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
    """Manages a single reusable RemoteServiceDiscovery tunnel for one UDID."""

    def __init__(self, udid: str):
        self.udid = udid
        self._tunnel: Any = None
        self.generations = 0
        self.last_connect_ms: float | None = None
        self.backend = "pymobiledevice3-userspace"

    @staticmethod
    def has_go_ios() -> bool:
        return bool(shutil.which("ios") or shutil.which("go-ios"))

    async def provider(self):
        if self._tunnel is not None and getattr(self._tunnel, "rsd", None) is not None:
            return self._tunnel.rsd
        return await self.reconnect()

    async def reconnect(self):
        await self.close()
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

        start = time.monotonic()
        tunnel = UserspaceRsdTunnel(serial=self.udid, autopair=False)
        try:
            rsd = await asyncio.wait_for(tunnel.aopen(), timeout=14.0)
            if rsd.udid != self.udid:
                raise RuntimeError(f"Tunnel UDID mismatch: got {rsd.udid}, expected {self.udid}")
        except BaseException:
            with contextlib.suppress(Exception):
                await tunnel.aclose()
            raise
        self._tunnel = tunnel
        self.generations += 1
        self.last_connect_ms = round((time.monotonic() - start) * 1000, 2)
        return self._tunnel.rsd

    async def close(self):
        if self._tunnel is not None:
            tunnel = self._tunnel
            self._tunnel = None
            with contextlib.suppress(Exception):
                await tunnel.aclose()
