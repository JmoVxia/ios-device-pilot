---
name: ios-device-pilot
description: Control real physical iOS devices and transfer sandbox data/logs via the `ios-device-pilot` MCP server (or `ios-pilot` CLI). Use for real-device UI testing, cross-app flows, smooth continuous scrolling, screenshots, app install, and sandbox file push/pull.
---

# iOS Device Pilot — Operating Rules

## 1. Prefer MCP Over Shell CLI
- Use the `ios-device-pilot` MCP tools directly (hot persistent session, Keep-Alive WDA, zero per-action settings flips).
- Only fall back to `ios-pilot` CLI when MCP is unavailable.
- Run `device_status(auto_start=true)` once at task start; reuse the existing session per UDID.

## 2. Smoothness & Token Discipline
- **Batch consecutive steps**: Use `batch_actions` to execute 2–6 predictable actions in one call (`launch`, `wait_settled`, `tap`, `type`, `tap_xy`, `swipe`) instead of stopping after every tap.
- **Never loop single swipes**: Use `continuous_scroll(direction, count, stop_on_end=true)` for smooth local scrolling with 0 VLM tokens.
- **OCR-first observation**: Call `observe_screen(mode="ocr")` first (compact text + `[x, y]` coordinates). Only request `mode="image"` or `"both"` when visual layout/graphics matter.
- **Pure taps stay zero-frame**: When coordinates are already known, pass `point=[x, y]` (`tap_xy`) so MJPEG stays idle.

## 3. Safety Guardrails (Stop & Verify)
- Keep `guard=true` (default) on autonomous batches.
- If execution returns `paused_by_guard` (system permission prompt, destructive/payment dialog, or unexpected foreground switch), **inspect the returned context first**; never blindly retry or auto-approve destructive prompts without explicit user intent.
- Only pass `allow_guard=true` on the single step explicitly intended to interact with a system dialog.

## 4. Universal Data Transfer & Cooling
- Use `transfer_data` directly for `install`, `apps`, `push`, `pull`, `list`, `remove`, `processes`, `launch`, `kill`, and `syslog` — no project-specific adapter needed for standard testing.
- After completing a long visual session, let the 3-second auto-cooldown drop MJPEG or call `power_sleep()` explicitly to keep the device cool.
