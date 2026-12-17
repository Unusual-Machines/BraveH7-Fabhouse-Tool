"""Upload this station's test logs to the CM-Flashing-TestingLogs repo.

Canonical copy: ``CM-Flashing-TestingLogs/client/prodlogs.py``. Each tool
carries an identical copy beside its ``rr_logging.py``: change it here, then
copy it over. Stdlib only, one daemon thread, never raises into the app.

* **Station number.** The first time a PC reaches GitHub it claims the next
  free number in ``Logs/stations.json``, keyed by a hash of the Windows
  MachineGuid, so a reinstall or a second tool on the same PC gets the same
  number. Cached in ``%LOCALAPPDATA%\\UnusualMachines\\CMTestLogs`` and
  shared by every tool on the PC.
* **Upload.** Every ``POLL_S`` it checks the files the tool lists. Any file
  whose content differs from what was last uploaded is PUT to
  ``Logs/<tool>/Station<N>/<name>`` through the GitHub contents API.
* **Offline queue.** The files themselves are the queue. What was last
  uploaded is stored as each file's git blob sha in ``state_<tool>.json``.
  Whatever changed while the PC was offline, or while the app was closed, goes
  up on the first tick that reaches GitHub. Nothing to replay, nothing to lose.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable, Iterable

REPO = "Unusual-Machines/CM-Flashing-TestingLogs"
REGISTRY = "Logs/stations.json"
POLL_S = 15
# rr_logging writes CRITICAL for uncaught exceptions; faulthandler writes the
# other two for native crashes.
CRASH_MARKERS = (b" CRITICAL ", b"Fatal Python error", b"Windows fatal exception")

Files = Callable[[], Iterable[tuple[Path, str]]]


def state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "UnusualMachines" / "CMTestLogs"


def machine_key() -> str:
    """A stable id for this PC: hashed Windows MachineGuid (MAC address elsewhere)."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                            0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            raw = str(winreg.QueryValueEx(key, "MachineGuid")[0])
    except (ImportError, OSError):
        raw = str(uuid.getnode())
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def blob_sha(data: bytes) -> str:
    """Git's blob sha. The contents API reports the same value for a file."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class GitHub:
    """The two calls this module needs from the contents API."""

    def __init__(self, token: str, repo: str = REPO) -> None:
        self.token, self.repo = token, repo

    def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = f"https://api.github.com/repos/{self.repo}/contents/{urllib.parse.quote(path)}"
        req = urllib.request.Request(
            url, method=method, data=json.dumps(body).encode() if body else None,
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as exc:  # before URLError: it is one
            return exc.code, {}

    def get(self, path: str) -> tuple[str | None, bytes]:
        """(sha, content) of ``path``; (None, b"") if it does not exist."""
        status, body = self._call("GET", path)
        if status == 404:
            return None, b""
        if status != 200:
            raise RuntimeError(f"GET {path}: HTTP {status}")
        # Files over 1 MB come back with an empty "content" but a real sha.
        return body["sha"], base64.b64decode(body.get("content") or "")

    def put(self, path: str, data: bytes, sha: str | None, message: str) -> str | None:
        """Write ``path``. Returns the new sha, or None if ``sha`` was stale."""
        body = {"message": message, "content": base64.b64encode(data).decode()}
        if sha:
            body["sha"] = sha
        status, resp = self._call("PUT", path, body)
        if status in (200, 201):
            return resp["content"]["sha"]
        if status in (409, 422):  # stale or missing sha
            return None
        raise RuntimeError(f"PUT {path}: HTTP {status}")


def claim_station(gh: GitHub, key: str) -> int:
    """This PC's station number from the registry, claiming the next one if new."""
    for _ in range(5):  # a lost race means another PC just claimed a number: retry
        sha, raw = gh.get(REGISTRY)
        registry = json.loads(raw) if raw else {}
        if key in registry:
            return int(registry[key]["station"])
        number = max((int(v["station"]) for v in registry.values()), default=0) + 1
        registry[key] = {"station": number, "hostname": platform.node(),
                         "claimed": time.strftime("%Y-%m-%d %H:%M:%S")}
        if gh.put(REGISTRY, (json.dumps(registry, indent=2) + "\n").encode(), sha,
                  f"Claim Station{number} for {platform.node()}"):
            return number
    raise RuntimeError("could not claim a station number")


