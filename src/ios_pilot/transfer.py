"""Universal high-speed real-device data transfer, sandbox pooling, delta sync & syslog.

Zero project-specific assumptions. Performance optimizations (100% lossless):
1. Per-device Lockdown + HouseArrest connection pool (eliminates 150-400ms TLS/service handshake per op).
2. SHA-256 + remote (size, mtime) verified incremental delta sync (0-byte skip for unchanged files).
3. Automatic high-frequency sensor/motion noise filtering for syslog sampling.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

from ios_pilot.config import atomic_write_json, cache_subdir, load_config, validate_udid

NOISY_SYSLOG_TOKENS: tuple[str, ...] = (
    "[CLGyro]",
    "[CLSensorFusionService]",
    "[Accelerometer]",
    "CMDeviceMotion:",
    "Motion event usagePage:",
)


def normalize_sandbox_path(rel_path: str) -> str:
    p = PurePosixPath(rel_path.lstrip("/"))
    if not p.parts or ".." in p.parts:
        raise ValueError(f"Sandbox path must be a safe relative path, got: {rel_path!r}")
    return "/" + str(p)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class SyncIndex:
    """Lossless byte-verified sync ledger keyed by (udid, bundle_id, remote_path)."""

    def __init__(self, udid: str, bundle_id: str):
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{udid}_{bundle_id}")
        self.path = cache_subdir("sync") / f"{safe}.json"
        self.entries: dict[str, dict[str, Any]] = {}
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.entries = loaded
            except (OSError, ValueError):
                self.entries = {}
        self._dirty = False

    def get(self, remote_path: str) -> dict[str, Any] | None:
        return self.entries.get(remote_path)

    def record(self, remote_path: str, *, sha256: str, size: int, remote_mtime: float) -> None:
        self.entries[remote_path] = {
            "sha256": sha256,
            "size": int(size),
            "remote_mtime": round(float(remote_mtime), 3),
        }
        self._dirty = True

    def remove(self, remote_path: str) -> None:
        if remote_path in self.entries:
            del self.entries[remote_path]
            self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        if len(self.entries) > 2000:
            keys = list(self.entries.keys())[-2000:]
            self.entries = {k: self.entries[k] for k in keys}
        atomic_write_json(self.path, self.entries, indent=None)
        self._dirty = False


def _stat_mtime_sec(info: dict[str, Any]) -> float:
    mt = info.get("st_mtime")
    if hasattr(mt, "timestamp"):
        return float(mt.timestamp())
    return float(mt or 0.0)


class SandboxPool:
    """Reusable Lockdown + per-bundle HouseArrest connection pool with idle eviction."""

    def __init__(self, udid: str, *, idle_ttl_sec: float = 60.0):
        self.udid = udid
        self.idle_ttl_sec = idle_ttl_sec
        self._lock = asyncio.Lock()
        self._conn: Any = None
        self._conn_type: str | None = None
        self._houses: dict[str, Any] = {}
        self._last_used: float = 0.0
        self.reuses = 0
        self.opens = 0

    async def _ensure_lockdown(self, conn_type: str) -> Any:
        from pymobiledevice3.lockdown import create_using_usbmux

        if self._conn is not None and self._conn_type == conn_type:
            return self._conn
        await self.close_unlocked()
        self._conn = await create_using_usbmux(serial=self.udid, autopair=False, connection_type=conn_type)
        self._conn_type = conn_type
        self.opens += 1
        return self._conn

    async def acquire_house(self, bundle_id: str, conn_type: str) -> tuple[Any, bool]:
        from pymobiledevice3.services.house_arrest import HouseArrestService

        await self._ensure_lockdown(conn_type)
        self._last_used = time.monotonic()
        existing = self._houses.get(bundle_id)
        if existing is not None:
            self.reuses += 1
            return existing, True
        house = await HouseArrestService.create(self._conn, bundle_id)
        self._houses[bundle_id] = house
        self.opens += 1
        return house, False

    async def drop_house(self, bundle_id: str) -> None:
        house = self._houses.pop(bundle_id, None)
        if house is not None:
            with contextlib.suppress(Exception):
                await house.close()

    @contextlib.asynccontextmanager
    async def house_session(self, bundle_id: str, conn_type: str):
        async with self._lock:
            house, reused = await self.acquire_house(bundle_id, conn_type)
            try:
                yield house, reused
                self._last_used = time.monotonic()
            except Exception:
                # Drop potentially stale handle on transport error so next call reconnects cleanly.
                await self.drop_house(bundle_id)
                raise

    @contextlib.asynccontextmanager
    async def lockdown_session(self, conn_type: str):
        async with self._lock:
            conn = await self._ensure_lockdown(conn_type)
            try:
                yield conn
                self._last_used = time.monotonic()
            except Exception:
                await self.close_unlocked()
                raise

    async def evict_if_idle(self) -> bool:
        if self._conn is None and not self._houses:
            return False
        if self._last_used > 0 and (time.monotonic() - self._last_used) >= self.idle_ttl_sec:
            if self._lock.locked():
                return False
            async with self._lock:
                await self.close_unlocked()
                return True
        return False

    async def close_unlocked(self) -> None:
        for house in list(self._houses.values()):
            with contextlib.suppress(Exception):
                await house.close()
        self._houses.clear()
        if self._conn is not None:
            with contextlib.suppress(Exception):
                await self._conn.close()
            self._conn = None
            self._conn_type = None

    async def close(self) -> None:
        async with self._lock:
            await self.close_unlocked()


async def list_usb_devices() -> list[dict[str, Any]]:
    """List all usbmux-visible physical iOS devices (USB first, then Wi-Fi Network)."""
    from pymobiledevice3 import usbmux

    devices = await usbmux.list_devices()
    out = []
    for d in devices:
        out.append(
            {
                "udid": d.serial,
                "connection_type": d.connection_type,
                "device_id": getattr(d, "devid", getattr(d, "device_id", None)),
            }
        )
    out.sort(key=lambda item: (0 if item["connection_type"] == "USB" else 1, item["udid"]))
    return out


def unique_udids(devices: list[dict[str, Any]]) -> list[str]:
    """Deduplicate device entries by UDID while preserving USB-first order."""
    seen: list[str] = []
    for d in devices:
        u = d.get("udid")
        if u and u not in seen:
            seen.append(u)
    return seen


def resolve_default_udid(explicit_udid: str | None = None, *, devices: list[dict[str, Any]] | None = None) -> str:
    """Resolve target UDID consistently across CLI, MCP, and fleet runners."""
    candidate = explicit_udid or load_config().get("default_udid")
    if candidate:
        return validate_udid(candidate)
    udids = unique_udids(devices if devices is not None else asyncio.run(list_usb_devices()))
    if len(udids) == 1:
        return validate_udid(udids[0])
    raise ValueError(
        f"Multiple or zero iOS devices found ({len(udids)}). Pass --udid/'udid' explicitly or run `ios-pilot init`."
    )


async def resolve_connection_type(udid: str, preference: str = "auto") -> str:
    """Resolve effective transport for a UDID: USB preferred in 'auto', fallback to 'Network' (Wi-Fi)."""
    pref = (preference or "auto").strip().lower()
    if pref == "usb":
        return "USB"
    if pref in ("wifi", "network"):
        return "Network"
    if pref != "auto":
        raise ValueError(f"Invalid connection preference '{preference}'; expected auto|usb|wifi")

    devices = await list_usb_devices()
    types = [d["connection_type"] for d in devices if d["udid"] == udid]
    if "USB" in types:
        return "USB"
    if "Network" in types:
        return "Network"
    return "USB"


async def discover_wda_runners(udid: str, connection_pref: str = "auto") -> list[str]:
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.installation_proxy import InstallationProxyService

    conn_type = await resolve_connection_type(udid, connection_pref)
    async with await create_using_usbmux(serial=udid, autopair=False, connection_type=conn_type) as conn:
        async with InstallationProxyService(conn) as proxy:
            apps = await proxy.get_apps(application_type="User")
    runners = []
    for bundle_id, info in apps.items():
        exe = str(info.get("CFBundleExecutable", ""))
        if "WebDriverAgent" in exe or "WebDriverAgent" in bundle_id:
            runners.append(bundle_id)
    return sorted(runners)


async def pull_sandbox_path(
    house: Any,
    remote_src: str,
    local_dst: Path,
    *,
    overwrite: bool = False,
    incremental: bool = True,
    sync_index: SyncIndex | None = None,
) -> dict[str, Any]:
    """Pull a file or directory from an app sandbox with optional lossless delta skipping."""
    file_count = 0
    skipped_count = 0
    total_bytes = 0

    root_info = await house.stat(remote_src)

    # Fast single-file lossless incremental skip when local_dst already exists & matches ledger
    if root_info["st_ifmt"] == "S_IFREG" and local_dst.is_file() and incremental and sync_index is not None:
        r_size = int(root_info["st_size"])
        r_mtime = _stat_mtime_sec(root_info)
        rec = sync_index.get(remote_src)
        if (
            rec is not None
            and rec.get("size") == r_size
            and abs(float(rec.get("remote_mtime", -1)) - r_mtime) <= 0.01
            and local_dst.stat().st_size == r_size
            and file_sha256(local_dst) == rec.get("sha256")
        ):
            return {"destination": str(local_dst), "files": 0, "skipped": 1, "bytes": 0, "delta_hit": True}

    if local_dst.exists() and not overwrite and not (incremental and root_info["st_ifmt"] == "S_IFDIR" and local_dst.is_dir()):
        raise FileExistsError(f"Destination already exists: {local_dst}")

    local_dst.parent.mkdir(parents=True, exist_ok=True)

    if root_info["st_ifmt"] == "S_IFDIR" and incremental and local_dst.is_dir():
        # In-place directory incremental sync: only pull changed/new files!
        async def _sync_dir(remote: str, local: Path) -> None:
            nonlocal file_count, skipped_count, total_bytes
            info = await house.stat(remote)
            if info["st_ifmt"] == "S_IFDIR":
                local.mkdir(parents=True, exist_ok=True)
                for name in await house.listdir(remote):
                    if name in ("", ".", "..") or "/" in name:
                        raise ValueError(f"Unsafe remote filename: {name!r}")
                    await _sync_dir(remote.rstrip("/") + "/" + name, local / name)
            elif info["st_ifmt"] == "S_IFREG":
                r_size = int(info["st_size"])
                r_mtime = _stat_mtime_sec(info)
                rec = sync_index.get(remote) if sync_index is not None else None
                if (
                    rec is not None
                    and local.is_file()
                    and rec.get("size") == r_size
                    and abs(float(rec.get("remote_mtime", -1)) - r_mtime) <= 0.01
                    and local.stat().st_size == r_size
                    and file_sha256(local) == rec.get("sha256")
                ):
                    skipped_count += 1
                    return
                tmp_file = local.with_name(f".{local.name}.tmp")
                try:
                    await house.pull(remote, str(tmp_file), progress_bar=False)
                    size = tmp_file.stat().st_size
                    if size != r_size:
                        raise IOError(f"Pulled size mismatch for {remote}: {size} != {r_size}")
                    tmp_file.replace(local)
                except BaseException:
                    tmp_file.unlink(missing_ok=True)
                    raise
                if sync_index is not None:
                    sync_index.record(remote, sha256=file_sha256(local), size=size, remote_mtime=r_mtime)
                file_count += 1
                total_bytes += size
            else:
                raise ValueError(f"Refusing special file or symlink: {remote}")

        await _sync_dir(remote_src, local_dst)
        return {
            "destination": str(local_dst),
            "files": file_count,
            "skipped": skipped_count,
            "bytes": total_bytes,
            "delta_hit": skipped_count > 0 and file_count == 0,
        }

    # Atomic staged pull for brand-new target or full overwrite
    with tempfile.TemporaryDirectory(dir=local_dst.parent) as stage:
        async def _fetch(remote: str, local: Path) -> None:
            nonlocal file_count, total_bytes
            info = await house.stat(remote)
            if info["st_ifmt"] == "S_IFDIR":
                local.mkdir()
                for name in await house.listdir(remote):
                    if name in ("", ".", "..") or "/" in name:
                        raise ValueError(f"Unsafe remote filename: {name!r}")
                    await _fetch(remote.rstrip("/") + "/" + name, local / name)
            elif info["st_ifmt"] == "S_IFREG":
                await house.pull(remote, str(local), progress_bar=False)
                size = local.stat().st_size
                if size != info["st_size"]:
                    raise IOError(f"Pulled size mismatch for {remote}: {size} != {info['st_size']}")
                if sync_index is not None:
                    sync_index.record(remote, sha256=file_sha256(local), size=size, remote_mtime=_stat_mtime_sec(info))
                file_count += 1
                total_bytes += size
            else:
                raise ValueError(f"Refusing special file or symlink: {remote}")

        staged = Path(stage) / "payload"
        await _fetch(remote_src, staged)
        if local_dst.exists():
            if local_dst.is_dir():
                shutil.rmtree(local_dst)
            else:
                local_dst.unlink()
        staged.rename(local_dst)

    return {"destination": str(local_dst), "files": file_count, "skipped": skipped_count, "bytes": total_bytes, "delta_hit": False}


async def push_sandbox_path(
    house: Any,
    local_src: Path,
    remote_dst: str,
    *,
    incremental: bool = True,
    sync_index: SyncIndex | None = None,
) -> dict[str, Any]:
    """Push a file or directory to an app sandbox, skipping byte-identical files when incremental=True."""
    from pymobiledevice3.exceptions import AfcFileNotFoundError

    if not local_src.exists():
        raise FileNotFoundError(local_src)

    async def _push_one(src_f: Path, dst_f: str) -> tuple[bool, int]:
        local_size = src_f.stat().st_size
        local_hash = file_sha256(src_f) if (incremental and sync_index is not None) else ""
        if incremental and sync_index is not None:
            rec = sync_index.get(dst_f)
            if rec is not None and rec.get("sha256") == local_hash and rec.get("size") == local_size:
                try:
                    info = await house.stat(dst_f)
                    if (
                        int(info["st_size"]) == local_size
                        and abs(_stat_mtime_sec(info) - float(rec.get("remote_mtime", -1))) <= 0.01
                    ):
                        return False, 0  # Lossless byte-verified skip!
                except AfcFileNotFoundError:
                    pass

        parent = str(PurePosixPath(dst_f).parent)
        if parent and parent != "/":
            await house.makedirs(parent)
        await house.push(str(src_f), dst_f)
        info = await house.stat(dst_f)
        if int(info["st_size"]) != local_size:
            raise IOError(f"Pushed size mismatch for {dst_f}")
        if sync_index is not None:
            sync_index.record(
                dst_f,
                sha256=local_hash or file_sha256(src_f),
                size=local_size,
                remote_mtime=_stat_mtime_sec(info),
            )
        return True, local_size

    if local_src.is_file():
        sent, nbytes = await _push_one(local_src, remote_dst)
        return {
            "remote": remote_dst,
            "files": 1 if sent else 0,
            "skipped": 0 if sent else 1,
            "bytes": nbytes,
            "delta_hit": not sent,
        }

    file_count = 0
    skipped_count = 0
    total_bytes = 0
    await house.makedirs(remote_dst)
    for root, _dirs, files in os.walk(local_src):
        rel_root = Path(root).relative_to(local_src)
        target_dir = remote_dst if str(rel_root) == "." else remote_dst.rstrip("/") + "/" + rel_root.as_posix()
        await house.makedirs(target_dir)
        for fname in files:
            src_f = Path(root) / fname
            dst_f = target_dir.rstrip("/") + "/" + fname
            sent, nbytes = await _push_one(src_f, dst_f)
            if sent:
                file_count += 1
                total_bytes += nbytes
            else:
                skipped_count += 1
    return {
        "remote": remote_dst,
        "files": file_count,
        "skipped": skipped_count,
        "bytes": total_bytes,
        "delta_hit": skipped_count > 0 and file_count == 0,
    }


async def perform_transfer(
    udid: str,
    tunnel_mgr: Any,
    params: dict[str, Any],
    *,
    sandbox_pool: SandboxPool | None = None,
) -> dict[str, Any]:
    """Execute universal data transfer, app install/list, process control, or filtered syslog sampling."""
    from pymobiledevice3.exceptions import AfcFileNotFoundError
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.house_arrest import HouseArrestService
    from pymobiledevice3.services.installation_proxy import InstallationProxyService
    from pymobiledevice3.services.os_trace import OsTraceService

    t0 = time.monotonic()
    action = params.get("action")
    if not action:
        raise ValueError("transfer requires 'action'")

    conn_pref = params.get("connection") or getattr(tunnel_mgr, "connection_pref", "auto")
    conn_type = await resolve_connection_type(udid, conn_pref)

    if action == "syslog":
        seconds = float(params.get("seconds", 3.0))
        pattern = params.get("regex")
        process_filter = params.get("process")
        max_lines = int(params.get("max_lines", 200))
        include_noise = bool(params.get("include_noise", False))
        rx = re.compile(pattern) if pattern else None
        captured: list[str] = []
        filtered_noise = 0
        deadline = time.monotonic() + min(max(seconds, 0.2), 60.0)
        async def _collect_syslog(conn: Any) -> dict[str, Any]:
            nonlocal filtered_noise
            async with OsTraceService(conn) as stream:
                async for entry in stream.syslog():
                    if time.monotonic() >= deadline or len(captured) >= max_lines:
                        break
                    proc_name = os.path.basename(entry.filename)
                    if process_filter and proc_name != process_filter:
                        continue
                    msg = entry.message
                    if not include_noise and any(tok in msg for tok in NOISY_SYSLOG_TOKENS):
                        filtered_noise += 1
                        continue
                    line = f"{entry.timestamp} [{proc_name}] {msg}"
                    if rx and not rx.search(line):
                        continue
                    captured.append(line)
            return {
                "lines": captured,
                "count": len(captured),
                "filtered_noise": filtered_noise,
                "connection_type": conn_type,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }

        if sandbox_pool is not None:
            async with sandbox_pool.lockdown_session(conn_type) as conn:
                return await _collect_syslog(conn)
        async with await create_using_usbmux(serial=udid, autopair=False, connection_type=conn_type) as conn:
            return await _collect_syslog(conn)

    if action in ("processes", "launch", "kill"):
        from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
        from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl

        rsd = await tunnel_mgr.provider()
        async with DvtProvider(rsd) as dvt:
            if action == "processes":
                async with DeviceInfo(dvt) as info:
                    procs = [
                        {"pid": x["pid"], "name": x.get("realAppName") or x.get("name")}
                        for x in await info.proclist()
                    ]
                return {"processes": procs, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2)}
            async with ProcessControl(dvt) as pc:
                if action == "launch":
                    bundle = params["bundle_id"]
                    pid = await pc.launch(bundle, kill_existing=bool(params.get("terminate_existing", False)))
                    return {"bundle_id": bundle, "pid": pid, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2)}
                if action == "kill":
                    pid = params.get("pid")
                    if not pid and params.get("bundle_id"):
                        pid = await pc.process_identifier_for_bundle_identifier(params["bundle_id"])
                    if not pid or int(pid) <= 0:
                        return {"killed": False, "reason": "process not running"}
                    await pc.kill(int(pid))
                    return {"killed": True, "pid": int(pid), "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2)}

    if action in ("install", "apps"):
        async def _run_install_proxy(conn: Any) -> dict[str, Any]:
            async with InstallationProxyService(conn) as proxy:
                if action == "install":
                    app_path = Path(params["path"]).expanduser().resolve()
                    if not app_path.exists():
                        raise FileNotFoundError(app_path)
                    if app_path.is_dir() and (app_path / "Info.plist").is_file():
                        with (app_path / "Info.plist").open("rb") as fh:
                            bundle = plistlib.load(fh)["CFBundleIdentifier"]
                        await asyncio.to_thread(
                            subprocess.run,
                            ["codesign", "--verify", "--deep", "--strict", str(app_path)],
                            check=True,
                        )
                    else:
                        bundle = params.get("bundle_id")
                    await proxy.install_from_local(app_path, developer=True)
                    if bundle:
                        installed = await proxy.get_apps(bundle_identifiers=[bundle])
                        if bundle not in installed:
                            raise RuntimeError(f"App {bundle} not found after install")
                    return {"installed": bundle or str(app_path), "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2)}
                apps = await proxy.get_apps(application_type="User")
                return {
                    "apps": [
                        {
                            "bundle_id": k,
                            "version": v.get("CFBundleShortVersionString", ""),
                            "build": v.get("CFBundleVersion", ""),
                            "developer": bool(v.get("Entitlements", {}).get("get-task-allow")),
                        }
                        for k, v in sorted(apps.items())
                    ],
                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }

        if sandbox_pool is not None:
            async with sandbox_pool.lockdown_session(conn_type) as conn:
                return await _run_install_proxy(conn)
        async with await create_using_usbmux(serial=udid, autopair=False, connection_type=conn_type) as conn:
            return await _run_install_proxy(conn)

    bundle_id = params.get("bundle_id")
    if not bundle_id:
        raise ValueError(f"Sandbox action '{action}' requires bundle_id")

    incremental = bool(params.get("incremental", True))
    sync_index = SyncIndex(udid, bundle_id) if incremental else None

    async def _run_house_op(house: Any, pool_reused: bool) -> dict[str, Any]:
        if action == "list":
            root = normalize_sandbox_path(params.get("remote", "."))
            search = params.get("search") or ""
            try:
                names = await house.listdir(root)
            except AfcFileNotFoundError:
                names = []
            rows = []
            for name in names:
                if name in ("", ".", ".."):
                    continue
                if search and search not in name:
                    continue
                info = await house.stat(root.rstrip("/") + "/" + name)
                mtime = info["st_mtime"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                rows.append(
                    {
                        "name": name,
                        "is_dir": info["st_ifmt"] == "S_IFDIR",
                        "size": info["st_size"],
                        "mtime": mtime,
                    }
                )
            return {
                "bundle_id": bundle_id,
                "remote": root,
                "files": rows,
                "pool_reused": pool_reused,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }

        if action == "pull":
            src = normalize_sandbox_path(params["remote"])
            dst = Path(params["local"]).expanduser().resolve()
            res = await pull_sandbox_path(
                house,
                src,
                dst,
                overwrite=bool(params.get("overwrite", False)),
                incremental=incremental,
                sync_index=sync_index,
            )
            if sync_index is not None:
                sync_index.save()
            res["pool_reused"] = pool_reused
            res["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            return res

        if action == "push":
            src = Path(params["local"]).expanduser().resolve()
            dst = normalize_sandbox_path(params["remote"])
            res = await push_sandbox_path(
                house,
                src,
                dst,
                incremental=incremental,
                sync_index=sync_index,
            )
            if sync_index is not None:
                sync_index.save()
            res["pool_reused"] = pool_reused
            res["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            return res

        if action == "remove":
            target = normalize_sandbox_path(params["remote"])
            try:
                await house.rm(target)
                removed = {"removed": target}
            except AfcFileNotFoundError:
                removed = {"removed": target, "already_absent": True}
            if sync_index is not None:
                sync_index.remove(target)
                sync_index.save()
            removed["pool_reused"] = pool_reused
            removed["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            return removed

        raise ValueError(f"Unsupported transfer action: {action}")

    if sandbox_pool is not None:
        # Retry once transparently if a pooled HouseArrest handle went stale on the device side.
        for attempt in range(2):
            try:
                async with sandbox_pool.house_session(bundle_id, conn_type) as (house, reused):
                    return await _run_house_op(house, reused)
            except (OSError, ConnectionError, EOFError):
                if attempt == 0:
                    continue
                raise

    async with await create_using_usbmux(serial=udid, autopair=False, connection_type=conn_type) as conn:
        async with await HouseArrestService.create(conn, bundle_id) as house:
            return await _run_house_op(house, False)
