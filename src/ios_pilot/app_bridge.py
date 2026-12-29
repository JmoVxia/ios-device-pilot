"""Universal #if DEBUG In-App Route & State Bridge client (Tier 4).

Connects over USB/Wi-Fi port forwarding to any app embedding `sdk/IOSPilotDebugBridge.swift`
(default device port 9200) for <10ms deep-route jumps, state resets, and live JSON inspection —
bypassing 5-10 layers of UI navigation for 20x-100x faster test setup.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import http.client
import json
from pathlib import Path
import socket
import time
from typing import Any
import zlib


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class DebugBridgeClient:
    """Persistent USB/Network forwarded HTTP client for an app's #if DEBUG bridge."""

    def __init__(self, udid: str, *, device_port: int = 9200, connection_type: str = "USB"):
        self.udid = udid
        self.device_port = int(device_port)
        self.connection_type = connection_type
        self.local_port: int | None = None
        self._fwd: Any = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    async def ensure_forwarded(self) -> int:
        async with self._lock:
            if self.local_port is not None and self._task is not None and not self._task.done():
                return self.local_port
            await self._close_unlocked()
            from pymobiledevice3.tcp_forwarder import UsbmuxTcpForwarder

            local_port = _free_local_port()
            ready = asyncio.Event()
            fwd = UsbmuxTcpForwarder(
                self.udid,
                self.device_port,
                local_port,
                ready,
                usbmux_connection_type=self.connection_type,
            )
            task = asyncio.create_task(fwd.start("127.0.0.1"))
            waiter = asyncio.create_task(ready.wait())
            try:
                await asyncio.wait((task, waiter), timeout=4.0, return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    task.result()
                if not ready.is_set():
                    raise RuntimeError(f"Debug bridge forward {self.device_port}->{local_port} failed to start")
            except BaseException:
                with contextlib.suppress(Exception):
                    fwd.stop()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            finally:
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiter

            self._fwd = fwd
            self._task = task
            self.local_port = local_port
            return local_port

    async def call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        port = await self.ensure_forwarded()

        def _http() -> dict[str, Any]:
            t0 = time.monotonic()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            try:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
                headers = {"Content-Type": "application/json", "Connection": "close"}
                conn.request(method, path, body, headers)
                resp = conn.getresponse()
                raw = resp.read()
                if not 200 <= resp.status < 300:
                    raise RuntimeError(f"Debug bridge {method} {path} HTTP {resp.status}: {raw[:240]!r}")
                parsed = json.loads(raw) if raw else {}
                if isinstance(parsed, dict):
                    parsed.setdefault("_bridge_ms", round((time.monotonic() - t0) * 1000.0, 2))
                    return parsed
                return {"value": parsed, "_bridge_ms": round((time.monotonic() - t0) * 1000.0, 2)}
            finally:
                conn.close()

        return await asyncio.to_thread(_http)

    async def pull_file_smart(self, remote_rel_path: str, local_dst: Path, *, timeout: float = 15.0) -> dict[str, Any]:
        """Pull a sandbox file via /__qa/pull-file with automatic raw-zlib lossless decompression."""
        resp = await self.call("POST", "/__qa/pull-file", {"path": remote_rel_path}, timeout=timeout)
        wire = base64.b64decode(resp["data_b64"])
        codec = resp.get("codec", "raw")
        raw = zlib.decompress(wire, -zlib.MAX_WBITS) if codec == "zlib" else wire
        if len(raw) != int(resp.get("raw_bytes", len(raw))):
            raise IOError("Decompressed size mismatch from debug bridge")
        local_dst.parent.mkdir(parents=True, exist_ok=True)
        local_dst.write_bytes(raw)
        return {
            "destination": str(local_dst),
            "codec": codec,
            "raw_bytes": len(raw),
            "wire_bytes": len(wire),
            "ratio": round(len(wire) / max(1, len(raw)), 3),
            "_bridge_ms": resp.get("_bridge_ms"),
        }

    async def _close_unlocked(self) -> None:
        if self._fwd is not None:
            with contextlib.suppress(Exception):
                self._fwd.stop()
            self._fwd = None
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self.local_port = None

    async def close(self) -> None:
        async with self._lock:
            await self._close_unlocked()
