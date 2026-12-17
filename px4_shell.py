"""Everything the tool says to a board over PX4's USB port.

* **MAVLink shell** (SERIAL_CONTROL): identify a board already running PX4
  (``ver all``), send it to its bootloader (``reboot -b``), and run
  ``atxxxx font`` after a flash, judging it from ``dmesg`` -- the OSD driver
  prints its result from its own thread, which reaches the system console and
  never the shell that ran the command (seen on the bench: the shell got only
  the prompt while ``dmesg`` held "font written").
* **PX4 bootloader** (``Bootloader``): upload a new application into a board
  that is already running PX4, so it can be flashed without the BOOT button.

Hand-rolled rather than pulling in pymavlink, because two messages
(HEARTBEAT and SERIAL_CONTROL) are all it needs.

Wire format: MAVLink v1 out (``FE len seq sys comp msgid payload crc``), v1 or
v2 in -- PX4 answers in whichever it decides to speak. The checksum is X.25
over everything after the start byte plus the message's CRC_EXTRA.

PX4's USB link (``cdcacm_autostart``) starts MAVLink only once it *receives*
MAVLink, so the board says nothing until a frame is sent; ``wait_heartbeat``
therefore sends a GCS heartbeat while it listens.
"""

from __future__ import annotations

import re
import struct
import time
from typing import Callable

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover - pyserial is a hard runtime dependency
    serial = None  # type: ignore[assignment]
    list_ports = None  # type: ignore[assignment]

#: The USB IDs the PX4 application and the PX4 bootloader enumerate as, both
#: read out of the shipped hex's own device descriptors.
PX4_USB_VID = 0x26AC
PX4_USB_PID = 0x1151
BL_USB_VID = 0x1209
BL_USB_PID = 0x5741

#: Where the application starts; the 128 KB below it is the PX4 bootloader,
#: which the bootloader protocol cannot (and must not) overwrite.
APP_BASE = 0x08020000

#: What the post-flash step runs, how long it listens, and what it accepts.
#: The strings are the firmware's own: ``atxxxx font`` prints
#: "font written, power-cycle the board to load it" on success and
#: "font write: %d of 256 characters timed out, run it again" on failure.
FONT_COMMAND = "atxxxx font"
FONT_WAIT_S = 15.0
FONT_OK_MARKER = "font written"

_MSG_HEARTBEAT = 0
_MSG_SERIAL_CONTROL = 126
_CRC_EXTRA = {_MSG_HEARTBEAT: 50, _MSG_SERIAL_CONTROL: 220}

_DEV_SHELL = 10
_FLAG_REPLY = 1
_FLAG_RESPOND = 2
_FLAG_EXCLUSIVE = 4
_DATA_LEN = 70

_GCS_SYSID = 255
_GCS_COMPID = 190

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def x25_crc(data: bytes, crc: int = 0xFFFF) -> int:
    for byte in data:
        tmp = byte ^ (crc & 0xFF)
        tmp = (tmp ^ (tmp << 4)) & 0xFF
        crc = ((crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)) & 0xFFFF
    return crc


class _Link:
    """One open port: frames out, SERIAL_CONTROL text and heartbeats in."""

    def __init__(self, conn) -> None:
        self.conn = conn
        self._seq = 0
        self._buf = bytearray()

    def send(self, msgid: int, payload: bytes) -> None:
        header = bytes([len(payload), self._seq, _GCS_SYSID, _GCS_COMPID, msgid])
        self._seq = (self._seq + 1) & 0xFF
        crc = x25_crc(header + payload)
        crc = x25_crc(bytes([_CRC_EXTRA[msgid]]), crc)
        self.conn.write(b"\xfe" + header + payload + struct.pack("<H", crc))

    def send_heartbeat(self) -> None:
        # custom_mode, type=GCS(6), autopilot=INVALID(8), base_mode, status, version 3
        self.send(_MSG_HEARTBEAT, struct.pack("<IBBBBB", 0, 6, 8, 0, 0, 3))

    def send_shell(self, text: bytes = b"") -> None:
        for start in range(0, max(len(text), 1), _DATA_LEN):
            chunk = text[start : start + _DATA_LEN]
            self.send(
                _MSG_SERIAL_CONTROL,
                struct.pack(
                    "<IHBBB", 0, 0, _DEV_SHELL, _FLAG_RESPOND | _FLAG_EXCLUSIVE, len(chunk)
                )
                + chunk.ljust(_DATA_LEN, b"\0"),
            )

    def poll(self) -> list[tuple[int, bytes]]:
        """Every complete, checksummed frame read so far as ``(msgid, payload)``."""
        waiting = getattr(self.conn, "in_waiting", 0) or 0
        self._buf += self.conn.read(max(1, waiting))
        return list(self._frames())

    def _frames(self):
        buf = self._buf
        while True:
            starts = [i for i in (buf.find(0xFE), buf.find(0xFD)) if i >= 0]
            if not starts:
                buf.clear()
                return
            del buf[: min(starts)]
            if len(buf) < 2:
                return
            v2 = buf[0] == 0xFD
            plen = buf[1]
            head = 10 if v2 else 6
            total = head + plen + 2 + (13 if v2 and len(buf) > 2 and buf[2] & 1 else 0)
            if len(buf) < total:
                return
            msgid = int.from_bytes(buf[7:10], "little") if v2 else buf[5]
            payload = bytes(buf[head : head + plen])
            extra = _CRC_EXTRA.get(msgid)
            crc = struct.unpack_from("<H", buf, head + plen)[0]
            if extra is None:
                # Telemetry we have no CRC_EXTRA for: skip it whole. Stepping
                # through it a byte at a time made every 0xFE/0xFD inside its
                # payload a false start, each stalling the parse until up to
                # 263 more bytes arrived.
                del buf[:total]
                continue
            if x25_crc(bytes([extra]), x25_crc(bytes(buf[1 : head + plen]))) != crc:
                del buf[:1]  # a false start byte: resync
                continue
            del buf[:total]
            yield msgid, payload


