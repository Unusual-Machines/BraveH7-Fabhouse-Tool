"""BraveH7 fab house station: flash, OSD font and onboard sensor tests, several boards at once.

The look is RRFlasherTool Version2.0's: same stylesheet, header, toolbar, flash
button states, device cards and details window.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

import dfu_commands
import paths
import prodlogs
import updater
from station import CHECK_COLUMNS, PX4_VERSION, Board, Station
from ui_scale import centre_on_screen, clamp_to_screen, sp

VERSION = "1.1.0"
TOOL = "BraveH7FabhouseTesting"
MODEL = f"19-0066-001  BraveH7 V4.2  (PX4 {PX4_VERSION})"
log = logging.getLogger("bh7")

# From RRFlasherTool's device_slot.py and constants.py.
PAD, MAX_COLUMNS, MIN_CARD_WIDTH, CARD_HEIGHT, ROW_HEIGHT = 10, 3, 300, 200, 40
TEXT, MUTED, GREEN_TEXT, RED_TEXT, SPIN = "#eae0f8", "#b0b0b0", "#6ecf6e", "#e08080", "#dfc551"
PULSE_A, PULSE_B, PULSE_FG = "#ebe2b0", "#dfc551", "#3a3420"
BANNERS = {"READY": ("rgba(155, 127, 196, 0.42)", TEXT), "PASS": ("#7ecf94", "#1e3224"), "FAIL": ("#f25959", "#3a2424")}
SPINNER = "|/—\\"
DOTS = {None: "#5a5a5a", True: "#7ecf94", False: "#f25959"}


def font(bold: bool, size: int = 11) -> QFont:
    f = QFont("Calibri" if bold else "Calibri Light", size)
    f.setBold(bold)
    return f


def label(text: str, bold: bool = False, size: int = 11, color: str = TEXT) -> QLabel:
    widget = QLabel(text, textFormat=Qt.PlainText)  # board output must never be read as markup
    widget.setFont(font(bold, size))
    widget.setStyleSheet(f"color: {color};")
    return widget


class OneLine(QLabel):
    """Shortens long text to the space there is, with all of it in the tooltip."""

    def __init__(self) -> None:
        super().__init__(textFormat=Qt.PlainText)
        self.full = ""
        self.setFont(font(False))
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def show_text(self, text: str) -> None:
        self.full = text
        self.setToolTip(text)
        self._fit()

    def _fit(self) -> None:
        self.setText(self.fontMetrics().elidedText(self.full, Qt.ElideRight, self.width()))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()


class TestDots(QWidget):
    """One dot per step: grey not run yet, green passed, red failed."""

    def __init__(self) -> None:
        super().__init__()
        self.size_px, self.gap = sp(10, self), sp(5, self)
        self.setFixedSize(len(CHECK_COLUMNS) * (self.size_px + self.gap) - self.gap, self.size_px)
        self.results: dict[str, bool] = {}

    def show_results(self, checks: list) -> None:
        self.results = {c.name: c.ok for c in checks}
        word = {None: "not run", True: "PASS", False: "FAIL"}
        self.setToolTip("\n".join(f"{name}: {word[self.results.get(name)]}" for name in CHECK_COLUMNS))
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        for i, name in enumerate(CHECK_COLUMNS):
            painter.setBrush(QColor(DOTS[self.results.get(name)]))
            painter.drawEllipse(i * (self.size_px + self.gap), 0, self.size_px, self.size_px)


class Summary(QWidget):
    """The rows shared by a device card and its details window."""

    def __init__(self) -> None:
        super().__init__()
        self.port, self.uid, self.mode, self.fw, self.percent = (label("—") for _ in range(5))
        self.uid.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status, self.dots = OneLine(), TestDots()
        self.bar = QProgressBar(textVisible=False)
        self.bar.setFixedHeight(sp(12, self))
        self.rows = QVBoxLayout(self)
        self.rows.setContentsMargins(10, 6, 10, 8)
        self.rows.setSpacing(0)
        self._row(label("PORT:", True), self.port, None, label("UID:", True), self.uid)
        self._row(label("USB Mode:", True), self.mode, None, label("FW Version:", True), self.fw)
        status = self._row(label("Flash Status:", True), self.status, label("TESTS", color=MUTED), self.dots)
        status.setStretch(1, 1)
        self.rows.addStretch(1)
        self.bar_row = self._row(self.bar, self.percent)
        self.bar_row.setStretch(0, 1)

    def _row(self, *widgets) -> QHBoxLayout:
        if self.rows.count():
            self.rows.addStretch(1)
        row = QHBoxLayout()
        row.setSpacing(6)
        for widget in widgets:
            row.addStretch(1) if widget is None else row.addWidget(widget)
        self.rows.addLayout(row)
        return row

    def show_board(self, b: Board) -> None:
        version = re.search(r"\b\d+\.\d+\.\d+\b", b.firmware)
        self.port.setText(b.port or b.path)
        self.uid.setText(f"0x{b.uid[2:]}" if b.uid.startswith("00") else b.uid)
        self.mode.setText("Wrong board" if b.mode == "BAD" else b.mode)
        self.fw.setText(version[0] if version else "?")
        self.dots.show_results(list(b.checks))
        self.bar.setValue(b.progress)
        self.percent.setText(f"{b.progress}%")
        if b.status == "RUNNING":
            # The elapsed time keeps moving even when the board is slow to report.
            took = int(time.monotonic() - b.started)
            text = f"{SPINNER[int(time.monotonic() / 0.12) % 4]} {took // 60}:{took % 60:02d} {b.stage}"
            color = f'{SPIN}; font-family: "Consolas", "Courier New", monospace'
        else:
            text = b.stage
            color = RED_TEXT if b.mode == "BAD" else {"PASS": GREEN_TEXT, "FAIL": RED_TEXT}.get(b.status, MUTED)
        self.status.setStyleSheet(f"color: {color};")
        self.status.show_text(text)


class Card(QFrame):
    def __init__(self, open_details) -> None:
        super().__init__(objectName="DeviceSlot")
        self.setMinimumSize(sp(MIN_CARD_WIDTH, self), sp(CARD_HEIGHT, self))
        self.banner = QLabel(alignment=Qt.AlignCenter, objectName="DeviceLbl")
        self.banner.setFixedHeight(sp(50, self))
        self.summary = Summary()
        details = QPushButton("Show details")
        details.setFont(font(False))
        details.clicked.connect(open_details)
        self.summary.bar_row.addWidget(details)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.banner)
        layout.addWidget(self.summary, 1)

    def show_board(self, b: Board, pulse: str) -> None:
        self.summary.show_board(b)
        key = "FAIL" if b.mode == "BAD" else b.status
        back, fore = (pulse, PULSE_FG) if key == "RUNNING" else BANNERS[key]
        word = "WRONG BOARD" if b.mode == "BAD" else b.status if b.status in ("PASS", "FAIL") else ""
        self.banner.setText(f"Device {b.number}" + (f" — {word}" if word else ""))
        self.banner.setStyleSheet(f"background-color: {back}; color: {fore}; border: none; border-radius: 8px;"
                                  ' font-family: "Calibri"; font-size: 14pt; font-weight: bold;')


class Details(QDialog):
    def __init__(self, parent: QWidget, board: Board) -> None:
        super().__init__(parent, objectName="LogDetailDialog")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"Log — Device {board.number}")
        self.setMinimumSize(sp(800, self), sp(520, self))
        self.summary = Summary()
        self.text = QPlainTextEdit(objectName="LogDetailText", readOnly=True, lineWrapMode=QPlainTextEdit.NoWrap)
        self.shown: list[str] = []
        layout = QVBoxLayout(self)
        layout.addWidget(label("Board (verbose output)", True))
        layout.addWidget(self.summary)
        layout.addWidget(self.text, 1)
        clamp_to_screen(self)
        centre_on_screen(self)

    def show_board(self, b: Board) -> None:
        self.summary.show_board(b)
        lines = list(b.lines)
        if lines[:len(self.shown)] != self.shown:  # a new run started
            self.text.clear()
            self.shown = []
        if len(lines) > len(self.shown):
            self.text.appendPlainText("\n".join(lines[len(self.shown):]))
        self.shown = lines


class UpdateDialog(QDialog):
    """A newer release: what it is, and installing it only when asked."""

    progress = Signal(int, int)
    done = Signal(object, str)  # helper script or None, error

    def __init__(self, parent: QWidget, info: updater.UpdateInfo, token: str) -> None:
        super().__init__(parent)
        self.info, self.token, self.busy = info, token, False
        self.setWindowTitle("Update available")
        self.setModal(True)
        self.resize(sp(520, self), sp(400, self))
        layout = QVBoxLayout(self)
        layout.addWidget(label(f"Version {info.version} is available. You have version {VERSION}.", bold=True))
        layout.addWidget(label(f"Download: {info.asset_name} ({info.size_mb:.0f} MB)", color=MUTED))
        if info.notes:
            notes = QPlainTextEdit(info.notes, readOnly=True)
            layout.addWidget(notes, 1)
        self.status = label("Install replaces this program and starts it again. "
                            "Your settings and logs are kept.", color=MUTED)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.bar = QProgressBar(maximum=100, visible=False)
        layout.addWidget(self.bar)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.install = QPushButton("Install and restart", default=True)
        self.install.clicked.connect(self._install)
        self.later = QPushButton("Not now")
        self.later.clicked.connect(self.reject)
        buttons.addWidget(self.install)
        buttons.addWidget(self.later)
        layout.addLayout(buttons)
        self.progress.connect(lambda done, total: self.bar.setValue(done * 100 // max(total, 1)))
        self.done.connect(self._finished)
        clamp_to_screen(self)
        centre_on_screen(self)

    def _fail(self, text: str) -> None:
        self.busy = False
        self.status.setStyleSheet(f"color: {SPIN};")
        self.status.setText(text)
        self.bar.hide()
        self.install.setEnabled(True)
        self.later.setEnabled(True)

    def _install(self) -> None:
        install_dir = paths.EXE_DIR
        problem = updater.install_problem(install_dir)
        if problem:
            self._fail(f"Cannot update: {problem}")
            return
        if QMessageBox.question(self, "Install update", f"Install version {self.info.version} and restart?") \
                != QMessageBox.Yes:
            return
        self.busy = True
        self.install.setEnabled(False)
        self.later.setEnabled(False)
        self.bar.show()
        self.status.setText("Downloading…")

        def work() -> None:
            try:
                self.done.emit(updater.prepare(self.info, install_dir, self.token, self.progress.emit), "")
            except Exception as exc:  # UpdateError, or anything unexpected: never half-install
                log.exception("update failed")
                self.done.emit(None, str(exc))
        threading.Thread(target=work, name="update", daemon=True).start()

    def _finished(self, script, error: str) -> None:
        if script is None:
            self._fail(f"Update failed: {error}")
            return
        self.status.setText("Restarting…")
        try:
            updater.launch(script)
        except Exception as exc:
            self._fail(f"Could not start the update: {exc}")
            return
        QApplication.instance().quit()  # the helper waits for this process to exit

    def reject(self) -> None:
        if not self.busy:  # a half-applied update is worse than a stuck dialog
            super().reject()


class Window(QMainWindow):
    changed = Signal()  # emitted from board and scanner threads, delivered on this one
    update_found = Signal(object)  # updater.UpdateInfo, from the update-check thread

    def __init__(self, station: Station, logs: Path) -> None:
        super().__init__()
        self.station, self.logs = station, logs
        self.cards: dict[str, Card] = {}
        self.details: dict[str, Details] = {}
        self.setWindowTitle("BraveH7 Fab House Testing")

        logo = QLabel(alignment=Qt.AlignCenter)
        logo.setFixedSize(sp(48, self), sp(48, self))
        logo.setStyleSheet("border: 1px solid #5a5a5a; border-radius: 6px;")
        logo.setPixmap(QPixmap(str(paths.BUNDLE / "resources" / "RRLogo.png")).scaled(
            logo.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        title = QLabel("BraveH7 Fab House Testing — Multiple Devices", objectName="titleLbl", margin=16)
        self.flashed = QLabel(objectName="flashedCountLbl")
        corner = QVBoxLayout()
        corner.setSpacing(0)
        corner.addWidget(self.flashed, 0, Qt.AlignRight)
        corner.addWidget(label(f"v{VERSION}", color=MUTED), 0, Qt.AlignRight)
        header = QHBoxLayout()
        header.setContentsMargins(16, 0, 16, 16)
        header.addWidget(logo)
        header.addWidget(title)
        header.addStretch()
        header.addLayout(corner)

        model = QComboBox(objectName="mainToolbarCombo", enabled=False)  # this tool flashes one model only
        model.addItem(MODEL)
        model.setFont(font(False, 14))
        self.test = QPushButton("Test Only")
        self.test.setToolTip("Repeat the sensor tests on boards that are already flashed")
        self.test.clicked.connect(lambda: self._start(False))
        folder = QPushButton("Open Logs")
        folder.clicked.connect(lambda: os.startfile(self.logs))
        # Hidden until a newer release is found: a "you are up to date" control is noise.
        self.update_btn = QPushButton("Update available", visible=False)
        self.update_btn.setStyleSheet("color: #3a3420; background-color: #dfc551;")
        self.update_btn.clicked.connect(self._open_update)
        self.update_info = None
        self.update_found.connect(self._show_update, Qt.QueuedConnection)
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(PAD, 0, PAD, 0)
        toolbar.addWidget(QLabel("Model:", objectName="ChooseModelLbl", margin=6))
        toolbar.addWidget(model, 1)
        toolbar.addWidget(self.test)
        toolbar.addWidget(folder)
        toolbar.addWidget(self.update_btn)
        for widget in (model, self.test, folder, self.update_btn):
            widget.setFixedHeight(sp(ROW_HEIGHT, self))

        self.flash = QPushButton(objectName="flashButton")
        self.flash.setMinimumHeight(sp(54, self))
        self.flash.clicked.connect(lambda: self._start(True))
        flash_row = QHBoxLayout()
        flash_row.setContentsMargins(PAD, 0, PAD, 0)
        flash_row.addWidget(self.flash)
        self.problem = label("", color=SPIN)
        self.problem.setWordWrap(True)
        self.problem.setContentsMargins(PAD, 0, PAD, 0)

        content = QWidget(objectName="content")
        content.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self.grid = QGridLayout(content)
        self.grid.setSpacing(16)
        self.grid.setAlignment(Qt.AlignTop)
        self.scroll = QScrollArea(widgetResizable=True, horizontalScrollBarPolicy=Qt.ScrollBarAlwaysOff)
        self.scroll.setWidget(content)

        central = QWidget(objectName="mainCentral")
        outer = QVBoxLayout(central)
        outer.setContentsMargins(PAD, PAD, PAD, PAD)
        for row in (header, toolbar, flash_row):
            outer.addLayout(row)
        outer.addWidget(self.problem)
        outer.addWidget(self.scroll, 1)
        self.setCentralWidget(central)

        self.setMinimumSize(sp(800, self), sp(520, self))
        self.resize(sp(1600, self), sp(900, self))
        clamp_to_screen(self)
        centre_on_screen(self)
        self.changed.connect(self.refresh, Qt.QueuedConnection)
        self.ticker = QTimer(self, interval=60)  # pulse, spinner and elapsed time while boards run
        self.ticker.timeout.connect(self.refresh)
        self.refresh()

    def _show_update(self, info) -> None:
        self.update_info = info
        self.update_btn.setToolTip(f"Version {info.version} is available")
        self.update_btn.show()

    def _open_update(self) -> None:
        if self.station.running:
            QMessageBox.information(self, "Update", "Wait until all boards are finished, then install the update.")
            return
        UpdateDialog(self, self.update_info, self.station.config["update_token"]).exec()

    def _start(self, flash: bool) -> None:
        self.station.start(flash)
        self.refresh()

    def _open_details(self, uid: str) -> None:
        board = self.station.boards.get(uid)
        if not board:
            return
        if uid not in self.details:
            self.details[uid] = Details(self, board)
            self.details[uid].destroyed.connect(lambda: self.details.pop(uid, None))
        self.details[uid].show_board(board)
        self.details[uid].show()
        self.details[uid].raise_()
        self.details[uid].activateWindow()

    def refresh(self) -> None:
        wave = (math.sin(time.monotonic() * 2 * math.pi / 1.5) + 1) / 2
        a, b = QColor(PULSE_A), QColor(PULSE_B)
        pulse = QColor(*(round(x + (y - x) * wave) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3]))).name()
        with self.station.lock:
            boards = sorted(self.station.boards.values(), key=lambda b: b.number)
            running, problem, flashed = self.station.running, self.station.problem, self.station.flashed
            waiting, testable = self.station.targets(True), self.station.targets(False)
        if [b.uid for b in boards] != list(self.cards):
            old, self.cards = self.cards, {}
            for board in boards:
                self.cards[board.uid] = old.pop(board.uid, None) or Card(
                    lambda _=False, uid=board.uid: self._open_details(uid))
            for card in old.values():
                card.deleteLater()
            self._regrid()
        for board in boards:
            self.cards[board.uid].show_board(board, pulse)
            if board.uid in self.details:
                self.details[board.uid].show_board(board)

        self.flashed.setText(f"Flashed this session: {flashed}")
        self.test.setEnabled(bool(testable))
        self.problem.setText("" if running else problem)
        self.problem.setVisible(bool(self.problem.text()))
        if running:
            state, text = "flashing", "Do Not Unplug!!! Flashing and Testing In Progress" + "." * (1 + int(time.monotonic() / 0.4) % 3)
        elif waiting:
            state, text = "ready", "Flash" if any(b.status == "READY" for b in waiting) else "Retry Failed Boards"
        elif any(b.status in ("PASS", "FAIL") for b in boards):
            state, text = "reset", "Please Disconnect All Devices Now!!!"
        else:
            state, text = "waiting", "Waiting for Devices to be Connected"
        self.flash.setText(text)
        self.flash.setEnabled(state == "ready")
        if self.flash.property("flashState") != state:
            self.flash.setProperty("flashState", state)
            self.flash.setStyleSheet("")
            self.flash.style().unpolish(self.flash)
            self.flash.style().polish(self.flash)
        if running:
            self.flash.setStyleSheet(
                f"QPushButton#flashButton {{ background-color: {pulse}; color: {PULSE_FG}; border: 2px solid {TEXT};"
                ' border-radius: 8px; padding: 9px; font-family: "Calibri"; font-size: 12pt; font-weight: bold; }')
        if bool(running) != self.ticker.isActive():
            self.ticker.start() if running else self.ticker.stop()

    def _regrid(self) -> None:
        columns = max(1, min(MAX_COLUMNS, (self.scroll.viewport().width() - PAD) // sp(MIN_CARD_WIDTH, self)))
        for card in self.cards.values():
            self.grid.removeWidget(card)
        for i, card in enumerate(self.cards.values()):
            self.grid.addWidget(card, i // columns, i % columns, Qt.AlignTop)
        for column in range(MAX_COLUMNS):
            self.grid.setColumnStretch(column, int(column < columns))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._regrid()

    def closeEvent(self, event) -> None:
        if self.station.running and QMessageBox.warning(
                self, "Flashing in progress",
                "Boards are still being flashed or tested. Closing now can leave them half-written and unbootable, "
                "and their results unsaved.\n\nClose anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            event.ignore()
            return
        event.accept()


def start_logging(logs: Path) -> Path:
    for old in sorted(logs.glob("session_*.log"))[:-30]:
        old.unlink(missing_ok=True)
    path = logs / time.strftime("session_%Y%m%d_%H%M%S.log")
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    # prodlogs uploads any session log holding a CRITICAL line.
    sys.excepthook = lambda *exc: log.critical("uncaught exception", exc_info=exc)
    threading.excepthook = lambda a: log.critical(
        "uncaught exception in %s", a.thread, exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    log.info("%s %s started", TOOL, VERSION)
    return path


def upload_files(logs: Path, session: Path) -> list[tuple[Path, str]]:
    return ([(p, p.name) for p in sorted(logs.glob("fab_results*.csv"))]
            + [(p, f"boards/{p.name}") for p in sorted((logs / "boards").glob("*.log"))]
            + prodlogs.crash_logs(logs, "session_*.log", skip=session))


def check_update(config: dict, window: Window) -> None:
    """Once, at start. A station with no network must still test boards, so failures are only logged."""
    try:
        info = updater.check_for_update(config["update_repo"], VERSION, config["update_token"])
    except updater.UpdateError as exc:
        log.warning("update check: %s", exc)
        return
    if info:
        log.info("update available: %s", info.version)
        window.update_found.emit(info)


def main() -> int:
    app = QApplication(sys.argv)
    app.setStyleSheet((paths.BUNDLE / "resources" / "style.qss").read_text(encoding="utf-8"))
    app.setWindowIcon(QIcon(str(paths.BUNDLE / "resources" / "RRLogo.png")))
    try:
        config = paths.load_config()
        logs = paths.logs_dir()
        session = start_logging(logs)
        firmware = sorted((paths.BUNDLE / "firmware").glob("*.hex"))
        if len(firmware) != 1:
            raise RuntimeError(f"expected one firmware .hex, found {len(firmware)}")
        station = Station(firmware[0], config, logs, VERSION)
    except Exception as exc:
        log.exception("startup failed")
        QMessageBox.critical(None, "BraveH7 Fab House Testing cannot start", str(exc))
        return 1
    window = Window(station, logs)
    station.changed = window.changed.emit
    prodlogs.start(TOOL, config["logs_token"], lambda: upload_files(logs, session), log)
    threading.Thread(target=station.scan_forever, name="scanner", daemon=True).start()
    if paths.FROZEN and config["update_check_enabled"]:  # a source run reports no version to compare
        threading.Thread(target=check_update, args=(config, window), name="update-check", daemon=True).start()
    window.show()
    try:
        return app.exec()
    finally:
        dfu_commands.kill_running()
        station.bin_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
