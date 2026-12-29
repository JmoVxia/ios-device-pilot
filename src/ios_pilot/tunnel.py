"""Persistent iOS 17+ RSD tunnel management.

Maintains one long-lived tunnel per device UDID with automatic recovery.
"""
from __future__ import annotations

import asyncio
import contextlib
import shutil
import time
from typing import Any


class TunnelManager:
    """Manages a single reusable RemoteServiceDiscovery tunnel for one UDID.

    Supports USB-first with automatic Wi-Fi (remotepairing) fallback when connection='auto'.
    """

    def __init__(self, udid: str, connection_pref: str = "auto"):
        self.udid = udid
        self.connection_pref = connection_pref
        self._tunnel: Any = None
        self._lock = asyncio.Lock()
        self.generations = 0
        self.last_connect_ms: float | None = None
        self.active_transport = "USB"
        self.backend = "pymobiledevice3-userspace"

    @staticmethod
    def has_go_ios() -> bool:
        return bool(shutil.which("ios") or shutil.which("go-ios"))

    async def provider(self):
        async with self._lock:
            if self._tunnel is not None and getattr(self._tunnel, "rsd", None) is not None:
                return self._tunnel.rsd
            return await self._reconnect_unlocked()

    async def reconnect(self, connection_pref: str | None = None):
        async with self._lock:
            return await self._reconnect_unlocked(connection_pref=connection_pref)

    async def _reconnect_unlocked(self, connection_pref: str | None = None):
        await self._close_unlocked()
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
        from ios_pilot.transfer import resolve_connection_type

        pref = (connection_pref or self.connection_pref or "auto").lower()
        resolved = await resolve_connection_type(self.udid, pref)
        use_remote = resolved == "Network"
        allow_fallback = pref == "auto"

        start = time.monotonic()
        tunnel = UserspaceRsdTunnel(
            serial=self.udid,
            autopair=False,
            remotepairing=use_remote,
            remotepairing_fallback=allow_fallback,
        )
        try:
            rsd = await asyncio.wait_for(tunnel.aopen(), timeout=16.0)
            if rsd.udid != self.udid:
                raise RuntimeError(f"Tunnel UDID mismatch: got {rsd.udid}, expected {self.udid}")
        except BaseException:
            with contextlib.suppress(Exception):
                await tunnel.aclose()
            raise
        self._tunnel = tunnel
        self.active_transport = resolved
        self.generations += 1
        self.last_connect_ms = round((time.monotonic() - start) * 1000, 2)
        return self._tunnel.rsd

    async def _close_unlocked(self):
        if self._tunnel is not None:
            tunnel = self._tunnel
            self._tunnel = None
            with contextlib.suppress(Exception):
                await tunnel.aclose()

    async def close(self):
        async with self._lock:
            await self._close_unlocked()
