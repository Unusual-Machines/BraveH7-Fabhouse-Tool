# BraveH7FabhouseTesting

Windows station for contract manufacturers. It flashes BraveH7 **V4.2** boards with PX4
(19-0066-001, v1.17.0), writes the OSD font, tests the onboard sensors, and logs every run.
It works on several boards at once and does not flash any other product.

Operators: see the [quick start](QUICKSTART.md). Download the program from
[Releases](https://github.com/Unusual-Machines/BraveH7-Fabhouse-Tool/releases).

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

The seven TESTS dots are the steps below, in order: grey not run, green passed, red failed. Point at them for the names. **Show details** opens the board's full log.

## What is tested

| Step | Passes when |
|---|---|
| Flash | PX4 was written and its CRC checked by the board |
| Firmware Check | the board reports `UMAC_BRAVEH7V4`, PX4 1.17.0, and the same MCU UID |
| OSD Font | the OSD chip confirms all 256 characters were written |
| IMU1, IMU2 (ICM42688P) | detected, updating, acceleration is about 1 g, gyro is near zero |
| IMU agreement | both IMUs measure gravity in the same direction |
| Barometer (MS5611) | detected, updating, pressure is 700 to 1080 hPa |

If only a "board moved" type of check fails, the sensors are tested once more automatically.

**Not tested:** the IST8310 magnetometer (on some boards it stops answering until power is
removed, so it failed good boards), the W25Q128 flash chip (this PX4 build has no driver for
it; the CSV says `NOT TESTED`), the SD card slot, connectors, motor outputs, and the video output itself.

V4.2 and V4.3 boards look identical to this tool. Make sure only V4.2 boards reach it.

## Setting up a station

1. Download `BraveH7FabhouseTesting-<version>.zip` from Releases and unzip it somewhere writable,
   such as the Desktop. The program must stay in its own folder: updates replace that folder.
2. Install the WinUSB driver for `STM32 BOOTLOADER` once, with a board in DFU mode, using
   [Zadig](https://zadig.akeo.ie). Without it the app says Windows has no driver.
3. Edit `config.json` beside the exe:
   - `site`: the manufacturer's name. It goes in every CSV row.
   - `logs_token`, `update_token`: leave blank. The keys come in `tokens.json` (see Releasing).
     A key set here is used instead of the one in `tokens.json`.
   - `limits`: pass limits.
   - `update_check_enabled`: `false` stops the update check.

## Updates

At start, the program asks GitHub for the latest release. If it is newer, a yellow
**Update available** button appears. It installs only when the operator presses
**Install and restart**, and not while boards are running. The station keeps its
`config.json` and `logs` folder, and takes the `tokens.json` of the new release. With no network, the program works as before.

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

`build.ps1` copies your `config.json`, tokens included, into the build: that build is for this
PC only. Never send it out.

### Releasing

1. Set `VERSION` in `app.py`. Commit and push.
2. `.\build.ps1`
3. `$env:GH_PUBLISH_TOKEN = "<token with write access to the repo>"`
4. `python scripts/publish_release.py <version> --include-tokens --notes "What changed"`

The release zip has a blank `config.json` and a `tokens.json` with the `logs_token` and
`update_token` of your `config.json`. **The repo is public, so anyone can read these keys.**
They are fine-grained keys: the logs key writes only to CM-Flashing-TestingLogs, the update
key only reads. To change a key, revoke the old one on GitHub and publish a new release.
Installed stations see the release at their next start.

| File | What it does |
|---|---|
| `app.py` | window, session log, start-up |
| `resources/style.qss`, `ui_scale.py` | look and sizing, from RRFlasherTool Version2.0 |
| `station.py` | finds boards, runs each one, writes results |
| `sensor_tests.py` | reads and judges the sensors |
| `dfu.py`, `dfu_commands.py`, `px4_shell.py` | flashing and OSD font, from RRFlasherTool Version2.0 |
| `updater.py` | self-update from GitHub Releases, from the Guardian Subassembly B tester |
| `scripts/publish_release.py` | packages and publishes a release |
| `prodlogs.py` | upload; the canonical copy is `client/prodlogs.py` in CM-Flashing-TestingLogs |

### How flashing works

ST's DFU bootloader writes only the 128 KB PX4 bootloader. The PX4 bootloader then writes the
rest over its own USB port. Do not go back to writing the whole image over DFU: on some H743
chips ST's bootloader hangs at `0x08100000`, the start of the second flash bank, and stays
hung until the board is unplugged. Two boards did this on 2026-12-17.

To change firmware, replace the one `.hex` in `firmware/` and update `PX4_VERSION` in `station.py`.
Builds without the `atxxxx font` command work, but the OSD font step is skipped.
