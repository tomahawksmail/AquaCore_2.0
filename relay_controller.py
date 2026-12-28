#!/usr/bin/env python3
"""AquaCore Orange Pi: apply database-requested equipment states to relays.

Run scheduler.py separately. Existing equipment status fields are read-only.
Only fertilizer_pump_status is published as the worker's commanded ON/OFF state.
Default mode is DRY RUN; pass --apply after testing pin assignments.
"""
import argparse
import logging
import os
import signal
import subprocess
import threading
from datetime import datetime
import gpiod
from gpiod.line import Direction, Value
import time

import pymysql
from pymysql.cursors import DictCursor
from dotenv import load_dotenv
from fertilizer_math import calibrated_seconds
from pump2_boot_safety import disarm_for_new_worker, is_armed

LOG = logging.getLogger("aquacore.relay")
RUNNING = True

# Orange Pi Zero 2W relay layout, by physical relay channel:
# CO2=PI0(256); Oxygen=PI6(262); Main Light=PH5(229);
# Backlight=PI16(272); Plant Light=PC12(76); UV=PH4(228);
# CPU cooler=PH8(232); Pump 1=PH6(230); Pump 2=PH7(231).
# Unassigned: PH9(233).
# Each pair is (PHYSICAL_HEADER_PIN, SUNXI_GPIO_NUMBER).
# Controlled using libgpiod v2 on gpiochip1.
PIN_MAP = {
    "co2_status": (29, 256),         # CO2 -> PI0 / header 29 (previous UV output)
    "o2_status": (22, 262),          # 2 PI6
    "MasterL_status": (24, 229),     # PH5
    "Backlight_status": (37, 272),   # 5 PI16
    "PlantL_status": (36, 76),       # 6 PC12
    "UV_status": (18, 228),          # UV -> PH4 / header 18 (previous CO2 output)
}

# Unused relay channels: kept unconfigured/uncontrolled.
SPARE_PIN_MAP = {
    "spare_ph9": (26, 233),  # PH9 / physical 26 (previous pump output)
}

COOLER_PIN = (21, 232)  # PH8 / physical pin 21
PUMP_PIN = (23, 230)    # Pump 1 / PH6 / physical pin 23; active-low
PUMP2_PIN = (19, 231)   # Pump 2 / PH7 / physical pin 19; verify SPI overlay and wiring
PUMP_MAX_SECONDS = 60
PUMP2_STARTUP_LOCK_SECONDS = 60  # additionally block arming during worker startup
RELAY_BOOT_WAIT_SECONDS = 60  # minimum safe-hold after start or preflight failure
RELAY_PREFLIGHT_READS = 3
RELAY_ARM_FILE = "/run/aquacore/relays-armed"

def relay_auto_resume():
    """Default manual arming: a healthy boot cannot unexpectedly energize loads."""
    return os.getenv("RELAY_AUTO_RESUME", "0").strip().lower() in ("1", "true", "yes", "on")


class RelayStartupGate:
    """Require continuous healthy checks and a minimum stable OFF interval.

    This is a userspace interlock; it has no effect before the GPIO line is
    claimed, during bootloader activity, or when Linux/power is unavailable.
    """
    def __init__(self, auto_resume=False, started=None):
        self.auto_resume = auto_resume
        self.since = time.monotonic() if started is None else started
        self.healthy_reads = 0

    def healthy(self):
        self.healthy_reads += 1

    def fault(self, now=None):
        self.since = time.monotonic() if now is None else now
        self.healthy_reads = 0

    def ready(self, now=None):
        now = time.monotonic() if now is None else now
        return (self.healthy_reads >= RELAY_PREFLIGHT_READS
                and now - self.since >= RELAY_BOOT_WAIT_SECONDS)

    def permitted(self, arm_marker, now=None):
        return self.ready(now) and (self.auto_resume or arm_marker)


