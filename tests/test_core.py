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


if __name__ == "__main__":
    unittest.main()