def _shell_text(payload: bytes) -> str:
    """The text of a SERIAL_CONTROL reply, or ``""`` for anything else."""
    payload = payload.ljust(9 + _DATA_LEN, b"\0")  # v2 trims trailing zeros
    _baud, _timeout, device, flags, count = struct.unpack_from("<IHBBB", payload)
    if device != _DEV_SHELL or not flags & _FLAG_REPLY:
        return ""
    return payload[9 : 9 + min(count, _DATA_LEN)].decode("utf-8", "replace")


def _ports(vid: int, pid: int) -> list:
    if list_ports is None:
        return []
    return [p for p in list_ports.comports() if p.vid == vid and p.pid == pid]


def port_location(port: str) -> str:
    """The USB bus path of a COM port (the same string dfu-util calls ``path``)."""
    if list_ports is None:
        return ""
    for p in list_ports.comports():
        if str(p.device) == port:
            return (p.location or "").split(":")[0].strip()
    return ""


def find_px4_port(
    bus_path: str, *, sole_port_ok: bool, usb_id: tuple[int, int] = (PX4_USB_VID, PX4_USB_PID)
) -> str:
    """The PX4 COM port on this board's USB path, ``""`` if not (yet) there.

    A board does not move on the USB tree across DFU -> app -> bootloader, so
    one bus path names it throughout. ``sole_port_ok`` falls back to "the only
    such port present", which is only safe when one board is being flashed.
    ``usb_id`` picks the application (default) or ``(BL_USB_VID, BL_USB_PID)``.
    """
    ports = _ports(*usb_id)
    want = (bus_path or "").strip()
    if want:
        # pyserial may suffix the interface (":x.0") to a composite device's path.
        on_path = [
            p for p in ports
            if (p.location or "").strip() == want
            or (p.location or "").strip().startswith(want + ":")
        ]
        if len(on_path) == 1:
            return str(on_path[0].device)
    if sole_port_ok and len(ports) == 1:
        return str(ports[0].device)
    return ""


#: ARK FPV: its PX4 app and its bootloader share this id.
ARK_FPV_USB_ID = (0x3185, 0x003B)


def present_ports() -> list[str]:
    """Every PX4 application port connected right now (BraveH7 and ARK FPV)."""
    return [str(p.device) for p in _ports(PX4_USB_VID, PX4_USB_PID) + _ports(*ARK_FPV_USB_ID)]


def open_port(port: str):
    return serial.Serial(port, 115200, timeout=0.1, write_timeout=1.0)


def wait_heartbeat(conn, timeout_s: float, should_cancel: Callable[[], bool] = lambda: False) -> bool:
    """Wake MAVLink on the port and wait for the board's heartbeat."""
    link = _Link(conn)
    deadline = time.monotonic() + timeout_s
    next_beat = 0.0
    while time.monotonic() < deadline and not should_cancel():
        if time.monotonic() >= next_beat:
            link.send_heartbeat()
            next_beat = time.monotonic() + 0.5
        if any(msgid == _MSG_HEARTBEAT for msgid, _ in link.poll()):
            return True
    return False


