---
name: ios-device-pilot
description: Control real physical iOS devices and transfer sandbox data/logs via the `ios-device-pilot` MCP server (or `ios-pilot` CLI). Use for real-device UI testing, cross-app flows, smooth continuous scrolling, screenshots, app install, sandbox file push/pull, self-healing macros, multi-device parallel runs, and #if DEBUG in-app route bridges.
---

# iOS Device Pilot — Operating Rules

## 1. Prefer MCP Over Shell CLI
- Use `ios-device-pilot` MCP tools directly (hot persistent session, Keep-Alive WDA, zero per-action settings flips).
- Start with `device_status(auto_start=true)` (`connection="auto"` uses USB first, falls back to Wi-Fi automatically; pass `warmup_vlm=true` if complex visual tasks are expected).

## 2. Extreme Speed & 0-Token Discipline
- **Compile & replay repeated flows as macros**: Pass `save_macro="<name>"` on `batch_actions` once a flow succeeds, then replay future runs with `macro_pilot(action="run", name="<name>")` (native speed, 0 cloud tokens, automatic local self-healing if UI drifts).
- **Use `#if DEBUG` bridge when available**: For own apps integrating `IOSPilotDebugBridge.swift`, use `accelerate_test(mode="debug_route"|"debug_state"|"debug_reset")` to jump straight to target screens in <10ms instead of clicking through 5+ menus.
- **Batch consecutive steps**: Use `batch_actions` for 2–6 steps in one call; pure tap/swipe/wait chains compile into a single W3C `/actions` HTTP request.
- **Continuous scroll**: Use `continuous_scroll(direction, count, stop_on_end=true|false)` (fixed counts compile into 1 W3C trajectory).
- **ROI OCR + Pruned Tree first**: Call `observe_screen(mode="ocr", roi="top"|"bottom"|"center")` (~10–15ms, 0 tokens), or `observe_screen(mode="tree")` for icon-only buttons (~80–150ms, zero MJPEG power, 0 VLM tokens). Only request `mode="image"` when graphics matter.
- **Update notice**: If `device_status` reports `update_available`, inform the user they can run `ios-pilot upgrade`.
- **Parallelize across fleet & simulators**: Use `accelerate_test(mode="fleet_run")` to split suites across all connected iPhones simultaneously, and `accelerate_test(mode="simulator")` to offload pure logic checks.

## 3. Safety Guardrails & Cooling
- Keep `guard=true` (default) on autonomous batches/macros. On `paused_by_guard`, inspect returned OCR before acting.
- On `needs_host_vision`, use the attached compressed image to pick exact coordinates (L3 escalation).
- Let the 3-second auto-cooldown drop MJPEG during short pauses; when the user's testing session is completely finished, call `power_sleep(shutdown=true)` to cleanly stop WDA and exit the daemon (otherwise it auto-exits after 30 min idle).
