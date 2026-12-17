"""Hardware-free checks: python -m pytest"""

from __future__ import annotations

import csv
import struct
import sys
import time
from pathlib import Path

import pytest

import dfu
import dfu_commands
import paths
import px4_shell
import sensor_tests as st
import station as station_mod
from station import Board, Station

LIMITS = paths.DEFAULTS["limits"]
UID = "002e003f3631580235333133"
VER = ("ver all\nHW arch: UMAC_BRAVEH7V4\nPX4 version: Release 1.17.0 (17891583)\n"
       "PX4GUID: 0006000000003533313336315802002e003f\nMCU: STM32H7[4|5]xxx, rev. V\nnsh> ")


class FakeBoard:
    """A serial port with PX4 behind it: heartbeats and a MAVLink shell."""

    def __init__(self, missing=(), frozen=(), tweak=None, font=True, ver=VER):
        self.missing, self.frozen, self.tweak, self.font, self.ver = missing, frozen, tweak or {}, font, ver
        self.out, self.n, self.font_ran, self.closed = bytearray(), 0, False, False
        self.rx = px4_shell._Link(self)

    in_waiting = property(lambda self: len(self.out))

    def read(self, n=1):
        data = bytes(self.out[:n])
        del self.out[:n]
        return data

    def close(self):
        self.closed = True

    def flush(self):
        pass

    def write(self, frame):
        msgid, payload = frame[5], frame[6:-2]
        if msgid == 0:
            self._send(0, struct.pack("<IBBBBB", 0, 2, 12, 0, 3, 3))
        elif payload[8]:
            self._reply(payload[9:9 + payload[8]].decode().strip())

    def _send(self, msgid, payload):
        head = bytes([len(payload), 0, 1, 1, msgid])
        crc = px4_shell.x25_crc(bytes([px4_shell._CRC_EXTRA[msgid]]), px4_shell.x25_crc(head + payload))
        self.out += b"\xfe" + head + payload + struct.pack("<H", crc)

    def _reply(self, command):
        if command.startswith("listener"):
            text = f"{command}\n{self._topic(command.split()[1])}nsh> \x1b[K"
        elif command == "ver all":
            text = self.ver
        elif command == "atxxxx font":
            self.font_ran, text = True, "atxxxx font\nnsh> "
        elif command == "dmesg":
            end = "font written, power-cycle the board to load it" if self.font else \
                "font write: 9 of 256 characters timed out, run it again"
            text = f"dmesg\nINFO  [atxxxx] writing OSD font to NVM, takes a few seconds...\nINFO  [atxxxx] {end}\nnsh> "
        else:
            text = "nsh> "
        data = text.replace("\n", "\r\n").encode()
        for i in range(0, len(data), 70):
            chunk = data[i:i + 70]
            self._send(126, struct.pack("<IHBBB", 0, 0, 10, 1, len(chunk)) + chunk.ljust(70, b"\0"))

    def _topic(self, topic):
        devices = {"sensor_accel": (st.IMU1_ID, st.IMU2_ID), "sensor_gyro": (st.IMU1_ID, st.IMU2_ID),
                   "sensor_baro": (st.BARO_ID,)}[topic]
        devices = [d for d in devices if d not in self.missing]
        if not devices:
            return "never published\n"
        out = f"\nTOPIC: {topic}\n"
        for d in devices:
            self.n += 0 if d in self.frozen else 1
            jitter = 0 if d in self.frozen else self.n * 1e-5
            f = {"sensor_accel": {"x": 0.1, "y": -0.2, "z": -9.8, "temperature": 35.0},
                 "sensor_gyro": {"x": 0.007, "y": -0.002, "z": 0.0, "temperature": 35.0},
                 "sensor_baro": {"pressure": 101325.0, "temperature": 30.0}}[topic]
            f = {**f, **self.tweak.get((topic, d), {})}
            stamp = 1 if d in self.frozen else 1000 + self.n
            out += f" {topic}\n    timestamp: {stamp} (0.001000 seconds ago)\n    timestamp_sample: {stamp - 1} (1 us before timestamp)\n"
            out += f"    device_id: {d} (Type: 0x26, SPI:4 (0x00))\n"
            for k, v in f.items():
                out += f"    {k}: {v if isinstance(v, str) else format(v + jitter, '.5f')}\n"
            out += "    error_count: 0\n    clip_counter: [0, 0, 0]\n    samples: 8\n"
        return out


def failures(board):
    return {c.name.split(" (")[0]: c.detail for c in st.run(board, LIMITS, lambda _: None) if not c.ok}


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(px4_shell, "FONT_WAIT_S", 0.1)
    monkeypatch.setattr(st.time, "sleep", lambda _s: None)
    real = px4_shell.run_command
    monkeypatch.setattr(px4_shell, "run_command", lambda c, cmd, listen, *a: real(c, cmd, min(listen, 0.3), *a))


