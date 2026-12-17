"""Where things live, from source and in the Nuitka build."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BUNDLE = Path(__file__).resolve().parent  # read-only data ships beside this module
FROZEN = "__compiled__" in globals()
EXE_DIR = Path(sys.argv[0]).resolve().parent if FROZEN else BUNDLE  # config.json and logs/

DEFAULTS = {
    "site": "",        # contract manufacturer's name, written to every CSV row
    "logs_token": "",  # GitHub token for CM-Flashing-TestingLogs; blank = local logs only
    "test_magnetometer": True,  # false: the CSV says NOT TESTED and the board can pass without it
    # Pass limits, all measured with the board sitting still on the bench.
    "limits": {
        "accel_norm_min": 9.0, "accel_norm_max": 10.6,  # m/s^2, gravity is 9.81
        "gyro_abs_max": 0.15,                           # rad/s per axis
        "imu_disagree_max": 1.0,                        # m/s^2 between the two IMUs
        "temp_min": -10.0, "temp_max": 85.0,            # deg C
        "pressure_min": 70000.0, "pressure_max": 108000.0,  # Pa; 70 kPa is about 3000 m
        "mag_norm_min": 0.05, "mag_norm_max": 3.0,      # Gauss; Earth is 0.25-0.65, benches add steel
        "error_growth_max": 10,                         # driver errors during the test
    },
}


def load_config() -> dict:
    path = EXE_DIR / "config.json"
    if not path.is_file():
        path.write_text(json.dumps(DEFAULTS, indent=2), encoding="utf-8")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    limits = {**DEFAULTS["limits"], **data.get("limits", {})}
    unknown = set(limits) - set(DEFAULTS["limits"])
    if unknown:  # a typo here would silently leave the default limit in force
        raise ValueError(f"unknown limit(s) in config.json: {', '.join(sorted(unknown))}")
    if not isinstance(data.get("test_magnetometer", True), bool):  # "false" as text would mean on
        raise ValueError("test_magnetometer in config.json must be true or false, without quotes")
    return {**DEFAULTS, **data, "limits": {k: float(v) for k, v in limits.items()}}


def logs_dir() -> Path:
    """``logs/`` beside the app, or under %LOCALAPPDATA% if that is not writable."""
    for base in (EXE_DIR, Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BraveH7FabhouseTesting"):
        folder = base / "logs"
        try:
            (folder / "boards").mkdir(parents=True, exist_ok=True)
            probe = folder / ".write_test"
            probe.write_text("")
            probe.unlink()
            return folder
        except OSError:
            continue
    raise OSError("no writable folder for logs")


def dfu_util_executable() -> str | None:
    exe = BUNDLE / "dependencies" / "dfu-util" / "dfu-util.exe"
    return str(exe) if exe.is_file() else None
