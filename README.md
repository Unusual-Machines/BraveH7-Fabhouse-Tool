# BraveH7FabhouseTesting

Windows station for contract manufacturers. It flashes BraveH7 **V4.2** boards with PX4
(19-0066-001, v1.17.0), writes the OSD font, tests the onboard sensors, and logs every run.
It works on several boards at once and does not flash any other product.

## For operators

1. Plug the boards in over USB. New boards appear on their own. If one does not, unplug it
   and hold its BOOT button while plugging it back in.
2. Lay the boards still on the bench. Press **Flash**.
3. Do not touch the boards while the bar is yellow. Each card shows its step, the time so far
   and a progress bar that keeps moving.
4. Every card ends as green **PASS** or red **FAIL**. Unplug the boards and start the next batch.

Let it finish: closing the app or unplugging early leaves the board half-written. (It is not
ruined. Plug it back in, with BOOT held if it does not appear, and flash it again.) If a write
stops moving, the app ends it within about a minute and shows FAIL: unplug that board and plug
it back in before retrying.

To retry failed boards, press **Retry Failed Boards**: boards that passed are left alone.
**Test Only** repeats the sensor tests without flashing.

The TESTS dots are the steps below, in order (seven when the magnetometer is not tested): grey not run, green passed, red
failed. Point at them for the names. **Show details** opens the board's full log.

## What is tested

| Step | Passes when |
|---|---|
| Flash | PX4 was written and its CRC checked by the board |
| Firmware Check | the board reports `UMAC_BRAVEH7V4`, PX4 1.17.0, and the same MCU UID |
| OSD Font | the OSD chip confirms all 256 characters were written |
| IMU1, IMU2 (ICM42688P) | detected, updating, acceleration is about 1 g, gyro is near zero |
| IMU agreement | both IMUs measure gravity in the same direction |
| Barometer (MS5611) | detected, updating, pressure is 700 to 1080 hPa |
| Magnetometer (IST8310) | detected, updating, field is 0.05 to 3 Gauss |

If only a "board moved" type of check fails, the sensors are tested once more automatically.

If the magnetometer is not detected, the app also checks its I2C lines and says which it is:
no pull-up resistor, a line stuck low, the chip at the wrong address, or good lines and a silent
chip. A silent chip on good lines is often not a fault: on some boards the IST8310 stops
answering, stays silent through every reset, and works again once power is removed. So unplug
the board, plug it back in and press **Test Only** before calling it bad.

**Not tested:** the W25Q128 flash chip (this PX4 build has no driver for it; the CSV says
`NOT TESTED`), the SD card slot, connectors, motor outputs, and the video output itself.

V4.2 and V4.3 boards look identical to this tool. Make sure only V4.2 boards reach it.

## Setting up a station

1. Copy the `BraveH7FabhouseTesting-<version>` folder to the PC, somewhere writable such as the Desktop.
2. Install the WinUSB driver for `STM32 BOOTLOADER` once, with a board in DFU mode, using
   [Zadig](https://zadig.akeo.ie). Without it the app says Windows has no driver.
3. Edit `config.json` beside the exe:
   - `site`: the manufacturer's name. It goes in every CSV row.
   - `logs_token`: GitHub token for CM-Flashing-TestingLogs. Blank means local logs only.
   - `test_magnetometer`: `false` skips the magnetometer; the CSV then says `NOT TESTED`.
   - `limits`: pass limits. `mag_norm_max` may need raising on a steel bench.

## Logs

In `logs/` beside the exe:

- `fab_results.csv`: one row per run, with every measurement. If it is open in Excel, the row
  goes to a `fab_results_<time>.csv` file instead.
- `boards/<time>_<UID>_<RESULT>.log`: everything the board said during that run.
- `session_*.log`: the app's own log.

Results and board logs upload to
[CM-Flashing-TestingLogs](https://github.com/Unusual-Machines/CM-Flashing-TestingLogs)
every 15 s while the app is open. Offline work uploads later.

## Development

```
pip install -r requirements.txt
python app.py
python -m pytest        # no hardware needed
.\build.ps1             # -> dist\BraveH7FabhouseTesting-<version>
```

`build.ps1` ships your `config.json`, token included.

| File | What it does |
|---|---|
| `app.py` | window, session log, start-up |
| `resources/style.qss`, `ui_scale.py` | look and sizing, from RRFlasherTool Version2.0 |
| `station.py` | finds boards, runs each one, writes results |
| `sensor_tests.py` | reads and judges the sensors |
| `dfu.py`, `dfu_commands.py`, `px4_shell.py` | flashing and OSD font, from RRFlasherTool Version2.0 |
| `prodlogs.py` | upload; the canonical copy is `client/prodlogs.py` in CM-Flashing-TestingLogs |

### How flashing works

ST's DFU bootloader writes only the 128 KB PX4 bootloader. The PX4 bootloader then writes the
rest over its own USB port. Do not go back to writing the whole image over DFU: on some H743
chips ST's bootloader hangs at `0x08100000`, the start of the second flash bank, and stays
hung until the board is unplugged. Two boards did this on 2026-12-17.

To change firmware, replace the one `.hex` in `firmware/` and update `PX4_VERSION` in `station.py`.
Builds without the `atxxxx font` command work, but the OSD font step is skipped.