def validate_relay_preflight(pins):
    """Read-only health checks: clock, scheduler, MariaDB and complete status.

    GPIO ownership is verified separately when libgpiod claims the lines.
    This cannot measure relay contact position, motor flow or electrical OFF.
    """
    if datetime.now().year < 2025:
        raise RuntimeError("System clock has not been set; schedules unsafe")
    scheduler = subprocess.run(
        ["systemctl", "is-active", "--quiet", "aquacore-scheduler.service"],
        check=False, timeout=3
    )
    if scheduler.returncode != 0:
        raise RuntimeError("aquacore-scheduler.service is not active")
    rows = get_status(pins)
    invalid = {name: rows.get(name) for name in pins
               if rows.get(name) not in ("checked", "unchecked")}
    if invalid:
        raise RuntimeError("Invalid relay status: " + repr(invalid))
    with database() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM options")
            if cursor.fetchone()["n"] != 1:
                raise RuntimeError("Expected one options row")
            if pump_enabled(2):
                cursor.execute("SELECT COUNT(*) AS n FROM fertilizer_pump2")
                if cursor.fetchone()["n"] != 1:
                    raise RuntimeError("Expected one Pump 2 configuration row")
    return rows


def hold_aquarium_outputs_off(request, pins, pumps, apply=True):
    """Drive all *claimed* aquarium channels HIGH/OFF, excluding CPU cooler.

    An unchecked GPIO or floating boot-time pin cannot be made safe by this
    function. External normally-open power control is still required.
    """
    if not apply or request is None:
        return
    for pump in pumps:
        if pump.apply and pump.active:
            pump.off(status="interrupted")
    for _physical, line in pins.values():
        request.set_value(line, Value.ACTIVE)
    for pump in pumps:
        if pump.apply:
            request.set_value(pump.pin[1], Value.ACTIVE)

def pump_enabled(number):
    """Independent opt-in flag for each pump. Existing Pump 1 installs stay enabled."""
    if number not in (1, 2):
        raise ValueError("Unsupported pump number")
    default = "1" if number == 1 else "0"
    return os.getenv(f"PUMP{number}_ENABLED", default).strip().lower() in ("1", "true", "yes", "on")

CPU_TEMP_PATH = "/sys/class/thermal/thermal_zone0/temp"
COOLER_ON_C = 70.0
COOLER_OFF_C = 65.0
COOLER_CONFIG_REFRESH_SECONDS = 10

def load_cooler_thresholds(previous=(COOLER_ON_C, COOLER_OFF_C)):
    """Get saved hysteresis values; retain last safe settings on DB failure."""
    try:
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT cooler_on_c,cooler_off_c FROM options LIMIT 1")
                row=cursor.fetchone()
        if not row:
            raise ValueError("Cooler settings not found")
        on=float(row["cooler_on_c"])
        off=float(row["cooler_off_c"])
        if not 50 <= on <= 85 or not 40 <= off <= 80 or on-off < 3:
            raise ValueError("Invalid cooler hysteresis thresholds")
        return (on,off)
    except (pymysql.MySQLError, OSError, ValueError, TypeError, KeyError):
        LOG.exception("Cooler thresholds unavailable; retaining previous safe values")
        return previous



def cpu_temperature_c(path=CPU_TEMP_PATH):
    """Read CPU temperature in degrees C; reject missing/implausible readings."""
    with open(path, "r", encoding="ascii") as file:
        raw = file.read().strip()
    temperature = float(raw) / 1000.0
    if not -20 <= temperature <= 130:
        raise ValueError("CPU temperature out of range: " + str(temperature))
    return temperature


def desired_cooler_on(temperature, previous_on, on_c=COOLER_ON_C, off_c=COOLER_OFF_C):
    """Hysteresis with independent ON/OFF thresholds."""
    if temperature > on_c:
        return True
    if temperature <= off_c:
        return False
    return previous_on


def update_cooler(request, previous_on, apply, thresholds=(COOLER_ON_C, COOLER_OFF_C)):
    try:
        temperature = cpu_temperature_c()
        on = desired_cooler_on(temperature, previous_on, *thresholds)
        description = f"{temperature:.1f}C"
    except (OSError, ValueError) as exc:
        # Cooling is fail-on if the CPU temperature cannot be read.
        on = True
        description = f"temperature unavailable ({exc}); fail-on"
    if previous_on is None or on != previous_on:
        if apply:
            if request is None:
                raise RuntimeError("GPIO request unavailable")
            request.set_value(COOLER_PIN[1], Value.INACTIVE if on else Value.ACTIVE)
        LOG.info("CPU cooler %s at %s (%s)", "ON" if on else "OFF", description,
                 "APPLIED" if apply else "DRY RUN")
    return on


