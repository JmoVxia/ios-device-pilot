"""Offline unit tests for ios-device-pilot core engine, guardrails, MJPEG stream, and MCP."""
from __future__ import annotations

import http.server
import io
import json
from pathlib import Path
import socket
import threading
import time
import unittest

from PIL import Image

from ios_pilot.config import DEFAULT_WDA_SETTINGS, validate_udid
from ios_pilot.flow import FlowEngine, GuardPausedError, parse_step
from ios_pilot.frames import Frame, ScreenStream, read_next_jpeg
from ios_pilot.mcp_server import TOOLS, handle_jsonrpc
from ios_pilot.safety import check_guard
from ios_pilot.transfer import normalize_sandbox_path
from ios_pilot.vision import Locator, ModelManager
from ios_pilot.wda import Client


def _make_jpeg(color: tuple[int, int, int], size: tuple[int, int] = (120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class FakeMJPEGServer:
    """Local mock MJPEG server pushing continuous frames over one persistent TCP stream."""

    def __init__(self):
        self.frames = [_make_jpeg((10, 20, 30)), _make_jpeg((200, 50, 50)), _make_jpeg((200, 50, 50))]
        self.connections = 0
        self.disconnects = 0
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(5)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        try:
            conn.recv(1024)
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: multipart/x-mixed-replace; boundary=--BoundaryString\r\n\r\n"
            )
            idx = 0
            while not self._stop.is_set():
                payload = self.frames[min(idx, len(self.frames) - 1)]
                idx += 1
                part = (
                    b"--BoundaryString\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                    + payload
                    + b"\r\n"
                )
                conn.sendall(part)
                time.sleep(0.02)
        except OSError:
            pass
        finally:
            self.disconnects += 1
            conn.close()

    def close(self):
        self._stop.set()
        self._sock.close()


class FakeWDAServer:
    """Local mock WDA server tracking keep-alive reuse, settings writes, and actions."""

    def __init__(self):
        self.settings_writes = 0
        self.requests: list[tuple[str, str]] = []
        self.connections = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                outer.connections += 1

            def _reply(self, obj: dict):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.requests.append(("GET", self.path))
                if self.path.endswith("/appium/settings"):
                    self._reply({"value": DEFAULT_WDA_SETTINGS})
                elif self.path.endswith("/window/size"):
                    self._reply({"value": {"width": 393, "height": 852}})
                elif self.path.endswith("/activeAppInfo"):
                    self._reply({"value": {"bundleId": "com.apple.Preferences"}})
                elif self.path.startswith("/session/") and "/source?" in self.path:
                    self._reply(
                        {
                            "value": {
                                "type": "Application",
                                "children": [
                                    {
                                        "type": "Button",
                                        "label": "Back",
                                        "name": "nav.back",
                                        "rect": {"x": 10, "y": 44, "width": 40, "height": 40},
                                    },
                                    {
                                        "type": "Button",
                                        "label": "",
                                        "name": "gear.icon",
                                        "rect": {"x": 330, "y": 44, "width": 44, "height": 44},
                                    },
                                ],
                            }
                        }
                    )
                else:
                    self._reply({"value": {"ready": True}})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length) if length else b""
                outer.requests.append(("POST", self.path))
                if self.path == "/session":
                    self._reply({"sessionId": "test-sid", "value": {"sessionId": "test-sid"}})
                elif self.path.endswith("/appium/settings"):
                    outer.settings_writes += 1
                    self._reply({"value": {}})
                else:
                    self._reply({"value": {}})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class CoreTests(unittest.TestCase):
    def test_udid_and_sandbox_validation(self):
        self.assertEqual(validate_udid("ABCD1234-5678"), "ABCD1234-5678")
        with self.assertRaises(ValueError):
            validate_udid("bad/udid")
        self.assertEqual(normalize_sandbox_path("Documents/a.zip"), "/Documents/a.zip")
        with self.assertRaises(ValueError):
            normalize_sandbox_path("../etc/passwd")

    def test_safety_guardrails(self):
        hit = check_guard(ocr_texts=["App 想要向您发送通知", "允许", "不允许"])
        self.assertIsNotNone(hit)
        self.assertEqual(hit.category, "permission_prompt")

        hit2 = check_guard(ocr_texts=["确认删除", "取消"])
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2.category, "destructive_or_payment")

        hit3 = check_guard(ocr_texts=["Settings"], active_bundle="com.apple.springboard", expected_bundle="com.example.app")
        self.assertIsNotNone(hit3)
        self.assertEqual(hit3.category, "unexpected_system_overlay")

        self.assertIsNone(check_guard(ocr_texts=["General", "Display", "Back"], active_bundle="com.apple.Preferences", expected_bundle="com.apple.Preferences"))

    def test_persistent_mjpeg_ring_buffer_and_disconnect(self):
        srv = FakeMJPEGServer()
        stream = ScreenStream(srv.port)
        try:
            self.assertFalse(stream.active)
            f1 = stream.fresh(max_age_ms=500.0)
            self.assertTrue(stream.active)
            self.assertEqual(srv.connections, 1)
            t0 = time.monotonic()
            f2 = stream.fresh(max_age_ms=500.0)
            hot_ms = (time.monotonic() - t0) * 1000.0
            self.assertLess(hot_ms, 50.0)
            self.assertEqual(srv.connections, 1)
            self.assertEqual(f1.size, (120, 200))
            self.assertEqual(f2.size, (120, 200))
            self.assertTrue(stream.disconnect())
            self.assertFalse(stream.active)
        finally:
            stream.disconnect()
            srv.close()

    def test_wda_keep_alive_and_zero_per_action_settings_writes(self):
        srv = FakeWDAServer()
        mjpeg = FakeMJPEGServer()
        client = Client(srv.port, settings=DEFAULT_WDA_SETTINGS)
        stream = ScreenStream(mjpeg.port)
        try:
            client.connect()
            self.assertEqual(srv.settings_writes, 1)
            self.assertEqual(client.settings_writes, 1)

            models = ModelManager({"fast_vision_model": "apple-vision", "strong_vision_model": "test"})
            loc = Locator("unit-test", ["en-US"], models, cold=True)
            engine = FlowEngine(
                udid="TEST-UDID-0001",
                client=client,
                screen=stream,
                locator=loc,
                window_size={"width": 393, "height": 852},
            )
            # Pure coordinate taps + W3C batch must NOT connect MJPEG or write settings!
            engine.run_steps(
                [
                    {"tap_xy": [0.5, 0.5]},
                    {"batch": [{"tap_xy": [0.2, 0.3]}, {"wait": 0.01}, {"tap_xy": [0.8, 0.7]}]},
                ]
            )
            self.assertFalse(stream.active)
            self.assertEqual(mjpeg.connections, 0)
            self.assertEqual(srv.settings_writes, 1)
            self.assertEqual(srv.connections, 1)  # Single Keep-Alive TCP connection reused!
            self.assertTrue(any(p.endswith("/actions") for _, p in srv.requests))
        finally:
            client.close()
            stream.disconnect()
            srv.close()
            mjpeg.close()

    def test_parse_bilingual_steps_and_mcp_protocol(self):
        self.assertEqual(parse_step("切换 com.apple.Preferences")[0], "activate")
        self.assertEqual(parse_step({"连续滑动": {"方向": "up", "次数": 3}})[0], "continuous_scroll")
        self.assertEqual(parse_step({"action": "tap_xy", "value": [0.5, 0.5]})[0], "tap_xy")

        init_resp = handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "ios-device-pilot")

        list_resp = handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(len(list_resp["result"]["tools"]), len(TOOLS))
        self.assertEqual(len(TOOLS), 10)

        # Notifications must return None
        self.assertIsNone(handle_jsonrpc({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_cross_flow_element_cache_and_l3_escalation_packing(self):
        from ios_pilot.mcp_server import _pack_action_result
        from PIL import ImageDraw

        # Build two frames: bottom half changes completely, top-left button stays identical.
        img1 = Image.new("RGB", (200, 400), (245, 245, 245))
        ImageDraw.Draw(img1).rectangle([20, 30, 80, 70], fill=(30, 120, 220))
        buf1 = io.BytesIO()
        img1.save(buf1, format="JPEG", quality=90)
        f1 = Frame(buf1.getvalue(), time.monotonic())

        img2 = Image.new("RGB", (200, 400), (245, 245, 245))
        ImageDraw.Draw(img2).rectangle([20, 30, 80, 70], fill=(30, 120, 220))
        ImageDraw.Draw(img2).rectangle([0, 180, 200, 400], fill=(40, 40, 40))  # big list change
        buf2 = io.BytesIO()
        img2.save(buf2, format="JPEG", quality=90)
        f2 = Frame(buf2.getvalue(), time.monotonic())

        models = ModelManager({"fast_vision_model": "apple-vision", "strong_vision_model": "missing-model", "auto_enable_local_vlm": False})
        self.assertFalse(models.is_available())

        ns = f"ut-cross-{time.time_ns()}"
        loc_a = Locator("flow-A", ["en-US"], models, cold=True, enable_cross_flow_cache=True, global_namespace=ns)
        loc_a.remember("step-a-key", f1, (0.25, 0.125), global_key="app:back_btn")
        loc_a.commit()

        # Brand new flow B with a different step key and changed list content must hit cross_flow_cache!
        loc_b = Locator("flow-B", ["en-US"], models, cold=False, enable_cross_flow_cache=True, global_namespace=ns)
        hit = loc_b.cached_point("step-b-key", f2, global_key="app:back_btn")
        self.assertIsNotNone(hit)
        pt, via = hit
        self.assertEqual(via, "cross_flow_cache")
        self.assertEqual(loc_b.cross_flow_hits, 1)
        self.assertAlmostEqual(pt[0], 0.25, places=3)

        # Verify L3 escalation packs text + image/jpeg blocks cleanly for host LLM.
        blocks = _pack_action_result(
            {
                "ok": False,
                "needs_host_vision": {
                    "target": "gear icon",
                    "reason": "escalated",
                    "image_jpeg_b64": "QUJD",
                },
            }
        )
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["type"], "text")
        self.assertEqual(blocks[1]["type"], "image")
        self.assertEqual(blocks[1]["mimeType"], "image/jpeg")
        self.assertNotIn("image_jpeg_b64", blocks[0]["text"])

    def test_w3c_swipe_merge_and_macro_patch_replay(self):
        from ios_pilot.macros import build_patch_anchor

        srv = FakeWDAServer()
        mjpeg = FakeMJPEGServer()
        client = Client(srv.port, settings=DEFAULT_WDA_SETTINGS)
        stream = ScreenStream(mjpeg.port)
        try:
            client.connect()
            models = ModelManager({"fast_vision_model": "apple-vision", "strong_vision_model": "missing", "auto_enable_local_vlm": False})
            loc = Locator("macro-ut", ["en-US"], models, cold=True)
            engine = FlowEngine(
                udid="TEST-UDID-0002",
                client=client,
                screen=stream,
                locator=loc,
                window_size={"width": 393, "height": 852},
            )
            # Fixed multi-swipe batch must compile into ONE /actions call!
            before_reqs = len(srv.requests)
            res = engine.continuous_scroll(direction="up", count=4, stop_on_end=False)
            self.assertEqual(res["via"], "w3c_actions_chain")
            self.assertEqual(res["swipes"], 4)
            new_reqs = srv.requests[before_reqs:]
            self.assertEqual(len(new_reqs), 1)
            self.assertTrue(new_reqs[0][1].endswith("/actions"))

            # Verify compiled macro replays patch-anchored tap + merged W3C swipes with 0 OCR/VLM calls!
            frame = stream.fresh(max_age_ms=500.0)
            macro = {
                "name": "ut_macro",
                "steps": [
                    {"action": "tap", "target": "Btn", "point": [0.5, 0.5], "anchor": build_patch_anchor(frame, (0.5, 0.5))},
                    {"action": "swipe", "value": [[0.5, 0.8], [0.5, 0.2]], "duration": 0.3, "hold": 0.02},
                    {"action": "tap_xy", "value": [0.4, 0.4]},
                ],
            }
            events, mutated = engine.run_compiled_macro(macro)
            self.assertFalse(mutated)
            self.assertEqual(events[0]["via"], "macro_patch_hit")
            self.assertEqual(events[1]["via"], "w3c_actions")
            self.assertEqual(events[1]["merged"], 2)
            self.assertEqual(loc.ocr_fast_calls, 0)
        finally:
            client.close()
            stream.disconnect()
            srv.close()
            mjpeg.close()

    def test_pruned_tree_and_updater_semver(self):
        from ios_pilot.updater import is_newer, parse_semver

        self.assertEqual(parse_semver("v0.5.0"), (0, 5, 0))
        self.assertTrue(is_newer("v0.5.0", "0.4.0"))
        self.assertFalse(is_newer("v0.5.0", "0.5.0"))
        self.assertFalse(is_newer("0.4.9", "0.5.0"))

        srv = FakeWDAServer()
        client = Client(srv.port, settings=DEFAULT_WDA_SETTINGS)
        try:
            client.connect()
            # Single tap must now route through W3C /actions
            client.tap_xy(100, 200)
            self.assertTrue(any(p.endswith("/actions") for _, p in srv.requests))

            items = client.pruned_tree({"width": 390, "height": 844})
            self.assertEqual(len(items), 2)
            self.assertEqual(items[0]["text"], "Back")
            self.assertEqual(items[0]["id"], "nav.back")
            self.assertEqual(items[1]["text"], "gear.icon")
        finally:
            client.close()
            srv.close()

    def test_sync_index_lossless_ledger_and_zlib_roundtrip(self):
        import tempfile
        import zlib
        from ios_pilot.transfer import SyncIndex, file_sha256

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "sample.json"
            payload = (json.dumps({"hello": "world", "items": list(range(200))}) * 5).encode("utf-8")
            f.write_bytes(payload)
            digest = file_sha256(f)

            idx = SyncIndex("TEST-SYNC-UDID", "com.example.ut")
            idx.record("/tmp/sample.json", sha256=digest, size=len(payload), remote_mtime=1700000000.5)
            idx.save()

            idx2 = SyncIndex("TEST-SYNC-UDID", "com.example.ut")
            rec = idx2.get("/tmp/sample.json")
            self.assertIsNotNone(rec)
            self.assertEqual(rec["sha256"], digest)
            self.assertEqual(rec["size"], len(payload))
            idx2.remove("/tmp/sample.json")
            idx2.save()

            # Verify raw deflate (Apple COMPRESSION_ZLIB format) lossless compression ratio on JSON
            comp = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
            wire = comp.compress(payload) + comp.flush()
            self.assertLess(len(wire), len(payload) * 0.2)
            restored = zlib.decompress(wire, -zlib.MAX_WBITS)
            self.assertEqual(restored, payload)

    def test_concurrent_port_allocation_and_diagnostics(self):
        from concurrent.futures import ThreadPoolExecutor
        from ios_pilot.config import allocate_port_pair, release_port_pair
        from ios_pilot.diagnostics import classify_error

        udids = [f"CONCURRENT-DEV-{i:04d}" for i in range(8)]
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                pairs = list(pool.map(lambda u: allocate_port_pair(u, preferred_wda=18100, preferred_mjpeg=19100), udids))
            all_ports = [p for pair in pairs for p in pair]
            self.assertEqual(len(all_ports), 16)
            self.assertEqual(len(set(all_ports)), 16)  # Zero collisions under 8-way concurrency!
        finally:
            for u in udids:
                release_port_pair(u)

        d1 = classify_error('XCTDaemonErrorDomain Code=41 "Not authorized for performing UI testing actions."')
        self.assertIsNotNone(d1)
        self.assertEqual(d1.code, "DEVICE_LOCKED")
        self.assertFalse(d1.retryable)

        d2 = classify_error("Provisioning profile has expired (0xe8008015)")
        self.assertIsNotNone(d2)
        self.assertEqual(d2.code, "WDA_SIGNATURE_EXPIRED")
        self.assertFalse(d2.retryable)

        d3 = classify_error("Please enable Developer Mode in Settings")
        self.assertIsNotNone(d3)
        self.assertEqual(d3.code, "DEVELOPER_MODE_OFF")

    def test_vlm_startup_failure_no_deadlock_and_shared_refcount(self):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td) / "model"
            model_dir.mkdir(parents=True, exist_ok=True)
            fake_bin = model_dir / "llama-server"
            fake_bin.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            (model_dir / "TestVLM.gguf").write_bytes(b"gguf")
            (model_dir / "mmproj-test.gguf").write_bytes(b"mmproj")

            # Part A: Failed llama-server startup must raise cleanly and NEVER deadlock on self._lock!
            mgr = ModelManager({"strong_vision_model": "TestVLM", "auto_enable_local_vlm": True})
            outcome: dict[str, object] = {}

            def _run() -> None:
                try:
                    with mock.patch("ios_pilot.vision.find_asset_dir", return_value=model_dir), \
                         mock.patch("ios_pilot.vision.cache_subdir", return_value=model_dir), \
                         mock.patch("ios_pilot.vision._host_memory_gb", return_value=16.0):
                        mgr._resolve_server("TestVLM")
                except Exception as exc:
                    outcome["exc"] = exc

            th = threading.Thread(target=_run, daemon=True)
            th.start()
            th.join(timeout=4.0)
            self.assertFalse(th.is_alive(), "ModelManager._resolve_server deadlocked on startup failure!")
            self.assertIsInstance(outcome.get("exc"), RuntimeError)
            self.assertFalse(mgr.local_running)

            # Part B: Two ModelManagers sharing one live server must ref-count cleanly without killing peer.
            class _HealthHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok"}')

            hsrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
            hport = hsrv.server_address[1]
            hth = threading.Thread(target=hsrv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            hth.start()
            try:
                shared_meta = model_dir / "shared_server.json"
                # Seed a healthy shared server owned by a dummy live PID (use current PID, mock terminate_pid).
                import os as _os
                shared_meta.write_text(
                    json.dumps({"model": "TestVLM", "port": hport, "pid": _os.getpid(), "clients": {}}),
                    encoding="utf-8",
                )
                mgr_a = ModelManager({"strong_vision_model": "TestVLM", "auto_enable_local_vlm": True})
                mgr_b = ModelManager({"strong_vision_model": "TestVLM", "auto_enable_local_vlm": True})
                with mock.patch("ios_pilot.vision.find_asset_dir", return_value=model_dir), \
                     mock.patch("ios_pilot.vision.cache_subdir", return_value=model_dir), \
                     mock.patch("ios_pilot.vision._host_memory_gb", return_value=16.0), \
                     mock.patch.object(ModelManager, "_terminate_pid", return_value=True) as mock_kill:
                    self.assertEqual(mgr_a._resolve_server("TestVLM")[1], hport)
                    self.assertEqual(mgr_b._resolve_server("TestVLM")[1], hport)
                    self.assertTrue(mgr_a.local_running)
                    self.assertTrue(mgr_b.local_running)

                    # Closing A while B is still alive must NOT terminate the shared server or delete metadata!
                    self.assertFalse(mgr_a.close())
                    self.assertEqual(mock_kill.call_count, 0)
                    self.assertTrue(shared_meta.is_file())
                    self.assertTrue(mgr_b.local_running)

                    # Closing the last live client (B) must clean metadata and terminate server once.
                    self.assertTrue(mgr_b.close())
                    self.assertEqual(mock_kill.call_count, 1)
                    self.assertFalse(shared_meta.is_file())
            finally:
                hsrv.shutdown()
                hsrv.server_close()

    def test_tap_xy_no_blind_retry_on_500_only_404_405(self):
        from ios_pilot.wda import WDAError

        # Server returning HTTP 500 (e.g. locked screen Code=41) on /actions must NEVER trigger /wda/tap.
        class _FaultWDA:
            def __init__(self, actions_status: int):
                self.actions_status = actions_status
                self.paths: list[str] = []
                outer = self

                class H(http.server.BaseHTTPRequestHandler):
                    protocol_version = "HTTP/1.1"

                    def log_message(self, *args):
                        pass

                    def _reply(self, code: int, obj: dict):
                        body = json.dumps(obj).encode("utf-8")
                        self.send_response(code)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def do_POST(self):
                        ln = int(self.headers.get("Content-Length", "0"))
                        _ = self.rfile.read(ln) if ln else b""
                        outer.paths.append(self.path)
                        if self.path.endswith("/actions"):
                            self._reply(outer.actions_status, {"value": {"error": "unknown error", "message": "Code=41 locked"}})
                        else:
                            self._reply(200, {"value": {}})

                self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
                self.port = self.srv.server_address[1]
                threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

            def close(self):
                self.srv.shutdown()
                self.srv.server_close()

        fault500 = _FaultWDA(500)
        c500 = Client(fault500.port, session="sid-1")
        try:
            with self.assertRaises(WDAError):
                c500.tap_xy(100, 200)
            self.assertEqual(len([p for p in fault500.paths if p.endswith("/wda/tap")]), 0)
        finally:
            c500.close()
            fault500.close()

        fault404 = _FaultWDA(404)
        c404 = Client(fault404.port, session="sid-2")
        try:
            c404.tap_xy(100, 200)
            self.assertEqual(len([p for p in fault404.paths if p.endswith("/wda/tap")]), 1)
        finally:
            c404.close()
            fault404.close()

    def test_cli_init_runner_branching_and_usb_wifi_dedup(self):
        import argparse
        import tempfile
        from unittest import mock
        from ios_pilot import cli, mcp_server

        dup_devices = [
            {"udid": "00008110-AAAA1111", "connection_type": "USB", "device_id": 1},
            {"udid": "00008110-AAAA1111", "connection_type": "Network", "device_id": 2},
        ]

        async def _fake_list():
            return dup_devices

        async def _fake_runners(_udid: str):
            return ["com.auto.WebDriverAgentRunner.xctrunner"]

        saved_calls: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            fake_cfg = Path(td) / "config.json"

            def _fake_save(updates: dict):
                saved_calls.append(dict(updates))
                return fake_cfg

            with mock.patch("ios_pilot.cli.list_usb_devices", side_effect=_fake_list), \
                 mock.patch("ios_pilot.cli.discover_wda_runners", side_effect=_fake_runners), \
                 mock.patch("ios_pilot.cli.save_config", side_effect=_fake_save), \
                 mock.patch("ios_pilot.cli._emit"):
                # Case 1: explicit --runner without --connection MUST NOT be overwritten!
                ns1 = argparse.Namespace(udid=None, runner="com.explicit.WDA", connection=None, no_skill=True)
                cli.cmd_init(ns1)
                self.assertEqual(saved_calls[-1]["wda_bundle_id"], "com.explicit.WDA")
                self.assertEqual(saved_calls[-1]["default_udid"], "00008110-AAAA1111")

                # Case 2: --connection usb without --runner MUST still auto-discover WDA!
                ns2 = argparse.Namespace(udid=None, runner=None, connection="usb", no_skill=True)
                cli.cmd_init(ns2)
                self.assertEqual(saved_calls[-1]["connection"], "usb")
                self.assertEqual(saved_calls[-1]["wda_bundle_id"], "com.auto.WebDriverAgentRunner.xctrunner")

            # Case 3: MCP _resolve_udid deduplicates USB+Wi-Fi entries for a single physical phone.
            with mock.patch("ios_pilot.mcp_server.list_usb_devices", side_effect=_fake_list), \
                 mock.patch("ios_pilot.mcp_server.load_config", return_value={}):
                self.assertEqual(mcp_server._resolve_udid({}), "00008110-AAAA1111")

    def test_safety_guard_and_diagnostics_precision(self):
        from ios_pilot.diagnostics import classify_error

        # Normal UI words containing "allow" / "允许" must NEVER false-trigger permission guard.
        self.assertIsNone(check_guard(ocr_texts=["Halloween Sale", "Allowed Devices", "Allowance", "允许后台刷新"]))
        # Standalone paired alert buttons MUST trigger permission guard.
        hit_cn = check_guard(ocr_texts=["权限提醒", "允许", "不允许"])
        self.assertIsNotNone(hit_cn)
        self.assertEqual(hit_cn.category, "permission_prompt")
        hit_en = check_guard(ocr_texts=["Access", "Allow", "Don't Allow"])
        self.assertIsNotNone(hit_en)
        self.assertEqual(hit_en.category, "permission_prompt")

        # Diagnostics must not misclassify unrelated "pair" or "usb" errors.
        self.assertIsNone(classify_error("TimeoutError: remotepairing tunnel handshake timed out"))
        self.assertIsNone(classify_error("RuntimeError: allocate_port_pair failed"))
        self.assertIsNone(classify_error("ValueError: invalid usb_mode argument"))
        self.assertEqual(classify_error("InvalidHostID: device not paired").code, "DEVICE_UNTRUSTED")
        self.assertEqual(classify_error("UsbmuxError: broken pipe").code, "USB_OR_TRANSPORT_DISCONNECTED")

    def test_flow_l2_fallback_roi_single_ocr_and_macro_batch_recording(self):
        from unittest import mock
        from ios_pilot.macros import verify_patch_anchor

        srv = FakeWDAServer()
        mjpeg = FakeMJPEGServer()
        client = Client(srv.port, settings=DEFAULT_WDA_SETTINGS)
        stream = ScreenStream(mjpeg.port)
        try:
            client.connect()
            models = ModelManager({"fast_vision_model": "apple-vision", "strong_vision_model": "TestVLM"})
            loc = Locator("l2-ut", ["en-US"], models, cold=True)
            engine = FlowEngine(
                udid="TEST-UDID-L2",
                client=client,
                screen=stream,
                locator=loc,
                window_size={"width": 393, "height": 852},
                record_macro=True,
                guard_enabled=False,
            )

            # 1) Ordinary tap (no visual=True) when OCR misses & local VLM is ready MUST fall back to L2!
            with mock.patch.object(models, "is_available", return_value=True), \
                 mock.patch.object(loc, "ocr_lines", return_value=[]), \
                 mock.patch.object(loc, "ask_vlm", return_value=(0.42, 0.58)) as mock_vlm:
                pt, via, _ = engine.locate(0, "tap", "HiddenIcon", {}, timeout=0.05)
                self.assertEqual(via, "vlm_local")
                self.assertEqual(pt, (0.42, 0.58))
                self.assertEqual(mock_vlm.call_count, 1)

            # 2) ROI search runs ROI OCR once (not twice!) per pass.
            roi_calls = []

            def _fake_ocr(_frame, *, accurate=False, roi=None):
                roi_calls.append((accurate, roi))
                if roi == "top_bar":
                    return [("Save", 0.9, 0.08, 0.1, 0.03)]
                return []

            with mock.patch.object(loc, "ocr_lines", side_effect=_fake_ocr):
                pt2, via2, _ = engine.locate(1, "tap", "Save", {"roi": "top_bar"}, timeout=0.2)
                self.assertEqual(via2, "ocr_roi")
                self.assertEqual(len([r for _, r in roi_calls if r == "top_bar"]), 1)

            # 3) Macro recording must expand W3C batch steps & preserve deep_link bundle_id.
            engine.run_steps(
                [
                    {"batch": [{"tap_xy": [0.2, 0.3]}, {"tap_xy": [0.8, 0.7]}]},
                    {"deep_link": "myapp://detail", "bundle_id": "com.example.app"},
                ]
            )
            acts = [s["action"] for s in engine.recorded_steps]
            self.assertEqual(acts, ["tap_xy", "tap_xy", "deep_link"])
            self.assertEqual(engine.recorded_steps[-1].get("bundle_id"), "com.example.app")

            # 4) Corrupted macro patch anchor must return (False, 999.0), never crash.
            f = stream.fresh(max_age_ms=500.0)
            ok, dist = verify_patch_anchor(f, {"size": list(f.size), "point": [0.5, 0.5], "region": "!!!bad!!!"})
            self.assertFalse(ok)
            self.assertEqual(dist, 999.0)
        finally:
            client.close()
            stream.disconnect()
            srv.close()
            mjpeg.close()

    def test_daemon_transfer_activity_housekeeping_idempotent_sleep_and_leases(self):
        import asyncio
        import tempfile
        from unittest import mock
        from ios_pilot.config import CACHE_DIR, allocate_port_pair, release_port_pair
        from ios_pilot.daemon import DeviceDaemon
        from ios_pilot.transfer import pull_sandbox_path

        # 1) Port lease ownership check: another live PID's lease must not be deleted by release_port_pair.
        udid = "TEST-LEASE-OWN-01"
        allocate_port_pair(udid, preferred_wda=18250, preferred_mjpeg=19250)
        leases_path = CACHE_DIR / "port_leases.json"
        try:
            data = json.loads(leases_path.read_text(encoding="utf-8"))
            data[udid]["pid"] = 1  # launchd PID 1 is always alive and != current PID
            leases_path.write_text(json.dumps(data), encoding="utf-8")
            release_port_pair(udid)
            after = json.loads(leases_path.read_text(encoding="utf-8"))
            self.assertIn(udid, after)
        finally:
            release_port_pair(udid, force=True)

        # 2) MCP power_sleep(shutdown=True) on stopped daemon must be idempotent (not isError).
        with mock.patch("ios_pilot.mcp_server._resolve_udid", return_value="STOPPED-DEV-0001"), \
             mock.patch("ios_pilot.mcp_server.rpc", side_effect=FileNotFoundError("no sock")):
            resp = handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "power_sleep", "arguments": {"shutdown": True}},
                }
            )
            self.assertFalse(resp["result"]["isError"])
            body = json.loads(resp["result"]["content"][0]["text"])
            self.assertTrue(body["already_stopped"])

        # 3) Daemon transfer refreshes last_activity & housekeeping lock yields to user commands.
        async def _check_daemon():
            d = DeviceDaemon("TEST-DAEMON-0001")
            d.last_activity = 0.0

            async def _fake_transfer(_u, _t, _p, sandbox_pool=None):
                self.assertEqual(d._active_transfers, 1)
                return {"ok": True}

            with mock.patch("ios_pilot.daemon.perform_transfer", side_effect=_fake_transfer):
                res = await d.dispatch({"op": "transfer", "params": {"action": "list"}})
                self.assertTrue(res["ok"])
                self.assertEqual(d._active_transfers, 0)
                self.assertGreater(d.last_activity, 0.0)

            # Housekeeping holding busy briefly must NOT cause user command to fail with busy error.
            d._housekeeping = True
            await d.busy.acquire()

            async def _release_soon():
                await asyncio.sleep(0.05)
                d._housekeeping = False
                d.busy.release()

            rel_task = asyncio.create_task(_release_soon())
            res2 = await d.dispatch({"op": "list_macros"})
            await rel_task
            self.assertIn("macros", res2)

            # Non-housekeeping busy must still reject concurrent user command immediately.
            await d.busy.acquire()
            try:
                with self.assertRaises(RuntimeError):
                    await d.dispatch({"op": "list_macros"})
            finally:
                d.busy.release()

            # 4) In-place incremental dir pull cleans up .tmp file on exception.
            with tempfile.TemporaryDirectory() as td:
                dst = Path(td) / "out"
                dst.mkdir()

                class _BrokenHouse:
                    async def stat(self, p: str):
                        if p == "/Documents":
                            return {"st_ifmt": "S_IFDIR", "st_size": 0, "st_mtime": 0}
                        return {"st_ifmt": "S_IFREG", "st_size": 100, "st_mtime": 1.0}

                    async def listdir(self, _p: str):
                        return ["bad.bin"]

                    async def pull(self, _remote: str, local_path: str, progress_bar: bool = False):
                        Path(local_path).write_bytes(b"partial")
                        raise OSError("cable unplugged")

                with self.assertRaises(OSError):
                    await pull_sandbox_path(_BrokenHouse(), "/Documents", dst, incremental=True)
                self.assertEqual(list(dst.iterdir()), [])

            # 5) DebugBridgeClient.ensure_forwarded cleans up forwarder & task on failure/timeout.
            from ios_pilot.app_bridge import DebugBridgeClient

            stopped = []
            cancelled = []

            class _StuckForwarder:
                def __init__(self, udid, remote_port, local_port, ready_event, usbmux_connection_type="USB"):
                    self._ready = ready_event

                async def start(self, _host: str):
                    try:
                        await asyncio.sleep(60.0)
                    except asyncio.CancelledError:
                        cancelled.append(True)
                        raise

                def stop(self):
                    stopped.append(True)

            client = DebugBridgeClient("TEST-BRIDGE-01", device_port=9200)
            orig_wait = asyncio.wait

            async def _fast_wait(fs, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
                return await orig_wait(fs, timeout=0.05, return_when=return_when)

            with mock.patch("pymobiledevice3.tcp_forwarder.UsbmuxTcpForwarder", _StuckForwarder), \
                 mock.patch("ios_pilot.app_bridge.asyncio.wait", side_effect=_fast_wait):
                with self.assertRaises(RuntimeError):
                    await client.ensure_forwarded()
            self.assertEqual(len(stopped), 1)
            self.assertEqual(len(cancelled), 1)
            self.assertIsNone(client._task)
            self.assertIsNone(client.local_port)

        asyncio.run(_check_daemon())

    def test_v103_empty_model_dir_no_shadowing_cjk_ocr_guard_w3c_swipe_and_lockfree_shutdown(self):
        import asyncio
        import tempfile
        from unittest import mock
        from ios_pilot import config as cfg_mod
        from ios_pilot.daemon import DeviceDaemon
        from ios_pilot.frames import needs_accurate_ocr
        from ios_pilot.vision import _find_local_llama_assets

        # 1) Empty primary CACHE_DIR/model with vlm.lock MUST NOT shadow real weights in LEGACY_CACHE_DIR/model!
        with tempfile.TemporaryDirectory() as td:
            primary_root = Path(td) / "ios-pilot"
            legacy_root = Path(td) / "ios-qa"
            (primary_root / "model").mkdir(parents=True)
            (primary_root / "model" / "vlm.lock").write_text("", encoding="utf-8")
            (legacy_root / "model").mkdir(parents=True)
            (legacy_root / "model" / "DemoVLM.gguf").write_bytes(b"gguf")
            (legacy_root / "model" / "mmproj-demo.gguf").write_bytes(b"mmproj")
            bin_path = legacy_root / "model" / "llama-server"
            bin_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            bin_path.chmod(0o755)

            with mock.patch.object(cfg_mod, "CACHE_DIR", primary_root), \
                 mock.patch.object(cfg_mod, "LEGACY_CACHE_DIR", legacy_root):
                self.assertEqual(cfg_mod.find_asset_dir("model"), legacy_root / "model")
                assets = _find_local_llama_assets("DemoVLM")
                self.assertIsNotNone(assets)
                self.assertEqual(assets[1], legacy_root / "model" / "DemoVLM.gguf")

        # 2) CJK OCR auto-accurate routing: non-ASCII targets -> Accurate; pure ASCII -> Fast; full-screen CJK -> Accurate.
        self.assertTrue(needs_accurate_ocr(["zh-Hans", "en-US"], ["通用"]))
        self.assertFalse(needs_accurate_ocr(["zh-Hans", "en-US"], ["Settings"]))
        self.assertTrue(needs_accurate_ocr(["zh-Hans", "en-US"], None))
        self.assertFalse(needs_accurate_ocr(["en-US"], None))

        # 3) WDA Client.swipe_xy uses W3C /actions, and active_bundle TTL caches & invalidates on POST.
        srv = FakeWDAServer()
        mjpeg = FakeMJPEGServer()
        client = Client(srv.port, settings=DEFAULT_WDA_SETTINGS)
        stream = ScreenStream(mjpeg.port)
        try:
            client.connect()
            before_app_reqs = len([1 for m, p in srv.requests if p.endswith("/activeAppInfo")])
            self.assertEqual(client.active_bundle(ttl_sec=1.0), "com.apple.Preferences")
            self.assertEqual(client.active_bundle(ttl_sec=1.0), "com.apple.Preferences")
            after_cached = len([1 for m, p in srv.requests if p.endswith("/activeAppInfo")])
            self.assertEqual(after_cached - before_app_reqs, 1)  # Second call hit TTL cache!

            # Swipe via W3C /actions must invalidate active_bundle cache
            before_actions = len([1 for m, p in srv.requests if p.endswith("/actions")])
            client.swipe_xy(100, 600, 100, 200, duration=0.25)
            after_actions = len([1 for m, p in srv.requests if p.endswith("/actions")])
            self.assertEqual(after_actions - before_actions, 1)
            self.assertEqual(client.active_bundle(ttl_sec=1.0), "com.apple.Preferences")
            after_invalidated = len([1 for m, p in srv.requests if p.endswith("/activeAppInfo")])
            self.assertEqual(after_invalidated - after_cached, 1)

            # 4) Pure text assert_text miss must NOT invoke local VLM even when l2_ready=True!
            models = ModelManager({"fast_vision_model": "apple-vision", "strong_vision_model": "TestVLM"})
            loc = Locator("v103-ut", ["zh-Hans", "en-US"], models, cold=True)
            engine = FlowEngine(
                udid="TEST-UDID-V103",
                client=client,
                screen=stream,
                locator=loc,
                window_size={"width": 393, "height": 852},
                guard_enabled=True,
            )
            with mock.patch.object(models, "is_available", return_value=True), \
                 mock.patch.object(loc, "ocr_lines", return_value=[("设置", 0.5, 0.1, 0.2, 0.05)]), \
                 mock.patch.object(loc, "ask_vlm") as mock_vlm:
                with self.assertRaises(TimeoutError):
                    engine.locate(0, "assert_text", "不存在的文字", {}, timeout=0.05)
                self.assertEqual(mock_vlm.call_count, 0)

            # 5) locate() with expected_app must fetch active_bundle and trigger foreground_mismatch guard!
            with mock.patch.object(loc, "ocr_lines", return_value=[("设置", 0.5, 0.1, 0.2, 0.05)]):
                with self.assertRaises(GuardPausedError) as ctx:
                    engine.locate(0, "tap", "设置", {"expected_app": "com.example.other"}, timeout=0.2)
                self.assertEqual(ctx.exception.hit.category, "foreground_mismatch")
        finally:
            client.close()
            stream.disconnect()
            srv.close()
            mjpeg.close()

        # 6) power_sleep(shutdown=True) bypasses busy lock immediately (no deadlock/refusal on hung ops).
        async def _check_lockfree_shutdown():
            d = DeviceDaemon("TEST-SHUTDOWN-01")
            await d.busy.acquire()
            try:
                res = await d.dispatch({"op": "power_sleep", "deep": False, "shutdown": True})
                self.assertTrue(res["shutting_down"])
                self.assertTrue(d.stop_event.is_set())
            finally:
                d.busy.release()

        asyncio.run(_check_lockfree_shutdown())


if __name__ == "__main__":
    unittest.main()
