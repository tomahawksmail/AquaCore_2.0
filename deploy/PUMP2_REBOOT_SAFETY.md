# Pump 2 reboot safety — PH7 / physical header pin 19

**Incident (2026-12-27):** Pump 2 unexpectedly ran while Orange Pi Zero 2W
was rebooting during a microSD/boot failure. Treat this as a physical
overdosing risk until hardware wiring is corrected.

## Immediate physical protection (before fixing the operating system)

1. **Remove power from Pump 2** or disconnect its motor load. Do not rely on
   `PUMP2_ENABLED=0`, the web switch, a database value, or a new Python release
   to keep it OFF during board boot, resets, or kernel crashes.
2. Confirm the pump is switched by a normally-open (NO) power contact: a relay
   with no power/coil drive must leave Pump 2 unpowered.
3. PH7 / header 19 / gpiochip1 offset 231 also has **SPI1_MOSI** alternate
   function. Firmware, pinmux overlays, or a floating active-low relay input
   can change its level **before the Python worker runs**.
4. With the load isolated, identify the actual relay module's input thresholds
   and any existing pull-up. Add an appropriately designed **external fail-OFF
   bias or independent power interlock**. If a suitable pull-up is used, it must
   use safe **3.3 V GPIO levels**, never 5 V into a 3.3 V Orange Pi GPIO.
   A pull-up alone may not prevent deliberate boot firmware SPI activity:
   choose an independent fail-OFF pump-power interlock for reliable protection.
5. Test repeated cold boots, warm reboots, worker crashes, and power failures
   using a test lamp or water collected **outside the aquarium**, not
   fertilizer entering the tank.

**Software alone cannot guarantee a relay's state before the OS loads**.
Never use this software as the only overdose safeguard.

## Software interlock implemented in relay_controller.py

- Pump 2 is already disabled by default: `PUMP2_ENABLED=0`. Keep it disabled
  until the wiring and physical interlock are safe.
- Even when explicitly enabled with `PUMP2_ENABLED=1`, it **cannot execute**
  a scheduled, manual, or calibration pulse on worker startup.
- Each **live relay-worker start** deletes `/run/aquacore/pump2-armed`.
  This also disarms it after any service restart, not just a cold reboot.
- An enabled Pump 2 line is claimed as GPIO HIGH / relay OFF initially.
  Disarmed state holds it OFF **while the worker owns the line**.
- Pending old Pump 2 manual/queued commands are discarded on worker restart.
- The worker must run for at least 60 seconds after startup and then receive
  an explicit local root-owned, mode 600 arming marker before Pump 2 can dose.
- Removing the marker while running forces an active Pump 2 pulse OFF during
  the next worker cycle (nominally 1 second, not an emergency-stop circuit).
- Pump 1 and other relay schedules are not changed.

## Deploy (only after Armbian and the microSD have been recovered)

**Keep Pump 2 physically disconnected** until boot behaviour has been verified.
On the recovered Orange Pi:

```bash
sudo systemctl stop aquacore-relays.service
sudo -u aquacore git -C /opt/aquacore pull --ff-only origin master
# If already enabled, temporarily disable Pump 2 in the environment:
sudoedit /etc/aquacore/web.env
# Confirm PUMP2_ENABLED=0 while validating, do not enable it yet.
sudo systemctl start aquacore-relays.service
sudo journalctl -u aquacore-relays.service -n 60 --no-pager
```

This feature has no database schema migration. Update code **after the PR is
merged**, not by downloading an unreviewed branch.

## Explicit rearm after safety tests

Only after verifying physical OFF on boot, relay wiring, safe power isolation,
and a stable running Orange Pi:

1. Set `PUMP2_ENABLED=1` in `/etc/aquacore/web.env` if appropriate.
2. Start/restart both web and relay services. Each relay-worker restart
   **automatically disarms Pump 2**.
3. Wait until the worker has run for at least 60 seconds. Confirm logs,
   intended schedule, tubing position and pump state.
4. Arm it locally using this **root-only** marker:

```bash
sudo install -d -o root -g root -m 700 /run/aquacore
sudo install -o root -g root -m 600 /dev/null /run/aquacore/pump2-armed
sudo journalctl -u aquacore-relays.service -n 30 --no-pager
```

To disarm immediately (worker attempts physical OFF within its next cycle):

```bash
sudo rm -f /run/aquacore/pump2-armed
```

**The marker is NOT an emergency stop**. Disconnect motor power for immediate
safety. Pump 2 will need this manual arming step **after every reboot and
every relay-worker restart**. A failed or unavailable MariaDB will not grant
arming permission.

## Checks

```bash
systemctl is-active aquacore-relays.service
sudo gpioinfo -c gpiochip1 231
sudo journalctl -u aquacore-relays.service -b --no-pager | grep -Ei 'Pump 2|fertilizer'
sudo grep -E '^PUMP2_ENABLED=' /etc/aquacore/web.env
```

Do not use `gpioset` or another writer to change the pin while the worker
owns it. Inspect `/boot/armbianEnv.txt` for SPI overlays without changing
them while the pump is connected. Avoid pin 19 for a safety-critical pump
if SPI is enabled; moving wires requires an explicit, separately validated
GPIO mapping change.
