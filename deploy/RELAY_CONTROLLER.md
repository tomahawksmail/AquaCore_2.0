# AquaCore relay controller — Orange Pi Zero 2W

The running controller is `relay_controller.py`, owned by the systemd unit `aquacore-relays.service`. It uses **libgpiod v2** and `/dev/gpiochip1`. Do not use old `gpio -g` / `gpio readall` examples to infer the active mapping.

## Current GPIO wiring (November 2026)

| Device | Status field | SoC pin | gpiochip1 offset | Physical header |
| --- | --- | --- | ---: | ---: |
| CO₂ | `co2_status` | PI0 | 256 | 29 |
| Oxygen | `o2_status` | PI6 | 262 | 22 |
| Main light | `MasterL_status` | PH5 | 229 | 24 |
| Backlight | `Backlight_status` | PI16 | 272 | 37 |
| Plant light | `PlantL_status` | PC12 | 76 | 36 |
| UV sterilizer | `UV_status` | PH4 | 228 | 18 |
| Pump 1 | `fertilizer_pump_status` | PH6 | 230 | 23 |
| Pump 2 | `fertilizer_pump2_status` | PH7 | 231 | 19 |
| CPU cooler | internal CPU thermal logic | PH8 | 232 | 21 |
| Spare (uncontrolled) | none | PH9 | 233 | 26 |

CO₂ and UV physical outputs were swapped: **CO₂ is PI0 / 256 / physical 29**; **UV is PH4 / 228 / physical 18**. Pump 1 is controlled by `PUMP1_ENABLED` (default 1); Pump 2 by `PUMP2_ENABLED` (default 0). These flags are read from `/etc/aquacore/web.env` by the systemd services.

Relay inputs are **active LOW**: HIGH is requested OFF (`Value.ACTIVE` in this libgpiod configuration without `active_low=True`), LOW is requested ON (`Value.INACTIVE`). Do not connect relay coils or motors directly to Orange Pi GPIO. Verify voltage compatibility and arrange physical failsafe OFF bias; the kernel does *not* guarantee OFF after line release.

## Reboot and service-start safe hold (December 2026)

**Incident:** Pump 2 unexpectedly ran during a failed Orange Pi microSD
boot. A program cannot guarantee that an active-low relay will remain OFF
**before Linux owns the GPIO, after a crash, or while power is lost**.
Physical protection is required: normally-open pump power contacts,
appropriate input bias at safe 3.3 V levels, and an independent fail-OFF
interlock. PH7 / physical pin 19 also has SPI MOSI alternate function.
Disconnect ALL loads (pumps, CO2, UV, lights) while testing. Keep the CPU
cooler independently powered during hardware checks.

The new relay worker holds **all claimed aquarium channels HIGH/OFF** at
startup while it checks itself, instead of immediately obeying the last
database state. It does NOT claim spare pins or disabled Pump 2 pins.
The CPU cooler on PH8 is an intentional exception: it can switch ON if
the CPU is hot or its temperature cannot be measured.

The worker requires all of the following before it can command loads:

1. Armbian clock indicates a valid current year (2025 or later).
2. `aquacore-scheduler.service` is active (avoids stale saved states).
3. MariaDB responds, exactly one `options`/status row exists, every
   equipment status is `checked` or `unchecked`, and Pump 2 config
   exists when Pump 2 has been enabled.
4. At least 3 consecutive successful checks and 60 seconds of stable
   operation since worker start or a failed check.
5. **Explicit operator arming**, unless
   `RELAY_AUTO_RESUME=1` is deliberately configured. This environment
   flag defaults to **0**, so all aquarium outputs remain OFF across
   unattended reboots; do not enable auto-resume until the hardware is
   electrically tested fail-OFF.

The worker removes all relay arming on **every service restart**, including
unexpected crashes. An invalid status/database/scheduler during operation
forces claimed aquarium GPIO HIGH/OFF, cancels active pump pulses, and
removes the general manual arm marker. After fixing an issue, the
self-check and stable-OFF interval run again. Lost system power or a
failed GPIO output write is *not* a physically guaranteed OFF state.
Equipment status fields in MariaDB are **requested states, not feedback**
that a particular relay contact is actually open.

### Existing installation update — one script, no database overwrite

**Only after you copy/verify a MariaDB backup outside the microSD and
physically isolate all powered relay loads:**

```bash
cd /opt/aquacore
# After this PR is merged into GitHub master:
sudo -u aquacore git -C /opt/aquacore pull --ff-only origin master
sudo bash /opt/aquacore/deploy/update_existing_safe.sh
```

However, if you manually pull before running the updater, remember
that the update script itself also performs the same fast-forward pull.
It never starts the live relay worker, and starts only web/system metrics
and scheduler (plus restarts only already running sensor/Telegram services).
It does not run schema migrations, delete files, or overwrite the SQL
database or service secrets. It refuses dirty tracked checkout files.

To start an isolated software/hardware OFF check (load power disconnected):

```bash
sudo systemctl start aquacore-relays.service
sudo journalctl -u aquacore-relays.service -b -f
```

The service begins in OFF hold. Once logs say the self-check is healthy,
and after independently confirming active-low electrical polarity and
the external interlock, **a local root user** may arm general equipment:

