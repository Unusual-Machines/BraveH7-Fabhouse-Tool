"""Self-update from GitHub Releases, ported from the Guardian Subassembly B tester.

* A build reports ``app.VERSION``; a source run reports ``dev`` and never updates,
  so a developer's checkout is never swapped for a release.
* The release repo (``update_repo``) is public, so no token is needed. ``update_token``
  is sent to the API if set, for the day the repo goes private.
* Checking is read-only; installing happens only after the operator says so.

Windows holds a lock on the running exe, so the install folder cannot be replaced
from inside the app. ``write_apply_script`` writes a helper that waits for this
process to exit, renames the old install aside and the new one into place, copies
the station's ``config.json`` and ``logs`` folder across, starts the new version,
and only then deletes the old one.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

API = "https://api.github.com"
EXE_NAME = "BraveH7FabhouseTesting.exe"
#: Written into every build folder by build.ps1, so into every release zip.
#: Only a folder carrying it is ever swapped: run from loose files on the
#: Desktop, the "install folder" would be the Desktop.
INSTALL_MARKER = "BraveH7FabhouseTesting.install"
DEV_VERSION = "dev"
_VERSION_RE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    tag: str
    notes: str
    asset_name: str
    asset_url: str  # the API url: browser_download_url 404s on a private repo
    asset_size: int
    asset_digest: str = ""  # SHA-256 hex GitHub reports for the asset, when it does

    @property
    def size_mb(self) -> float:
        return self.asset_size / (1024 * 1024)


def parse_version(text: str) -> tuple[int, int, int] | None:
    """``"v1.4.2"`` -> ``(1, 4, 2)``; None for text with no number (``dev``)."""
    match = _VERSION_RE.search(text or "")
    if not match:
        return None
    return tuple(int(g) if g else 0 for g in match.groups())  # type: ignore[return-value]


def is_newer(candidate: str, current: str) -> bool:
    """Strictly higher. Anything uncomparable is never offered: a wrong guess replaces a working install."""
    new, old = parse_version(candidate), parse_version(current)
    return new is not None and old is not None and new > old


class _NoAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """GitHub sends asset downloads to a signed storage URL that rejects a second credential."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.request.urlparse(newurl).netloc != urllib.request.urlparse(req.full_url).netloc:
            new.remove_header("Authorization")
        return new


_opener = urllib.request.build_opener(_NoAuthOnRedirect)


def _open(url: str, token: str, accept: str, timeout_s: float):
    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "BraveH7FabhouseTesting"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return _opener.open(urllib.request.Request(url, headers=headers), timeout=timeout_s)


def check_for_update(repo: str, current: str, token: str = "", timeout_s: float = 15.0) -> UpdateInfo | None:
    """The newest release if it is newer than ``current``, else None.

    Raises UpdateError only for something worth telling the operator about.
    """
    if not repo or parse_version(current) is None:
        return None
    url = f"{API}/repos/{repo}/releases/latest"
    try:
        with _open(url, token, "application/vnd.github+json", timeout_s) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None  # no release yet
        raise UpdateError(f"GitHub returned {exc.code} for {repo}") from exc
    except Exception as exc:
        raise UpdateError(f"could not reach GitHub: {exc}") from exc
    tag = str(payload.get("tag_name") or "")
    if not is_newer(tag, current):
        return None
    zips = [a for a in payload.get("assets") or [] if str(a.get("name", "")).lower().endswith(".zip")]
    if not zips:
        raise UpdateError(f"release {tag} has no .zip to install")
    asset = zips[0]
    algo, _, digest = str(asset.get("digest") or "").partition(":")
    return UpdateInfo(
        version=tag.lstrip("vV"), tag=tag, notes=str(payload.get("body") or "").strip(),
        asset_name=str(asset.get("name") or ""), asset_url=str(asset.get("url") or ""),
        asset_size=int(asset.get("size") or 0),
        asset_digest=digest.lower() if algo.lower() == "sha256" else "",
    )


