"""WebDriverAgent Keep-Alive client, W3C Actions batching, and Runner lifecycle.

Key speed & thermal principles:
- One persistent HTTP Keep-Alive connection per device (eliminates USB TCP churn).
- Balanced WDA settings applied ONCE on session connect (zero per-action setting writes).
- Read requests retry once on transient disconnect; mutating touch/click actions NEVER
  blindly retry after transmission to avoid duplicate taps.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import threading
import time
from typing import Any
from urllib.parse import quote


class WDAError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, wda_error: str | None = None):
        super().__init__(message)
        self.status = status
        self.wda_error = wda_error


def _probe_wda_ready(port: int, timeout: float = 1.0) -> bool:
    """Isolated short probe used while waiting for WDA boot (avoids polluting main client reconnect counters)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/status", headers={"Connection": "close"})
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            return False
        data = json.loads(raw) if raw else {}
        val = data.get("value")
        return isinstance(val, dict) and bool(val.get("ready"))
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        conn.close()


class Client:
    """Thread-safe HTTP Keep-Alive client for WebDriverAgent."""

    def __init__(self, port: int, session: str | None = None, settings: dict[str, Any] | None = None):
        self.port = port
        self.session = session
        self.default_settings = dict(settings or {})
        self._lock = threading.RLock()
        self._conn: http.client.HTTPConnection | None = None
        self._active_bundle_cache: tuple[float, str] | None = None
        self.settings_writes = 0
        self.requests_count = 0
        self.reconnects = 0

    def _drop_conn(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None

    def _ensure_conn(self, timeout: float) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        else:
            self._conn.timeout = timeout
            if self._conn.sock is not None:
                with contextlib.suppress(OSError):
                    self._conn.sock.settimeout(timeout)
        return self._conn

    def close(self) -> None:
        with self._lock:
            self._drop_conn()

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        timeout: float = 8.0,
        *,
        scoped: bool = True,
        idempotent: bool | None = None,
    ) -> dict[str, Any]:
        if scoped:
            if not self.session:
                raise WDAError("Missing WDA session")
            full_path = "/session/" + quote(self.session, safe="") + path
        else:
            full_path = path

        is_idempotent = (method == "GET") if idempotent is None else idempotent
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }

        with self._lock:
            attempts = 2 if is_idempotent else 1
            for attempt in range(attempts):
                conn = self._ensure_conn(timeout)
                had_existing_sock = conn.sock is not None
                try:
                    conn.request(method, full_path, data, headers)
                except (OSError, http.client.HTTPException):
                    # Connection was already stale before request went out: safe to reconnect once.
                    self._drop_conn()
                    self.reconnects += 1
                    if had_existing_sock or attempt + 1 < attempts:
                        conn = self._ensure_conn(timeout)
                        conn.request(method, full_path, data, headers)
                    else:
                        raise

                try:
                    resp = conn.getresponse()
                    raw = resp.read()
                except (OSError, http.client.HTTPException) as exc:
                    self._drop_conn()
                    self.reconnects += 1
                    if is_idempotent and attempt + 1 < attempts:
                        continue
                    raise WDAError(f"{method} {full_path} disconnected mid-flight: {exc}") from exc

                self.requests_count += 1
                if resp.will_close:
                    self._drop_conn()

                try:
                    result = json.loads(raw) if raw else {}
                except ValueError as exc:
                    raise WDAError(f"{full_path} HTTP {resp.status} non-JSON response") from exc

                value = result.get("value")
                if not 200 <= resp.status < 300 or (isinstance(value, dict) and value.get("error")):
                    msg = value.get("message") if isinstance(value, dict) else str(value)
                    err_code = str(value.get("error")) if isinstance(value, dict) and value.get("error") else None
                    raise WDAError(
                        f"{full_path} HTTP {resp.status} {str(msg)[:360]}",
                        status=resp.status,
                        wda_error=err_code,
                    )
                return result

        raise WDAError(f"{method} {full_path} exhausted retries")

    def get(self, path: str, **kw: Any) -> Any:
        return self.request("GET", path, **kw).get("value")

    def post(self, path: str, data: Any = None, **kw: Any) -> Any:
        if path != "/appium/settings":
            self._active_bundle_cache = None
        return self.request("POST", path, data if data is not None else {}, **kw).get("value")

    def invalidate_active_bundle(self) -> None:
        self._active_bundle_cache = None

    def active_bundle(self, *, ttl_sec: float = 0.5) -> str:
        """Return foreground bundleId with a short TTL cache (auto-invalidated on every mutating POST)."""
        now = time.monotonic()
        cached = self._active_bundle_cache
        if ttl_sec > 0 and cached is not None and (now - cached[0]) <= ttl_sec:
            return cached[1]
        info = self.get("/wda/activeAppInfo")
        bundle = str((info or {}).get("bundleId") or "")
        self._active_bundle_cache = (time.monotonic(), bundle)
        return bundle

    def apply_settings(self, changes: dict[str, Any], *, verify: bool = False) -> None:
        if not changes:
            return
        self.post("/appium/settings", {"settings": changes})
        self.settings_writes += 1
        if verify:
            got = self.get("/appium/settings")
            # Only verify keys recognized by the installed WDA version so newer tuning keys stay backward-compatible.
            bad = {k: got.get(k) for k, v in changes.items() if k in got and got.get(k) != v}
            if bad:
                raise WDAError(f"WDA settings mismatch: {bad}")

    def connect(self, settings: dict[str, Any] | None = None) -> str:
        target_settings = dict(self.default_settings)
        if settings:
            target_settings.update(settings)
        caps = {
            "alwaysMatch": {
                "waitForIdleTimeout": target_settings.get("waitForIdleTimeout", 0),
                "shouldTerminateApp": False,
            }
        }
        reply = self.request("POST", "/session", {"capabilities": caps}, timeout=15.0, scoped=False)
        session_id = reply.get("sessionId") or (reply.get("value") or {}).get("sessionId")
        if not session_id:
            raise WDAError("WDA /session did not return sessionId")
        self.session = session_id
        # Apply balanced settings ONCE on session creation; no further flips during actions.
        self.apply_settings(target_settings, verify=True)
        return session_id

    def actions(self, pointer_actions: list[dict[str, Any]], timeout: float = 15.0) -> Any:
        """Submit a W3C Actions sequence in one HTTP round-trip."""
        payload = {
            "actions": [
                {
                    "type": "pointer",
                    "id": "finger1",
                    "parameters": {"pointerType": "touch"},
                    "actions": pointer_actions,
                }
            ]
        }
        return self.post("/actions", payload, timeout=timeout)

    def tap_xy(self, x: int, y: int, timeout: float = 6.0) -> Any:
        """Fast single tap via W3C /actions pointer (bypasses legacy /wda/tap snapshot overhead).

        Safety contract: NEVER blindly retry on disconnect, timeout, Code=41 lock, or HTTP 500
        (which would risk double-tapping mutating controls). Only fall back to legacy /wda/tap
        when the WDA build deterministically reports that /actions is unsupported (404/405/unknown command).
        """
        try:
            return self.actions(
                [
                    {"type": "pointerMove", "duration": 0, "x": x, "y": y},
                    {"type": "pointerDown", "button": 0},
                    {"type": "pause", "duration": 25},
                    {"type": "pointerUp", "button": 0},
                ],
                timeout=timeout,
            )
        except WDAError as exc:
            err_kind = (exc.wda_error or "").lower()
            err_text = str(exc).lower()
            if exc.status in (404, 405) or err_kind in ("unknown command", "unsupported operation") or "unknown command" in err_text:
                return self.post("/wda/tap", {"x": x, "y": y}, timeout=timeout)
            raise

    def pruned_tree(
        self,
        window_size: dict[str, int],
        *,
        max_elements: int = 120,
        timeout: float = 4.0,
    ) -> list[dict[str, Any]]:
        """Fetch a pruned JSON accessibility tree excluding slow WDA attributes (~80-150ms).

        Ideal for icon-only buttons (back arrows, gear icons, close 'X') that OCR cannot read,
        without invoking any local or cloud VLM.
        """
        raw = self.get(
            "/source?format=json&excluded_attributes=visible,enabled,accessible,index,hittable,traits",
            timeout=timeout,
        )
        tree = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(tree, dict):
            return []

        w = max(1.0, float(window_size.get("width", 390)))
        h = max(1.0, float(window_size.get("height", 844)))
        interactive_types = {
            "Button",
            "Cell",
            "TextField",
            "SecureTextField",
            "SearchField",
            "Switch",
            "Link",
            "Tab",
            "Icon",
            "StaticText",
            "Image",
            "MenuItem",
            "CheckBox",
            "Slider",
        }
        items: list[dict[str, Any]] = []
        seen: set[tuple[str, int, int]] = set()

        def _walk(node: dict[str, Any], depth: int) -> None:
            if len(items) >= max_elements or depth > 26:
                return
            ntype = str(node.get("type") or "")
            label = str(node.get("label") or "").strip()
            name = str(node.get("name") or "").strip()
            title = label or name
            rect = node.get("rect")
            if title and isinstance(rect, dict) and ntype in interactive_types:
                rw, rh = float(rect.get("width", 0)), float(rect.get("height", 0))
                if rw > 2 and rh > 2:
                    cx = (float(rect.get("x", 0)) + rw / 2.0) / w
                    cy = (float(rect.get("y", 0)) + rh / 2.0) / h
                    if 0.0 < cx < 1.0 and 0.0 < cy < 1.0:
                        dedup_key = (title, round(cx * 50), round(cy * 50))
                        if dedup_key not in seen:
                            seen.add(dedup_key)
                            entry: dict[str, Any] = {
                                "type": ntype,
                                "text": title,
                                "x": round(cx, 4),
                                "y": round(cy, 4),
                            }
                            if name and name != title:
                                entry["id"] = name
                            items.append(entry)
            for child in node.get("children") or ():
                if isinstance(child, dict):
                    _walk(child, depth + 1)

        _walk(tree, 0)
        return items

    def long_press_xy(self, x: int, y: int, duration: float = 0.8, timeout: float = 10.0) -> Any:
        return self.post("/wda/touchAndHold", {"x": x, "y": y, "duration": duration}, timeout=max(timeout, duration + 4))

    def swipe_xy(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        *,
        duration: float = 0.4,
        press_duration: float = 0.03,
        hold_duration: float = 0.04,
        timeout: float = 12.0,
    ) -> Any:
        """Fast single swipe via W3C /actions (~2x faster than legacy /wda/pressAndDragWithVelocity).

        Only falls back to legacy drag_xy on deterministic unsupported-endpoint responses (404/405).
        """
        move_ms = max(40, round(duration * 1000))
        press_ms = max(10, round(press_duration * 1000))
        hold_ms = max(0, round(hold_duration * 1000))
        try:
            return self.actions(
                [
                    {"type": "pointerMove", "duration": 0, "x": from_x, "y": from_y},
                    {"type": "pointerDown", "button": 0},
                    {"type": "pause", "duration": press_ms},
                    {"type": "pointerMove", "duration": move_ms, "x": to_x, "y": to_y},
                    {"type": "pause", "duration": hold_ms},
                    {"type": "pointerUp", "button": 0},
                ],
                timeout=max(timeout, duration + hold_duration + 6.0),
            )
        except WDAError as exc:
            err_kind = (exc.wda_error or "").lower()
            err_text = str(exc).lower()
            if exc.status in (404, 405) or err_kind in ("unknown command", "unsupported operation") or "unknown command" in err_text:
                import math
                dist = max(1.0, math.hypot(to_x - from_x, to_y - from_y))
                return self.drag_xy(
                    from_x,
                    from_y,
                    to_x,
                    to_y,
                    velocity=dist / max(0.05, duration),
                    press_duration=press_duration,
                    hold_duration=hold_duration,
                    timeout=timeout,
                )
            raise

    def drag_xy(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        velocity: float,
        press_duration: float = 0.04,
        hold_duration: float = 0.05,
        timeout: float = 12.0,
    ) -> Any:
        return self.post(
            "/wda/pressAndDragWithVelocity",
            {
                "fromX": from_x,
                "fromY": from_y,
                "toX": to_x,
                "toY": to_y,
                "pressDuration": press_duration,
                "velocity": velocity,
                "holdDuration": hold_duration,
            },
            timeout=timeout,
        )

    def type_text(self, text: str, frequency: int = 60, timeout: float = 10.0) -> Any:
        return self.post("/wda/keys", {"value": list(text), "frequency": frequency}, timeout=timeout)


