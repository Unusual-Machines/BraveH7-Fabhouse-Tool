"""Finds BraveH7 boards on USB and runs each one through flash, OSD font and sensor tests.

Boards are worked in batches: scanning stops while a batch runs, because listing
DFU devices touches boards that dfu-util is writing. A board keeps its USB path
from DFU through the bootloader to PX4, so that path ties the steps together.
"""

from __future__ import annotations

import csv
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

import dfu
import px4_shell
import sensor_tests
from sensor_tests import Check

log = logging.getLogger("bh7")

HW_ARCH = "UMAC_BRAVEH7V4"
PX4_VERSION = "1.17.0"  # what the bundled hex reports; change both together
VALUE_COLUMNS = [
    "IMU1 Accel (m/s2)", "IMU1 Gyro Peak (rad/s)", "IMU1 Temp (C)",
    "IMU2 Accel (m/s2)", "IMU2 Gyro Peak (rad/s)", "IMU2 Temp (C)",
    "IMU Difference (m/s2)", "Pressure (Pa)", "Baro Temp (C)",
]
CHECK_COLUMNS = ["Flash", "Firmware Check", "OSD Font", "IMU1 (ICM42688P, SPI4)", "IMU2 (ICM42688P, SPI1)",
                 "IMU agreement", "Barometer (MS5611, SPI3)"]
COLUMNS = (["Timestamp", "Site", "Result", "MCU UID", "Run", "Firmware File", "Firmware Reported"]
           + CHECK_COLUMNS + ["Flash Chip (W25Q128)"] + VALUE_COLUMNS + ["Duration (s)", "Detail", "Board Log", "Tool Version"])


class StepFailed(RuntimeError):
    """A failure whose message is written for the operator."""


@dataclass
class Board:
    uid: str
    path: str
    mode: str  # "DFU", "PX4", or "BAD" for something this tool must not flash
    number: int
    port: str = ""
    status: str = "READY"  # READY, RUNNING, PASS, FAIL
    stage: str = "Ready"
    progress: int = 0
    checks: list[Check] = field(default_factory=list)
    firmware: str = ""
    lines: list[str] = field(default_factory=list)
    misses: int = 0
    seen: bool = True  # on USB since its last run ended
    started: float = 0.0  # time.monotonic() when its run began

    def log(self, line: str) -> None:
        line = line.rstrip()
        self.lines.append(f"{time.strftime('%H:%M:%S')} {line}")
        log.info("[board %d] %s", self.number, line)


