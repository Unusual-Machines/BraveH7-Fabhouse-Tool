"""Publish a build as the GitHub release that installed stations update to.

    .\\build.ps1                                          # VERSION in app.py, e.g. 1.0.1
    python scripts/publish_release.py 1.0.1 --include-tokens --notes "What changed"
    python scripts/publish_release.py 1.0.1 --include-tokens --dry-run   # make the zip only

Zips dist\\BraveH7FabhouseTesting-<version> as BraveH7FabhouseTesting\\, with the
default config.json and no logs. --include-tokens adds tokens.json with this PC's
logs_token and update_token: the repo is PUBLIC, so anyone can read those keys
(the owner chose this in 1.1.0). A station keeps its own config.json across
updates and takes the new tokens.json, so a key change reaches every station.

Creates the release as a draft, uploads the zip, then publishes it: installs
never see a release whose zip is still uploading. Needs GH_PUBLISH_TOKEN (write
access to the repo) and a clean, pushed HEAD, so the tag names the code built.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
NAME = "BraveH7FabhouseTesting"
REPO = "Unusual-Machines/BraveH7-Fabhouse-Tool"
API, UPLOADS = "https://api.github.com", "https://uploads.github.com"


def package(version: str, out_dir: Path, include_tokens: bool) -> Path:
    dist = ROOT / "dist" / f"{NAME}-{version}"
    marker = dist / f"{NAME}.install"
    if not (dist / f"{NAME}.exe").is_file():
        sys.exit(f"error: no build at {dist}: run .\\build.ps1 first")
    if not marker.is_file() or marker.read_text(encoding="ascii").strip() != version:
        # A build older than its release would offer to update itself forever.
        sys.exit(f"error: {dist} is not a complete {version} build: run .\\build.ps1 again")
    folder = out_dir / NAME
    shutil.copytree(dist, folder, ignore=shutil.ignore_patterns("logs"))
    # The program's defaults, never this PC's config.json: no site, no tokens, current settings only.
    sys.path.insert(0, str(ROOT))
    import paths
    data = dict(paths.DEFAULTS)
    assert not any(v for k, v in data.items() if "token" in k), "a default token would be published"
    (folder / "config.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    (folder / "tokens.json").unlink(missing_ok=True)
    if include_tokens:
        local = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
        keys = {k: local.get(k, "") for k in ("logs_token", "update_token")}
        if not all(keys.values()):
            sys.exit("error: --include-tokens needs logs_token and update_token in config.json")
        (folder / "tokens.json").write_text(json.dumps(keys, indent=2), encoding="utf-8")
    return Path(shutil.make_archive(str(out_dir / f"{NAME}-{version}"), "zip", out_dir, NAME))


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=ROOT, check=True).stdout.strip()


def publish(version: str, archive: Path, notes: str) -> str:
    tag, head = f"v{version}", git("rev-parse", "HEAD")
    if git("status", "--porcelain"):
        sys.exit("error: uncommitted changes: commit, push and rebuild first")
    git("fetch", "--quiet", "origin")
    if not git("branch", "-r", "--contains", head):
        sys.exit("error: HEAD is not on GitHub yet: push it first")
    token = os.environ.get("GH_PUBLISH_TOKEN", "").strip()
    if not token:
        sys.exit("error: set GH_PUBLISH_TOKEN to a token with write access to the repo")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    if requests.get(f"{API}/repos/{REPO}/releases/tags/{tag}", headers=headers, timeout=30).status_code == 200:
        sys.exit(f"error: {REPO} already has a release {tag}")
    made = requests.post(f"{API}/repos/{REPO}/releases", headers=headers, timeout=30, json={
        "tag_name": tag, "target_commitish": head, "name": f"Version {version}", "body": notes, "draft": True})
    if made.status_code != 201:
        sys.exit(f"error: creating the release failed: {made.status_code} {made.text[:300]}")
    release = made.json()
    try:
        with open(archive, "rb") as body:
            up = requests.post(f"{UPLOADS}/repos/{REPO}/releases/{release['id']}/assets", params={"name": archive.name},
                               data=body, timeout=600, headers={**headers, "Content-Type": "application/zip"})
        if up.status_code != 201 or int(up.json().get("size") or 0) != archive.stat().st_size:
            raise RuntimeError(f"uploading {archive.name} failed: {up.status_code} {up.text[:300]}")
        done = requests.patch(release["url"], headers=headers, timeout=30, json={"draft": False, "make_latest": "true"})
        if done.status_code != 200:
            raise RuntimeError(f"publishing failed: {done.status_code} {done.text[:300]}")
    except Exception as exc:
        state = requests.get(release["url"], headers=headers, timeout=30)
        if state.status_code == 200 and state.json().get("draft"):
            requests.delete(release["url"], headers=headers, timeout=30)  # only ever delete a draft
        sys.exit(f"error: {exc}")
    return done.json()["html_url"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("version")
    parser.add_argument("--notes", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-tokens", action="store_true", help="ship this PC's keys in tokens.json")
    args = parser.parse_args()
    version = args.version.lstrip("vV")
    out = Path(tempfile.mkdtemp(prefix="bh7-release-"))
    archive = package(version, out, args.include_tokens)
    keys = "tokens.json inside" if args.include_tokens else "no tokens inside"
    print(f"packaged {archive} ({archive.stat().st_size / 1e6:.1f} MB, {keys})")
    if not args.dry_run:
        print(f"published {publish(version, archive, args.notes)}")


if __name__ == "__main__":
    main()
