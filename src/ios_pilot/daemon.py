"""Per-UDID hot-session daemon with 3-tier thermal power state machine.

Power states:
- ACTIVE    : MJPEG ring-buffer stream connected (only when frames are needed).
- COOLDOWN  : Entered automatically after `mjpeg_idle_disconnect_sec` (default 3s)
              of no frame requests -> immediately drops MJPEG TCP socket so WDA halts
              GPU video encoding with ZERO /appium/settings HTTP writes.
- DEEP_IDLE : Entered after `model_idle_unload_sec` (default 10m) -> unloads local
              llama-server to free RAM/GPU; WDA probes stay minimal (GET /status).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
from pathlib import Path
import signal
import sys
import time
import traceback
from typing import Any

from ios_pilot.app_bridge import DebugBridgeClient
from ios_pilot.config import (
    WIFI_WDA_SETTINGS,
    allocate_port_pair,
    cache_subdir,
    device_dir,
    device_lock,
    load_config,
    release_port_pair,
    validate_udid,
)
from ios_pilot.diagnostics import classify_error
from ios_pilot.flow import FlowEngine, GuardPausedError, NeedsHostVisionError, load_external_adapter, parse_step
from ios_pilot.frames import ScreenStream, needs_accurate_ocr
from ios_pilot.macros import delete_macro, list_macros, load_macro, save_macro
from ios_pilot.transfer import SandboxPool, discover_wda_runners, perform_transfer, resolve_connection_type
from ios_pilot.tunnel import TunnelManager
from ios_pilot.updater import get_update_notice
from ios_pilot.vision import Locator, ModelManager
from ios_pilot.wda import Runner, WDAError


class DeviceDaemon:
    def __init__(self, udid: str):
        self.udid = validate_udid(udid)
        self.cfg = load_config()
        self.connection_pref = str(self.cfg.get("connection", "auto") or "auto").lower()
        self.tunnel = TunnelManager(self.udid, connection_pref=self.connection_pref)
        self.runner: Runner | None = None
        self.screen: ScreenStream | None = None
        self.models = ModelManager(self.cfg)
        self.sandbox_pool = SandboxPool(self.udid, idle_ttl_sec=60.0)
        self.debug_bridges: dict[int, DebugBridgeClient] = {}
        self.window_size: dict[str, int] | None = None
        self._hot_locator: Locator | None = None
        self.busy = asyncio.Lock()
        self._housekeeping = False
        self._active_transfers = 0
        self.stop_event = asyncio.Event()
        self.watchdog_task: asyncio.Task | None = None

        self.power_state = "COOLDOWN"
        self.last_activity = time.monotonic()
        self.total_actions = 0
        self.actions_since_refresh = 0
        self.mjpeg_disconnects = 0
        self.model_unloads = 0
        self._last_probe = 0.0

    def _compute_power_state(self) -> str:
        if self.screen is not None and self.screen.active:
            return "ACTIVE"
        idle = time.monotonic() - self.last_activity
        if not self.models.local_running and idle >= float(self.cfg.get("model_idle_unload_sec", 600.0)):
            return "DEEP_IDLE"
        return "COOLDOWN"

    def _ensure_hot_session(self) -> tuple[Runner, ScreenStream, dict[str, int], Locator]:
        if self.runner is None or not self.runner.is_alive() or self.screen is None:
            raise WDAError("WDA session is not running. Start it with `ios-pilot start` or `device_status`.")
        if self.window_size is None:
            self.window_size = self.runner.client.get("/window/size", scoped=False)
        if self._hot_locator is None:
            self._hot_locator = Locator(
                context=["hot", self.udid, self.window_size],
                languages=list(self.cfg.get("languages", ["zh-Hans", "en-US"])),
                models=self.models,
                enable_cross_flow_cache=bool(self.cfg.get("enable_cross_flow_cache", True)),
                global_namespace=f"{self.udid}_{self.window_size['width']}x{self.window_size['height']}",
            )
        return self.runner, self.screen, self.window_size, self._hot_locator

    def _sync_transfer_bridge(self, loop: asyncio.AbstractEventLoop):
        def _call(params: dict[str, Any]) -> dict[str, Any]:
            fut = asyncio.run_coroutine_threadsafe(
                perform_transfer(self.udid, self.tunnel, params, sandbox_pool=self.sandbox_pool),
                loop,
            )
            return fut.result(timeout=float(params.get("timeout", 90.0)))
        return _call

    def _sync_debug_bridge(self, loop: asyncio.AbstractEventLoop):
        def _call(method: str, path: str, payload: dict[str, Any] | None, port: int = 9200) -> dict[str, Any]:
            fut = asyncio.run_coroutine_threadsafe(self._call_debug_bridge(method, path, payload, port), loop)
            return fut.result(timeout=10.0)
        return _call

    async def _call_debug_bridge(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
        port: int = 9200,
    ) -> dict[str, Any]:
        bridge = self.debug_bridges.get(port)
        if bridge is None:
            conn_type = self.runner.connection_type if self.runner is not None else await resolve_connection_type(self.udid, self.connection_pref)
            bridge = DebugBridgeClient(self.udid, device_port=port, connection_type=conn_type)
            self.debug_bridges[port] = bridge
        return await bridge.call(method, path, payload)

    def _save_blackbox(
        self,
        *,
        kind: str,
        error_text: str,
        diagnostic: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> str:
        """Capture failure context + zero-cost RAM frame into ~/Library/Caches/ios-pilot/blackbox."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        box_dir = cache_subdir("blackbox") / f"{stamp}_{self.udid[-8:]}_{kind}"
        box_dir.mkdir(parents=True, exist_ok=True)
        meta: dict[str, Any] = {
            "udid": self.udid,
            "kind": kind,
            "timestamp": stamp,
            "error": error_text,
            "diagnostic": diagnostic,
            "events": events or [],
            "power_state": self.power_state,
        }
        frame = self.screen.peek_latest() if self.screen is not None else None
        if frame is not None:
            shot = box_dir / "last_frame.jpg"
            shot.write_bytes(frame.raw_jpeg)
            meta["last_frame"] = str(shot)
        (box_dir / "context.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(box_dir)

    def _pack_guard_pause(self, gp: GuardPausedError, *, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        box = self._save_blackbox(kind="guard", error_text=gp.hit.reason, events=events)
        return {
            "category": gp.hit.category,
            "reason": gp.hit.reason,
            "matched": gp.hit.matched,
            "step_index": gp.step_index,
            "active_bundle": gp.active_bundle,
            "ocr": gp.ocr_lines,
            "blackbox": box,
        }

    @staticmethod
    def _pack_host_vision(nv: NeedsHostVisionError, *, macro: str | None = None) -> dict[str, Any]:
        payload = nv.frame.jpeg_for_model(max_short_side=720, quality=60)
        out: dict[str, Any] = {
            "target": nv.target,
            "reason": nv.reason,
            "step_index": nv.step_index,
            "active_bundle": nv.active_bundle,
            "ocr": nv.ocr_lines,
            "image_jpeg_b64": base64.b64encode(payload).decode("ascii"),
            "image_bytes": len(payload),
        }
        if macro is not None:
            out["macro"] = macro
        return out

    async def start_wda(
        self,
        runner_id: str | None = None,
        port: int | None = None,
        mjpeg_port: int | None = None,
        connection: str | None = None,
    ) -> dict[str, Any]:
        self.cfg = load_config()
        pref = (connection or self.cfg.get("connection") or "auto").lower()
        self.connection_pref = pref
        self.tunnel.connection_pref = pref
        conn_type = await resolve_connection_type(self.udid, pref)

        resolved_runner = runner_id or self.cfg.get("wda_bundle_id") or ""
        if not resolved_runner:
            found = await discover_wda_runners(self.udid, connection_pref=pref)
            if not found:
                raise RuntimeError(
                    "No WebDriverAgent runner found on device and wda_bundle_id is unset. "
                    "Install signed WDA or pass --runner / configure ~/.config/ios-pilot/config.json."
                )
            resolved_runner = found[0]

        explicit_ports = port is not None or mjpeg_port is not None
        pref_wda = int(port if port is not None else self.cfg.get("wda_port", 8100))
        pref_mj = int(mjpeg_port if mjpeg_port is not None else self.cfg.get("mjpeg_port", 9100))

        if self.runner is not None:
            if explicit_ports and (resolved_runner, pref_wda, pref_mj) != self.runner.identity:
                raise RuntimeError(
                    f"WDA already running with {self.runner.identity}; stop it before changing runner/ports."
                )
            if not explicit_ports and resolved_runner != self.runner.bundle_id:
                raise RuntimeError(
                    f"WDA already running with runner {self.runner.bundle_id}; stop it before changing runner."
                )
            if self.runner.is_alive():
                return self._status_dict()
            await self.runner.recover()
            return self._status_dict()

        # Cross-process collision-free port allocation (safe for concurrent multi-device startups!)
        wda_port, mj_port = allocate_port_pair(
            self.udid,
            preferred_wda=pref_wda,
            preferred_mjpeg=pref_mj,
            explicit=explicit_ports,
        )

        # Automatically use lower MJPEG bandwidth when falling back to Wi-Fi (Network).
        settings = dict(WIFI_WDA_SETTINGS if conn_type == "Network" else self.cfg.get("wda_settings", {}))
        runner = Runner(
            udid=self.udid,
            tunnel_mgr=self.tunnel,
            bundle_id=resolved_runner,
            port=wda_port,
            mjpeg_port=mj_port,
            settings=settings,
            connection_type=conn_type,
        )
        try:
            await runner.start()
        except BaseException:
            release_port_pair(self.udid)
            await runner.close()
            raise

        self.runner = runner
        self.screen = ScreenStream(mj_port)
        self.window_size = await asyncio.to_thread(runner.client.get, "/window/size", scoped=False)
        self._hot_locator = None
        self.last_activity = time.monotonic()
        self.power_state = "COOLDOWN"
        return self._status_dict()

    def _status_dict(self) -> dict[str, Any]:
        self.power_state = self._compute_power_state()
        base: dict[str, Any] = {
            "udid": self.udid,
            "pid": os.getpid(),
            "mode": "wda" if self.runner is not None else "tunnel",
            "connection_pref": self.connection_pref,
            "connection_type": self.runner.connection_type if self.runner is not None else self.tunnel.active_transport,
            "power_state": self.power_state,
            "busy": self.busy.locked(),
            "tunnels": self.tunnel.generations,
            "local_vlm_available": self.models.is_available(),
            "local_vlm_running": self.models.local_running,
            "total_actions": self.total_actions,
            "mjpeg_disconnects": self.mjpeg_disconnects,
            "model_unloads": self.model_unloads,
        }
        if self.runner is not None:
            base.update(
                {
                    "runner": self.runner.bundle_id,
                    "session": self.runner.client.session,
                    "port": self.runner.port,
                    "mjpeg_port": self.runner.mjpeg_port,
                    "wda_requests": self.runner.client.requests_count,
                    "wda_settings_writes": self.runner.client.settings_writes,
                    "wda_reconnects": self.runner.client.reconnects,
                    "wda_restarts": self.runner.restarts,
                    "session_refreshes": self.runner.session_refreshes,
                    "mjpeg_active": bool(self.screen and self.screen.active),
                    "recent_frames_ms": list(self.screen.recent_ms[-10:]) if self.screen else [],
                    "window_size": self.window_size,
                }
            )
        update = get_update_notice(force_sync=False)
        if update is not None:
            base["update_available"] = update
        return base

    async def _op_observe(self, req: dict[str, Any]) -> dict[str, Any]:
        runner, screen, size, locator = self._ensure_hot_session()
        mode = str(req.get("mode", "ocr"))
        accurate = bool(req.get("accurate", False))
        require_new = bool(req.get("require_new", False))
        roi = req.get("roi")

        def _work() -> dict[str, Any]:
            t0 = time.monotonic()
            # mode='tree' queries pruned AXTree directly without waking MJPEG (zero video power!).
            if mode == "tree":
                res: dict[str, Any] = {"window_size": size}
                if req.get("include_app", True):
                    res["active_bundle"] = runner.client.active_bundle(ttl_sec=0.5)
                res["elements"] = runner.client.pruned_tree(size, max_elements=int(req.get("max_elements", 120)))
                res["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
                return res

            frame = screen.fresh(max_age_ms=120.0, require_new=require_new)
            res = {
                "frame_ms": screen.recent_ms[-1] if screen.recent_ms else 0.0,
                "size": list(frame.size),
                "window_size": size,
            }
            if roi is not None:
                res["roi"] = roi
            if req.get("include_app", True):
                res["active_bundle"] = runner.client.active_bundle(ttl_sec=0.5)
            if mode in ("ocr", "both"):
                # Auto-use Accurate OCR for CJK languages since Apple Vision Fast OCR garbles CJK text.
                use_accurate = accurate or (not bool(req.get("fast_only", False)) and needs_accurate_ocr(locator.languages))
                lines = locator.ocr_lines(frame, accurate=use_accurate, roi=roi)
                res["ocr"] = [
                    {"text": t, "x": round(x, 4), "y": round(y, 4)}
                    for t, x, y, _w, _h in lines
                ]
            if mode in ("image", "both"):
                max_side = int(req.get("max_short_side", 720))
                quality = int(req.get("quality", 60))
                payload = frame.jpeg_for_model(max_short_side=max_side, quality=quality)
                res["image_jpeg_b64"] = base64.b64encode(payload).decode("ascii")
                res["image_bytes"] = len(payload)
            if req.get("save_path"):
                out = Path(req["save_path"]).expanduser().resolve()
                out.parent.mkdir(parents=True, exist_ok=True)
                if out.suffix.lower() in (".jpg", ".jpeg"):
                    out.write_bytes(frame.raw_jpeg)
                else:
                    frame.image.save(out, format="PNG")
                res["saved"] = str(out)
            res["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            return res

        return await asyncio.to_thread(_work)

    async def _op_execute_steps(self, req: dict[str, Any], loop: asyncio.AbstractEventLoop) -> dict[str, Any]:
        runner, screen, size, hot_locator = self._ensure_hot_session()
        steps = req.get("steps") or []
        if not steps:
            raise ValueError("steps must be a non-empty list")

        cold = bool(req.get("cold", False))
        guard = bool(req.get("guard", True))
        out_dir = Path(req["out"]).expanduser().resolve() if req.get("out") else None
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)

        spec = req.get("spec") or {"steps": steps}
        adapter_path = req.get("adapter") or spec.get("适配器路径") or spec.get("adapter_path")
        adapter = load_external_adapter(adapter_path, out_dir, self.udid, spec) if adapter_path else None

        # Reuse hot locator for interactive/batch calls; isolated locator for full named flows or --cold.
        use_locator = (
            Locator(
                context=[self.udid, size, spec.get("名称") or spec.get("name") or steps],
                languages=list(spec.get("语言") or spec.get("languages") or self.cfg.get("languages", ["zh-Hans", "en-US"])),
                models=self.models,
                cold=cold,
                enable_cross_flow_cache=bool(self.cfg.get("enable_cross_flow_cache", True)) and not cold,
                global_namespace=f"{self.udid}_{size['width']}x{size['height']}",
            )
            if (cold or req.get("isolated_cache") or adapter is not None)
            else hot_locator
        )

        save_macro_name = req.get("save_macro")
        engine = FlowEngine(
            udid=self.udid,
            client=runner.client,
            screen=screen,
            locator=use_locator,
            window_size=size,
            transfer_cb=self._sync_transfer_bridge(loop),
            bridge_cb=self._sync_debug_bridge(loop),
            out_dir=out_dir,
            adapter=adapter,
            guard_enabled=guard,
            host_vision_fallback=bool(req.get("host_vision_fallback", False)),
            record_macro=bool(save_macro_name),
        )

        def _work() -> dict[str, Any]:
            t0 = time.monotonic()
            paused: dict[str, Any] | None = None
            host_vision: dict[str, Any] | None = None
            saved_macro_path: str | None = None
            ok = False
            try:
                engine.run_steps(steps, emit_progress=False)
                ok = True
                if save_macro_name and engine.recorded_steps:
                    saved_macro_path = str(
                        save_macro(
                            save_macro_name,
                            {
                                "udid": self.udid,
                                "window_size": engine.size,
                                "steps": engine.recorded_steps,
                                "runs": 1,
                                "self_heals": 0,
                            },
                        )
                    )
            except GuardPausedError as gp:
                paused = self._pack_guard_pause(gp, events=engine.events)
            except NeedsHostVisionError as nv:
                host_vision = self._pack_host_vision(nv)
            finally:
                self.window_size = engine.size
                self.total_actions += engine.actions_executed
                self.actions_since_refresh += engine.actions_executed
                use_locator.commit()

            report: dict[str, Any] = {
                "ok": ok,
                "paused_by_guard": paused,
                "needs_host_vision": host_vision,
                "saved_macro": saved_macro_path,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                "connection_type": runner.connection_type,
                "events": engine.events,
                "wda_settings_writes": runner.client.settings_writes,
                "recent_frames_ms": list(screen.recent_ms[-10:]),
                "cache_hits": use_locator.hits,
                "cross_flow_hits": use_locator.cross_flow_hits,
                "ocr_fast": use_locator.ocr_fast_calls,
                "ocr_accurate": use_locator.ocr_accurate_calls,
                "vlm_calls": self.models.calls,
                "vlm_tokens": self.models.tokens,
                "vlm_invocations": list(self.models.invocations[-5:]),
            }
            if out_dir is not None:
                save_report = dict(report)
                if save_report.get("needs_host_vision"):
                    nhv = dict(save_report["needs_host_vision"])
                    nhv.pop("image_jpeg_b64", None)
                    save_report["needs_host_vision"] = nhv
                (out_dir / "run.json").write_text(json.dumps(save_report, ensure_ascii=False, indent=2), encoding="utf-8")
                report["out"] = str(out_dir)
            return report

        return await asyncio.to_thread(_work)

    async def _op_run_macro(self, req: dict[str, Any], loop: asyncio.AbstractEventLoop) -> dict[str, Any]:
        runner, screen, size, hot_locator = self._ensure_hot_session()
        name = str(req["name"])
        macro = load_macro(name)
        out_dir = Path(req["out"]).expanduser().resolve() if req.get("out") else None
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)

        engine = FlowEngine(
            udid=self.udid,
            client=runner.client,
            screen=screen,
            locator=hot_locator,
            window_size=size,
            transfer_cb=self._sync_transfer_bridge(loop),
            bridge_cb=self._sync_debug_bridge(loop),
            out_dir=out_dir,
            guard_enabled=bool(req.get("guard", True)),
            host_vision_fallback=bool(req.get("host_vision_fallback", False)),
        )

        def _work() -> dict[str, Any]:
            t0 = time.monotonic()
            paused: dict[str, Any] | None = None
            host_vision: dict[str, Any] | None = None
            ok = False
            mutated = False
            try:
                _, mutated = engine.run_compiled_macro(macro)
                ok = True
                save_macro(name, macro)
            except GuardPausedError as gp:
                paused = self._pack_guard_pause(gp, events=engine.events)
            except NeedsHostVisionError as nv:
                host_vision = self._pack_host_vision(nv, macro=name)
            finally:
                self.window_size = engine.size
                self.total_actions += engine.actions_executed
                self.actions_since_refresh += engine.actions_executed
                hot_locator.commit()

            return {
                "ok": ok,
                "macro": name,
                "self_heals": engine.self_heals,
                "macro_updated": mutated,
                "paused_by_guard": paused,
                "needs_host_vision": host_vision,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                "events": engine.events,
                "wda_settings_writes": runner.client.settings_writes,
                "vlm_calls": self.models.calls,
                "vlm_tokens": self.models.tokens,
            }

        return await asyncio.to_thread(_work)

    async def _op_scroll(self, req: dict[str, Any], loop: asyncio.AbstractEventLoop) -> dict[str, Any]:
        runner, screen, size, hot_locator = self._ensure_hot_session()
        engine = FlowEngine(
            udid=self.udid,
            client=runner.client,
            screen=screen,
            locator=hot_locator,
            window_size=size,
            transfer_cb=self._sync_transfer_bridge(loop),
            guard_enabled=bool(req.get("guard", False)),
        )

        def _work() -> dict[str, Any]:
            t0 = time.monotonic()
            paused: dict[str, Any] | None = None
            res: dict[str, Any] = {}
            ok = False
            try:
                res = engine.continuous_scroll(
                    direction=str(req.get("direction", "up")),
                    start=req.get("start"),
                    end=req.get("end"),
                    count=int(req.get("count", 5)),
                    duration=float(req.get("duration", 0.42)),
                    interval=float(req.get("interval", 0.02)),
                    hold=float(req.get("hold", 0.03)),
                    stop_on_end=bool(req.get("stop_on_end", True)),
                    guard=bool(req.get("guard", False)),
                    expected_bundle=req.get("expected_bundle"),
                )
                ok = True
            except GuardPausedError as gp:
                paused = self._pack_guard_pause(gp, events=engine.events)
            finally:
                self.total_actions += engine.actions_executed
                self.actions_since_refresh += engine.actions_executed
            res["ok"] = ok
            res["paused_by_guard"] = paused
            res["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            res["wda_settings_writes"] = runner.client.settings_writes
            return res

        return await asyncio.to_thread(_work)

    async def _op_power_sleep(self, req: dict[str, Any]) -> dict[str, Any]:
        deep = bool(req.get("deep", False))
        shutdown = bool(req.get("shutdown", False))
        disconnected = False
        unloaded = False
        if self.screen is not None:
            disconnected = self.screen.disconnect()
            if disconnected:
                self.mjpeg_disconnects += 1
        if deep or shutdown:
            unloaded = self.models.close()
            if unloaded:
                self.model_unloads += 1
        if shutdown:
            self.stop_event.set()
            return {
                "mjpeg_disconnected": disconnected,
                "model_unloaded": unloaded,
                "shutting_down": True,
                "power_state": "STOPPING",
            }
        self.power_state = self._compute_power_state()
        return {
            "mjpeg_disconnected": disconnected,
            "model_unloaded": unloaded,
            "power_state": self.power_state,
        }

    async def _watchdog_loop(self) -> None:
        """Enforces 3-tier thermal power states + idle session refresh + lightweight health probes."""
        while not self.stop_event.is_set():
            await asyncio.sleep(1.0)
            if self.busy.locked():
                continue

            now = time.monotonic()
            mjpeg_idle = float(self.cfg.get("mjpeg_idle_disconnect_sec", 3.0))
            model_idle = float(self.cfg.get("model_idle_unload_sec", 600.0))
            probe_interval = float(self.cfg.get("health_interval_idle_sec", 30.0))
            refresh_actions = int(self.cfg.get("session_refresh_actions", 200))
            refresh_sec = float(self.cfg.get("session_refresh_sec", 7200.0))

            # Tier 2: COOLDOWN — drop MJPEG socket after 3s idle so WDA halts GPU frame encoding.
            if self.screen is not None and self.screen.active:
                if (now - self.screen.last_used) >= mjpeg_idle:
                    if self.screen.disconnect():
                        self.mjpeg_disconnects += 1
                        self.power_state = "COOLDOWN"

            # Evict idle HouseArrest sandbox pool handles after 60s
            await self.sandbox_pool.evict_if_idle()

            # Tier 3: DEEP_IDLE — unload local llama-server after 10m idle to free RAM/GPU.
            if self.models.unload_if_idle(model_idle):
                self.model_unloads += 1
                self.power_state = "DEEP_IDLE"

            # Tier 4: AUTO_EXIT — cleanly close WDA, release port leases, and exit daemon after long idle.
            exit_idle = float(self.cfg.get("daemon_idle_exit_sec", 1800.0))
            if (
                exit_idle > 0
                and self._active_transfers == 0
                and not self.busy.locked()
                and (now - self.last_activity) >= exit_idle
            ):
                print(f"Auto-exiting idle daemon after {int(now - self.last_activity)}s of inactivity.", flush=True)
                self.stop_event.set()
                return

            # Idle-boundary WDA session refresh (clears iOS memory fragmentation without interrupting work).
            if self.runner is not None and self._active_transfers == 0 and (
                self.actions_since_refresh >= refresh_actions
                or (self.runner.session_created_at > 0 and (now - self.runner.session_created_at) >= refresh_sec)
            ):
                if not self.busy.locked():
                    self._housekeeping = True
                    try:
                        async with self.busy:
                            try:
                                if self.screen is not None and self.screen.active:
                                    self.screen.disconnect()
                                await self.runner.refresh_session()
                                self.actions_since_refresh = 0
                            except Exception as exc:
                                print("Idle session refresh failed:", exc, flush=True)
                    finally:
                        self._housekeeping = False

            # Low-frequency lightweight probe (GET /status only — zero /appium/settings churn).
            if self.runner is not None and self._active_transfers == 0 and (now - self._last_probe) >= probe_interval:
                self._last_probe = now
                if not self.busy.locked():
                    self._housekeeping = True
                    try:
                        async with self.busy:
                            try:
                                await self.runner.lightweight_probe()
                            except Exception as exc:
                                print("Lightweight probe failed, recovering:", exc, flush=True)
                                try:
                                    if self.screen is not None:
                                        self.screen.disconnect()
                                    await self.runner.recover()
                                    self.actions_since_refresh = 0
                                except Exception as rec_exc:
                                    print("Recovery failed:", rec_exc, flush=True)
                    finally:
                        self._housekeeping = False

    async def dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        op = req.get("op")
        if req.get("udid") and req["udid"] != self.udid:
            raise ValueError(f"UDID mismatch: daemon={self.udid}, req={req['udid']}")

        if op == "ping":
            return self._status_dict()
        if op == "status":
            return self._status_dict()
        if op == "stop":
            self.stop_event.set()
            return {"stopping": True, "udid": self.udid}
        if op == "power_sleep" and req.get("shutdown"):
            # Bypass busy lock on explicit shutdown just like `stop` so slow/stuck commands never block exit.
            return await self._op_power_sleep(req)

        if op == "transfer":
            params = req.get("params") or {}
            timeout = float(params.get("timeout", 90.0))
            self.last_activity = time.monotonic()
            self._active_transfers += 1
            try:
                return await asyncio.wait_for(
                    perform_transfer(self.udid, self.tunnel, params, sandbox_pool=self.sandbox_pool),
                    timeout=timeout,
                )
            finally:
                self._active_transfers -= 1
                self.last_activity = time.monotonic()

        if self.busy.locked():
            if self._housekeeping:
                # Never reject a real user command just because a background 30s health probe is running.
                try:
                    await asyncio.wait_for(self.busy.acquire(), timeout=8.0)
                except asyncio.TimeoutError:
                    raise RuntimeError(f"Device {self.udid} is busy finishing background health recovery") from None
            else:
                raise RuntimeError(f"Device {self.udid} is currently executing another command")
        else:
            await self.busy.acquire()

        try:
            self.last_activity = time.monotonic()
            loop = asyncio.get_running_loop()

            if op == "start":
                res = await self.start_wda(
                    runner_id=req.get("runner"),
                    port=req.get("port"),
                    mjpeg_port=req.get("mjpeg_port"),
                    connection=req.get("connection"),
                )
                if req.get("warmup_vlm"):
                    res["vlm_warmup_started"] = self.models.warmup_async()
                return res

            if op == "warmup_vlm":
                return {"started": self.models.warmup_async(), "already_running": self.models.local_running}

            if op == "list_macros":
                return {"macros": list_macros()}

            if op == "delete_macro":
                return {"deleted": delete_macro(str(req["name"])), "name": req["name"]}

            if op == "run_macro":
                return await self._op_run_macro(req, loop)

            if op == "debug_bridge":
                method = str(req.get("method", "GET")).upper()
                path = str(req["path"])
                payload = req.get("payload")
                port = int(req.get("port", 9200))
                return await self._call_debug_bridge(method, path, payload, port)

            if op == "power_sleep":
                return await self._op_power_sleep(req)

            if op == "observe":
                return await self._op_observe(req)

            if op == "scroll":
                return await self._op_scroll(req, loop)

            if op in ("act", "batch", "run_flow"):
                return await self._op_execute_steps(req, loop)

            raise ValueError(f"Unknown daemon op: {op}")
        finally:
            self.last_activity = time.monotonic()
            self.busy.release()

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        def send(**fields: Any) -> None:
            writer.write((json.dumps(fields, ensure_ascii=False) + "\n").encode("utf-8"))

        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not raw:
                return
            req = json.loads(raw)
            result = await self.dispatch(req)
            send(result=result)
        except Exception as exc:
            traceback.print_exc()
            raw_err = f"{type(exc).__name__}: {exc}"
            diag = classify_error(exc)
            diag_dict = diag.to_dict(raw_err) if diag is not None else None
            box = self._save_blackbox(kind="error", error_text=raw_err, diagnostic=diag_dict)
            if diag is not None:
                send(
                    error=f"[{diag.code}] {diag.summary} Hint: {diag.hint} (blackbox: {box}) | {raw_err}",
                    diagnostic=diag_dict,
                    blackbox=box,
                )
            else:
                send(error=f"{raw_err} (blackbox: {box})", blackbox=box)
        finally:
            with contextlib.suppress(ConnectionError, OSError):
                await writer.drain()
                writer.close()
                await writer.wait_closed()

    async def serve(self) -> None:
        sock_path = device_dir(self.udid) / "daemon.sock"
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stop_event.set)

        # Open RSD tunnel eagerly so WDA start and DVT ops are instant.
        await self.tunnel.provider()
        sock_path.unlink(missing_ok=True)
        self.watchdog_task = asyncio.create_task(self._watchdog_loop())
        try:
            server = await asyncio.start_unix_server(self.handle_client, path=str(sock_path), limit=4 * 1024 * 1024)
            os.chmod(sock_path, 0o600)
            async with server:
                await self.stop_event.wait()
        finally:
            sock_path.unlink(missing_ok=True)
            if self.watchdog_task is not None:
                self.watchdog_task.cancel()
                await asyncio.gather(self.watchdog_task, return_exceptions=True)
            if self.screen is not None:
                self.screen.disconnect()
            await self.sandbox_pool.close()
            for bridge in self.debug_bridges.values():
                await bridge.close()
            self.debug_bridges.clear()
            self.models.close()
            if self.runner is not None:
                await self.runner.close()
            release_port_pair(self.udid)
            await self.tunnel.close()


def main() -> None:
    import logging

    logging.basicConfig(level=logging.ERROR)
    os.umask(0o077)
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python -m ios_pilot.daemon <UDID>")
    udid = validate_udid(sys.argv[1])
    with device_lock(udid, "daemon"):
        asyncio.run(DeviceDaemon(udid).serve())


if __name__ == "__main__":
    main()
