"""dfu-util subprocess wrappers (derived from ``JuansRefactor/dfuCommands.py``).

dfu-util is targeted by USB bus path (``-p``) — set per-UID at fleet prep time
using the ``flashtool.list_dfu_paths`` + ``read_dfu_mcu_uid`` mapping. Raw .bin
firmware needs an explicit DfuSe target (``-t 2048 -s 0x{addr}:leave``); .dfu
files carry their own segments and use ``-s :leave``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from paths import dfu_util_executable


def subprocess_hide_console_kwargs() -> dict[str, Any]:
    """Avoid transient ``cmd`` windows when spawning console exes from a GUI on Windows."""
    if sys.platform != "win32":
        return {}
    return {"creationflags": subprocess.CREATE_NO_WINDOW}


def _default_dfu_timeout_s() -> float:
    raw = (os.environ.get("RR_DFU_UTIL_TIMEOUT_S") or "").strip()
    try:
        return max(1.0, float(raw)) if raw else 15.0
    except ValueError:
        return 15.0


def run_dfu_argv(argv: list[str], timeout_s: float | None = None) -> tuple[int, str, str]:
    """Run ``dfu-util`` with the given args. ``rc=-1`` means executable missing.

    A wedged dfu-util (half-enumerated USB device) can otherwise block forever
    while holding the discovery scan lock, so every run is bounded by
    ``timeout_s`` (default ``RR_DFU_UTIL_TIMEOUT_S``, 15 s). ``rc=124`` means
    the process was killed on timeout.
    """
    exe = dfu_util_executable()
    if not exe:
        return (
            -1,
            "",
            "dfu-util not found. Bundle dependencies/dfu-util or install dfu-util on PATH.",
        )
    cmd = [exe] + list(argv)
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_s if timeout_s is not None else _default_dfu_timeout_s(),
            **subprocess_hide_console_kwargs(),
        )
        return result.returncode, result.stdout or "", result.stderr or ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        return 124, out or "", "dfu-util killed after timeout"
    except FileNotFoundError:
        return -1, "", "dfu-util not found. Install dfu-util and add it to PATH."


def is_success_or_stm32_leave_quirk(returncode: int) -> bool:
    """STM32F4 bootloaders may exit 74 on ``:leave`` even when flash succeeded."""
    return returncode in (0, 74)


# Substrings that indicate a transient USB/erase failure that's worth retrying.
# The exact wording varies across dfu-util / libusb builds so we look for the
# stable identifiers (the libusb error code name and the dfu-util command name)
# rather than full sentences.
_TRANSIENT_FAILURE_MARKERS = (
    "libusb_error_pipe",
    "libusb_error_io",
    'special command "erase_page"',
    'special command "erase_page" download',
    "erase_page not correctly executed",
    "dfuerror",
)


def is_transient_dfu_failure(returncode: int, output: str) -> bool:
    """Heuristic: did this dfu-util run fail in a way that's likely retryable?

    We only retry when:
      * the run did NOT exit cleanly (so we don't redo a healthy flash), AND
      * the merged stdout/stderr contains one of the well-known transient
        markers (libusb pipe/io error, ERASE_PAGE failure, dfuERROR state).

    Returns False for permanent issues like missing files or unsupported
    target slices — those need user intervention, not a retry.
    """
    if is_success_or_stm32_leave_quirk(returncode):
        return False
    blob = (output or "").lower()
    return any(marker in blob for marker in _TRANSIENT_FAILURE_MARKERS)


def _build_flash_argv(
    dfu_port: str, filepath: str, start_addr: int | None = None
) -> list[str]:
    if start_addr is None:
        spec = ["-s", ":leave"]
    else:
        spec = ["-s", f"0x{int(start_addr):08X}:leave"]
    return ["-p", str(dfu_port), "-a", "0", *spec, "-D", str(filepath)]    
    #return ["-p", str(dfu_port), "-a", "0", *spec, "-D", str(filepath)]


def flash_firmware(
    dfu_port: str, filepath: str, start_addr: int | None = None
) -> tuple[int, str, str]:
    """Single-shot flash. Returns ``(rc, stdout, stderr)``.

    A full write takes far longer than the default probe timeout, so this
    uses a generous fixed bound instead.
    """
    return run_dfu_argv(
        _build_flash_argv(dfu_port, filepath, start_addr=start_addr),
        timeout_s=600.0,
    )


def flash_firmware_streaming(
    dfu_port: str,
    filepath: str,
    line_callback: Callable[[str], None] | None = None,
    start_addr: int | None = None,
    timeout_s: float | None = None,
) -> tuple[int, str]:
    """Flash with per-line callback so the GUI can show live progress."""
    argv = _build_flash_argv(dfu_port, filepath, start_addr=start_addr)
    exe = dfu_util_executable()
    if not exe:
        return (
            -1,
            "dfu-util not found. Bundle dependencies/dfu-util or install dfu-util on PATH.\n",
        )
    return stream([exe] + argv, line_callback, timeout_s)


# dfu-util prints every 1-3 s while erasing and writing. Silence this long means
# the USB transfer is stuck. Raise it if a crowded hub ever trips it.
STALL_S = 60.0
_running: set[subprocess.Popen] = set()


def kill_running() -> None:
    """For app exit: a dfu-util left behind would keep the board locked."""
    for proc in list(_running):
        proc.kill()


def stream(
    cmd: list[str],
    line_callback: Callable[[str], None] | None = None,
    timeout_s: float | None = None,
    stall_s: float = STALL_S,
) -> tuple[int, str]:
    """Run ``cmd``, passing each line on as it is printed. Kills it if it goes silent."""
    try:
        # Binary and unbuffered, so read() returns what has been printed so far.
        # RRFlasherTool reads in text mode, where read(512) waits for 512
        # characters: the progress bar froze for 18 s at a time.
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            **subprocess_hide_console_kwargs(),
        )
    except FileNotFoundError:
        return -1, "dfu-util not found. Install dfu-util and add it to PATH.\n"

    _running.add(proc)
    chunks: list[str] = []
    remainder = ""
    done = threading.Event()
    timed_out = ""
    start_ts = last_output = time.monotonic()

    def _reader() -> None:
        nonlocal remainder, last_output
        if proc.stdout is None:
            done.set()
            return
        try:
            while True:
                data = proc.stdout.read(512)
                if not data:
                    break
                last_output = time.monotonic()
                piece = data.decode("ascii", "replace")
                chunks.append(piece)
                if not line_callback:
                    continue
                remainder += piece
                while True:
                    nl_idx = remainder.find("\n")
                    cr_idx = remainder.find("\r")
                    if nl_idx == -1 and cr_idx == -1:
                        break
                    if nl_idx == -1:
                        split_idx = cr_idx
                    elif cr_idx == -1:
                        split_idx = nl_idx
                    else:
                        split_idx = min(nl_idx, cr_idx)
                    line = remainder[: split_idx + 1]
                    remainder = remainder[split_idx + 1 :]
                    line_callback(line)
            if remainder and line_callback:
                line_callback(remainder)
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            done.set()

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    while proc.poll() is None:
        now = time.monotonic()
        if now - last_output > stall_s:
            timed_out = f"no progress for {stall_s:.0f} s"
        elif timeout_s is not None and timeout_s > 0 and now - start_ts > timeout_s:
            timed_out = f"not finished after {timeout_s:.0f} s"
        if timed_out:
            try:
                proc.terminate()
            except Exception:
                pass
            time.sleep(0.2)
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            break
        time.sleep(0.1)
    try:
        rc = proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        # Kill signals didn't land (driver holding the handle) — don't hang the lane.
        timed_out = timed_out or "it did not exit"
        rc = 124
    _running.discard(proc)
    done.wait(timeout=2.0)
    reader.join(timeout=1.0)
    output = "".join(chunks)
    if timed_out:
        rc = 124
        output += f"\ndfu-util was stopped: {timed_out}\n"
    return rc, output