def run_command(
    conn,
    command: str,
    listen_s: float,
    should_cancel: Callable[[], bool] = lambda: False,
) -> str:
    """Type ``command`` into the PX4 shell and return everything it printed in ``listen_s``."""
    link = _Link(conn)
    out: list[str] = []
    link.send_shell(b"\n")  # opens the shell; its prompt is discarded below
    settle = time.monotonic() + 1.0
    while time.monotonic() < settle:
        link.poll()
    link.send_shell(command.encode("ascii") + b"\n")
    deadline = time.monotonic() + listen_s
    next_poll = 0.0
    while time.monotonic() < deadline and not should_cancel():
        if time.monotonic() >= next_poll:
            link.send_shell()  # an empty request asks for any pending output
            next_poll = time.monotonic() + 0.25
        for msgid, payload in link.poll():
            if msgid == _MSG_SERIAL_CONTROL:
                out.append(_shell_text(payload))
    return _ANSI.sub("", "".join(out)).replace("\r", "")


def send_shell_line(conn, line: str) -> None:
    """Type one line into the shell without waiting for anything back.

    For ``reboot -b``: the port vanishes under the reply, so nothing is read.
    """
    link = _Link(conn)
    link.send_shell(b"\n")
    time.sleep(0.5)
    link.send_shell(line.encode("ascii") + b"\n")
    conn.flush()


_GUID = re.compile(r"PX4GUID:\s*([0-9a-fA-F]{24,})")


def uid_from_px4guid(guid_hex: str) -> str:
    """The MCU UID, in the form DFU reads it, from PX4's ``PX4GUID``.

    PX4 prints the three UID words highest-address first after a family
    prefix: ``0006 00000000 35333133 36315802 002e003f`` is the board DFU
    reads as ``002e003f 36315802 35333133`` (verified on a BraveH7).
    """
    tail = guid_hex.strip().lower()[-24:]
    if len(tail) != 24:
        return ""
    return tail[16:24] + tail[8:16] + tail[0:8]


def identify(conn) -> tuple[str, str]:
    """``(mcu_uid, firmware line)`` of a board running PX4; ``("", "")`` if unsure."""
    text = run_command(conn, "ver all", 2.0)
    match = _GUID.search(text)
    if not match:
        return "", ""
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    # "STM32H7[4|5]xxx" carries the family the model filter needs.
    fw_line = " ".join(
        part for part in (
            "PX4", fields.get("PX4 version", ""), fields.get("HW arch", ""),
            "/", fields.get("MCU", "").split(",")[0],
        ) if part
    )
    return uid_from_px4guid(match.group(1)), fw_line


_FONT_START = "writing OSD font"


def run_font_command(conn, should_cancel: Callable[[], bool] = lambda: False) -> tuple[bool, str, str]:
    """Run ``atxxxx font``, wait ``FONT_WAIT_S``, then judge it from ``dmesg``.

    Returns ``(ok, reason, transcript)``. Only lines after the *last* "writing
    OSD font" in ``dmesg`` count, so an earlier run's result in the same boot
    cannot pass this one.
    """
    shell = run_command(conn, FONT_COMMAND, FONT_WAIT_S, should_cancel)
    if should_cancel():
        return False, "cancelled", shell
    dmesg = run_command(conn, "dmesg", 4.0, should_cancel)
    lines = [line.strip() for line in (shell + "\n" + dmesg).splitlines() if line.strip()]
    starts = [i for i, line in enumerate(lines) if _FONT_START in line]
    ok, reason = font_write_result(lines[starts[-1]:] if starts else lines)
    return ok, reason, shell + dmesg


def font_write_result(lines: list[str]) -> tuple[bool, str]:
    """``(ok, reason)`` for the console lines following the font command."""
    for line in lines:
        if FONT_OK_MARKER in line:
            return True, "OSD font written"
    for line in lines:
        if "font write" in line or "Bad font" in line or (
            "atxxxx" in line and ("ERROR" in line or "not running" in line)
        ):
            return False, line
    if not any(_FONT_START in line for line in lines):
        return False, f"'{FONT_COMMAND}' never started (nothing in dmesg)"
    return False, f"'{FONT_COMMAND}' started but never reported a result"


# ---------------------------------------------------------------- PX4 bootloader

_INSYNC, _EOC, _OK, _FAILED, _INVALID = 0x12, 0x20, 0x10, 0x11, 0x13
_GET_SYNC, _GET_DEVICE, _CHIP_ERASE, _PROG_MULTI, _GET_CRC, _REBOOT = (
    0x21, 0x22, 0x23, 0x27, 0x29, 0x30,
)
_INFO_BL_REV, _INFO_BOARD_ID, _INFO_BOARD_REV, _INFO_FLASH_SIZE = 1, 2, 3, 4
_PROG_MULTI_MAX = 252  # a multiple of 4 that fits the one-byte length


def px4_crc32(data: bytes, state: int = 0) -> int:
    """The bootloader's CRC: the CRC-32 table with no pre/post inversion."""
    import zlib

    return (~zlib.crc32(data, ~state & 0xFFFFFFFF)) & 0xFFFFFFFF


