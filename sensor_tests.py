"""Onboard sensor tests for the BraveH7 V4.2, read through the PX4 shell.

``listener <topic>`` prints the latest raw sample of every instance of a sensor
topic. Each topic is read ``SAMPLES`` times and judged on four things: the
expected chip is there (by PX4 device id, which encodes chip type, bus and
address), it is still producing new samples, its readings are plausible for a
board lying still, and its driver is not piling up errors.

The sensor_* topics are raw driver output, so the calibration defaults baked
into the firmware do not affect them.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Callable

import px4_shell

SAMPLES = 8
TOPICS = ("sensor_accel", "sensor_gyro", "sensor_baro", "sensor_mag")

# PX4 device id = type << 16 | address << 8 | bus << 3 | bus kind (1 I2C, 2 SPI).
# All four were read off a real V4.2 board.
IMU1_ID = 0x260022  # 2490402: ICM42688P, SPI4
IMU2_ID = 0x26000A  # 2490378: ICM42688P, SPI1
BARO_ID = 0x3D001A  # 3997722: MS5611, SPI3
MAG_ID = 0x060C19   # 396313:  IST8310, I2C3 address 0x0C

Samples = dict[str, dict[int, list[dict[str, float]]]]  # topic -> device id -> readings


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    values: dict[str, float] = field(default_factory=dict)  # extra CSV columns
    motion: bool = False  # failed in a way that moving the board also causes


class Shell:
    """PX4's MAVLink shell, one command at a time, ending at the next prompt."""

    def __init__(self, conn, log: Callable[[str], None]) -> None:
        self.link, self.log = px4_shell._Link(conn), log
        self.link.send_shell(b"\n")
        settle = time.monotonic() + 1.0
        while time.monotonic() < settle:
            self.link.poll()

    def run(self, command: str, timeout_s: float = 5.0) -> str:
        self.link.send_shell(command.encode("ascii") + b"\n")
        raw, text = "", ""
        deadline = time.monotonic() + timeout_s
        next_ask = time.monotonic() + 0.25
        while time.monotonic() < deadline:
            for msgid, payload in self.link.poll():
                if msgid == px4_shell._MSG_SERIAL_CONTROL:
                    raw += px4_shell._shell_text(payload)
            text = px4_shell._ANSI.sub("", raw).replace("\r", "")
            # The echoed command must be there, or a late prompt ends this early.
            if command in text and text.rstrip().endswith("nsh>"):
                break
            if time.monotonic() >= next_ask:
                self.link.send_shell()
                next_ask = time.monotonic() + 0.25
        else:
            self.log(f"[shell] no prompt after '{command}' in {timeout_s:.0f} s")
        for line in text.splitlines():
            if line.strip():
                self.log(f"[shell] {line.rstrip()}")
        return text


def parse_listener(text: str) -> list[dict[str, float]]:
    """Every message in ``listener`` output, as ``{field: number}``."""
    messages: list[dict[str, float]] = []
    for name, value in re.findall(r"^\s+(\w+): (-?(?:\d+(?:\.\d+)?|nan|inf))\b", text, re.M | re.I):
        if name == "timestamp":
            messages.append({})
        if messages:
            messages[-1][name] = float(value)
    return [m for m in messages if "device_id" in m]


def collect(shell: Shell) -> Samples:
    samples: Samples = {topic: {} for topic in TOPICS}
    for _ in range(SAMPLES):
        for topic in TOPICS:
            for message in parse_listener(shell.run(f"listener {topic}")):
                samples[topic].setdefault(int(message["device_id"]), []).append(message)
    return samples


def _problems(readings: list[dict], fields: tuple[str, ...], limits: dict) -> list[str]:
    """What is wrong with a sensor whatever it measures."""
    if not readings:
        return ["not detected"]
    if len(readings) < SAMPLES // 2:
        return [f"only {len(readings)} of {SAMPLES} reads answered"]
    if any(not math.isfinite(r.get(f, math.nan)) for r in readings for f in fields):
        return ["reading missing or not a number"]
    out = []
    if len({r["timestamp"] for r in readings}) < 2:
        out.append("stopped updating")
    elif len({tuple(r[f] for f in fields) for r in readings}) < 2:
        out.append("reading is frozen")  # real sensors always have noise
    growth = readings[-1].get("error_count", 0) - readings[0].get("error_count", 0)
    if growth > limits["error_growth_max"]:
        out.append(f"{growth:.0f} driver errors during the test")
    return out


def _mean(readings: list[dict], name: str) -> float:
    return sum(r[name] for r in readings) / len(readings)


def _norm(readings: list[dict]) -> float:
    return math.sqrt(sum(_mean(readings, axis) ** 2 for axis in "xyz"))


def _outside(label: str, value: float, low: float, high: float, unit: str) -> list[str]:
    return [] if low <= value <= high else [f"{label} {value:.2f} {unit} is outside {low:g} to {high:g}"]


def _check_imu(name: str, key: str, accel: list[dict], gyro: list[dict], limits: dict) -> Check:
    hard = [f"accel {p}" for p in _problems(accel, ("x", "y", "z", "temperature"), limits)]
    hard += [f"gyro {p}" for p in _problems(gyro, ("x", "y", "z"), limits)]
    if hard:
        return Check(name, False, "; ".join(hard))
    norm, temp = _norm(accel), _mean(accel, "temperature")
    peak = max(abs(r[axis]) for r in gyro for axis in "xyz")
    values = {f"{key} Accel (m/s2)": norm, f"{key} Gyro Peak (rad/s)": peak, f"{key} Temp (C)": temp}
    hard = _outside("temperature", temp, limits["temp_min"], limits["temp_max"], "C")
    soft = _outside("accel", norm, limits["accel_norm_min"], limits["accel_norm_max"], "m/s2")
    soft += _outside("gyro", peak, 0.0, limits["gyro_abs_max"], "rad/s")
    detail = "; ".join(hard + soft) or f"accel {norm:.2f} m/s2, gyro {peak:.3f} rad/s, {temp:.1f} C"
    return Check(name, not (hard or soft), detail, values, motion=bool(soft) and not hard)


