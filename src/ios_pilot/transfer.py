"""Universal real-device data transfer, app lifecycle, and syslog utilities.

Zero project-specific assumptions. Works across any iOS app via usbmux/AFC/DVT.
"""
from __future__ import annotations

import asyncio
from datetime import timezone
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import subprocess
import tempfile
import time
from typing import Any


def normalize_sandbox_path(rel_path: str) -> str:
    p = PurePosixPath(rel_path.lstrip("/"))
    if not p.parts or ".." in p.parts:
        raise ValueError(f"Sandbox path must be a safe relative path, got: {rel_path!r}")
    return "/" + str(p)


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
    # Sort so USB entries always precede Network (Wi-Fi) entries for the same device.
    out.sort(key=lambda item: (0 if item["connection_type"] == "USB" else 1, item["udid"]))
    return out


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


async def pull_sandbox_path(house: Any, remote_src: str, local_dst: Path, *, overwrite: bool = False) -> dict[str, Any]:
    """Atomically pull a file or directory from an app sandbox, verifying byte lengths."""
    if local_dst.exists() and not overwrite:
        raise FileExistsError(f"Destination already exists: {local_dst}")
    local_dst.parent.mkdir(parents=True, exist_ok=True)
    file_count = 0
    total_bytes = 0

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
                file_count += 1
                total_bytes += size
            else:
                raise ValueError(f"Refusing special file or symlink: {remote}")

        staged = Path(stage) / "payload"
        await _fetch(remote_src, staged)
        if local_dst.exists():
            if local_dst.is_dir():
                import shutil
                shutil.rmtree(local_dst)
            else:
                local_dst.unlink()
        staged.rename(local_dst)

    return {"destination": str(local_dst), "files": file_count, "bytes": total_bytes}


async def push_sandbox_path(house: Any, local_src: Path, remote_dst: str) -> dict[str, Any]:
    if not local_src.exists():
        raise FileNotFoundError(local_src)
    if local_src.is_file():
        parent = str(PurePosixPath(remote_dst).parent)
        if parent and parent != "/":
            await house.makedirs(parent)
        await house.push(str(local_src), remote_dst)
        size = (await house.stat(remote_dst))["st_size"]
        if size != local_src.stat().st_size:
            raise IOError(f"Pushed size mismatch for {remote_dst}")
        return {"remote": remote_dst, "files": 1, "bytes": size}

    file_count = 0
    total_bytes = 0
    await house.makedirs(remote_dst)
    for root, _dirs, files in os.walk(local_src):
        rel_root = Path(root).relative_to(local_src)
        target_dir = remote_dst if str(rel_root) == "." else remote_dst.rstrip("/") + "/" + rel_root.as_posix()
        await house.makedirs(target_dir)
        for fname in files:
            src_f = Path(root) / fname
            dst_f = target_dir.rstrip("/") + "/" + fname
            await house.push(str(src_f), dst_f)
            sz = (await house.stat(dst_f))["st_size"]
            if sz != src_f.stat().st_size:
                raise IOError(f"Pushed size mismatch for {dst_f}")
            file_count += 1
            total_bytes += sz
    return {"remote": remote_dst, "files": file_count, "bytes": total_bytes}


async def perform_transfer(udid: str, tunnel_mgr: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Execute universal data transfer, app install/list, process control, or syslog sampling."""
    from pymobiledevice3.exceptions import AfcFileNotFoundError
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.house_arrest import HouseArrestService
    from pymobiledevice3.services.installation_proxy import InstallationProxyService
    from pymobiledevice3.services.os_trace import OsTraceService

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
        rx = re.compile(pattern) if pattern else None
        captured: list[str] = []
        deadline = time.monotonic() + min(max(seconds, 0.2), 60.0)
        async with await create_using_usbmux(serial=udid, autopair=False, connection_type=conn_type) as conn:
            async with OsTraceService(conn) as stream:
                async for entry in stream.syslog():
                    if time.monotonic() >= deadline or len(captured) >= max_lines:
                        break
                    proc_name = os.path.basename(entry.filename)
                    if process_filter and proc_name != process_filter:
                        continue
                    line = f"{entry.timestamp} [{proc_name}] {entry.message}"
                    if rx and not rx.search(line):
                        continue
                    captured.append(line)
        return {"lines": captured, "count": len(captured), "connection_type": conn_type}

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
                return {"processes": procs}
            async with ProcessControl(dvt) as pc:
                if action == "launch":
                    bundle = params["bundle_id"]
                    pid = await pc.launch(bundle, kill_existing=bool(params.get("terminate_existing", False)))
                    return {"bundle_id": bundle, "pid": pid}
                if action == "kill":
                    pid = params.get("pid")
                    if not pid and params.get("bundle_id"):
                        pid = await pc.process_identifier_for_bundle_identifier(params["bundle_id"])
                    if not pid or int(pid) <= 0:
                        return {"killed": False, "reason": "process not running"}
                    await pc.kill(int(pid))
                    return {"killed": True, "pid": int(pid)}

    async with await create_using_usbmux(serial=udid, autopair=False, connection_type=conn_type) as conn:
        if action == "install":
            app_path = Path(params["path"]).expanduser().resolve()
            if not app_path.exists():
                raise FileNotFoundError(app_path)
            if app_path.is_dir() and (app_path / "Info.plist").is_file():
                with (app_path / "Info.plist").open("rb") as fh:
                    bundle = plistlib.load(fh)["CFBundleIdentifier"]
                subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app_path)], check=True)
            else:
                bundle = params.get("bundle_id")
            async with InstallationProxyService(conn) as proxy:
                await proxy.install_from_local(app_path, developer=True)
                if bundle:
                    installed = await proxy.get_apps(bundle_identifiers=[bundle])
                    if bundle not in installed:
                        raise RuntimeError(f"App {bundle} not found after install")
            return {"installed": bundle or str(app_path)}

        if action == "apps":
            async with InstallationProxyService(conn) as proxy:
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
                ]
            }

        bundle_id = params.get("bundle_id")
        if not bundle_id:
            raise ValueError(f"Sandbox action '{action}' requires bundle_id")

        async with await HouseArrestService.create(conn, bundle_id) as house:
            if action == "list":
                root = normalize_sandbox_path(params.get("remote", "."))
                search = params.get("search") or ""
                try:
                    names = await house.listdir(root)
                except AfcFileNotFoundError:
                    names = []
                rows = []
                for name in names:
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
                return {"bundle_id": bundle_id, "remote": root, "files": rows}

            if action == "pull":
                src = normalize_sandbox_path(params["remote"])
                dst = Path(params["local"]).expanduser().resolve()
                return await pull_sandbox_path(house, src, dst, overwrite=bool(params.get("overwrite", False)))

            if action == "push":
                src = Path(params["local"]).expanduser().resolve()
                dst = normalize_sandbox_path(params["remote"])
                return await push_sandbox_path(house, src, dst)

            if action == "remove":
                target = normalize_sandbox_path(params["remote"])
                try:
                    await house.rm(target)
                    return {"removed": target}
                except AfcFileNotFoundError:
                    return {"removed": target, "already_absent": True}

    raise ValueError(f"Unsupported transfer action: {action}")