class BootloaderError(RuntimeError):
    pass


class Bootloader:
    """PX4's own USB bootloader protocol (the one ``px_uploader.py`` speaks).

    Every reply ends ``INSYNC OK``; data, when a command returns any, comes
    *before* that pair. The bootloader holds back the image's first word until
    REBOOT, so an interrupted upload leaves a board that stays in its
    bootloader rather than one that jumps into half an image.
    """

    def __init__(self, conn) -> None:
        self.conn = conn

    def _recv(self, n: int, timeout_s: float) -> bytes:
        out = bytearray()
        deadline = time.monotonic() + timeout_s
        while len(out) < n and time.monotonic() < deadline:
            out += self.conn.read(n - len(out))
        if len(out) < n:
            raise BootloaderError("bootloader stopped answering")
        return bytes(out)

    def _sync(self, timeout_s: float = 1.0, what: str = "command") -> None:
        insync, status = self._recv(2, timeout_s)
        if insync != _INSYNC:
            raise BootloaderError(f"bootloader out of sync after {what} (got 0x{insync:02X})")
        if status == _INVALID:
            raise BootloaderError(f"bootloader refused {what} as invalid")
        if status != _OK:
            raise BootloaderError(f"bootloader reported failure on {what} (0x{status:02X})")

    def _int(self, timeout_s: float = 1.0) -> int:
        return struct.unpack("<I", self._recv(4, timeout_s))[0]

    def sync(self) -> None:
        last: Exception | None = None
        for _ in range(5):
            self.conn.reset_input_buffer()
            self.conn.write(bytes([_GET_SYNC, _EOC]))
            try:
                self._sync(0.5)
                return
            except BootloaderError as exc:
                last = exc
        raise BootloaderError(f"no sync with the PX4 bootloader: {last}")

    def info(self, param: int) -> int:
        self.conn.write(bytes([_GET_DEVICE, param, _EOC]))
        value = self._int()
        self._sync(what=f"GET_DEVICE {param}")
        return value

    def erase(self) -> None:
        self.conn.write(bytes([_CHIP_ERASE, _EOC]))
        self._sync(timeout_s=60.0, what="erase")  # 13 s for a BraveH7 on the bench

    def program(self, image: bytes, on_progress: Callable[[int, int], None] | None = None) -> None:
        for offset in range(0, len(image), _PROG_MULTI_MAX):
            chunk = image[offset : offset + _PROG_MULTI_MAX]
            self.conn.write(bytes([_PROG_MULTI, len(chunk)]) + chunk + bytes([_EOC]))
            self._sync(timeout_s=2.0, what=f"write at offset {offset}")
            if on_progress is not None:
                on_progress(offset + len(chunk), len(image))

    def crc(self) -> int:
        self.conn.write(bytes([_GET_CRC, _EOC]))
        value = self._int(timeout_s=10.0)  # the board checksums its whole flash first
        self._sync(what="GET_CRC")
        return value

    def reboot(self) -> None:
        self.conn.write(bytes([_REBOOT, _EOC]))
        self.conn.flush()


def app_image(firmware_bin: bytes, start_addr: int) -> bytes:
    """The application part of a ``with_bl`` image, padded to whole words."""
    offset = APP_BASE - start_addr
    if offset < 0 or offset >= len(firmware_bin):
        raise BootloaderError("firmware has no application above the PX4 bootloader")
    image = firmware_bin[offset:]
    return image + b"\xff" * (-len(image) % 4)


def upload(conn, image: bytes, on_progress: Callable[[int, int], None] | None = None) -> None:
    """Erase, write and CRC-verify ``image`` through the PX4 bootloader, then boot it."""
    bl = Bootloader(conn)
    bl.sync()
    # The full identify sequence px_uploader sends, in its order. It is not
    # politeness: this bootloader refuses CHIP_ERASE as INVALID after a sync
    # and a flash-size query alone (measured on a BraveH7), and accepts it
    # after all four.
    for param in (_INFO_BL_REV, _INFO_BOARD_ID, _INFO_BOARD_REV):
        bl.info(param)
    flash_size = bl.info(_INFO_FLASH_SIZE)
    if len(image) > flash_size:
        raise BootloaderError(
            f"firmware ({len(image)} bytes) is larger than the board's application "
            f"flash ({flash_size} bytes)"
        )
    bl.erase()
    bl.program(image, on_progress)
    expected = px4_crc32(image + b"\xff" * (flash_size - len(image)))
    actual = bl.crc()
    if actual != expected:
        raise BootloaderError(
            f"flash verify failed: board CRC 0x{actual:08X}, expected 0x{expected:08X}"
        )
    bl.reboot()
