# AquaCore 2.0 — ADS1115 A1 NTC wiring and calibration

This replaces the obsolete three-buffer pH procedure in the original
documentation branch. **Current software uses pH 6.86 and 4.01 only.**
For production deployment/migration, also read
[Two-buffer pH and database audit](PH_AND_DATABASE_AUDIT_20261116.md).

## Wiring: Orange Pi Zero 2W, ADS1115, NTC B3950

- **A0:** analog pH interface output.
- **A1:** waterproof, two-wire NTC **10 kΩ at 25°C, B3950**, wired with a
  separate **fixed 10 kΩ pull-up resistor** to a 3.3 V supply.
- **A3:** analog TDS interface output.
- **ADS1115:** configured for I²C bus 2, usually 0x48 with ADDR to GND;
  verify the live bus and address on your board.

```text
   Orange Pi / ADS1115                         Waterproof NTC probe

               +3.3 V ───────────────────────> ADS1115 VDD
                  │
          [fixed 10 kΩ resistor]
                  │
                  ├──────────────────────────> ADS1115 A1
                  │
         [NTC 10 kΩ B3950]
                  │
   common GND ────┴──────────────────────────> ADS1115 GND

   Orange Pi I²C SDA ────────────────────────> ADS1115 SDA
   Orange Pi I²C SCL ────────────────────────> ADS1115 SCL
   Orange Pi GND ────────────────────────────> ADS1115 GND
   ADS1115 ADDR ─────────────────────────────> GND (typically 0x48)
```

The **fixed resistor belongs above A1**, and the NTC belongs between
A1 and ground. Reversing them changes the voltage/temperature polarity.
The NTC's two bare leads have no polarity.

At 25°C, when both resistors are roughly 10 kΩ, A1 should read
approximately **1.65 V** on a 3.3 V supply. As temperature **rises**,
NTC resistance falls, so A1 voltage falls in this wiring arrangement.

The conversion used by `sensor_conversion.ntc_celsius` is:

```text
R_NTC = 10000 × V_A1 / (V_supply − V_A1)
```

The software then uses the B3950 beta equation.

**Electrical safety:** power off before wiring, share a common ground,
and NEVER apply 5 V to an ADS1115 input or Orange Pi 3.3 V I²C pin.
Check the actual Orange Pi I²C header pins and boot overlays instead
of assuming an unrelated board's SDA/SCL pin labels. The pH amplifier
must have a suitable ground and output voltage within the ADC input range.
Do not connect an old pH module T1/T2 output to the thermistor's A1 node.

## Read-only hardware check

After recovering the Armbian/microSD system and verifying the external
GPIO relay wiring is electrically isolated, inspect the sensor voltages:

```bash
sudo -u aquacore /opt/aquacore/.venv/bin/python \
    /opt/aquacore/sensorstest.py \
    --bus 2 --all-channels --ntc --once
```

This should print A0, A1, A3, and a derived water temperature. The
tester displays raw readings and illustrative estimates; it does not
automatically write calibration values into MariaDB. Check `/dev/i2c-*`
and service user's I²C group permissions if it cannot reach the bus.
A floating analog input can give a plausible voltage by accident.

## Enable and calibrate A1

Use **Settings → Sensor calibration → Temperature**, not legacy
environment-only NTC configuration. Enable the installed A1 NTC with
the actual measured divider supply (typically 3.3 V) and save.

1. Put the NTC and an independent reference thermometer in the **same**
   well-mixed water.
2. Let them stabilize, capture the A1 temperature measurement, enter the
   reference thermometer's reading, and save the temperature calibration.
3. Check that the displayed temperature is reasonable and stable before
   relying on pH or TDS compensation.

If the NTC is disabled, damaged, or uncalibrated, the current collector
must **not invent a default 22°C water temperature or provisional pH**.
Temperature and pH/TDS values may be unavailable until A1 is repaired.

## Two-buffer pH calibration — current software

Use fresh, labeled **pH 6.86** and **pH 4.01** solutions. Prepare powders
using the manufacturer's specified distilled/deionized water volume, if
applicable. These are real *buffer solutions*, never aquarium water
assumed to be a reference.

1. In **Settings → Sensor calibration → pH**, choose buffer 6.86.
2. Rinse and gently blot the pH probe. Place it in pH 6.86 buffer and wait
   for a stable A0 voltage.
3. Record the **actual liquid temperature**. To use A1 automatically,
   place the calibrated A1 NTC **in that same calibration liquid**; if
   A1 stays in the aquarium, enter the buffer temperature manually.
4. Capture pH 6.86, rinse between buffers, and repeat for pH 4.01.
5. Verify the captured voltages are distinct and stable, then save the
   **two-buffer** calibration. This writes two voltage/temperature
   references, not any pH 9.18 reference.

The last operator-supplied references were **2.54 V at pH 6.86**
and **3.04 V at pH 4.01**, both assumed at 25°C until the buffers are
remeasured. These are not proof of the actual aquarium pH.

When A0 is abnormal (for example 1.7–2.0 V), first verify fresh buffer
readings, a clean probe connector and A0 vs amplifier PO with a meter.
Do not offset the software calibration just to force a visually
plausible aquarium pH.

## TDS calibration and temperature

A3 is the analog TDS channel, but its estimated ppm depends on calibrated
A1 water temperature. Use **Settings → Sensor calibration → TDS** to
adjust the TDS factor against a suitable reference solution or known
measured standard. Do not infer calibration from a guessed drinking-water
value. A1 and A3 must be correctly wired before saving a factor.

## Separate Pump 2 reboot safety

**Do not power Pump 2 during Orange Pi boot verification.** PH7 / physical
pin 19 is shared with SPI and can energize a low-trigger relay before
the Python process runs. See
[Pump 2 reboot hardware safety requirements](PUMP2_REBOOT_SAFETY.md).
The software startup interlock does not provide a hardware fail-OFF.
