"""Draws the real window with simulated boards and saves the quick start pictures.

    python scripts/quickstart_shots.py        # -> docs/images/*.png

No hardware is needed. Run it again after a change to the window.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QRect, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app  # noqa: E402
import paths  # noqa: E402
import updater  # noqa: E402
from sensor_tests import Check  # noqa: E402
from station import CHECK_COLUMNS, Board  # noqa: E402

OUT = ROOT / "docs" / "images"
FW = "PX4 Release 1.17.0 (17891583) UMAC_BRAVEH7V4 / STM32H7[4|5]xxx"
UIDS = ["002900383431510135303338", "0051003b3431510135303338", "005100393431510135303338"]


class FakeStation:
    config = {"update_token": ""}
    lock = threading.RLock()
    boards: dict = {}
    running = problem = flashed = 0

    def targets(self, flash):
        return [] if self.running else [b for b in self.boards.values()
                                        if b.mode == "PX4" or flash and b.status != "PASS"]

    def start(self, flash):
        pass


def passed(names):
    return [Check(n, True, "") for n in names]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    qt = QApplication([])
    qt.setStyleSheet((paths.BUNDLE / "resources" / "style.qss").read_text(encoding="utf-8"))
    station = FakeStation()
    station.problem = ""
    window = app.Window(station, OUT)
    window.setAttribute(Qt.WA_DontShowOnScreen)
    window.resize(1400, 760)
    window.show()

    def shot(name: str, widget=window, height: int = 0) -> None:
        """``height``: keep only the top of the window; below the cards it is empty."""
        for _ in range(3):
            window.refresh()
            qt.processEvents()
        widget.grab(QRect(0, 0, widget.width(), height or widget.height())).save(str(OUT / name))

    shot("01-start.png", height=210)

    station.boards = {uid: Board(uid, f"1-1.{i + 1}", "DFU", i + 1) for i, uid in enumerate(UIDS)}
    shot("02-ready.png", height=410)

    a, b, c = station.boards.values()
    now = time.monotonic()
    a.status, a.stage, a.progress, a.started = "RUNNING", "Writing firmware", 52, now - 95
    b.status, b.stage, b.progress, b.started = "RUNNING", "Writing OSD font", 80, now - 130
    b.mode, b.port, b.firmware, b.checks = "PX4", "COM42", FW, passed(CHECK_COLUMNS[:2])
    c.status, c.stage, c.progress, c.started = "RUNNING", "Testing sensors (do not move the board)", 90, now - 150
    c.mode, c.port, c.firmware, c.checks = "PX4", "COM43", FW, passed(CHECK_COLUMNS[:3])
    station.running = 3
    shot("03-running.png", height=410)

    for board, port in ((a, "COM41"), (b, "COM42")):
        board.status, board.stage, board.progress = "PASS", "All tests passed", 100
        board.mode, board.port, board.firmware, board.checks = "PX4", port, FW, passed(CHECK_COLUMNS)
    c.status, c.stage, c.progress = "FAIL", "Barometer (MS5611, SPI3): not detected", 100
    c.checks = passed(CHECK_COLUMNS[:-1]) + [Check(CHECK_COLUMNS[-1], False, "not detected")]
    c.lines = [
        "16:13:13 == Writing OSD font",
        "16:13:34 [px4] font attempt 1: OSD font written",
        "16:13:34 == Testing sensors (do not move the board)",
        "16:13:35 [shell] listener sensor_baro",
        "16:13:35 [shell] never published",
        "16:13:36 [test] PASS IMU1 (ICM42688P, SPI4): accel 9.80 m/s2, gyro 0.007 rad/s, 37.4 C",
        "16:13:36 [test] PASS IMU2 (ICM42688P, SPI1): accel 9.79 m/s2, gyro 0.005 rad/s, 37.9 C",
        "16:13:36 [test] PASS IMU agreement: IMUs differ by 0.07 m/s2",
        "16:13:36 [test] FAIL Barometer (MS5611, SPI3): not detected",
        "16:13:36 == FAIL: Barometer (MS5611, SPI3): not detected",
    ]
    station.running, station.flashed = 0, 3
    shot("04-results.png", height=410)

    window._open_details(c.uid)
    details = window.details[c.uid]
    details.setAttribute(Qt.WA_DontShowOnScreen)
    details.resize(900, 420)
    shot("05-details.png", details)
    details.close()

    info = updater.UpdateInfo("1.0.1", "v1.0.1", "Example: what changed in this version.",
                              "BraveH7FabhouseTesting-1.0.1.zip", "", 61_000_000)
    window._show_update(info)
    shot("06-update-button.png", height=135)
    dialog = app.UpdateDialog(window, info, "")
    dialog.setAttribute(Qt.WA_DontShowOnScreen)
    dialog.show()
    shot("07-update-dialog.png", dialog)
    print(f"saved to {OUT}")


if __name__ == "__main__":
    main()
