---
name: ios-device-pilot
description: Control real physical iOS devices and transfer sandbox data/logs via the `ios-device-pilot` MCP server (or `ios-pilot` CLI). Use for real-device UI testing, cross-app flows, smooth continuous scrolling, screenshots, app install, and sandbox file push/pull.
---

# iOS Device Pilot — Operating Rules

## 1. Prefer MCP Over Shell CLI
- Use `ios-device-pilot` MCP tools directly (hot persistent session, Keep-Alive WDA, zero per-action settings flips).
- Run `device_status(auto_start=true)` once at task start (`connection="auto"` uses USB first, falls back to Wi-Fi automatically).

## 2. Smoothness & 4-Tier Token Discipline
- **Trust built-in caching & local tiers**: `tap_or_locate` and `batch_actions` automatically run `L0 step/cross-flow cache (0ms, 0 tokens)` -> `L1 Apple Vision OCR (~40ms, 0 tokens)` -> `L2 local VLM (0 cloud tokens)` -> `L3 host LLM` (returns a compressed image only when local tiers fail).
- **Batch consecutive steps**: Use `batch_actions` to execute 2–6 predictable actions in one call (`launch`, `wait_settled`, `tap`, `type`, `tap_xy`, `swipe`).
- **Never loop single swipes**: Use `continuous_scroll(direction, count, stop_on_end=true)` for smooth local scrolling with 0 VLM tokens.
- **OCR-first observation**: Call `observe_screen(mode="ocr")` first; only pass `mode="image"` when visual graphics/layout matter.
- **Pure taps stay zero-frame**: When coordinates are known, pass `point=[x, y]` (`tap_xy`) so MJPEG stays idle.

## 3. Safety Guardrails (Stop & Verify)
- Keep `guard=true` (default) on autonomous batches.
- If a call returns `paused_by_guard` (permission prompt, destructive/payment dialog, or unexpected foreground switch), inspect the returned context first; never blindly approve destructive prompts without user confirmation.
- Only pass `allow_guard=true` on the single step explicitly intended to interact with a system dialog.

## 4. Universal Data Transfer & Cooling
- Use `transfer_data` directly for `install`, `apps`, `push`, `pull`, `list`, `remove`, `processes`, `launch`, `kill`, and `syslog`.
- After a long visual session, let the 3-second auto-cooldown drop MJPEG or call `power_sleep()` explicitly.
