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
    "update_repo": "Unusual-Machines/BraveH7-Fabhouse-Tool",  # GitHub releases this program updates from
    "update_token": "",  # not needed while that repo is public
    "update_check_enabled": True,
    # Pass limits, all measured with the board sitting still on the bench.
    "limits": {
        "accel_norm_min": 9.0, "accel_norm_max": 10.6,  # m/s^2, gravity is 9.81
        "gyro_abs_max": 0.15,                           # rad/s per axis
        "imu_disagree_max": 1.0,                        # m/s^2 between the two IMUs
        "temp_min": -10.0, "temp_max": 85.0,            # deg C
        "pressure_min": 70000.0, "pressure_max": 108000.0,  # Pa; 70 kPa is about 3000 m
        "error_growth_max": 10,                         # driver errors during the test
    },
}


def load_config() -> dict:
    path = EXE_DIR / "config.json"
    if not path.is_file():
        path.write_text(json.dumps(DEFAULTS, indent=2), encoding="utf-8")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    data.pop("test_magnetometer", None)  # settings of older builds, which tested the magnetometer
    limits = {k: v for k, v in data.get("limits", {}).items() if k not in ("mag_norm_min", "mag_norm_max")}
    limits = {**DEFAULTS["limits"], **limits}
    unknown = set(limits) - set(DEFAULTS["limits"])
    if unknown:  # a typo here would silently leave the default limit in force
        raise ValueError(f"unknown limit(s) in config.json: {', '.join(sorted(unknown))}")
    # Release keys ship in tokens.json: an update keeps the station's old config.json, so a key
    # put there would never reach a station. A key the station set in config.json still wins.
    tokens = EXE_DIR / "tokens.json"
    shipped = json.loads(tokens.read_text(encoding="utf-8-sig")) if tokens.is_file() else {}
    for key in ("logs_token", "update_token"):
        if not data.get(key) and shipped.get(key):
            data[key] = shipped[key]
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