def load_config():
    load_dotenv(os.getenv("AQUACORE_ENV", "/home/orangepi/AquaCore/.env"))
    all_pins = [physical for physical, _ in (*PIN_MAP.values(), *SPARE_PIN_MAP.values(), COOLER_PIN, PUMP_PIN, PUMP2_PIN)]
    if len(set(all_pins)) != len(all_pins):
        raise ValueError('Duplicate physical header pins across relay modules')
    return dict(PIN_MAP)

def database():
    config = {
        "host": os.getenv("DB_HOST") or os.getenv("HOST"),
        "user": os.getenv("DB_USER") or os.getenv("USER"),
        "password": os.getenv("DB_PASSWORD") or os.getenv("PASSWORD"),
        "database": os.getenv("DB_NAME") or os.getenv("DATABASE"),
        "connect_timeout": 4,
        "read_timeout": 4,
        "write_timeout": 4,
        "cursorclass": DictCursor,
        "autocommit": True,
    }
    if not config["database"] or not config["user"]:
        raise RuntimeError("Database credentials not configured")
    return pymysql.connect(**config)

def get_status(pins):
    fields = ", ".join("`" + name + "`" for name in pins)
    with database() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT " + fields + " FROM `status`")
            rows = cursor.fetchall()
    if len(rows) != 1:
        raise RuntimeError("Expected exactly one status row; got " + str(len(rows)))
    return rows[0]

def request_relay_lines(pins):
    """Claim aquarium and cooler GPIO lines in one persistent request."""
    line_ids=[number for _,number in pins.values()] + [COOLER_PIN[1]]
    if pump_enabled(1):
        line_ids.append(PUMP_PIN[1])
    if pump_enabled(2):
        line_ids.append(PUMP2_PIN[1])
    settings=gpiod.LineSettings(direction=Direction.OUTPUT,output_value=Value.ACTIVE)
    # No active_low flag: ACTIVE means physical HIGH; on the relay module HIGH = OFF.
    request=gpiod.request_lines("/dev/gpiochip1",consumer="aquacore-relays",
                               config={tuple(line_ids):settings})
    return request


def setup_pins(pins, apply):
    for field,(physical,pin) in pins.items():
        LOG.info("%s => physical pin %s / chip1 offset %s",field,physical,pin)
    LOG.info("CPU cooler => physical pin %s / chip1 offset %s", *COOLER_PIN)
    LOG.info("Fertilizer Pump 1 => pin %s / chip1 offset %s; enabled=%s",
             *PUMP_PIN, pump_enabled(1))
    LOG.info("Fertilizer Pump 2 => pin %s / chip1 offset %s; enabled=%s",
             *PUMP2_PIN, pump_enabled(2))
    return request_relay_lines(pins) if apply else None


def apply_states(rows,pins,previous,apply,request=None):
    for field,(physical,pin) in pins.items():
        state=rows[field]
        if state not in ("checked","unchecked"):
            LOG.warning("Ignoring invalid state %s=%r",field,state)
            continue
        if previous.get(field)==state:
            continue
        # Active-low relay input: LOW energizes; HIGH de-energizes.
        level=Value.INACTIVE if state=="checked" else Value.ACTIVE
        if apply:
            if request is None:
                raise RuntimeError("GPIO request unavailable")
            request.set_value(pin,level)
        LOG.info("%s -> %s, pin %s / line %s (%s)",field,state,physical,pin,
                 "APPLIED" if apply else "DRY RUN")
        previous[field]=state