_crash_cache: dict[Path, tuple[tuple[int, int], bool]] = {}


def crash_logs(folder: Path, pattern: str, skip: Path | None = None) -> list[tuple[Path, str]]:
    """(log, "crashes/<name>") for each session log in ``folder`` holding a crash.

    ``skip`` is this session's own log. It is still growing, and uploading it
    would make a commit every tick, so it goes up on the next launch instead.
    """
    out = []
    for path in sorted(Path(folder).glob(pattern)):
        if skip is not None and path == Path(skip):
            continue
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            cached = _crash_cache.get(path)
            if cached is None or cached[0] != sig:
                data = path.read_bytes()
                _crash_cache[path] = cached = (sig, any(m in data for m in CRASH_MARKERS))
        except OSError:
            continue
        if cached[1]:
            out.append((path, f"crashes/{path.name}"))
    return out


class Uploader:
    def __init__(self, tool: str, gh: GitHub, files: Files, log=None, folder: Path | None = None) -> None:
        self.tool, self.gh, self.files, self.log = tool, gh, files, log
        self.folder = folder or state_dir()
        self.state_file = self.folder / f"state_{tool}.json"
        self.state: dict[str, str] = self._read(self.state_file)  # remote path -> blob sha
        self.seen: dict[Path, tuple[int, int]] = {}  # unchanged files are not re-read
        self.station: int | None = None
        self._last_error: str | None = ""

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _write(self, path: Path, data: dict) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _station(self) -> int:
        if self.station is None:
            key, cache = machine_key(), self.folder / "station.json"
            cached = self._read(cache)
            if cached.get("machine") == key:
                self.station = int(cached["station"])
            else:
                self.station = claim_station(self.gh, key)
                self._write(cache, {"machine": key, "station": self.station})
                self._say(f"this PC is Station{self.station}")
        return self.station

    def sync(self) -> int:
        """Upload every listed file that changed. Returns how many went up."""
        changed = []
        for path, name in self.files():
            try:
                st = path.stat()
            except OSError:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            if self.seen.get(path) != sig:
                changed.append((path, name, sig))
        if not changed:
            return 0  # no network at all while nothing changes
        prefix = f"Logs/{self.tool}/Station{self._station()}"
        sent = 0
        for path, name, sig in changed:
            try:
                data = path.read_bytes()
            except OSError:
                continue  # locked mid-write: next tick
            remote, blob = f"{prefix}/{name}", blob_sha(data)
            if self.state.get(remote) != blob:
                message = f"{self.tool} Station{self.station}: {name}"
                new = self.gh.put(remote, data, self.state.get(remote), message)
                if new is None:  # our idea of the remote sha was stale: ask
                    current, _ = self.gh.get(remote)
                    new = blob if current == blob else self.gh.put(remote, data, current, message)
                if new is None:
                    raise RuntimeError(f"{remote}: changed remotely while uploading")
                self.state[remote] = new
                self._write(self.state_file, self.state)
                sent += 1
            self.seen[path] = sig
        return sent

    def _say(self, msg: str) -> None:
        if self.log is not None:
            self.log.info("log upload: %s", msg)

    def run_forever(self) -> None:
        while True:
            try:
                sent = self.sync()
                error = None
                if sent:
                    self._say(f"uploaded {sent} file(s)")
            except Exception as exc:  # offline lands here; the next tick retries
                error = f"{type(exc).__name__}: {exc}"
            if error != self._last_error and self.log is not None:
                if error:
                    self.log.warning("log upload: waiting to retry (%s)", error)
                elif self._last_error:
                    self.log.info("log upload: connected again")
            self._last_error = error
            time.sleep(POLL_S)


def start(tool: str, token: str, files: Files, log=None) -> threading.Thread | None:
    """Start uploading in the background. A blank ``token`` turns it off."""
    if not token.strip():
        if log is not None:
            log.info("log upload: off (no logs_token in config.json)")
        return None
    uploader = Uploader(tool, GitHub(token.strip()), files, log)
    thread = threading.Thread(target=uploader.run_forever, name="prodlogs", daemon=True)
    thread.start()
    return thread