def test_healthy_board_passes():
    assert failures(FakeBoard()) == {}


@pytest.mark.parametrize("device, name", [
    (st.IMU1_ID, "IMU1"), (st.IMU2_ID, "IMU2"), (st.BARO_ID, "Barometer")])
def test_missing_or_frozen_chip_fails_by_name(device, name):
    assert "not detected" in failures(FakeBoard(missing={device}))[name]
    assert "stopped updating" in failures(FakeBoard(frozen={device}))[name]


def test_implausible_readings_fail():
    tilted = {("sensor_accel", st.IMU2_ID): {"x": 9.8, "z": 0.1}}  # gravity right, axes wrong
    assert set(failures(FakeBoard(tweak=tilted))) == {"IMU agreement"}
    assert "Barometer" in failures(FakeBoard(tweak={("sensor_baro", st.BARO_ID): {"pressure": 0.0}}))
    assert "Barometer" in failures(FakeBoard(tweak={("sensor_baro", st.BARO_ID): {"pressure": "nan"}}))


def test_only_a_bumped_board_is_retested():
    runs = []
    st.run(FakeBoard(tweak={("sensor_gyro", st.IMU1_ID): {"x": 1.0}}), LIMITS, runs.append)
    assert sum("IMU1" in r and "[test] FAIL" in r for r in runs) == 2
    runs.clear()
    st.run(FakeBoard(missing={st.BARO_ID}), LIMITS, runs.append)
    assert sum("Barometer" in r and "[test] FAIL" in r for r in runs) == 1


def test_dfu_listing_names_the_chip():
    line = 'Found DFU: [0483:df11] ver=0200, devnum=9, cfg=1, intf=0, path="1-4", alt={}, name="{}", serial="x"\n'
    text = (line.format(1, "@Option Bytes   /0x5200201C/01*128 e") + line.format(0, "@Internal Flash  /0x08000000/16*128Kg")
            + line.replace("1-4", "1-5").format(1, "@Option Bytes  /0x1FFF0000/01*048 e"))
    assert dfu.parse_listing(text) == {"1-4": "STM32H7", "1-5": "STM32F7"}


@pytest.fixture
def make(tmp_path, monkeypatch):
    (tmp_path / "boards").mkdir()
    monkeypatch.setattr(station_mod.dfu, "hex_to_bin", lambda p: (tmp_path / "fw.bin", b"font written".ljust(0x20010, b"\0")))

    def build(*fakes, mode="DFU", flash_error=None):
        s = Station(Path("fw.hex"), {"site": "TestCM", "limits": LIMITS}, tmp_path, "t")
        byport = {}
        for i, fake in enumerate(fakes):
            uid = UID if i == 0 else f"{i:024x}"
            fake.ver = fake.ver.replace("35333133" + "36315802" + "002e003f", uid[16:] + uid[8:16] + uid[:8])
            s.boards[uid] = Board(uid, f"1-{i}", mode, i + 1, f"COM{i}")
            byport[f"COM{i}"] = fake
        monkeypatch.setattr(px4_shell, "find_px4_port", lambda path, **k: "COM" + path[2:])
        monkeypatch.setattr(px4_shell, "open_port", lambda port: byport[port])
        monkeypatch.setattr(dfu, "read_uid", lambda path: next(b.uid for b in s.boards.values() if b.path == path))

        def flash(path, _bin, on_line):
            on_line("Download [====] 50%")
            if flash_error:
                raise RuntimeError(flash_error)
        monkeypatch.setattr(dfu, "flash", flash)
        s.uploaded = []
        monkeypatch.setattr(px4_shell, "upload", lambda conn, image, on_progress: s.uploaded.append(len(image)))
        return s
    return build


def finish(s, flash=True):
    assert s.start(flash)
    import threading
    for t in [t for t in threading.enumerate() if t.name.startswith("board-")]:
        t.join(60)
    with (s.logs / "fab_results.csv").open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_batch_records_every_board(make):
    s = make(FakeBoard(), FakeBoard(missing={st.BARO_ID}), FakeBoard(font=False))
    rows = {r["MCU UID"]: r for r in finish(s)}
    good, bad, font = rows[UID], rows[f"{1:024x}"], rows[f"{2:024x}"]
    assert (good["Result"], good["OSD Font"], good["Site"]) == ("PASS", "PASS", "TestCM")
    assert good["Flash Chip (W25Q128)"] == "NOT TESTED"
    assert float(good["Pressure (Pa)"]) == pytest.approx(101325, abs=1)
    assert (bad["Result"], bad["Barometer (MS5611, SPI3)"]) == ("FAIL", "FAIL")
    assert (font["Result"], font["OSD Font"]) == ("FAIL", "FAIL")
    assert len(list((s.logs / "boards").glob("*.log"))) == 3
    assert s.running == 0 and [b.uid for b in s.targets(True)] == [bad["MCU UID"], font["MCU UID"]]


