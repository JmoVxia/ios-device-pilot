"""Universal flow executor with event-driven step chaining, safety guardrails,
batch actions, continuous local scrolling, and dynamic external adapters.

Zero project-specific logic lives in this module.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import math
from pathlib import Path
import re
import time
from typing import Any

from ios_pilot.frames import Frame, ScreenStream, crop_region, needs_accurate_ocr, thumb_delta
from ios_pilot.macros import build_patch_anchor, verify_patch_anchor
from ios_pilot.safety import GuardHit, check_guard
from ios_pilot.vision import Locator, normalized_text, stable_digest
from ios_pilot.wda import Client, WDAError

# Bilingual action aliases mapped to canonical action names.
ACTION_ALIASES: dict[str, str] = {
    "打开": "launch",
    "launch": "launch",
    "切换": "activate",
    "activate": "activate",
    "前台": "foreground",
    "foreground": "foreground",
    "网址": "url",
    "url": "url",
    "点按": "tap_xy",
    "tap_xy": "tap_xy",
    "点击": "tap",
    "tap": "tap",
    "长按": "long_press",
    "long_press": "long_press",
    "输入": "type",
    "type": "type",
    "滑动": "swipe",
    "swipe": "swipe",
    "连续滑动": "continuous_scroll",
    "continuous_scroll": "continuous_scroll",
    "scroll": "continuous_scroll",
    "批动作": "batch",
    "batch": "batch",
    "等待稳定": "wait_settled",
    "wait_settled": "wait_settled",
    "等待出现": "wait_for",
    "wait_for": "wait_for",
    "等待": "wait",
    "wait": "wait",
    "确认": "assert_text",
    "assert_text": "assert_text",
    "视觉断言": "assert_visual",
    "assert_visual": "assert_visual",
    "按键": "button",
    "button": "button",
    "主屏幕": "home",
    "home": "home",
    "控制中心": "control_center",
    "control_center": "control_center",
    "控件": "element",
    "element": "element",
    "截图": "screenshot",
    "screenshot": "screenshot",
    "取证": "checkpoint",
    "checkpoint": "checkpoint",
    "推文件": "push_file",
    "push_file": "push_file",
    "拉文件": "pull_file",
    "pull_file": "pull_file",
    "装包": "install_app",
    "install_app": "install_app",
    "直达路由": "debug_route",
    "debug_route": "debug_route",
    "读取状态": "debug_state",
    "debug_state": "debug_state",
    "重置状态": "debug_reset",
    "debug_reset": "debug_reset",
    "注入状态": "debug_seed",
    "debug_seed": "debug_seed",
    "深链": "deep_link",
    "deep_link": "deep_link",
}

KNOWN_KEYS = set(ACTION_ALIASES.keys())


class GuardPausedError(RuntimeError):
    """Raised when a safety guardrail halts autonomous continuous execution."""

    def __init__(self, hit: GuardHit, *, step_index: int, ocr_lines: list[dict[str, Any]], active_bundle: str | None):
        super().__init__(f"Paused by safety guard ({hit.category}): {hit.reason}")
        self.hit = hit
        self.step_index = step_index
        self.ocr_lines = ocr_lines
        self.active_bundle = active_bundle


class NeedsHostVisionError(RuntimeError):
    """Raised when L0/L1/L2 local tiers cannot resolve a visual target and L3 host LLM should take over."""

    def __init__(
        self,
        *,
        target: str,
        reason: str,
        frame: Frame,
        step_index: int,
        ocr_lines: list[dict[str, Any]],
        active_bundle: str | None = None,
    ):
        super().__init__(f"Needs host vision (L3) for '{target}': {reason}")
        self.target = target
        self.reason = reason
        self.frame = frame
        self.step_index = step_index
        self.ocr_lines = ocr_lines
        self.active_bundle = active_bundle


def normalize_point(xy: Any) -> tuple[float, float]:
    if not isinstance(xy, (list, tuple)) or len(xy) != 2:
        raise ValueError(f"Normalized point must be [x, y] in [0, 1], got {xy!r}")
    x, y = float(xy[0]), float(xy[1])
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise ValueError(f"Point out of [0, 1] range: ({x}, {y})")
    return (x, y)


def parse_step(row: Any) -> tuple[str, Any, dict[str, Any]]:
    if isinstance(row, str):
        head, _, tail = row.partition(" ")
        row = {head.strip(): tail.strip()}
    if not isinstance(row, dict):
        raise ValueError(f"Step must be string or dict, got {type(row).__name__}")

    if "action" in row and row["action"] in ACTION_ALIASES:
        canonical = ACTION_ALIASES[row["action"]]
        val = row.get("value", row.get("target", row.get("point", row.get("text"))))
        return canonical, val, row

    matched = set(row.keys()) & KNOWN_KEYS
    if len(matched) != 1:
        raise ValueError(f"Step must specify exactly one action key, got keys={list(row.keys())}")
    raw_key = matched.pop()
    return ACTION_ALIASES[raw_key], row[raw_key], row


def load_external_adapter(adapter_path: str | Path, out: Path | None, udid: str, spec: dict[str, Any]) -> Any:
    path = Path(adapter_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"External adapter not found: {path}")
    module_name = f"ios_pilot_ext_adapter_{abs(hash(str(path)))}"
    mod_spec = importlib.util.spec_from_file_location(module_name, str(path))
    if mod_spec is None or mod_spec.loader is None:
        raise ImportError(f"Cannot load external adapter from {path}")
    module = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(module)

    if hasattr(module, "create_adapter"):
        return module.create_adapter(out=out, device=udid, spec=spec)
    for cls_name in ("Adapter", "Archive"):
        if hasattr(module, cls_name):
            return getattr(module, cls_name)(out, udid, spec)
    raise ValueError(f"Adapter module {path} must define create_adapter(out, device, spec) or class Adapter")


def _eventually(check: Any, timeout: float, label: str, interval: float = 0.08) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        res = check()
        if res:
            return res
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {label}")
        time.sleep(interval)


class FlowEngine:
    """Executes single actions, action batches, continuous scrolls, and full flows
    on top of a hot WDA Client and lazy ScreenStream.
    """

    def __init__(
        self,
        *,
        udid: str,
        client: Client,
        screen: ScreenStream,
        locator: Locator,
        window_size: dict[str, int],
        transfer_cb: Any = None,
        bridge_cb: Any = None,
        out_dir: Path | None = None,
        adapter: Any = None,
        guard_enabled: bool = True,
        host_vision_fallback: bool = False,
        record_macro: bool = False,
    ):
        self.udid = udid
        self.c = client
        self.screen = screen
        self.loc = locator
        self.size = dict(window_size)
        self.transfer_cb = transfer_cb
        self.bridge_cb = bridge_cb
        self.out = out_dir
        self.adapter = adapter
        self.guard_enabled = guard_enabled
        self.host_vision_fallback = host_vision_fallback
        self.record_macro = record_macro
        self.recorded_steps: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.actions_executed = 0
        self.self_heals = 0

    def active_bundle(self, *, fresh: bool = False) -> str:
        return self.c.active_bundle(ttl_sec=0.0 if fresh else 0.5)

    def to_px(self, pos: tuple[float, float]) -> dict[str, int]:
        x, y = normalize_point(pos)
        return {
            "x": round(x * (self.size["width"] - 1)),
            "y": round(y * (self.size["height"] - 1)),
        }

    def _sync_orientation(self, frame: Frame) -> None:
        if (self.size["width"] > self.size["height"]) != (frame.size[0] > frame.size[1]):
            self.size = self.c.get("/window/size", scoped=False)

    def swipe_once(
        self,
        start: Any,
        end: Any,
        *,
        duration: float = 0.42,
        hold: float = 0.04,
        press: float = 0.03,
    ) -> None:
        if not 0 < duration <= 60 or not 0 <= hold <= 5:
            raise ValueError("Invalid swipe duration or hold")
        a, b = self.to_px(normalize_point(start)), self.to_px(normalize_point(end))
        dist = math.hypot(b["x"] - a["x"], b["y"] - a["y"])
        if dist <= 1e-3:
            raise ValueError("Swipe start and end points coincide")
        self.c.swipe_xy(
            a["x"],
            a["y"],
            b["x"],
            b["y"],
            duration=duration,
            press_duration=press,
            hold_duration=hold,
            timeout=duration + hold + 8.0,
        )
        self.actions_executed += 1

    def continuous_scroll(
        self,
        *,
        direction: str = "up",
        start: Any = None,
        end: Any = None,
        count: int = 5,
        duration: float = 0.42,
        interval: float = 0.02,
        hold: float = 0.03,
        stop_on_end: bool = True,
        end_delta: float = 0.9,
        guard: bool = False,
        expected_bundle: str | None = None,
    ) -> dict[str, Any]:
        """High-speed local continuous scroll with <5ms RAM-frame bottom detection (0 VLM tokens)."""
        presets = {
            "up": ([0.5, 0.78], [0.5, 0.24]),
            "down": ([0.5, 0.26], [0.5, 0.78]),
            "left": ([0.82, 0.5], [0.18, 0.5]),
            "right": ([0.18, 0.5], [0.82, 0.5]),
        }
        if start is None or end is None:
            if direction not in presets:
                raise ValueError(f"Unknown scroll direction: {direction}")
            start, end = presets[direction]

        swipes_done = 0
        reached_end = False
        stale_streak = 0
        deltas: list[float] = []
        total_swipes = max(1, min(int(count), 60))

        # Tier 2 ultra-fast path: compile fixed multi-swipe chains into ONE W3C /actions HTTP call!
        if not stop_on_end and not guard and total_swipes >= 2:
            a, b = self.to_px(normalize_point(start)), self.to_px(normalize_point(end))
            move_ms = max(40, round(duration * 1000))
            hold_ms = max(0, round(hold * 1000))
            gap_ms = max(15, round(interval * 1000))
            pointer_ops: list[dict[str, Any]] = []
            for _ in range(total_swipes):
                pointer_ops.extend(
                    [
                        {"type": "pointerMove", "duration": 0, "x": a["x"], "y": a["y"]},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pause", "duration": 25},
                        {"type": "pointerMove", "duration": move_ms, "x": b["x"], "y": b["y"]},
                        {"type": "pause", "duration": hold_ms},
                        {"type": "pointerUp", "button": 0},
                        {"type": "pause", "duration": gap_ms},
                    ]
                )
            est_sec = total_swipes * (duration + hold + interval + 0.05) + 8.0
            self.c.actions(pointer_ops, timeout=est_sec)
            self.actions_executed += total_swipes
            return {
                "swipes": total_swipes,
                "reached_end": False,
                "deltas": [],
                "via": "w3c_actions_chain",
            }

        prev_thumb = self.screen.fresh(max_age_ms=150.0).thumb if stop_on_end else None

        for _ in range(total_swipes):
            self.swipe_once(start, end, duration=duration, hold=hold, press=0.03)
            swipes_done += 1
            if interval > 0:
                time.sleep(interval)

            if stop_on_end or guard:
                cur = self.screen.fresh(max_age_ms=120.0)
                if prev_thumb is not None:
                    d = round(thumb_delta(prev_thumb, cur.thumb), 2)
                    deltas.append(d)
                    if d <= end_delta:
                        stale_streak += 1
                        if stale_streak >= 2:
                            reached_end = True
                            break
                    else:
                        stale_streak = 0
                prev_thumb = cur.thumb

                if guard and expected_bundle:
                    active = self.active_bundle()
                    if active != expected_bundle:
                        lines = self.loc.ocr_lines(cur, accurate=needs_accurate_ocr(self.loc.languages))
                        hit = check_guard(
                            ocr_texts=[t for t, *_ in lines],
                            active_bundle=active,
                            expected_bundle=expected_bundle,
                        )
                        if hit:
                            raise GuardPausedError(
                                hit,
                                step_index=swipes_done,
                                ocr_lines=[{"text": t, "x": round(x, 4), "y": round(y, 4)} for t, x, y, _, _ in lines],
                                active_bundle=active,
                            )

        return {
            "swipes": swipes_done,
            "reached_end": reached_end,
            "deltas": deltas,
        }

    def find_element_by_id(self, acc_id: str) -> tuple[float, float] | None:
        try:
            elem = self.c.post("/element", {"using": "accessibility id", "value": acc_id}, timeout=4.0)
            eid = elem.get("ELEMENT") or elem.get("element-6066-11e4-a52e-4f735466cecf")
            if not eid:
                return None
            prefix = "/element/" + eid
            if not self.c.get(prefix + "/displayed") or not self.c.get(prefix + "/enabled"):
                return None
            r = self.c.get(prefix + "/rect")
            if min(r["width"], r["height"]) <= 0:
                return None
            return normalize_point(
                (
                    (r["x"] + r["width"] / 2.0) / self.size["width"],
                    (r["y"] + r["height"] / 2.0) / self.size["height"],
                )
            )
        except WDAError as exc:
            if "HTTP 404" not in str(exc):
                raise
            return None

    def find_in_pruned_tree(self, labels: list[str], *, contains: bool = False) -> tuple[float, float] | None:
        """L1.5: Locate icon-only buttons / native labels via fast pruned accessibility tree (0 VLM tokens)."""
        try:
            items = self.c.pruned_tree(self.size, max_elements=120, timeout=3.5)
        except WDAError:
            return None
        wanted = [normalized_text(v) for v in labels if normalized_text(v)]
        if not wanted:
            return None
        for item in items:
            hay = normalized_text(item.get("text", ""))
            hay_id = normalized_text(item.get("id", ""))
            if any(
                (t in hay or t in hay_id) if contains else (t == hay or t == hay_id)
                for t in wanted
            ):
                return normalize_point((item["x"], item["y"]))
        return None

    def _run_guard_if_needed(
        self,
        frame: Frame,
        *,
        step_index: int,
        row: dict[str, Any],
        ocr_lines: list[tuple[str, float, float, float, float]] | None = None,
        active_bundle: str | None = None,
    ) -> None:
        if not self.guard_enabled or row.get("allow_guard") or row.get("允许弹窗"):
            return
        expected_app = row.get("应用") or row.get("app") or row.get("expected_app")
        allow_sys = bool(
            row.get("allow_system_prompts")
            or expected_app == "com.apple.springboard"
            or row.get("同时可见")
        )
        allow_dest = bool(row.get("allow_destructive"))
        if expected_app and active_bundle is None:
            active_bundle = self.active_bundle()
        lines = (
            ocr_lines
            if ocr_lines is not None
            else self.loc.ocr_lines(frame, accurate=needs_accurate_ocr(self.loc.languages))
        )
        hit = check_guard(
            ocr_texts=[t for t, *_ in lines],
            active_bundle=active_bundle,
            expected_bundle=expected_app,
            allow_system_prompts=allow_sys,
            allow_destructive=allow_dest,
        )
        if hit is not None:
            raise GuardPausedError(
                hit,
                step_index=step_index,
                ocr_lines=[{"text": t, "x": round(x, 4), "y": round(y, 4)} for t, x, y, _, _ in lines],
                active_bundle=active_bundle,
            )

    def locate(
        self,
        idx: int,
        action: str,
        value: Any,
        row: dict[str, Any],
        timeout: float,
    ) -> tuple[tuple[float, float], str, Frame]:
        ext_ctx = getattr(self.adapter, "cache_context", None) if self.adapter else None
        expected_app = row.get("应用") or row.get("app") or ""
        acc_id = row.get("标识") or row.get("accessibility_id")
        cache_key = stable_digest([idx, action, value, expected_app, acc_id, ext_ctx])
        labels = [value] if isinstance(value, str) else list(value or [])
        if not labels or not all(isinstance(x, str) and x for x in labels):
            raise ValueError(f"Action '{action}' requires a non-empty target description or text list")
        global_key = stable_digest([expected_app, labels, acc_id]) if action in ("tap", "long_press") else None

        is_visual_assert = action == "assert_visual"
        is_text_assert = action in ("assert_text", "wait_for")
        deadline = time.monotonic() + timeout
        found: tuple[float, float] | None = None
        via = "ocr_fast"
        l2_ready = self.loc.models.is_available()

        while True:
            frame = self.screen.fresh(max_age_ms=120.0)
            self._sync_orientation(frame)

            # L0a/L0b: Dual-layer feature-verified cache (0ms, 0 tokens)
            if not is_visual_assert and not row.get("no_cache"):
                cached = self.loc.cached_point(cache_key, frame, global_key=global_key)
                if cached is not None:
                    point, cache_via = cached
                    return point, cache_via, frame

            before = time.monotonic()
            ocr_lines_for_guard: list[tuple[str, float, float, float, float]] | None = None

            if is_visual_assert:
                if l2_ready:
                    ok = self.loc.ask_vlm(frame, labels[0], strong=True, assertion=True)
                    if ok:
                        return (0.5, 0.5), "vlm_local", frame
                    if time.monotonic() < deadline:
                        time.sleep(0.12)
                        continue
                if self.host_vision_fallback:
                    ocr_raw = self.loc.ocr_lines(frame, accurate=False)
                    raise NeedsHostVisionError(
                        target=labels[0],
                        reason="Local VLM unavailable or assertion uncertain; escalated to host LLM (L3)",
                        frame=frame,
                        step_index=idx + 1,
                        ocr_lines=[{"text": t, "x": round(x, 4), "y": round(y, 4)} for t, x, y, _, _ in ocr_raw],
                    )
                raise ValueError(f"Visual assertion failed: {labels[0]}")

            # L1: Native Apple Vision OCR (skip OCR when caller explicitly requests visual/VLM grounding)
            roi = row.get("roi") or row.get("区域")
            force_visual = bool(row.get("复杂定位") or row.get("visual"))
            is_final_pass = time.monotonic() >= deadline
            if not force_visual and (self.loc.models.fast == "apple-vision" or is_text_assert):
                # Only escalate to heavier Accurate OCR on the final pass (or explicit accurate=True)
                # so polling loops stay ultra-lightweight (~18ms Fast OCR).
                found, ocr_lines = self.loc.search_text_with_lines(
                    frame,
                    labels,
                    contains=is_text_assert or bool(row.get("contains")),
                    allow_accurate_fallback=is_final_pass or bool(row.get("accurate")),
                    roi=roi,
                )
                # Reuse OCR lines for safety guard only when full-screen OCR was run AND matches CJK accuracy needs.
                cjk_guard_ok = not needs_accurate_ocr(self.loc.languages) or needs_accurate_ocr(self.loc.languages, labels) or is_final_pass or bool(row.get("accurate"))
                ocr_lines_for_guard = ocr_lines if (roi is None and cjk_guard_ok) else None
                via = "ocr_roi" if roi is not None else "ocr"
            elif not force_visual and self.loc.models.is_available(self.loc.models.fast):
                found = self.loc.ask_vlm(frame, labels[0], strong=False)
                via = "vlm_fast"

            # Optional Accessibility ID fallback
            if not found and acc_id:
                found = self.find_element_by_id(acc_id)
                via = "accessibility_id"

            # L1.5: Fast pruned accessibility tree fallback (catches icon-only buttons with 0 VLM tokens!)
            if not found and not force_visual and not is_text_assert and is_final_pass:
                found = self.find_in_pruned_tree(labels, contains=bool(row.get("contains")))
                if found:
                    via = "pruned_tree"

            # L2: Local VLM fallback on timeout or explicit visual grounding (0 cloud tokens).
            # Pure text assertions (assert_text/wait_for) stay OCR-only unless visual=True to avoid
            # cold-starting 2GB local VLM just to verify absent text!
            if not found and (is_final_pass or force_visual):
                allow_local_vlm = l2_ready and not bool(row.get("no_vlm")) and (not is_text_assert or force_visual)
                if allow_local_vlm:
                    if is_text_assert:
                        if self.loc.ask_vlm(frame, f"Clearly visible: {labels[0]}", strong=True, assertion=True):
                            found, via = (0.5, 0.5), "vlm_local"
                    else:
                        found = self.loc.ask_vlm(frame, labels[0], strong=True)
                        via = "vlm_local"
                if not found:
                    # Before escalating or failing, check if a guard prompt blocked the screen!
                    self._run_guard_if_needed(frame, step_index=idx + 1, row=row, ocr_lines=ocr_lines_for_guard)
                    if self.host_vision_fallback:
                        ocr_raw = (
                            ocr_lines_for_guard
                            if ocr_lines_for_guard is not None
                            else self.loc.ocr_lines(frame, accurate=needs_accurate_ocr(self.loc.languages))
                        )
                        reason = (
                            "Local VLM did not locate target; escalated to host LLM (L3)"
                            if allow_local_vlm
                            else (
                                "Text assertion not matched by OCR; escalated to host LLM (L3)"
                                if is_text_assert
                                else "Local VLM not installed on this host; escalated to host LLM (L3)"
                            )
                        )
                        raise NeedsHostVisionError(
                            target=labels[0],
                            reason=reason,
                            frame=frame,
                            step_index=idx + 1,
                            ocr_lines=[{"text": t, "x": round(x, 4), "y": round(y, 4)} for t, x, y, _, _ in ocr_raw],
                            active_bundle=expected_app or None,
                        )
                    raise TimeoutError(f"Target not found within {timeout}s: {labels[0]}")

            if found is not None:
                # Safety guard check using already-computed OCR (0 extra frame cost)
                self._run_guard_if_needed(frame, step_index=idx + 1, row=row, ocr_lines=ocr_lines_for_guard)

                # Anti-drift check ONLY if localization took > 200ms (uses <10ms RAM frame, zero new TCP!)
                if action in ("tap", "long_press") and (time.monotonic() - before) > 0.20:
                    current = self.screen.fresh(max_age_ms=80.0)
                    if (
                        thumb_delta(frame.thumb, current.thumb) > 2.2
                        or thumb_delta(crop_region(frame.image, *found), crop_region(current.image, *found)) > 4.2
                    ):
                        if time.monotonic() >= deadline:
                            raise RuntimeError(f"Screen drifted during locate for '{labels[0]}'; tap aborted.")
                        continue

                self.loc.remember(cache_key, frame, found, global_key=global_key)
                return found, via, frame

            # Check guard before sleeping so unexpected permission prompts pause immediately
            self._run_guard_if_needed(frame, step_index=idx + 1, row=row, ocr_lines=ocr_lines_for_guard)
            time.sleep(0.08)

    def _try_w3c_pointer_batch(self, sub_steps: list[tuple[str, Any, dict[str, Any]]]) -> bool:
        """Compile pure coordinate tap/swipe/wait chains into a SINGLE W3C /actions HTTP call."""
        if len(sub_steps) < 2:
            return False
        if not all(act in ("tap_xy", "swipe", "wait") for act, _, _ in sub_steps):
            return False
        pointer_ops: list[dict[str, Any]] = []
        total_ms = 0
        touch_count = 0
        for act, val, row in sub_steps:
            if act == "wait":
                ms = max(0, round(float(val) * 1000))
                pointer_ops.append({"type": "pause", "duration": ms})
                total_ms += ms
            elif act == "tap_xy":
                px = self.to_px(normalize_point(val))
                pointer_ops.extend(
                    [
                        {"type": "pointerMove", "duration": 0, "x": px["x"], "y": px["y"]},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pause", "duration": 30},
                        {"type": "pointerUp", "button": 0},
                        {"type": "pause", "duration": 40},
                    ]
                )
                total_ms += 70
                touch_count += 1
            elif act == "swipe":
                start, end = val
                a, b = self.to_px(normalize_point(start)), self.to_px(normalize_point(end))
                dur_ms = max(40, round(float(row.get("秒", row.get("duration", 0.42))) * 1000))
                hold_ms = max(0, round(float(row.get("收尾停留", row.get("hold", 0.04))) * 1000))
                pointer_ops.extend(
                    [
                        {"type": "pointerMove", "duration": 0, "x": a["x"], "y": a["y"]},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pause", "duration": 25},
                        {"type": "pointerMove", "duration": dur_ms, "x": b["x"], "y": b["y"]},
                        {"type": "pause", "duration": hold_ms},
                        {"type": "pointerUp", "button": 0},
                        {"type": "pause", "duration": 35},
                    ]
                )
                total_ms += dur_ms + hold_ms + 60
                touch_count += 1
        self.c.actions(pointer_ops, timeout=max(10.0, total_ms / 1000.0 + 6.0))
        self.actions_executed += touch_count
        return True

    def execute_step(self, idx: int, parsed: tuple[str, Any, dict[str, Any]]) -> dict[str, Any]:
        action, value, row = parsed
        timeout = float(row.get("超时", row.get("timeout", 6.0)))
        if not 0 < timeout <= 300:
            raise ValueError("timeout must be in (0, 300]")

        expected_app = row.get("应用") or row.get("app")
        if expected_app and action not in ("launch", "activate", "foreground"):
            _eventually(lambda: self.active_bundle(fresh=True) == expected_app, timeout, f"foreground {expected_app}")

        t0 = time.monotonic()
        info: dict[str, Any] = {"index": idx + 1, "action": action, "via": "direct"}

        # --- Zero-frame pure control actions (NEVER touch MJPEG or WDA settings!) ---
        if action in ("launch", "activate", "foreground"):
            bundle = str(value)
            if action == "launch":
                self.c.post("/wda/apps/launch", {"bundleId": bundle})
                self.actions_executed += 1
            elif action == "activate":
                self.c.post("/wda/apps/activate", {"bundleId": bundle})
                self.actions_executed += 1
            check_fg = row.get("检查前台", row.get("verify_foreground", True))
            if check_fg:
                _eventually(lambda: self.active_bundle(fresh=True) == bundle, timeout, f"foreground {bundle}")
            info["bundle_id"] = bundle

        elif action == "url":
            browser = row.get("浏览器", row.get("bundle_id", "com.apple.mobilesafari"))
            self.c.post("/url", {"url": str(value), "bundleId": browser})
            self.actions_executed += 1

        elif action == "home":
            self.c.post("/wda/homescreen", scoped=False)
            self.actions_executed += 1

        elif action == "button":
            self.c.post("/wda/pressButton", {"name": str(value)})
            self.actions_executed += 1

        elif action == "type":
            self.c.type_text(str(value), frequency=int(row.get("frequency", 60)))
            self.actions_executed += 1

        elif action == "wait":
            secs = float(value)
            if not 0 <= secs <= 300:
                raise ValueError("wait duration out of range")
            time.sleep(secs)

        elif action == "tap_xy":
            xy = normalize_point(value)
            self.c.tap_xy(**self.to_px(xy))
            self.actions_executed += 1
            info["point"] = [round(xy[0], 4), round(xy[1], 4)]
            info["via"] = "xy"

        elif action == "swipe":
            start, end = value
            dur = float(row.get("秒", row.get("duration", 0.45)))
            hold = float(row.get("收尾停留", row.get("hold", 0.05)))
            self.swipe_once(start, end, duration=dur, hold=hold)

        elif action == "control_center":
            self.swipe_once([0.92, 0.005], [0.92, 0.58], duration=0.32, hold=0.04)

        elif action == "element":
            xy = _eventually(lambda: self.find_element_by_id(str(value)), timeout, f"element {value}")
            self.c.tap_xy(**self.to_px(xy))
            self.actions_executed += 1
            info["point"] = [round(xy[0], 4), round(xy[1], 4)]
            info["via"] = "accessibility_id"

        # --- Smart event-driven / visual / batched actions ---
        elif action == "wait_settled":
            quiet_ms = float(row.get("quiet_ms", row.get("静止毫秒", 120.0)))
            min_change = float(row.get("min_change", 1.5))
            _, changed = self.screen.wait_settled(
                min_change=min_change,
                quiet_ms=quiet_ms,
                timeout=float(value) if isinstance(value, (int, float)) else timeout,
            )
            info["changed"] = changed
            info["via"] = "frame_diff"

        elif action == "continuous_scroll":
            params = value if isinstance(value, dict) else {"direction": str(value or "up")}
            merged = {**row, **params}
            res = self.continuous_scroll(
                direction=str(merged.get("direction", merged.get("方向", "up"))),
                start=merged.get("start", merged.get("起点")),
                end=merged.get("end", merged.get("终点")),
                count=int(merged.get("count", merged.get("次数", 5))),
                duration=float(merged.get("duration", merged.get("秒", 0.42))),
                interval=float(merged.get("interval", merged.get("间隔", 0.02))),
                hold=float(merged.get("hold", merged.get("收尾停留", 0.03))),
                stop_on_end=bool(merged.get("stop_on_end", merged.get("遇底停止", True))),
                guard=bool(merged.get("guard", False)),
                expected_bundle=expected_app,
            )
            info.update(res)
            info["via"] = res.get("via", "local_scroll")

        elif action == "batch":
            if not isinstance(value, list) or not value:
                raise ValueError("batch action requires a non-empty list of steps")
            sub_parsed = [parse_step(s) for s in value]
            if self._try_w3c_pointer_batch(sub_parsed):
                info["via"] = "w3c_actions"
                info["sub_steps"] = len(sub_parsed)
                if self.record_macro:
                    for sub_act, sub_val, sub_row in sub_parsed:
                        rec = self._compile_record_entry(sub_act, sub_val, sub_row, {}, None)
                        if rec is not None:
                            self.recorded_steps.append(rec)
            else:
                sub_events = []
                for sub_i, sp in enumerate(sub_parsed):
                    sub_events.append(self.execute_step(sub_i, sp))
                info["via"] = "batch_chain"
                info["sub_events"] = sub_events

        elif action in ("tap", "long_press", "assert_text", "assert_visual", "wait_for"):
            if action == "long_press" and isinstance(value, list) and len(value) == 2 and all(isinstance(n, (int, float)) for n in value):
                xy = normalize_point(value)
                self.c.long_press_xy(**self.to_px(xy), duration=float(row.get("秒", row.get("duration", 0.8))))
                self.actions_executed += 1
                info["point"] = [round(xy[0], 4), round(xy[1], 4)]
                info["via"] = "xy"
            else:
                xy, via, frame = self.locate(idx, action, value, row, timeout)
                self._last_located_frame = frame
                info["via"] = via
                if action in ("assert_text", "assert_visual", "wait_for"):
                    info["point"] = [round(xy[0], 4), round(xy[1], 4)]
                else:
                    co_visible = row.get("同时可见") or row.get("co_visible")
                    if co_visible and not self.loc.search_text(frame, [co_visible], contains=True):
                        raise ValueError(f"Missing co-visible anchor: {co_visible}")
                    px = self.to_px(xy)
                    if action == "long_press":
                        self.c.long_press_xy(**px, duration=float(row.get("秒", row.get("duration", 0.8))))
                    else:
                        self.c.tap_xy(**px)
                    self.actions_executed += 1
                    info["point"] = [round(xy[0], 4), round(xy[1], 4)]

        elif action == "screenshot":
            if not self.out:
                raise ValueError("screenshot step requires an output directory (--out)")
            fname = str(value)
            if not re.fullmatch(r"[\w.-]+", fname):
                raise ValueError(f"Unsafe screenshot name: {fname!r}")
            out_path = self.out / (fname if fname.endswith(".png") else f"{fname}.png")
            frame = self.screen.fresh(max_age_ms=100.0)
            frame.image.save(out_path, format="PNG")
            info["path"] = str(out_path)
            info["via"] = "mjpeg_ram"

        elif action == "checkpoint":
            if self.adapter is None:
                raise ValueError("checkpoint step requires an external adapter (--adapter)")
            self.adapter.checkpoint(str(value), self)
            info["via"] = "adapter"

        elif action in ("push_file", "pull_file", "install_app"):
            if self.transfer_cb is None:
                raise RuntimeError("Transfer handler unavailable")
            params = dict(value) if isinstance(value, dict) else dict(row)
            if action == "push_file":
                params["action"] = "push"
            elif action == "pull_file":
                params["action"] = "pull"
            else:
                params["action"] = "install"
                if isinstance(value, str):
                    params["path"] = value
            res = self.transfer_cb(params)
            info["transfer"] = res
            info["via"] = "transfer"

        elif action == "deep_link":
            target_url = str(value)
            bundle = row.get("bundle_id") or row.get("应用")
            payload = {"url": target_url}
            if bundle:
                payload["bundleId"] = bundle
            self.c.post("/url", payload)
            self.actions_executed += 1
            info["url"] = target_url
            info["via"] = "deep_link"

        elif action in ("debug_route", "debug_state", "debug_reset", "debug_seed"):
            if self.bridge_cb is None:
                raise RuntimeError("Debug bridge callback unavailable")
            port = int(row.get("port", 9200))
            if action == "debug_route":
                route = value if isinstance(value, str) else str(value.get("route"))
                params = value.get("params", {}) if isinstance(value, dict) else (row.get("params") or {})
                res = self.bridge_cb("POST", "/__qa/route", {"route": route, "params": params}, port)
            elif action == "debug_state":
                res = self.bridge_cb("GET", "/__qa/state", None, port)
            elif action == "debug_reset":
                scope = str(value or row.get("scope") or "all")
                res = self.bridge_cb("POST", "/__qa/reset", {"scope": scope}, port)
            else:
                payload = value if isinstance(value, dict) else (row.get("payload") or {})
                res = self.bridge_cb("POST", "/__qa/seed", payload, port)
            info["bridge"] = res
            info["via"] = "debug_bridge"

        else:
            raise ValueError(f"Unsupported action: {action}")

        if self.record_macro:
            rec = self._compile_record_entry(action, value, row, info, getattr(self, "_last_located_frame", None))
            if rec is not None:
                self.recorded_steps.append(rec)
            self._last_located_frame = None

        info["ms"] = round((time.monotonic() - t0) * 1000.0, 2)
        self.events.append(info)
        return info

    def _compile_record_entry(
        self,
        action: str,
        value: Any,
        row: dict[str, Any],
        info: dict[str, Any],
        frame: Frame | None,
    ) -> dict[str, Any] | None:
        if action in ("tap", "long_press") and info.get("point"):
            entry: dict[str, Any] = {
                "action": action,
                "target": value,
                "point": info["point"],
                "roi": row.get("roi") or row.get("区域"),
                "accessibility_id": row.get("标识") or row.get("accessibility_id"),
                "duration": float(row.get("秒", row.get("duration", 0.8))) if action == "long_press" else None,
            }
            if frame is not None:
                entry["anchor"] = build_patch_anchor(frame, (info["point"][0], info["point"][1]))
            return entry
        if action == "tap_xy":
            return {"action": "tap_xy", "value": value}
        if action == "swipe":
            return {
                "action": "swipe",
                "value": value,
                "duration": float(row.get("秒", row.get("duration", 0.45))),
                "hold": float(row.get("收尾停留", row.get("hold", 0.05))),
            }
        if action in (
            "launch",
            "activate",
            "foreground",
            "url",
            "deep_link",
            "home",
            "button",
            "type",
            "wait",
            "wait_settled",
            "control_center",
            "continuous_scroll",
            "element",
            "assert_text",
            "wait_for",
            "debug_route",
            "debug_state",
            "debug_reset",
            "debug_seed",
        ):
            clean: dict[str, Any] = {"action": action, "value": value}
            alias_map = (
                ("duration", ("duration", "秒")),
                ("interval", ("interval", "间隔")),
                ("count", ("count", "次数")),
                ("direction", ("direction", "方向")),
                ("stop_on_end", ("stop_on_end", "遇底停止")),
                ("quiet_ms", ("quiet_ms", "静止毫秒")),
                ("min_change", ("min_change",)),
                ("bundle_id", ("bundle_id", "应用", "浏览器")),
                ("frequency", ("frequency",)),
                ("contains", ("contains",)),
                ("roi", ("roi", "区域")),
                ("timeout", ("timeout", "超时")),
                ("params", ("params",)),
                ("payload", ("payload",)),
                ("scope", ("scope",)),
                ("port", ("port",)),
            )
            for canonical, keys in alias_map:
                for k in keys:
                    if k in row and row[k] is not None:
                        clean[canonical] = row[k]
                        break
            return clean
        return None

    def run_compiled_macro(self, macro: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """Replay a compiled macro at native speed with <2ms patch verification & in-place self-healing."""
        steps = list(macro.get("steps") or [])
        mutated = False
        i = 0
        while i < len(steps):
            st = steps[i]
            act = st.get("action")

            # Merge contiguous pure coordinate tap_xy / swipe / wait steps into ONE W3C /actions call!
            if act in ("tap_xy", "swipe", "wait"):
                run_chunk: list[tuple[str, Any, dict[str, Any]]] = []
                j = i
                while j < len(steps) and steps[j].get("action") in ("tap_xy", "swipe", "wait"):
                    run_chunk.append((steps[j]["action"], steps[j].get("value"), steps[j]))
                    j += 1
                if len(run_chunk) >= 2 and self._try_w3c_pointer_batch(run_chunk):
                    self.events.append(
                        {"index": i + 1, "action": "macro_w3c_chunk", "via": "w3c_actions", "merged": len(run_chunk)}
                    )
                    i = j
                    continue

            if act in ("tap", "long_press") and st.get("anchor") and st.get("point"):
                t0 = time.monotonic()
                # Allow a brief settle window (~0.8s) for transition animations before declaring UI drift.
                patch_deadline = t0 + 0.8
                ok = False
                dist = 999.0
                while True:
                    frame = self.screen.fresh(max_age_ms=120.0)
                    ok, dist = verify_patch_anchor(frame, st["anchor"])
                    if ok or time.monotonic() >= patch_deadline:
                        break
                    time.sleep(0.08)
                if ok:
                    pt = normalize_point(st["point"])
                    px = self.to_px(pt)
                    if act == "long_press":
                        self.c.long_press_xy(**px, duration=float(st.get("duration") or 0.8))
                    else:
                        self.c.tap_xy(**px)
                    self.actions_executed += 1
                    self.events.append(
                        {
                            "index": i + 1,
                            "action": act,
                            "via": "macro_patch_hit",
                            "point": [round(pt[0], 4), round(pt[1], 4)],
                            "patch_delta": dist,
                            "ms": round((time.monotonic() - t0) * 1000.0, 2),
                        }
                    )
                    i += 1
                    continue

                # Self-heal in place via L1 OCR / L2 local VLM (or escalate cleanly to L3 host LLM)
                heal_row = {
                    "roi": st.get("roi"),
                    "accessibility_id": st.get("accessibility_id"),
                    "no_cache": True,
                }
                new_pt, via, new_frame = self.locate(i, act, st["target"], heal_row, timeout=4.0)
                px = self.to_px(new_pt)
                if act == "long_press":
                    self.c.long_press_xy(**px, duration=float(st.get("duration") or 0.8))
                else:
                    self.c.tap_xy(**px)
                self.actions_executed += 1
                self.self_heals += 1
                st["point"] = [round(new_pt[0], 5), round(new_pt[1], 5)]
                st["anchor"] = build_patch_anchor(new_frame, new_pt)
                mutated = True
                self.events.append(
                    {
                        "index": i + 1,
                        "action": act,
                        "via": f"self_healed:{via}",
                        "point": [round(new_pt[0], 4), round(new_pt[1], 4)],
                        "ms": round((time.monotonic() - t0) * 1000.0, 2),
                    }
                )
                i += 1
                continue

            parsed = parse_step(st)
            self.execute_step(i, parsed)
            i += 1

        macro["steps"] = steps
        macro["runs"] = int(macro.get("runs", 0)) + 1
        macro["self_heals"] = int(macro.get("self_heals", 0)) + self.self_heals
        return self.events, mutated

    def run_steps(self, raw_steps: list[Any], *, emit_progress: bool = False) -> list[dict[str, Any]]:
        parsed_steps = [parse_step(s) for s in raw_steps]
        ctx = self.adapter if self.adapter is not None and hasattr(self.adapter, "__enter__") else contextlib.nullcontext()
        with ctx:
            if self.adapter is not None and hasattr(self.adapter, "before_run"):
                self.adapter.before_run(self)
            for idx, parsed in enumerate(parsed_steps):
                ev = self.execute_step(idx, parsed)
                if emit_progress:
                    print(json.dumps(ev, ensure_ascii=False), flush=True)
            if self.adapter is not None:
                if hasattr(self.adapter, "after_run"):
                    self.adapter.after_run(self)
                elif hasattr(self.adapter, "finish"):
                    self.adapter.finish(self)
        self.loc.commit()
        return self.events
