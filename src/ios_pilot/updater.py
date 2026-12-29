"""Non-blocking GitHub update checker (24h TTL cache) & one-command `ios-pilot upgrade`."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from ios_pilot import __version__
from ios_pilot.config import CACHE_DIR

REPO_SLUG = "JmoVxia/ios-device-pilot"
REPO_GIT_URL = f"https://github.com/{REPO_SLUG}.git"
RELEASES_API = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
TAGS_API = f"https://api.github.com/repos/{REPO_SLUG}/tags?per_page=5"
CHECK_TTL_SEC = 24 * 3600.0

_bg_lock = threading.Lock()
_bg_running = False


def parse_semver(ver: str) -> tuple[int, int, int]:
    cleaned = (ver or "").strip().lstrip("vV")
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", cleaned)
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def is_newer(latest: str, current: str = __version__) -> bool:
    return parse_semver(latest) > parse_semver(current)


def _cache_file() -> Path:
    CACHE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    return CACHE_DIR / "update_check.json"


def _fetch_latest_from_github(timeout: float = 2.5) -> dict[str, Any] | None:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"ios-device-pilot/{__version__}",
    }
    for url, kind in ((RELEASES_API, "release"), (TAGS_API, "tags")):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            continue

        if kind == "release" and isinstance(data, dict) and data.get("tag_name"):
            tag = str(data["tag_name"])
            return {
                "latest": tag.lstrip("vV"),
                "tag": tag,
                "release_url": str(data.get("html_url") or f"https://github.com/{REPO_SLUG}/releases/tag/{tag}"),
                "checked_at": time.time(),
            }
        if kind == "tags" and isinstance(data, list) and data:
            best_tag = max((str(item.get("name", "")) for item in data if item.get("name")), key=parse_semver, default="")
            if best_tag:
                return {
                    "latest": best_tag.lstrip("vV"),
                    "tag": best_tag,
                    "release_url": f"https://github.com/{REPO_SLUG}/releases/tag/{best_tag}",
                    "checked_at": time.time(),
                }
    return None


def _read_cached_check() -> dict[str, Any] | None:
    path = _cache_file()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_cached_check(payload: dict[str, Any]) -> None:
    path = _cache_file()
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        tmp = Path(fh.name)
    tmp.replace(path)


def _refresh_in_background() -> None:
    global _bg_running
    with _bg_lock:
        if _bg_running:
            return
        _bg_running = True

    def _worker() -> None:
        global _bg_running
        try:
            info = _fetch_latest_from_github(timeout=2.5)
            if info is not None:
                _write_cached_check(info)
        finally:
            with _bg_lock:
                _bg_running = False

    threading.Thread(target=_worker, name="ios-pilot-update-check", daemon=True).start()


def get_update_notice(*, current: str = __version__, force_sync: bool = False) -> dict[str, Any] | None:
    """Return update_available dict if a newer GitHub version exists.

    When force_sync=False (default on status/device_status), NEVER blocks hot paths:
    returns cached result immediately and triggers a background refresh if older than 24h.
    """
    cached = _read_cached_check()
    stale = cached is None or (time.time() - float(cached.get("checked_at", 0.0))) >= CHECK_TTL_SEC

    if force_sync:
        fresh = _fetch_latest_from_github(timeout=4.0)
        if fresh is not None:
            _write_cached_check(fresh)
            cached = fresh
    elif stale:
        _refresh_in_background()

    if not cached or not cached.get("latest"):
        return None
    latest = str(cached["latest"])
    if not is_newer(latest, current):
        return None
    return {
        "current": current,
        "latest": latest,
        "tag": cached.get("tag", f"v{latest}"),
        "release_url": cached.get("release_url", f"https://github.com/{REPO_SLUG}/releases"),
        "upgrade_cmd": "ios-pilot upgrade",
    }


def _detect_editable_repo() -> Path | None:
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / ".git").exists() and (candidate / "pyproject.toml").is_file():
        return candidate
    return None


def perform_upgrade(*, check_only: bool = False) -> dict[str, Any]:
    notice = get_update_notice(force_sync=True)
    cached = _read_cached_check() or {}
    latest = str(cached.get("latest") or __version__)

    if check_only:
        return {
            "current": __version__,
            "latest": latest,
            "up_to_date": notice is None,
            "update_available": notice,
        }

    editable_repo = _detect_editable_repo()
    method = "uv"
    steps_run: list[str] = []

    if editable_repo is not None:
        method = "editable-git"
        status = subprocess.run(
            ["git", "-C", str(editable_repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if status:
            raise RuntimeError(
                f"Editable repository at {editable_repo} has uncommitted changes; commit or stash before upgrading."
            )
        subprocess.run(["git", "-C", str(editable_repo), "pull", "--ff-only"], check=True)
        steps_run.append("git pull --ff-only")
        if shutil.which("uv"):
            subprocess.run(["uv", "tool", "install", "--force", "--editable", str(editable_repo)], check=True)
            steps_run.append("uv tool install --force --editable")
    elif shutil.which("uv"):
        method = "uv"
        subprocess.run(["uv", "tool", "install", "--force", f"git+{REPO_GIT_URL}"], check=True)
        steps_run.append(f"uv tool install --force git+{REPO_GIT_URL}")
    elif shutil.which("pipx"):
        method = "pipx"
        subprocess.run(["pipx", "install", "--force", f"git+{REPO_GIT_URL}"], check=True)
        steps_run.append(f"pipx install --force git+{REPO_GIT_URL}")
    else:
        method = "pip"
        subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", f"git+{REPO_GIT_URL}"], check=True)
        steps_run.append("pip install --upgrade")

    # Refresh installed thin SKILL.md via the newly upgraded binary
    pilot_bin = shutil.which("ios-pilot") or str(Path.home() / ".local" / "bin" / "ios-pilot")
    if Path(pilot_bin).is_file():
        subprocess.run([pilot_bin, "skill-install"], check=False)
        steps_run.append("ios-pilot skill-install")

    return {
        "ok": True,
        "previous_version": __version__,
        "latest_remote": latest,
        "method": method,
        "steps": steps_run,
        "next_step": "If a device daemon is already running, restart it when idle (`ios-pilot stop && ios-pilot start`) to load the new runtime.",
    }