class FertilizerPump:
    """At-most-once manual and scheduled pulses, with bounded GPIO runtime.

    Progress records describe GPIO commands, not measured liquid movement.
    The OFF timer runs independently of database and UI polling.
    """
    def __init__(self, request, apply, *, table="options", pin=PUMP_PIN, status_field="fertilizer_pump_status", activation_gate=None):
        if table not in ("options", "fertilizer_pump2"):
            raise ValueError("Invalid pump table")
        if status_field not in ("fertilizer_pump_status", "fertilizer_pump2_status"):
            raise ValueError("Invalid pump status field")
        self.table = table
        self.pin = pin
        self.status_field = status_field
        self.request = request
        self.apply = apply
        self.activation_gate = activation_gate
        self.lock = threading.Lock()
        self.timer = None
        self.active = False
        self.pulse_request_id = None
        self.generation = 0  # invalidate callbacks from an older pump pulse
        self.last_published = None  # status.fertilizer_pump_status, only in LIVE mode
        self.created_at = time.monotonic()
        if apply:
            # The freshly claimed line is initialized HIGH/OFF. A previous
            # interrupted run must never display as still running.
            # A DB failure at boot must NOT prevent the worker from holding
            # its already-claimed GPIO lines OFF during later preflight.
            try:
                with database() as connection:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f"UPDATE {self.table} SET fertilizer_pulse_state='interrupted',"
                            "fertilizer_pulse_finished_at=NOW(3) "
                            "WHERE fertilizer_pulse_state='running'"
                        )
                        if self.table == "fertilizer_pump2":
                            # Never replay a pending Pump 2 pulse from before reboot,
                            # even when its timestamp happens to be recent.
                            cursor.execute(
                                "UPDATE fertilizer_pump2 SET "
                                "fertilizer_manual_processed_id=GREATEST("
                                "fertilizer_manual_processed_id,fertilizer_manual_request_id),"
                                "fertilizer_pulse_state='interrupted',"
                                "fertilizer_pulse_finished_at=NOW(3) "
                                "WHERE fertilizer_pulse_state IN ('queued','stop_requested') "
                                "OR fertilizer_manual_processed_id<fertilizer_manual_request_id"
                            )
            except (pymysql.MySQLError, OSError, RuntimeError) as exc:
                LOG.error("Cannot clear old pump %s state during startup: %s; "
                          "all aquarium outputs remain OFF until preflight succeeds",
                          self.table, exc)

    def sync_status(self):
        """Mirror commanded GPIO pump state to the existing status singleton.

        Never read this field as a command to energize the pump. GPIO is driven
        only by calibrated schedules and guarded manual requests.
        Database I/O occurs OUTSIDE the relay lock so it cannot delay the
        timer-driven automatic OFF. A sub-second run can be momentarily stale.
        """
        if not self.apply:
            return
        with self.lock:
            desired = "checked" if self.active else "unchecked"
        if self.last_published == desired:
            return
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) AS n FROM `status`")
                if cursor.fetchone()["n"] != 1:
                    raise RuntimeError("Expected one status row for pump sync")
                cursor.execute(
                    f"UPDATE `status` SET `{self.status_field}`=%s",
                    (desired,)
                )
        self.last_published = desired
        LOG.info("fertilizer_pump_status => %s (GPIO requested; not flow feedback)",desired)

    def record_pulse_end(self, request_id, status):
        if request_id is None or not self.apply:
            return
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {self.table} SET fertilizer_pulse_state=%s,"
                    "fertilizer_pulse_finished_at=NOW(3) "
                    "WHERE fertilizer_pulse_request_id=%s "
                    "AND fertilizer_pulse_state IN ('running','stop_requested')",
                    (status, request_id)
                )

    def off(self, completed=True, status=None, expected_generation=None):
        """Switch OFF; an old timer can never stop a newer pump run."""
        request_id = None
        state = status or ("completed" if completed else "interrupted")
        with self.lock:
            if expected_generation is not None and expected_generation != self.generation:
                return
            self.generation += 1
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            on_before = self.active
            request_id = self.pulse_request_id
            try:
                if self.apply and self.request is not None:
                    self.request.set_value(self.pin[1], Value.ACTIVE)  # HIGH=OFF
            except OSError:
                LOG.exception("Fertilizer GPIO OFF failed")
                state = "failed"
            finally:
                self.active = False
                self.pulse_request_id = None
            if on_before:
                LOG.info("Fertilizer pump OFF (%s)",state)
        if request_id is not None:
            try:
                self.record_pulse_end(request_id,state)
            except pymysql.MySQLError:
                LOG.exception("Unable to record pump stop: physical OFF was attempted")

    def close(self):
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
        self.off(completed=False)

    def activate(self, duration, source, request_id=None):
        """Start one GPIO pulse after recording the relay worker's start."""
        if not self.apply:
            return
        if self.activation_gate is not None and not self.activation_gate():
            raise RuntimeError("Aquarium equipment disarmed or preflight incomplete")
        # Defense in depth: even a future new caller of activate() cannot
        # bypass the per-worker manual arming and startup stability window.
        if self.table == "fertilizer_pump2" and (
                not is_armed() or
                time.monotonic() - self.created_at < PUMP2_STARTUP_LOCK_SECONDS):
            raise RuntimeError("Pump 2 disarmed or still in boot safety window")
        if not 0.25 <= float(duration) <= PUMP_MAX_SECONDS:
            raise ValueError("Unsafe fertilizer pulse duration")
        if request_id is not None:
            with database() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"UPDATE {self.table} SET fertilizer_pulse_state='running',"
                        "fertilizer_pulse_started_at=NOW(3),"
                        "fertilizer_pulse_finished_at=NULL,"
                        "fertilizer_pulse_duration_seconds=%s "
                        "WHERE fertilizer_pulse_request_id=%s "
                        "AND fertilizer_manual_processed_id=%s "
                        "AND fertilizer_pulse_state='queued'",
                        (duration,request_id,request_id)
                    )
                    if cursor.rowcount != 1:
                        LOG.warning("Fertilizer pulse %s is not in queued state",request_id)
                        return
        try:
            with self.lock:
                if self.active:
                    raise RuntimeError("Fertilizer pulse already active")
                self.request.set_value(self.pin[1], Value.INACTIVE)  # LOW=ON
                self.active = True
                self.pulse_request_id = request_id
                self.generation += 1
                timer = threading.Timer(
                    duration, self.off, kwargs={"expected_generation": self.generation}
                )
                timer.daemon = True
                self.timer = timer
                timer.start()
        except Exception:
            with self.lock:
                self.active = False
                self.pulse_request_id = None
                if self.timer is not None:
                    self.timer.cancel()
                    self.timer = None
                try:
                    self.request.set_value(self.pin[1], Value.ACTIVE)  # best-effort OFF
                except OSError:
                    LOG.exception("Unable to deactivate fertilizer relay after start error")
            if request_id is not None:
                try:
                    self.record_pulse_end(request_id,"failed")
                except pymysql.MySQLError:
                    LOG.exception("Unable to record failed fertilizer activation")
            raise
        LOG.info("Fertilizer pump ON for %.2f seconds (%s)",float(duration),source)

    def poll_manual(self):
        """At-most-once manual request; reject stale requests after restart."""
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT fertilizer_manual_request_id AS manual_request_id,"
                    "fertilizer_manual_processed_id AS manual_processed_id,"
                    "fertilizer_manual_requested_at AS manual_requested_at,"
                    "fertilizer_manual_duration_seconds AS manual_duration_seconds,"
                    "fertilizer_manual_kind AS manual_kind,"
                    "fertilizer_pulse_state AS pulse_state,NOW() AS db_now "
                    f"FROM {self.table} LIMIT 1"
                )
                row = cursor.fetchone()
                if row is None:
                    raise RuntimeError("Missing options row")
                request_id = int(row["manual_request_id"])
                if request_id <= int(row["manual_processed_id"]):
                    return False
                age = ((row["db_now"]-row["manual_requested_at"]).total_seconds()
                       if row["manual_requested_at"] else 9999)
                duration = float(row["manual_duration_seconds"])
                kind = row["manual_kind"]
                if row["pulse_state"] == "stop_requested":
                    if self.apply:
                        cursor.execute(
                            f"UPDATE {self.table} SET fertilizer_manual_processed_id=%s,"
                            "fertilizer_pulse_state='stopped',"
                            "fertilizer_pulse_finished_at=NOW(3) "
                            "WHERE fertilizer_manual_request_id=%s "
                            "AND fertilizer_pulse_state='stop_requested'",
                            (request_id, request_id)
                        )
                    LOG.info("Manual pump request %s canceled before GPIO ON", request_id)
                    return True
                if not self.apply:
                    LOG.info("DRY RUN: pending %s fertilizer pulse %.2fs (age %.1fs)",
                             kind,duration,age)
                    return True
                # Claim before physical activation to prevent accidental re-doses.
                cursor.execute(
                    f"UPDATE {self.table} SET fertilizer_manual_processed_id=%s "
                    "WHERE fertilizer_manual_request_id=%s "
                    "AND fertilizer_manual_processed_id<%s",
                    (request_id,request_id,request_id)
                )
                if cursor.rowcount != 1:
                    return False
        if (not 0 <= age <= 15 or not 0.25 <= duration <= PUMP_MAX_SECONDS
                or kind not in ("dose","calibration","manual")):
            LOG.warning("Skipped stale/invalid fertilizer request %s (age %.1fs)",
                        request_id,age)
            with database() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"UPDATE {self.table} SET fertilizer_pulse_state='skipped',"
                        "fertilizer_pulse_finished_at=NOW(3) "
                        "WHERE fertilizer_pulse_request_id=%s "
                        "AND fertilizer_pulse_state='queued'",
                        (request_id,)
                    )
            return True
        self.activate(duration,kind,request_id)
        return True

    def poll_stop(self):
        """Honor OFF within the normal 1s worker cycle; no web GPIO access."""
        if not self.apply:
            return False
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT fertilizer_pulse_request_id AS pulse_request_id,"
                    "fertilizer_pulse_kind AS pulse_kind,"
                    "fertilizer_pulse_state AS pulse_state "
                    f"FROM {self.table} LIMIT 1"
                )
                row = cursor.fetchone()
                if not row or row["pulse_kind"] != "manual" or row["pulse_state"] != "stop_requested":
                    return False
                request_id = int(row["pulse_request_id"])
        if self.active and self.pulse_request_id == request_id:
            self.off(status="stopped")
        elif not self.active:
            # This covers an OFF request arriving after DB claim but before GPIO ON.
            with database() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"UPDATE {self.table} SET fertilizer_manual_processed_id=GREATEST("
                        "fertilizer_manual_processed_id,%s),"
                        "fertilizer_pulse_state='stopped',"
                        "fertilizer_pulse_finished_at=NOW(3) "
                        "WHERE fertilizer_pulse_request_id=%s "
                        "AND fertilizer_pulse_state='stop_requested'",
                        (request_id,request_id)
                    )
        return True

    def poll(self):
        # Disabled pumps never claim schedules, queue entries, or GPIO lines.
        if not self.apply:
            return
        if self.poll_stop():
            return
        if self.active:
            return
        if self.poll_manual():
            return
        # Only accept a dose in the first ten seconds of its scheduled minute.
        # Never catch up a missed dose after a restart or clock change.
        with database() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT fertilizer_start_time AS start_time,"
                    "fertilizer_dose_ml AS dose_ml,"
                    "fertilizer_ml_per_second AS ml_per_second,"
                    "fertilizer_last_run_date AS last_run_date,"
                    "fertilizer_weekdays AS weekdays,"
                    f"NOW() AS db_now FROM {self.table} LIMIT 1"
                )
                config = cursor.fetchone()
                if not config:
                    raise RuntimeError("Missing options row; run fertilizer_options.sql")
                now = config["db_now"]
                duration = calibrated_seconds(config["dose_ml"],config["ml_per_second"])
                start = config["start_time"]
                if isinstance(start, str):
                    hour, minute = map(int, start.split(":")[:2])
                else:
                    hour = start.seconds // 3600
                    minute = (start.seconds // 60) % 60
                if duration is None:
                    return
                if not (int(config['weekdays']) & (1 << now.weekday())):
                    return
                if (now.hour != hour or now.minute != minute or
                        now.second >= 10 or config["last_run_date"] == now.date()):
                    return
                if not self.apply:
                    LOG.info("DRY RUN: would dose fertilizer for %.2f seconds",duration)
                    return
                cursor.execute(
                    f"UPDATE {self.table} SET fertilizer_last_run_date=CURDATE() "
                    "WHERE (fertilizer_last_run_date IS NULL "
                    "OR fertilizer_last_run_date<CURDATE()) "
                    "AND fertilizer_dose_ml=%s "
                    "AND fertilizer_ml_per_second=%s AND fertilizer_start_time=%s "
                    "AND (fertilizer_weekdays & %s) <> 0",
                    (config["dose_ml"],config["ml_per_second"],start,1 << now.weekday())
                )
                if cursor.rowcount != 1:
                    return
        LOG.info("Fertilizer scheduled dose claimed: %.2f seconds",duration)
        self.activate(duration,"scheduled")


def stop(_signum, _frame):
    global RUNNING
    RUNNING = False

def main():
    parser = argparse.ArgumentParser(description="AquaCore GPIO relay worker")
    parser.add_argument("--apply", action="store_true",
                        help="Actually write GPIO; default is dry-run")
    parser.add_argument("--interval", type=float, default=1.0)
    args = parser.parse_args()
    if args.interval < 0.2:
        parser.error("interval must be at least 0.2 seconds")
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    pins = load_config()
    if not args.apply:
        LOG.warning("DRY RUN: no GPIO changes will be made")
    else:
        LOG.warning("LIVE MODE: verify pin wiring and relay polarity first")
    # Existing relay commands may be stale after a crash. No aquarium load
    # is allowed to energize until post-boot checks and explicit arming.
    previous = {}
    if args.apply:
        disarm_for_new_worker()  # independent Pump 2 interlock
        disarm_for_new_worker(RELAY_ARM_FILE)  # all aquarium outputs
        LOG.warning("All aquarium relays DISARMED after worker start. "
                    "Software cannot control pins during bootloader/kernel "
                    "startup. Keep equipment isolated until hardware is safe.")
    request = setup_pins(pins, args.apply)
    worker_started = time.monotonic()
    boot_gate = RelayStartupGate(auto_resume=relay_auto_resume(),
                                started=worker_started)
    pump2_armed_logged = None
    last_gate_message = None
    was_permitted = False
    cooler_on = None
    cooler_thresholds = (COOLER_ON_C, COOLER_OFF_C)
    cooler_next_refresh = 0.0
    allow_pump_activation = lambda: boot_gate.permitted(
        is_armed(RELAY_ARM_FILE) if args.apply else False)
    pump = FertilizerPump(request, args.apply and pump_enabled(1),
                          activation_gate=allow_pump_activation)
    pump2 = FertilizerPump(request, args.apply and pump_enabled(2),
                           table="fertilizer_pump2", pin=PUMP2_PIN,
                           status_field="fertilizer_pump2_status",
                           activation_gate=allow_pump_activation)
    try:
      while RUNNING:
        # Keep CPU cooling independent of aquarium arming. On an unknown CPU
        # temperature, the cooler intentionally fails ON to protect the SoC.
        try:
            if time.monotonic() >= cooler_next_refresh:
                cooler_thresholds = load_cooler_thresholds(cooler_thresholds)
                cooler_next_refresh = time.monotonic() + COOLER_CONFIG_REFRESH_SECONDS
            cooler_on = update_cooler(request, cooler_on, args.apply, cooler_thresholds)
        except (OSError, RuntimeError, ValueError):
            LOG.exception("Cooler update failed")
        rows = None
        preflight_problem = None
        try:
            rows = validate_relay_preflight(pins)
            boot_gate.healthy()
        except (pymysql.MySQLError, OSError, RuntimeError,
                ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            preflight_problem = str(exc)
            boot_gate.fault()
            if was_permitted and args.apply:
                # A failure must require new deliberate arming, not just
                # restoration of a stale database or scheduler process.
                disarm_for_new_worker(RELAY_ARM_FILE)
            was_permitted = False
            previous.clear()

        permitted = (preflight_problem is None and boot_gate.permitted(
            is_armed(RELAY_ARM_FILE) if args.apply else False))
        if not permitted:
            if args.apply:
                try:
                    hold_aquarium_outputs_off(request, pins, (pump, pump2))
                except (OSError, pymysql.MySQLError, RuntimeError):
                    LOG.exception("CRITICAL: unable to hold relays HIGH/OFF; "
                                  "physical power isolation is required")
                    raise
            message = (("preflight failed: " + preflight_problem) if preflight_problem
                       else "waiting for 60s stable preflight" if not boot_gate.ready()
                       else "healthy; waiting for manual /run/aquacore/relays-armed"
                            if not boot_gate.auto_resume else "healthy; auto-resume enabled")
            if message != last_gate_message:
                LOG.warning("Aquarium outputs OFF: %s", message)
                last_gate_message = message
            # Publish both pump states as unchecked while disarmed.
            for pump_controller in (pump, pump2):
                try:
                    pump_controller.sync_status()
                except (pymysql.MySQLError, OSError, RuntimeError, ValueError):
                    LOG.exception("Unable to sync pump OFF status")
            time.sleep(args.interval)
            continue

        if not was_permitted:
            LOG.warning("Aquarium relay output gate OPEN after stable self-check; "
                        "restoring valid database commands")
            previous.clear()
        was_permitted = True
        last_gate_message = None

        try:
            pump.poll()
        except (pymysql.MySQLError, OSError, RuntimeError, ValueError, KeyError):
            LOG.exception("Pump 1 scheduling failed")
        try:
            pump.sync_status()
        except (pymysql.MySQLError, OSError, RuntimeError, ValueError, KeyError):
            LOG.exception("Unable to synchronize Pump 1 status")

        try:
            if pump2.apply:
                armed = is_armed()
                if armed != pump2_armed_logged:
                    LOG.warning("Pump 2 %s; output remains OFF unless worker "
                                "is stable and marker valid",
                                "ARMED" if armed else "DISARMED")
                    pump2_armed_logged = armed
                if not armed:
                    if pump2.active:
                        pump2.off(status="interrupted")
                elif time.monotonic() - worker_started >= PUMP2_STARTUP_LOCK_SECONDS:
                    pump2.poll()
        except (pymysql.MySQLError, OSError, RuntimeError, ValueError, KeyError):
            LOG.exception("Pump 2 scheduling failed")
        try:
            pump2.sync_status()
        except (pymysql.MySQLError, OSError, RuntimeError, ValueError, KeyError):
            LOG.exception("Unable to synchronize Pump 2 status")
        try:
            apply_states(rows, pins, previous, args.apply, request)
        except (pymysql.MySQLError, OSError, RuntimeError, ValueError, KeyError):
            LOG.exception("Relay command failed; dropping to OFF at next cycle")
            boot_gate.fault()
            previous.clear()
            was_permitted = False
            if args.apply:
                disarm_for_new_worker(RELAY_ARM_FILE)
                hold_aquarium_outputs_off(request, pins, (pump, pump2))
        time.sleep(args.interval)
    finally:
        pump.close()
        pump2.close()
        try:
            pump2.sync_status()
        except (pymysql.MySQLError,OSError,RuntimeError,ValueError,KeyError):
            LOG.exception("Pump 2 OFF status update failed")
        try:
            pump.sync_status()
        except (pymysql.MySQLError,OSError,RuntimeError,ValueError,KeyError):
            LOG.exception("Could not record fertilizer pump OFF during shutdown")
        if request is not None:
            # Before releasing, ask for OFF. Released line levels still are not
            # guaranteed by the kernel; use external hardware failsafes.
            for _field,(_physical,pin) in pins.items():
                try:request.set_value(pin,Value.ACTIVE)
                except OSError:LOG.exception("Unable to de-energize line %s",pin)
            try:
                request.set_value(COOLER_PIN[1], Value.INACTIVE)  # request cooling on shutdown
            except OSError:
                LOG.exception("Unable to energize CPU cooler on shutdown")
            request.release()

if __name__ == "__main__":
    main()