def test_failed_flash_is_recorded_and_later_steps_not_run(make):
    row = finish(make(FakeBoard(), flash_error="write error"))[0]
    assert (row["Result"], row["Flash"], row["Barometer (MS5611, SPI3)"]) == ("FAIL", "FAIL", "NOT RUN")
    assert "write error" in row["Detail"]


def test_wrong_board_and_wrong_firmware_fail(make):
    assert "Wrong board" in finish(make(FakeBoard(ver=VER.replace("3f\nMCU", "40\nMCU"))))[0]["Detail"]
    row = finish(make(FakeBoard(ver=VER.replace("1.17.0", "1.16.0"))))[-1]
    assert (row["Result"], row["Firmware Check"]) == ("FAIL", "FAIL")


def test_test_only_skips_flash_and_font(make):
    fake = FakeBoard()
    row = finish(make(fake, mode="PX4"), flash=False)[0]
    assert (row["Result"], row["Flash"], row["OSD Font"], fake.font_ran) == ("PASS", "NOT RUN", "NOT RUN", False)


def test_open_csv_does_not_lose_the_row(make, monkeypatch):
    s, real = make(FakeBoard()), station_mod._append

    def locked(path, row):
        if path.name == "fab_results.csv":
            raise PermissionError("open in Excel")
        real(path, row)
    monkeypatch.setattr(station_mod, "_append", locked)
    (s.logs / "fab_results.csv").write_text("")
    finish(s)
    assert len(list(s.logs.glob("fab_results_*.csv"))) == 1 and s.boards[UID].status == "PASS"


def test_scan_adds_refuses_and_removes(make, monkeypatch):
    s = make()
    usb = {"1-1": "STM32H7", "1-2": "STM32F7"}
    monkeypatch.setattr(dfu, "list_boards", lambda: (dict(usb), ""))
    monkeypatch.setattr(dfu, "read_uid", lambda path: UID)
    monkeypatch.setattr(px4_shell, "present_ports", lambda: [])
    s.scan()
    assert s.boards[UID].mode == "DFU" and s.boards["usb-1-2"].mode == "BAD"
    assert [b.uid for b in s.targets(True)] == [UID]  # the F7 is never flashed
    usb.clear()
    s.scan()
    assert len(s.boards) == 2  # one missed scan is not an unplug
    s.scan()
    assert not s.boards


def test_a_board_that_died_keeps_its_fail_until_the_next_start(make, monkeypatch):
    s = make(FakeBoard(), flash_error="boom")
    finish(s)
    monkeypatch.setattr(dfu, "list_boards", lambda: ({}, ""))
    monkeypatch.setattr(px4_shell, "present_ports", lambda: [])
    for _ in range(4):
        s.scan()
    assert s.boards[UID].status == "FAIL"


def test_bundled_firmware_is_the_px4_image():
    hexes = list((paths.BUNDLE / "firmware").glob("*.hex"))
    assert len(hexes) == 1
    path, data = dfu.hex_to_bin(hexes[0])
    first = path.read_bytes()
    path.unlink()
    # DFU must stay in the first flash bank, and leave no bootable old application.
    assert dfu.FLASH_BASE + len(first) < 0x08100000 and first[:dfu.APP_OFFSET] == data[:dfu.APP_OFFSET]
    assert first[dfu.APP_OFFSET:dfu.APP_OFFSET + 8] == b"\xff" * 4 + b"\0" * 4
    assert b"UMAC_BRAVEH7V4" in data and b"font written" in data
    assert len(px4_shell.app_image(data, dfu.FLASH_BASE)) > 1_000_000


PRINT = "import sys,time\nfor p in {0}:\n sys.stdout.write('\\rErase  [=]  %d%%' % p); sys.stdout.flush(); time.sleep({1})\n"


def test_progress_arrives_while_the_write_runs():
    times, start = [], time.monotonic()
    code, text = dfu_commands.stream([sys.executable, "-c", PRINT.format("(1, 2, 3, 4)", 0.5)],
                                     lambda line: times.append(time.monotonic() - start))
    assert code == 0 and "4%" in text
    assert times[-1] - times[1] > 0.8  # spread out, not one burst at the end


def test_a_stuck_write_is_stopped_and_not_retried(monkeypatch):
    code, text = dfu_commands.stream([sys.executable, "-c", PRINT.format("(1,)", 60)], stall_s=1.5)
    assert code == 124 and "no progress" in text
    calls = []
    monkeypatch.setattr(dfu_commands, "flash_firmware_streaming", lambda *a, **k: calls.append(1) or (code, text))
    with pytest.raises(RuntimeError, match="no progress"):
        dfu.flash("1-1", Path("fw.bin"), lambda line: None)
    assert len(calls) == 1