class Runner:
    """Manages USB port forwarding + WDA XCTest runner process for a single device."""

    def __init__(
        self,
        udid: str,
        tunnel_mgr: Any,
        bundle_id: str,
        port: int,
        mjpeg_port: int,
        settings: dict[str, Any],
        connection_type: str = "USB",
    ):
        self.udid = udid
        self.tunnel_mgr = tunnel_mgr
        self.bundle_id = bundle_id
        self.port = port
        self.mjpeg_port = mjpeg_port
        self.settings = dict(settings)
        self.connection_type = connection_type
        self.identity = (bundle_id, port, mjpeg_port)
        self.client = Client(port, settings=settings)
        self._forwards: list[tuple[Any, asyncio.Task]] = []
        self._test_task: asyncio.Task | None = None
        self.started_at: float = 0.0
        self.session_created_at: float = 0.0
        self.restarts = 0
        self.session_refreshes = 0
        self.health_errors = 0

    async def start(self) -> None:
        from pymobiledevice3.tcp_forwarder import UsbmuxTcpForwarder

        if self.port == self.mjpeg_port or any(not 1 <= p <= 65535 for p in (self.port, self.mjpeg_port)):
            raise ValueError("WDA port and MJPEG port must be two distinct valid TCP ports")

        for dest, local in ((8100, self.port), (9100, self.mjpeg_port)):
            ready = asyncio.Event()
            fwd = UsbmuxTcpForwarder(
                self.udid,
                dest,
                local,
                ready,
                usbmux_connection_type=self.connection_type,
            )
            task = asyncio.create_task(fwd.start("127.0.0.1"))
            self._forwards.append((fwd, task))
            waiter = asyncio.create_task(ready.wait())
            try:
                await asyncio.wait((task, waiter), timeout=5.0, return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    task.result()
                if not ready.is_set():
                    raise RuntimeError(
                        f"{self.connection_type} port forward {dest}->{local} failed to become ready"
                    )
            finally:
                waiter.cancel()

        await self.launch()
        self.started_at = time.monotonic()

    async def launch(self) -> None:
        from pymobiledevice3.services.dvt.testmanaged.xcuitest import TestConfig, XCUITestService

        provider = await self.tunnel_mgr.provider()
        cfg = await TestConfig.create_for(provider, self.bundle_id)
        executable = cfg.runner_app_info.get("CFBundleExecutable", "")
        if "WebDriverAgent" not in executable:
            raise ValueError(f"Target runner {self.bundle_id} is not WebDriverAgent (executable={executable})")
        cfg.runner_app_env = {
            "USE_PORT": "8100",
            "MJPEG_SERVER_PORT": "9100",
            "USE_IP": "127.0.0.1",
        }
        self._test_task = asyncio.create_task(XCUITestService(provider).run(cfg))
        deadline = time.monotonic() + 28.0
        while time.monotonic() < deadline:
            if self._test_task.done():
                self._test_task.result()
                raise WDAError("WDA runner exited immediately after launch")
            await asyncio.sleep(0.15)
            ready = await asyncio.to_thread(_probe_wda_ready, self.port, 1.0)
            if ready and not self._test_task.done():
                await asyncio.to_thread(self.client.connect, self.settings)
                self.session_created_at = time.monotonic()
                return
        raise WDAError("Timed out waiting for WDA readiness. Check unlock state, Developer Mode, and signing.")

    def is_alive(self) -> bool:
        if self._test_task is None or self._test_task.done():
            return False
        if any(task.done() for _, task in self._forwards):
            return False
        return True

    async def lightweight_probe(self) -> dict[str, Any]:
        """Minimal-cost probe using GET /status (no settings or source queries)."""
        if not self.is_alive():
            raise WDAError("WDA runner or USB forwarder stopped")
        status = await asyncio.to_thread(self.client.get, "/status", scoped=False, timeout=3.0)
        if not isinstance(status, dict) or not status.get("ready"):
            raise WDAError("WDA /status reported not ready")
        return status

    async def refresh_session(self) -> str:
        """Gracefully recycle WDA session during idle periods to clear iOS memory fragmentation."""
        if self.client.session:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.client.request, "DELETE", "", timeout=3.0)
        sid = await asyncio.to_thread(self.client.connect, self.settings)
        self.session_created_at = time.monotonic()
        self.session_refreshes += 1
        return sid

    async def recover(self) -> None:
        self.health_errors += 1
        try:
            if self.is_alive():
                await self.refresh_session()
                self.restarts += 1
                return
        except Exception:
            pass
        await self.stop_test()
        await self.tunnel_mgr.reconnect()
        await self.launch()
        self.restarts += 1

    async def stop_test(self) -> None:
        if self._test_task is not None:
            self._test_task.cancel()
            await asyncio.gather(self._test_task, return_exceptions=True)
            self._test_task = None

    async def close(self) -> None:
        if self.client.session:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.client.request, "DELETE", "", timeout=2.5)
        self.client.close()
        await self.stop_test()
        for fwd, task in self._forwards:
            with contextlib.suppress(Exception):
                fwd.stop()
        if self._forwards:
            await asyncio.gather(*(task for _, task in self._forwards), return_exceptions=True)
        self._forwards.clear()
