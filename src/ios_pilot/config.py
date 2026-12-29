"""Configuration, paths, device locking, and local UNIX-socket RPC.

All machine-specific and personal identifiers live exclusively in
~/.config/ios-pilot/config.json or environment variables, never in source code.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any

CONFIG_DIR = Path.home() / ".config" / "ios-pilot"
CONFIG_FILE = CONFIG_DIR / "config.json"
CACHE_DIR = Path(os.environ.get("IOS_PILOT_CACHE_DIR", Path.home() / "Library" / "Caches" / "ios-pilot"))
LEGACY_CACHE_DIR = Path.home() / "Library" / "Caches" / "ios-qa"

# Balanced WDA settings written ONCE on session creation (zero per-action setting flips).
DEFAULT_WDA_SETTINGS: dict[str, Any] = {
    "waitForIdleTimeout": 0,
    "animationCoolOffTimeout": 0,
    "snapshotMaxDepth": 25,
    "snapshotMaxChildren": 40,
    "mjpegServerFramerate": 12,
    "mjpegServerScreenshotQuality": 50,
    "mjpegScalingFactor": 60,
}

# Lower-bandwidth settings automatically selected when running over Wi-Fi (Network).
WIFI_WDA_SETTINGS: dict[str, Any] = {
    "waitForIdleTimeout": 0,
    "animationCoolOffTimeout": 0,
    "snapshotMaxDepth": 25,
    "snapshotMaxChildren": 40,
    "mjpegServerFramerate": 7,
    "mjpegServerScreenshotQuality": 45,
    "mjpegScalingFactor": 55,
}

DEFAULT_CONFIG: dict[str, Any] = {
    "default_udid": "",
    "wda_bundle_id": "",
    "connection": "auto",  # auto (USB first, Wi-Fi fallback) | usb | wifi
    "wda_port": 8100,
    "mjpeg_port": 9100,
    "mjpeg_idle_disconnect_sec": 3.0,
    "model_idle_unload_sec": 600.0,
    "daemon_idle_exit_sec": 1800.0,  # Auto-stop WDA & exit daemon cleanly after 30 min idle (0 to disable)
    "session_refresh_actions": 200,
    "session_refresh_sec": 7200.0,
    "health_interval_idle_sec": 30.0,
    "fast_vision_model": "apple-vision",
    "strong_vision_model": "Qwen3VL-2B-Instruct-Q4_K_M",
    "vision_url": "",
    "vision_api_key_env": "",
    "allow_remote_vision": False,
    "auto_enable_local_vlm": True,
    "enable_cross_flow_cache": True,
    "languages": ["zh-Hans", "en-US"],
    "wda_settings": DEFAULT_WDA_SETTINGS,
}

_UDID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def load_config() -> dict[str, Any]:
    cfg: dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_FILE.is_file():
        try:
            user_cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                wda_override = user_cfg.pop("wda_settings", None)
                cfg.update(user_cfg)
                if isinstance(wda_override, dict):
                    cfg["wda_settings"].update(wda_override)
        except (OSError, ValueError):
            pass

    env_map = {
        "IOS_PILOT_UDID": "default_udid",
        "IOS_QA_UDID": "default_udid",
        "IOS_PILOT_WDA_BUNDLE_ID": "wda_bundle_id",
        "IOS_QA_RUNNER": "wda_bundle_id",
        "IOS_PILOT_CONNECTION": "connection",
        "FAST_VISION_MODEL": "fast_vision_model",
        "STRONG_VISION_MODEL": "strong_vision_model",
        "IOS_PILOT_VISION_URL": "vision_url",
        "IOS_QA_VISION_URL": "vision_url",
    }
    for env_key, cfg_key in env_map.items():
        val = os.getenv(env_key)
        if val:
            cfg[cfg_key] = val

    if os.getenv("IOS_PILOT_ALLOW_REMOTE_VISION") in ("1", "true", "TRUE"):
        cfg["allow_remote_vision"] = True
    if os.getenv("IOS_PILOT_WDA_PORT"):
        cfg["wda_port"] = int(os.environ["IOS_PILOT_WDA_PORT"])
    if os.getenv("IOS_PILOT_MJPEG_PORT"):
        cfg["mjpeg_port"] = int(os.environ["IOS_PILOT_MJPEG_PORT"])
    return cfg


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: int | None = 2,
    mode: int | None = None,
    trailing_newline: bool = False,
) -> Path:
    """Crash-safe, race-free atomic JSON write via same-directory NamedTemporaryFile + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=indent) + ("\n" if trailing_newline else "")
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as fh:
            fh.write(text)
            tmp = Path(fh.name)
        if mode is not None:
            os.chmod(tmp, mode)
        tmp.replace(path)
        return path
    except BaseException:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def file_lock(path: Path, *, blocking: bool = True, busy_msg: str | None = None):
    """Advisory cross-process flock guard with explicit blocking vs non-blocking semantics."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fh.fileno(), flags)
        except BlockingIOError:
            raise RuntimeError(busy_msg or f"Lock held: {path}") from None
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def save_config(updates: dict[str, Any]) -> Path:
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = {}
    if CONFIG_FILE.is_file():
        try:
            current = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            current = {}
    current.update(updates)
    return atomic_write_json(CONFIG_FILE, current, indent=2, mode=0o600, trailing_newline=True)


def validate_udid(udid: str | None) -> str:
    resolved = (udid or load_config().get("default_udid") or "").strip()
    if not resolved or not _UDID_RE.fullmatch(resolved):
        raise ValueError("Missing or invalid device UDID. Pass --udid or configure default_udid via `ios-pilot init`.")
    return resolved


def device_dir(udid: str) -> Path:
    udid = validate_udid(udid)
    folder = CACHE_DIR / "devices" / udid
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def cache_subdir(name: str) -> Path:
    folder = CACHE_DIR / name
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def asset_dir_candidates(name: str) -> list[Path]:
    """Return candidate asset directories in priority order (primary first, legacy fallback)."""
    return [CACHE_DIR / name, LEGACY_CACHE_DIR / name]


def _dir_has_real_assets(folder: Path, name: str) -> bool:
    if not folder.is_dir():
        return False
    if name == "model":
        return any(folder.glob("*.gguf"))
    for child in folder.iterdir():
        if child.name.startswith(".") or child.suffix in (".lock", ".log", ".tmp"):
            continue
        return True
    return False


def find_asset_dir(name: str) -> Path:
    """Locate cached runtime assets (e.g. 'model', 'vision'), never letting an empty dir shadow legacy assets."""
    candidates = asset_dir_candidates(name)
    for folder in candidates:
        if _dir_has_real_assets(folder, name):
            return folder
    for folder in candidates:
        if folder.is_dir():
            return folder
    primary = candidates[0]
    primary.mkdir(mode=0o700, parents=True, exist_ok=True)
    return primary


def resolve_python_executable() -> str:
    """Prefer current Python when pymobiledevice3 is importable, else fallback to uv tool env."""
    try:
        import pymobiledevice3  # noqa: F401
        return sys.executable
    except ImportError:
        pass
    candidates = [
        Path.home() / ".local" / "share" / "uv" / "tools" / "ios-device-pilot" / "bin" / "python",
        Path.home() / ".local" / "share" / "uv" / "tools" / "pymobiledevice3" / "bin" / "python",
    ]
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return sys.executable


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


_pid_alive = pid_alive


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def allocate_port_pair(
    udid: str,
    *,
    preferred_wda: int = 8100,
    preferred_mjpeg: int = 9100,
    explicit: bool = False,
) -> tuple[int, int]:
    """Cross-process lock-protected port allocator preventing multi-device port collisions."""
    udid = validate_udid(udid)
    CACHE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = CACHE_DIR / "ports.lock"
    leases_path = CACHE_DIR / "port_leases.json"

    with file_lock(lock_path, blocking=True):
        leases: dict[str, dict[str, int]] = {}
        if leases_path.is_file():
            try:
                raw = json.loads(leases_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    leases = {
                        k: v
                        for k, v in raw.items()
                        if isinstance(v, dict) and pid_alive(int(v.get("pid", 0)))
                    }
            except (OSError, ValueError):
                leases = {}

        # Reuse existing lease for this same UDID & PID if already allocated
        used_ports: set[int] = set()
        for dev, entry in leases.items():
            if dev != udid:
                used_ports.add(int(entry.get("wda", 0)))
                used_ports.add(int(entry.get("mjpeg", 0)))

        if explicit:
            wda_p, mj_p = int(preferred_wda), int(preferred_mjpeg)
            if wda_p in used_ports or mj_p in used_ports or not _port_free(wda_p) or not _port_free(mj_p):
                raise RuntimeError(
                    f"Requested ports ({wda_p}, {mj_p}) are already in use; omit --port for automatic collision-free allocation."
                )
        else:
            wda_p = mj_p = 0
            for offset in range(64):
                cand_w = int(preferred_wda) + offset
                cand_m = int(preferred_mjpeg) + offset
                if cand_w == cand_m or cand_w in used_ports or cand_m in used_ports:
                    continue
                if _port_free(cand_w) and _port_free(cand_m):
                    wda_p, mj_p = cand_w, cand_m
                    break
            if not wda_p:
                raise RuntimeError("Unable to find a free (wda, mjpeg) port pair after 64 offsets")

        leases[udid] = {"wda": wda_p, "mjpeg": mj_p, "pid": os.getpid()}
        atomic_write_json(leases_path, leases, indent=2)
        return wda_p, mj_p


def release_port_pair(udid: str, *, force: bool = False) -> None:
    lock_path = CACHE_DIR / "ports.lock"
    leases_path = CACHE_DIR / "port_leases.json"
    if not leases_path.is_file():
        return
    with file_lock(lock_path, blocking=True):
        try:
            leases = json.loads(leases_path.read_text(encoding="utf-8"))
            if isinstance(leases, dict) and udid in leases:
                entry = leases[udid]
                owner_pid = int(entry.get("pid", 0)) if isinstance(entry, dict) else 0
                if force or owner_pid == os.getpid() or not pid_alive(owner_pid):
                    del leases[udid]
                    atomic_write_json(leases_path, leases, indent=2)
        except (OSError, ValueError):
            pass


@contextlib.contextmanager
def device_lock(udid: str, name: str = "use", *, blocking: bool = False):
    path = device_dir(udid) / f"{name}.lock"
    with file_lock(
        path,
        blocking=blocking,
        busy_msg=f"Device {udid} is busy ({name} lock held); refusing concurrent access.",
    ):
        yield


def rpc(udid: str, op: str, timeout: float = 20.0, **fields: Any) -> dict[str, Any]:
    sock_path = device_dir(udid) / "daemon.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(sock_path))
        payload = json.dumps({"op": op, "udid": udid, **fields}, ensure_ascii=False) + "\n"
        sock.sendall(payload.encode("utf-8"))
        with sock.makefile("rb") as reader:
            for raw in reader:
                data = json.loads(raw)
                if "line" in data:
                    print(data["line"], flush=True)
                elif "error" in data:
                    raise RuntimeError(data["error"])
                elif "result" in data:
                    return data["result"]
    raise RuntimeError("Daemon connection terminated mid-operation. Inspect device state before retrying actions.")


def ensure_daemon(udid: str, startup_timeout: float = 20.0) -> dict[str, Any]:
    udid = validate_udid(udid)
    with device_lock(udid, "startup", blocking=True):
        try:
            return rpc(udid, "ping", timeout=2.0)
        except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
            pass

        log_path = device_dir(udid) / "daemon.log"
        py = resolve_python_executable()
        env = dict(os.environ)
        pkg_root = str(Path(__file__).resolve().parents[1])
        existing_pp = env.get("PYTHONPATH", "")
        if pkg_root not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = pkg_root + (os.pathsep + existing_pp if existing_pp else "")

        with log_path.open("ab") as log_file:
            proc = subprocess.Popen(
                [py, "-u", "-m", "ios_pilot.daemon", udid],
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                env=env,
                start_new_session=True,
            )

        deadline = time.monotonic() + startup_timeout
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                return rpc(udid, "ping", timeout=2.0)
            except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
                time.sleep(0.08)

        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        raise RuntimeError(f"Daemon failed to become ready for {udid}. Inspect {log_path}")