def test_retry_restarts_the_bar_and_progress_is_logged(make, monkeypatch):
    s, seen = make(FakeBoard()), []
    board = s.boards[UID]

    def flash(_path, _bin, on_line):
        for line in ("Erase  [=] 50%", "Download [=] 90%", "dfu-util attempt 1/2 failed with code 1", "Erase  [=] 10%"):
            on_line(line)
            seen.append(board.progress)
    monkeypatch.setattr(dfu, "flash", flash)
    finish(s)
    assert seen == [4, 11, 1, 2]
    assert s.flashed == 1 and any("Download 90%" in line for line in board.lines)


def test_px4_is_written_through_its_bootloader_and_a_failure_there_is_recorded(make, monkeypatch):
    s = make(FakeBoard())
    assert finish(s)[0]["Flash"] == "PASS" and s.uploaded == [0x10]  # all that follows the 128 KB bootloader
    s = make(FakeBoard())

    def broken(*_args):
        raise px4_shell.BootloaderError("bootloader stopped answering")
    monkeypatch.setattr(px4_shell, "upload", broken)
    row = finish(s)[-1]
    assert (row["Result"], row["Flash"]) == ("FAIL", "FAIL") and "stopped answering. Unplug" in row["Detail"]


def test_firmware_without_the_font_command_skips_it_and_says_so(make):
    fake = FakeBoard()
    s = make(fake)
    s.has_font = False
    row = finish(s)[0]
    assert (row["Result"], row["OSD Font"], fake.font_ran) == ("PASS", "NOT RUN", False)
    assert "OSD font not written" in row["Detail"]



def test_a_results_file_with_older_columns_is_moved_aside(make):
    s = make(FakeBoard())
    (s.logs / "fab_results.csv").write_text("Timestamp,Magnetometer (IST8310, I2C3)\nx,PASS\n", encoding="utf-8")
    rows = finish(s)
    assert len(rows) == 1 and list(rows[0]) == station_mod.COLUMNS
    assert len(list(s.logs.glob("fab_results.*.csv"))) == 1


def test_an_update_swaps_the_program_and_keeps_settings_and_logs(tmp_path):
    import subprocess
    import updater
    import zipfile

    def build(folder, version):
        folder.mkdir(parents=True)
        # A real exe that exits at once, standing in for the app the helper starts.
        (folder / updater.EXE_NAME).write_bytes(Path(r"C:\Windows\System32\where.exe").read_bytes())
        (folder / updater.INSTALL_MARKER).write_text(version)
        (folder / "config.json").write_text('{"logs_token": ""}')
    install = tmp_path / "Desktop" / "BraveH7FabhouseTesting"
    build(install, "1.0.0")
    (install / "config.json").write_text('{"site": "CM1", "logs_token": "kept"}')
    (install / "logs" / "boards").mkdir(parents=True)
    (install / "logs" / "fab_results.csv").write_text("results")
    (install / "logs" / "boards" / "b.log").write_text("board")
    build(tmp_path / "zip" / "BraveH7FabhouseTesting", "1.0.1")
    archive = tmp_path / "BraveH7FabhouseTesting-1.0.1.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for f in (tmp_path / "zip").rglob("*"):
            z.write(f, f.relative_to(tmp_path / "zip"))

    assert updater.is_newer("v1.0.1", "1.0.0") and not updater.is_newer("v1.0.0", "dev")
    staging = install.parent / "BraveH7FabhouseTesting.update"
    new_dir = updater.extract_update(archive, staging)
    gone = subprocess.Popen(["cmd", "/c", "exit"]).pid  # a process that has already ended
    time.sleep(0.5)
    script = updater.write_apply_script(new_dir, install, staging, tmp_path / "apply.cmd", pid=gone)
    assert subprocess.run(["cmd", "/c", str(script)], timeout=60).returncode == 0

    assert (install / updater.INSTALL_MARKER).read_text() == "1.0.1"
    assert '"kept"' in (install / "config.json").read_text()
    assert (install / "logs" / "fab_results.csv").read_text() == "results"
    assert (install / "logs" / "boards" / "b.log").read_text() == "board"
    assert not staging.exists() and not install.with_name(install.name + ".old").exists()


def test_shipped_keys_fill_only_blank_keys(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(paths, "EXE_DIR", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"logs_token": "", "update_token": "station"}))
    (tmp_path / "tokens.json").write_text(json.dumps({"logs_token": "L", "update_token": "U"}))
    config = paths.load_config()
    assert (config["logs_token"], config["update_token"]) == ("L", "station")
