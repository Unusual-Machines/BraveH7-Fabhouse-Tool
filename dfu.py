"""STM32H7 over ST's DFU bootloader. The H7 part of RRFlasherTool's Backend/flashtool.py."""

from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path
from typing import Callable

from intelhex import IntelHex

import dfu_commands

FLASH_BASE = 0x08000000
FLASH_END = 0x08200000  # STM32H743xI: 2 MB
UID_SLICE = "0x1FF1E800:12:unprotect:force"  # H7 UID base (RM0433)
# The option-bytes address in the DFU listing differs per family, so it names
# the chip without reading any memory.
FAMILY = {0x1FFFC000: "STM32F4", 0x1FFF0000: "STM32F7", 0x5200201C: "STM32H7"}
ATTEMPTS = 2
APP_OFFSET = 0x20000  # the PX4 bootloader owns the first 128 KB sector
WRITE_TIMEOUT_S = 300.0  # about 20 s for one board; several sharing one hub are slower

_OPTION_BYTES = re.compile(r'name="@Option Bytes\s*/0x([0-9A-Fa-f]+)/')


def parse_listing(text: str) -> dict[str, str]:
    """``{usb path: family}`` from ``dfu-util -l``; family is "" if not recognised."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = re.search(r'path="([^"]+)"', line)
        if "0483:df11" not in line or not match:
            continue
        found.setdefault(match.group(1), "")
        option = _OPTION_BYTES.search(line)
        if option:
            found[match.group(1)] = FAMILY.get(int(option.group(1), 16), "")
    return found


def list_boards() -> tuple[dict[str, str], str]:
    """``({usb path: family}, problem)``; ``problem`` is for the operator."""
    code, out, err = dfu_commands.run_dfu_argv(["-l", "--device", ","])
    text = out + err
    if code == -1:
        return {}, "dfu-util is missing from this install"
    found = parse_listing(text)
    if not found and "Cannot open DFU device 0483:df11" in text:
        return {}, "A board is in DFU but Windows has no WinUSB driver for it (see README)"
    return found, ""


def read_uid(path: str) -> str:
    """The MCU UID, 24 hex characters, as Betaflight and PX4GUID report it."""
    with tempfile.TemporaryDirectory(prefix="bh7_uid_") as folder:
        target = Path(folder) / "uid.bin"
        code, out, err = dfu_commands.run_dfu_argv(["-p", path, "-a", "0", "-s", UID_SLICE, "-U", str(target)])
        data = target.read_bytes() if target.is_file() else b""
    if not dfu_commands.is_success_or_stm32_leave_quirk(code) or len(data) < 12:
        raise RuntimeError(f"could not read the MCU UID on USB {path}: {(out + err).strip()[-300:]}")
    return "".join(data[i:i + 4][::-1].hex() for i in (0, 4, 8))


def hex_to_bin(hex_path: Path) -> tuple[Path, bytes]:
    """A temporary .bin of the PX4 bootloader for dfu-util, and the whole image.

    ST's ROM bootloader hangs, busy for good, when some H743 chips are told to
    erase the second flash bank (0x08100000). So DFU writes only the PX4
    bootloader, in the first bank, and that bootloader writes the application.
    """
    image = IntelHex(str(hex_path))
    if image.minaddr() != FLASH_BASE or image.maxaddr() >= FLASH_END:
        raise ValueError(f"{hex_path.name} does not cover an H743 from 0x{FLASH_BASE:08X}")
    data = bytes(image.tobinarray(start=FLASH_BASE, end=image.maxaddr()))
    with tempfile.NamedTemporaryFile(prefix="bh7_", suffix=".bin", delete=False) as out:
        # The extra 1 KB breaks any old application, so the PX4 bootloader waits
        # for a new one: an erased first word and an impossible entry point. It is
        # not all 0xFF, or the bootloader might take the sector for already erased.
        out.write(data[:APP_OFFSET] + b"\xff" * 4 + b"\0" * 1020)
    return Path(out.name), data


def flash(path: str, bin_path: Path, on_line: Callable[[str], None]) -> None:
    """Write the PX4 bootloader, retrying once on a transient USB error."""
    text = ""
    for attempt in range(1, ATTEMPTS + 1):
        code, text = dfu_commands.flash_firmware_streaming(
            path, str(bin_path), line_callback=on_line, start_addr=FLASH_BASE, timeout_s=WRITE_TIMEOUT_S)
        if dfu_commands.is_success_or_stm32_leave_quirk(code):
            return
        on_line(f"dfu-util attempt {attempt}/{ATTEMPTS} failed with code {code}\n")
        # A stuck transfer (124) needs the board replugged, so do not retry it.
        if code == 124 or not dfu_commands.is_transient_dfu_failure(code, text):
            break
        time.sleep(1.5)
    raise RuntimeError("Firmware write failed. Unplug the board, plug it back in and try again. "
                       f"({text.strip().splitlines()[-1] if text.strip() else 'no output'})")