class Station:
    def __init__(self, hex_path: Path, config: dict, logs: Path, version: str,
                 changed: Callable[[], None] = lambda: None) -> None:
        self.hex_path, self.config, self.logs, self.version = hex_path, config, logs, version
        self.bin_path, self.image = dfu.hex_to_bin(hex_path)
        self.has_font = b"font written" in self.image  # older PX4 builds have no "atxxxx font"
        self.changed = changed
        self.boards: dict[str, Board] = {}  # by UID
        self.problem = ""
        self.lock = threading.RLock()
        self.csv_lock = threading.Lock()
        self.scan_lock = threading.Lock()  # held while a scan has boards open
        self.running = 0
        self.flashed = 0  # boards written since the app started
        self.cohort = 0

    # ------------------------------------------------------------ discovery

    def scan_forever(self) -> None:
        while True:
            try:
                self.scan()
            except Exception:
                log.exception("scan failed")
            time.sleep(1.5)

    def scan(self) -> None:
        with self.scan_lock:
            if not self.running:
                self._scan()

    def _scan(self) -> None:
        found, self.problem = dfu.list_boards()
        ports = {px4_shell.port_location(p) or p: p for p in px4_shell.present_ports()}
        for path, family in found.items():
            self._see(path, "DFU", "", family)
        for path, port in ports.items():
            self._see(path, "PX4", port, "")
        with self.lock:
            if self.running:
                return
            for board in list(self.boards.values()):
                if board.path in found or board.path in ports:
                    board.misses, board.seen = 0, True
                    continue
                board.misses += 1
                # A failed board that never came back stays up, or its FAIL would
                # vanish before anyone read it. start() clears those.
                if board.misses >= 2 and (board.seen or board.status != "FAIL"):
                    del self.boards[board.uid]
        self.changed()

    def _see(self, path: str, mode: str, port: str, family: str) -> None:
        with self.lock:
            if self.running:
                return
            here = next((b for b in self.boards.values() if b.path == path), None)
            if here and (here.mode == mode or here.mode == "BAD") and here.misses == 0:
                here.port = port
                return
        uid, firmware, bad = "", "", ""
        try:
            if mode == "DFU" and family and family != "STM32H7":
                uid, bad = f"usb-{path}", f"Not a BraveH7: this is an {family}"
            elif mode == "DFU":
                uid = dfu.read_uid(path)
            else:
                uid, firmware = identify(port)
                if uid and HW_ARCH not in firmware.split():
                    bad = f"Not a BraveH7 V4.2: {firmware}"
        except Exception as exc:
            log.warning("USB %s: %s", path, exc)
        if not uid:
            self.problem = f"A board on USB {path} is not answering. Unplug it and plug it back in."
            return
        with self.lock:
            if self.running:
                return
            old = self.boards.get(uid)
            if old and (old.path, old.mode) == (path, mode) and old.misses < 2:
                old.port = port  # one scan missed it: keep its result
                return
            for b in [b for b in self.boards.values() if b.path == path and b.uid != uid]:
                del self.boards[b.uid]
            used = {b.number for b in self.boards.values()}
            number = old.number if old else next(n for n in range(1, 1000) if n not in used)
            self.boards[uid] = Board(uid, path, "BAD" if bad else mode, number, port,
                                     stage=bad or "Ready", firmware=firmware)
            log.info("board %d on USB %s: %s %s %s", number, path, mode, uid, bad or firmware)

    # ------------------------------------------------------------ running

    def targets(self, flash: bool) -> list[Board]:
        with self.lock:
            return [] if self.running else [
                b for b in self.boards.values() if b.misses == 0 and
                (b.mode == "PX4" or (flash and b.mode == "DFU")) and not (flash and b.status == "PASS")]

    def start(self, flash: bool) -> int:
        """Run every waiting board at once. ``flash=False`` only repeats the sensor tests."""
        with self.lock:
            batch = self.targets(flash)
            if not batch:
                return 0
            for board in [b for b in self.boards.values() if b.misses]:
                del self.boards[board.uid]
            self.running = self.cohort = len(batch)
            for b in batch:
                b.status, b.stage, b.progress, b.checks, b.lines = "RUNNING", "Starting", 0, [], []
                b.started = time.monotonic()
        for board in batch:
            threading.Thread(target=self._run, args=(board, flash), name=f"board-{board.number}", daemon=True).start()
        self.changed()
        return len(batch)

    def _step(self, board: Board, stage: str, progress: int) -> None:
        board.progress = max(board.progress, progress)
        if stage != board.stage:
            board.stage = stage
            board.log(f"== {stage}")
        self.changed()

    def _run(self, board: Board, flash: bool) -> None:
        started = time.time()
        detail, ok = "", False
        try:
            with self.scan_lock:
                pass  # a scan that began before START may still have this board open
            if flash:
                self._flash(board)
                board.checks.append(Check("Flash", True, "firmware written"))
                with self.lock:
                    self.flashed += 1
            self._check_px4(board, font=flash and self.has_font)
            failed = [c for c in board.checks if not c.ok]
            ok = not failed
            detail = "All tests passed" if ok else "; ".join(f"{c.name}: {c.detail}" for c in failed)
            if flash and not self.has_font:
                detail += " (OSD font not written: this firmware cannot)"
        except StepFailed as exc:
            detail = str(exc)
        except Exception as exc:
            log.exception("board %d", board.number)
            detail = f"{board.stage}: {exc}"
        if flash and not any(c.name == "Flash" for c in board.checks):
            board.checks.insert(0, Check("Flash", False, detail))
        board.log(f"== {'PASS' if ok else 'FAIL'}: {detail}")
        try:
            self._record(board, ok, detail, flash, started)
        except Exception as exc:
            log.exception("could not save the result of board %d", board.number)
            # A PASS with no record is worthless to whoever audits the batch.
            ok, detail = False, f"Result could not be saved to disk: {exc}"
        with self.lock:
            board.stage, board.progress, board.seen = detail, 100, False
            board.status = "PASS" if ok else "FAIL"
            self.running -= 1
        self.changed()

    def _flash(self, board: Board) -> None:
        """Get the board into its PX4 bootloader, then write PX4 through that (CRC-checked)."""
        if board.mode == "PX4":
            self._enter_bootloader(board)
        else:
            self._write_bootloader(board)
        # The bootloader starts PX4 again unless it is spoken to quickly, and its
        # port is listed before Windows lets it open. The first board on a PC
        # also waits for Windows to set the port up.
        self._step(board, "Waiting for bootloader", 20)
        conn = self._open(board, 40.0, (px4_shell.BL_USB_VID, px4_shell.BL_USB_PID), poll_s=0.2)
        if conn is None:
            raise StepFailed("The bootloader never appeared. Unplug the board, plug it back in and try again.")
        try:
            self._step(board, "Erasing flash", 22)
            px4_shell.upload(conn, px4_shell.app_image(self.image, dfu.FLASH_BASE),
                             lambda done, total: self._step(board, "Writing firmware", 25 + done * 45 // total))
            board.log("[px4] firmware written and CRC-verified")
        except px4_shell.BootloaderError as exc:
            raise StepFailed(f"Firmware write failed: {exc}. Unplug the board, plug it back in and try again.") from exc
        finally:
            _close(conn)

    def _write_bootloader(self, board: Board) -> None:
        self._step(board, "Preparing to flash", 1)
        if dfu.read_uid(board.path) != board.uid:
            raise StepFailed("The board was swapped. Unplug it, plug it back in and try again.")
        logged = ""

        def on_line(line: str) -> None:
            nonlocal logged
            match = re.match(r"\s*(Erase|Download)\b.*?(\d{1,3})%", line)
            if not match:
                if line.strip():
                    board.log(f"[dfu] {line}")
                if line.startswith("dfu-util attempt"):
                    board.progress = 1  # the retry starts over, and so must the bar
                return
            phase, share = match[1], min(100, int(match[2]))
            if f"{phase} {share // 10}" != logged:  # every 10%, so a log shows where a write stopped
                logged = f"{phase} {share // 10}"
                board.log(f"[dfu] {phase} {share}%")
            self._step(board, "Writing bootloader", 2 + share * 5 // 100 + (5 if phase == "Download" else 0))

        dfu.flash(board.path, self.bin_path, on_line)

    def _enter_bootloader(self, board: Board) -> None:
        self._step(board, "Entering bootloader", 2)
        conn = px4_shell.open_port(board.port)
        try:
            if not px4_shell.wait_heartbeat(conn, 8.0):
                raise StepFailed("PX4 is not answering. Unplug the board, plug it back in and try again.")
            px4_shell.send_shell_line(conn, "reboot -b")
        finally:
            _close(conn)

    def _open(self, board: Board, timeout_s: float, usb_id: tuple[int, int], poll_s: float = 0.5,
              ready: Callable[[object], bool] = lambda conn: True):
        """This board's port once it exists, opens and is ``ready``; None on timeout."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            port = px4_shell.find_px4_port(board.path, sole_port_ok=self.cohort == 1, usb_id=usb_id)
            conn = None
            if port:
                try:
                    conn = px4_shell.open_port(port)
                    if ready(conn):
                        board.port = port
                        return conn
                except Exception:
                    pass  # still enumerating, or the port went away as PX4 took over
                _close(conn)
            time.sleep(poll_s)
        return None

    def _check_px4(self, board: Board, font: bool) -> None:
        self._step(board, "Waiting for PX4 to start", 72)
        conn = self._open(board, 60.0 + 5.0 * self.cohort, (px4_shell.PX4_USB_VID, px4_shell.PX4_USB_PID),
                          ready=lambda c: px4_shell.wait_heartbeat(c, 8.0))
        if conn is None:
            raise StepFailed("PX4 did not start. Unplug the board, plug it back in and try again.")
        try:
            board.mode = "PX4"
            self._step(board, "Checking firmware", 75)
            uid, firmware = "", ""
            for _ in range(3):
                uid, firmware = px4_shell.identify(conn)
                if uid:
                    break
            board.firmware = firmware
            board.log(f"[px4] {uid or 'no UID'} {firmware}")
            if uid != board.uid:
                raise StepFailed(f"Wrong board answered (UID {uid or 'unreadable'}). "
                                 "Unplug the board, plug it back in and try again.")
            good = HW_ARCH in firmware.split() and PX4_VERSION in firmware.split()
            board.checks.append(Check("Firmware Check", good, firmware if good else
                                      f"expected {HW_ARCH} {PX4_VERSION}, board reports {firmware}"))
            if font:
                self._step(board, "Writing OSD font", 80)
                for attempt in (1, 2):
                    ok, reason, output = px4_shell.run_font_command(conn)
                    for line in output.splitlines():
                        if line.strip():
                            board.log(f"[px4] {line.rstrip()}")
                    board.log(f"[px4] font attempt {attempt}: {reason}")
                    if ok:
                        break
                board.checks.append(Check("OSD Font", ok, reason))
            self._step(board, "Testing sensors (do not move the board)", 90)
            board.checks += sensor_tests.run(conn, self.config["limits"], board.log)
        finally:
            _close(conn)

    # ------------------------------------------------------------ results

    def _record(self, board: Board, ok: bool, detail: str, flash: bool, started: float) -> None:
        """One CSV row and one full log per run. Both are uploaded by prodlogs."""
        result = "PASS" if ok else "FAIL"
        name = f"{time.strftime('%Y%m%d_%H%M%S')}_{board.uid}_{result}.log"
        (self.logs / "boards" / name).write_text("\n".join(board.lines) + "\n", encoding="utf-8")
        row = dict.fromkeys(COLUMNS, "")
        row.update({
            "Timestamp": datetime.now().astimezone().isoformat(timespec="seconds"), "Site": self.config["site"], "Result": result,
            "MCU UID": board.uid, "Run": "Flash + Test" if flash else "Test Only",
            "Firmware File": self.hex_path.name if flash else "", "Firmware Reported": board.firmware,
            # This PX4 build has no W25Q128 driver. Say so rather than imply it passed.
            "Flash Chip (W25Q128)": "NOT TESTED",
            "Duration (s)": round(time.time() - started), "Detail": detail, "Board Log": name,
            "Tool Version": self.version,
        })
        row.update(dict.fromkeys(CHECK_COLUMNS, "NOT RUN"))
        for check in board.checks:
            row[check.name] = "PASS" if check.ok else "FAIL"
            row.update({k: f"{v:.4g}" if abs(v) < 1000 else f"{v:.0f}" for k, v in check.values.items()})
        with self.csv_lock:
            try:
                _append(self.logs / "fab_results.csv", row)
            except PermissionError:  # open in Excel: keep the row in a file beside it
                _append(self.logs / time.strftime("fab_results_%Y%m%d_%H%M%S.csv"), row)


def _append(path: Path, row: dict) -> None:
    if path.exists() and path.stat().st_size:
        with path.open(encoding="utf-8", newline="") as f:
            header = next(csv.reader(f), [])
        if header != COLUMNS:  # an older tool's columns: rows would land under the wrong headings
            path.rename(path.with_name(f"{path.stem}.{datetime.now():%Y%m%d_%H%M%S}.csv"))
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, COLUMNS)  # raises on a key that is not a column
        if new:
            writer.writeheader()
        writer.writerow(row)


def _close(conn) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def identify(port: str) -> tuple[str, str]:
    conn = px4_shell.open_port(port)
    try:
        return px4_shell.identify(conn) if px4_shell.wait_heartbeat(conn, 5.0) else ("", "")
    finally:
        _close(conn)