```bash
sudo install -d -o root -g root -m 700 /run/aquacore
sudo install -o root -g root -m 600 /dev/null /run/aquacore/relays-armed
```

To disarm general aquarium outputs:

```bash
sudo rm -f /run/aquacore/relays-armed
```

Pump 2 has a **separate** required root-owned
`/run/aquacore/pump2-armed` marker and remains OFF without it even when
general equipment is armed. See [Pump 2 safety](PUMP2_REBOOT_SAFETY.md).
Neither deleting markers nor stopping a service is an emergency
power-disconnect mechanism. Disconnect the physical load supply.

`RELAY_AUTO_RESUME=1` is **opt-in** only and causes automatic restoration
of last scheduled database states after healthy checks and the OFF interval.
It does not bypass the independent Pump 2 interlock. Do not enable it
without repeated cold boot and crash tests with equipment isolated.

There is NO benefit from deleting arbitrary project files or MariaDB
history to free disk space: the previously examined 64 GB microSD was
only 5% used. Avoid removing unknown services, old on-disk databases or
calibration records.

## Read-only inspection while AquaCore is running

```bash
systemctl is-active aquacore-relays.service
gpioinfo -c gpiochip1 256 262 229 272 76 228 230 231 232
sudo grep -E 'PH4|PI0|PI6|PH5|PI16|PC12|PH6|PH7|PH8' /sys/kernel/debug/pinctrl/300b000.pinctrl/pinmux-pins
sudo journalctl -u aquacore-relays.service -n 40 --no-pager
```

`gpioinfo` shows ownership, direction and (on supporting versions) configuration, **not a guaranteed actual voltage measurement**. `gpioget` may return “Device or resource busy” for lines held by AquaCore; don't stop the service merely to read a pin.

## Bounded manual relay click test (no aquarium/mains loads)

**Safety requirements:** Disconnect **every** controlled external load, including UV, CO₂ solenoid, pumps and lights. The relay service also controls the CPU cooling fan on PH8, so provide independent CPU cooling during testing and monitor CPU temperature. Check all relay outputs are electrically isolated and the board has stable OFF bias when GPIO is released. Only test the *relay input*, never directly energize a mains or aquarium load. Perform a one-channel test with an appropriate 3.3V-compatible relay module. If any prerequisite cannot be met, do not perform the manual test.

1. Confirm the active `relay_controller.py` mapping from the local checkout and stop the worker *after* loads are isolated:
   ```bash
   grep -E '"(co2_status|o2_status|MasterL_status|Backlight_status|PlantL_status|UV_status)"|PUMP(2)?_PIN|COOLER_PIN' /opt/aquacore/relay_controller.py
   sudo systemctl stop aquacore-relays.service
   ```
2. Run this single-purpose test. Change `LINE=256` to the mapped line you want to test. It requests **HIGH/OFF immediately**, then holds LOW/ON for **0.5 seconds**, then HIGH/OFF again. It is not suitable for the CPU cooler channel:
   ```bash
   cd /opt/aquacore
   sudo LINE=256 .venv/bin/python - <<'PY'
import os
import time
import gpiod
from gpiod.line import Direction, Value

line = int(os.environ["LINE"])
allowed = {256, 262, 229, 272, 76, 228, 230, 231}
if line not in allowed:
    raise SystemExit("Unknown or disallowed relay line")
with gpiod.request_lines(
    "/dev/gpiochip1",
    consumer="aquacore-manual-test",
    config={line: gpiod.LineSettings(
        direction=Direction.OUTPUT,
        output_value=Value.ACTIVE,  # physical HIGH = OFF
    )},
) as request:
    print(f"Line {line}: HIGH/OFF")
    time.sleep(1)
    try:
        print(f"Line {line}: LOW/ON for 0.5s")
        request.set_value(line, Value.INACTIVE)
        time.sleep(0.5)
    finally:
        request.set_value(line, Value.ACTIVE)  # physical HIGH = OFF
        print(f"Line {line}: HIGH/OFF")
        time.sleep(1)
print("Released GPIO; OFF state is not guaranteed after release")
PY
   ```
3. After safely restoring equipment connections and confirming valid schedules/states and fan operation, start the sole relay worker:
   ```bash
   sudo systemctl start aquacore-relays.service
   sudo systemctl is-active aquacore-relays.service
   sudo journalctl -u aquacore-relays.service -n 30 --no-pager
   ```

The worker now holds claimed aquarium outputs HIGH/OFF on startup until it passes the 60-second self-check and is explicitly armed (or an operator deliberately enables automatic resume). Do not reconnect aquarium/mains loads until you have confirmed those commands and output polarity. Never run a manual `gpioset` process concurrently with the worker.

## Database scheduling versus physical state

`scheduler.py` computes status requests, and the relay worker drives GPIO. The database flags (`checked` or `unchecked`) indicate *commands*, not independent physical feedback. A GPIO/DB failure can leave a relay in its last state; use hardware interlocks for critical loads. Pump manual/calibration is handled by independent safeguarded APIs and the relay worker; do **not** toggle pump GPIO while those services are running.

## Legacy notes

Older `deploy/NATIVE_ARMBIAN.md` sections describe earlier relay maps and obsolete pump SQL migrations. The current source code and this document take precedence. Use the current `deploy/FERTILIZER_PUMP2.md` for the two pump wiring and enable flags.