def evaluate(samples: Samples, limits: dict, mag: bool = True) -> list[Check]:
    def get(topic: str, device: int) -> list[dict]:
        return samples.get(topic, {}).get(device, [])

    accel1, accel2 = get("sensor_accel", IMU1_ID), get("sensor_accel", IMU2_ID)
    checks = [
        _check_imu("IMU1 (ICM42688P, SPI4)", "IMU1", accel1, get("sensor_gyro", IMU1_ID), limits),
        _check_imu("IMU2 (ICM42688P, SPI1)", "IMU2", accel2, get("sensor_gyro", IMU2_ID), limits),
    ]

    # Both chips report in the same board axes, so a rotated part, or one with a
    # bad axis whose total still looks like gravity, shows up here.
    name = "IMU agreement"
    if any(_problems(a, ("x", "y", "z"), limits) for a in (accel1, accel2)):
        checks.append(Check(name, False, "needs both IMUs"))
    else:
        gap = math.sqrt(sum((_mean(accel1, a) - _mean(accel2, a)) ** 2 for a in "xyz"))
        ok = gap <= limits["imu_disagree_max"]
        checks.append(Check(name, ok, f"IMUs differ by {gap:.2f} m/s2", {"IMU Difference (m/s2)": gap}, not ok))

    name, baro = "Barometer (MS5611, SPI3)", get("sensor_baro", BARO_ID)
    bad = _problems(baro, ("pressure", "temperature"), limits)
    if bad:
        checks.append(Check(name, False, "; ".join(bad)))
    else:
        pressure, temp = _mean(baro, "pressure"), _mean(baro, "temperature")
        bad = _outside("pressure", pressure, limits["pressure_min"], limits["pressure_max"], "Pa")
        bad += _outside("temperature", temp, limits["temp_min"], limits["temp_max"], "C")
        checks.append(Check(name, not bad, "; ".join(bad) or f"{pressure / 100:.1f} hPa, {temp:.1f} C",
                            {"Pressure (Pa)": pressure, "Baro Temp (C)": temp}))

    if not mag:
        return checks
    name, mag = "Magnetometer (IST8310, I2C3)", get("sensor_mag", MAG_ID)
    bad = _problems(mag, ("x", "y", "z"), limits)
    if bad:
        checks.append(Check(name, False, "; ".join(bad)))
    else:
        norm = _norm(mag)
        bad = _outside("field", norm, limits["mag_norm_min"], limits["mag_norm_max"], "Gauss")
        checks.append(Check(name, not bad, "; ".join(bad) or f"field {norm:.2f} Gauss", {"Mag Field (Gauss)": norm}))
    return checks


def _line_state(shell: Shell, pin: str) -> str:
    """"ok", "no pull-up" or "stuck low": how an idle I2C line answers the MCU's weak (~40k) pulls."""
    level = {}
    for pull in ("PULLDOWN", "PULLUP"):
        for _ in range(2):  # the second read is after the line has settled
            found = re.search(r"^\s*([01]) OK", shell.run(f"gpio read {pin} {pull} --force"), re.M)
        if not found:
            return "unreadable"
        level[pull] = found[1] == "1"
    if level["PULLDOWN"]:
        return "ok"  # something stronger than our pull-down holds it high
    return "no pull-up" if level["PULLUP"] else "stuck low"


def diagnose_mag(shell: Shell) -> str:
    """Why the magnetometer is silent, for whoever repairs the board.

    Takes SCL (PH7) and SDA (PH8) away from the I2C driver, so the bus is dead
    until the board is next powered up. Only called when nothing works on it.
    """
    table = shell.run("i2cdetect -b 3", 8.0)
    found = [f"0x{a}" for row in re.findall(r"^[0-7]0: (.*)$", table, re.M) for a in re.findall(r"\b[0-9a-f]{2}\b", row)]
    if found:
        return f"I2C3 works, but the chip answers at {', '.join(found)} instead of 0x0c: wrong part or address strap"
    lines = {"SCL (PH7)": _line_state(shell, "H7"), "SDA (PH8)": _line_state(shell, "H8")}
    bad = [f"{name} {state}" for name, state in lines.items() if state != "ok"]
    if bad:
        return f"I2C3 fault: {', '.join(bad)}"
    # Seen on good boards: the IST8310 stays silent through every reset until power is removed.
    return ("SCL and SDA are pulled up correctly but the chip does not answer. Unplug the board, plug it "
            "back in and press Test Only. If it fails again, check the chip's power and soldering")


def run(conn, limits: dict, log: Callable[[str], None], mag: bool = True) -> list[Check]:
    """Test every sensor. One retry, only when all failures could be a bumped board."""
    for attempt in (1, 2):
        shell = Shell(conn, log)
        checks = evaluate(collect(shell), limits, mag)
        if mag and checks[-1].detail == "not detected":  # the magnetometer, always last
            checks[-1].detail += f". {diagnose_mag(shell)}"
        for c in checks:
            log(f"[test] {'PASS' if c.ok else 'FAIL'} {c.name}: {c.detail}")
        failed = [c for c in checks if not c.ok]
        if attempt == 1 and failed and all(c.motion for c in failed):
            log("[test] the board may have been moved; testing once more")
            time.sleep(2.0)
            continue
        break
    return checks
