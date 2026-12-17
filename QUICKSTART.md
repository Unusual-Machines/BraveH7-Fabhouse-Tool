# BraveH7 Fabhouse Testing: Quick Start

This guide gives the steps to flash BraveH7 V4.2 boards and do a test of their sensors.
CM is contract manufacturer. USB is universal serial bus. DFU is the USB boot mode of the board.
OSD is on-screen display. IMU is inertial measurement unit.

> CAUTION: USE THIS PROGRAM ONLY WITH BRAVEH7 V4.2 BOARDS. THE PROGRAM CANNOT SEE THE
> DIFFERENCE BETWEEN V4.2 AND V4.3. INCORRECT FIRMWARE CAN CAUSE DAMAGE.

## 1. Install the program (one time for each computer)

1. Download `BraveH7FabhouseTesting-<version>.zip` from
   [Releases](https://github.com/Unusual-Machines/BraveH7-Fabhouse-Tool/releases).
2. Unzip it to the Desktop. Keep all the files in the `BraveH7FabhouseTesting` folder.
3. Hold the BOOT button on one board while you connect it to the computer. This starts DFU mode.
4. Use [Zadig](https://zadig.akeo.ie) to install the WinUSB driver for `STM32 BOOTLOADER`.
5. Open `config.json` in the program folder with Notepad.
6. Set `site` to the name of your company.
7. Save `config.json`. You do not set an access key: the program has the keys in `tokens.json`.
   Do not delete `tokens.json`. Without it, the logs stay on this computer only.

## 2. Flash and test boards

1. Start `BraveH7FabhouseTesting.exe`. The program shows **Waiting for Devices to be Connected**.

   ![The program before you connect boards](docs/images/01-start.png)

2. Connect the boards to the computer with USB cables. Each board shows as a card.
   If a board does not show, disconnect it. Hold its BOOT button while you connect it again.
3. Put the boards flat on the bench. Do not move them during the test.
4. Click **Flash**.

   ![Three boards that are ready](docs/images/02-ready.png)

5. Do not disconnect or touch the boards while the bar is yellow. Each card shows the step,
   the time, and the progress.

   ![Flash and test in progress](docs/images/03-running.png)

6. Wait until each card shows **PASS** (green) or **FAIL** (red). This takes approximately
   1.5 minutes.

   ![Two boards passed and one board failed](docs/images/04-results.png)

7. Disconnect the boards that passed.
8. If a board failed, click **Retry Failed Boards**. The program does the work again only on
   the boards that failed.
9. If a board fails two times, put it aside and tell Unusual Machines. The logs give the
   reason to Unusual Machines.

## 3. Read the results

- The seven TESTS dots on each card are the seven steps. Grey is not done. Green is a pass.
  Red is a failure. Put the mouse on the dots to see the step names.
- Click **Show details** to see all the data from that board.

  ![The details of a board that failed](docs/images/05-details.png)

- Click **Test Only** to do the sensor tests again on boards that are flashed.
  The program does not flash the boards again.
- Click **Open Logs** to see the results file, `fab_results.csv`.

## 4. Install an update

When there is a new version, the program shows a yellow **Update available** button.

![The Update available button](docs/images/06-update-button.png)

1. Let all boards finish. You cannot install an update while boards are in progress.
2. Click **Update available**.
3. Click **Install and restart**. Then click **Yes**.

   ![The update window](docs/images/07-update-dialog.png)

4. Wait. The program closes and starts again with the new version.

The update keeps your `config.json` and your logs. If the computer has no internet
connection, the program operates as usual without updates.

## 5. Malfunctions

| Problem | Action |
|---|---|
| A board does not show | Disconnect it. Hold BOOT while you connect it again. |
| The program says that Windows has no driver | Do steps 3 and 4 of section 1. |
| You disconnected a board too soon | Connect it again and flash it again. The board is not damaged. |
| A card stops and shows FAIL after one minute with no progress | Disconnect the board. Connect it again. Click **Retry Failed Boards**. |
| A sensor test fails because the board moved | Put the board flat. Do not touch it. Click **Test Only**. |
| **Cannot update: ... is not writable** | Move the program folder to the Desktop. Then do the update again. |

## What the program does a test of

| Step | Pass condition |
|---|---|
| Flash | The board writes the firmware and does a check of it. |
| Firmware check | The board shows `UMAC_BRAVEH7V4` and PX4 1.17.0. |
| OSD font | The OSD chip accepts all 256 characters. |
| IMU1 and IMU2 | Each IMU measures approximately 1 g. Rotation is near zero. |
| IMU agreement | The two IMUs measure gravity in the same direction. |
| Barometer | Pressure is 700 to 1080 hPa. |

The program does not do a test of the magnetometer, the flash chip, the SD card slot, the
connectors, the motor outputs, or the video output.