def download_update(info: UpdateInfo, dest_dir: Path, token: str = "",
                    progress: Callable[[int, int], None] | None = None, timeout_s: float = 60.0) -> Path:
    """Fetch the zip to a ``.part`` file, check size, SHA-256 and zip-ness, then rename it."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / info.asset_name
    part = final.with_name(final.name + ".part")
    written, digest = 0, hashlib.sha256()
    try:
        with _open(info.asset_url, token, "application/octet-stream", timeout_s) as response, open(part, "wb") as out:
            while chunk := response.read(1 << 16):
                out.write(chunk)
                digest.update(chunk)
                written += len(chunk)
                if progress and info.asset_size:
                    progress(written, info.asset_size)
    except Exception as exc:
        part.unlink(missing_ok=True)
        raise UpdateError(f"download failed: {exc}") from exc
    problem = ""
    if info.asset_size and written != info.asset_size:
        problem = f"download is {written} bytes, expected {info.asset_size}: truncated"
    elif info.asset_digest and digest.hexdigest() != info.asset_digest:
        problem = "download does not match the release's SHA-256: corrupted"
    elif not zipfile.is_zipfile(part):
        problem = "downloaded file is not a readable zip"
    if problem:
        part.unlink(missing_ok=True)
        raise UpdateError(problem)
    final.unlink(missing_ok=True)
    part.replace(final)
    return final


def extract_update(zip_path: Path, staging: Path) -> Path:
    """Unpack the zip; return the folder holding the exe. Rejects unsafe paths and partial builds."""
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    with zipfile.ZipFile(zip_path) as archive:
        for name in archive.namelist():
            if name.startswith(("/", "\\")) or ".." in Path(name).parts:
                raise UpdateError(f"refusing unsafe path in update zip: {name}")
        archive.extractall(staging)
    found = next((p.parent for p in sorted(staging.rglob(EXE_NAME)) if p.is_file()), None)
    if found is None:
        raise UpdateError(f"the update zip does not contain {EXE_NAME}")
    if not (found / INSTALL_MARKER).is_file():
        raise UpdateError(f"the update zip is not a full build (no {INSTALL_MARKER})")
    return found


def _bat(path) -> str:
    """A path as literal batch text: cmd expands % even inside quotes."""
    return str(path).replace("%", "%%")


def write_apply_script(new_dir: Path, install_dir: Path, staging: Path, script: Path, pid: int = 0) -> Path:
    """The helper that swaps the install after this process exits.

    Each line is from the Guardian tester, where each was a field failure:
    chcp 65001 for accented user names, pushd for UNC paths, retries for a file
    an antivirus still holds, and never deleting a backup that could not be
    cleared first. Here ``logs`` (results CSV, board logs) is copied across too;
    if that copy fails, the previous install is kept, not deleted.
    """
    pid = pid or os.getpid()
    name, backup = _bat(install_dir.name), _bat(f"{install_dir.name}.old")
    body = f"""@echo off
chcp 65001 >nul
setlocal
rem Wait for the running app to exit; it holds a lock on its own exe.
:wait
tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul
if not errorlevel 1 (
    timeout /t 1 /nobreak >nul
    goto wait
)
pushd "{_bat(install_dir.parent)}" || goto fail
if exist "{backup}" rmdir /s /q "{backup}"
if exist "{backup}" goto fail
set tries=0
:aside
move "{name}" "{backup}" >nul && goto place
set /a tries+=1
if %tries% lss 30 (timeout /t 1 /nobreak >nul & goto aside)
goto fail
:place
set tries=0
:place_retry
move "{_bat(new_dir)}" "{name}" >nul && goto placed
set /a tries+=1
if %tries% lss 30 (timeout /t 1 /nobreak >nul & goto place_retry)
goto rollback
:placed
if exist "{_bat(staging)}" rmdir /s /q "{_bat(staging)}"
rem This station's settings and results outlive the release's.
if exist "{backup}\\config.json" copy /y "{backup}\\config.json" "{name}\\config.json" >nul
set keep=
if exist "{backup}\\logs" xcopy "{backup}\\logs" "{name}\\logs\\" /e /i /y /q >nul || set keep=1
start "" "{name}\\{EXE_NAME}"
timeout /t 5 /nobreak >nul
if not defined keep rmdir /s /q "{backup}"
popd
exit /b 0

:rollback
move "{backup}" "{name}" >nul
:fail
popd 2>nul
start "" "{_bat(install_dir / EXE_NAME)}"
exit /b 1
"""
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(body, encoding="utf-8")
    return script


def install_problem(install_dir: Path) -> str:
    """Why this install cannot update itself, or "" when it can."""
    if not (install_dir / INSTALL_MARKER).is_file():
        return f"{install_dir} is not a complete install of this program (no {INSTALL_MARKER})."
    probe = install_dir.parent / f".bh7_update_probe_{os.getpid()}"
    try:
        probe.touch()
        probe.unlink()
    except OSError:
        return f"{install_dir.parent} is not writable. Move the program folder to the Desktop."
    return ""


def prepare(info: UpdateInfo, install_dir: Path, token: str = "",
            progress: Callable[[int, int], None] | None = None) -> Path:
    """Download and unpack beside the install (cmd cannot move a folder across drives); return the helper."""
    staging = install_dir.parent / f"{install_dir.name}.update"
    archive = download_update(info, staging.with_name(staging.name + "-download"), token, progress)
    new_dir = extract_update(archive, staging)
    shutil.rmtree(archive.parent, ignore_errors=True)
    return write_apply_script(new_dir, install_dir, staging, staging.with_name(staging.name + ".cmd"))


def launch(script: Path) -> None:
    """Start the helper detached and windowless, so it outlives this process."""
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    subprocess.Popen(["cmd.exe", "/c", str(script)], cwd=str(script.parent), close_fds=True, creationflags=flags)
