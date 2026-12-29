# ios-device-pilot

**High-speed, low-power, zero-stall real iOS device automation engine with a native MCP server and cross-agent Skill.**

[English](README.md) | [简体中文](README.zh-CN.md)

`ios-device-pilot` is a universal infrastructure layer for AI agents and automated test pipelines to control **physical iOS devices** and **transfer app sandbox data/logs** with near-native responsiveness, minimal token usage, and automatic thermal protection. Install once and use across any iOS project and any MCP-compatible client (Codex, Claude Code, Antigravity, Cursor, Windsurf, or custom agents).

---

## Key Features

- **Zero Per-Action WDA Settings Churn**: Balanced WDA settings (`waitForIdleTimeout=0`, `mjpegServerFramerate=12`, `mjpegServerScreenshotQuality=50`, `mjpegScalingFactor=60`) are applied **once** on session creation. Pure coordinate taps and app switches **never connect to MJPEG** and perform **0 `/appium/settings` reads/writes**.
- **Persistent MJPEG Ring Buffer (< 15 ms hot frame fetch)**: Lazily opens a single persistent MJPEG TCP connection when visual observation is needed. A background reader drops stale frames and retains only the newest raw JPEG in RAM — zero TCP reconnect latency and zero frame backlog.
- **3-Tier Thermal Power State Machine (Cool & Stable All Day)**:
  - **`ACTIVE`**: Single 12 FPS MJPEG stream active only while frames are being requested.
  - **`COOLDOWN`** *(auto-triggered after 3 s idle)*: Immediately drops the MJPEG TCP socket so WDA stops GPU video encoding instantly — **zero HTTP settings writes**.
  - **`DEEP_IDLE`** *(auto-triggered after 10 min idle)*: Automatically unloads the local VLM (`llama-server`) to reclaim host RAM/GPU; WDA liveness probes stay minimal (`GET /status` every 30 s).
  - **`AUTO_EXIT`** *(auto-triggered after 30 min idle, configurable via `daemon_idle_exit_sec`)*: Cleanly stops WDA, releases port leases and USB tunnels, and exits the daemon automatically (or trigger immediately via `power_sleep(shutdown=true)` / `ios-pilot stop`).
- **Self-Healing Compiled Macros (Tier 1 — 0-Token Native Replay)**: Pass `save_macro="<name>"` once an AI-explored flow succeeds. Future runs execute locally via `macro_pilot(action="run")` with merged W3C pointer chains and `< 2 ms` patch verification (**0 cloud tokens**). If UI drifts, execution halts at that exact step, self-heals locally (L1/L2) and updates the macro in place — or escalates to L3 host vision.
- **Microsecond Local Optimizations (Tier 2)**:
  - **Single-HTTP W3C `/actions` multi-swipe & tap merging**: Contiguous taps, swipes, and pauses compile into one W3C pointer trajectory (`w3c_actions_chain`), eliminating inter-gesture HTTP gaps.
  - **ROI-cropped Apple Vision OCR + Pruned Accessibility Tree (L1.5)**: Pass `roi="top"|"bottom"|"top_bar"|"center"` for 3–5x faster OCR, or `observe_screen(mode="tree")` to fetch a pruned accessibility tree (`excluded_attributes` + `snapshotMaxChildren=40`, ~80–150 ms, zero MJPEG power) that resolves icon-only buttons with **0 VLM tokens**.
- **W3C `/actions` Native Taps**: Single taps use W3C pointer actions to bypass legacy `/wda/tap` snapshot overhead.
- **Built-in Update Awareness & One-Command Upgrade**: `status` / `doctor` / `device_status` asynchronously check GitHub Releases every 24h (zero hot-path latency) and notify other machines via `update_available`; update anytime with `ios-pilot upgrade`.
  - **448px L2 visual grounding + async background warmup**: Cuts local VLM image tokens by ~65% (~250 tokens vs ~800) with zero blocking wait via `--warmup-vlm`.
- **Multi-Device Parallel Fleet & Simulator Offload (Tier 3)**: Run suites concurrently across all connected physical iPhones (`ios-pilot farm` / `accelerate_test(mode="fleet_run")`) with lock-protected automatic collision-free port allocation (`ports.lock`), cross-process shared local VLM (`vlm.lock` so multi-device runs share ONE GPU model instance without OOM), and fast macOS Simulator offload (`ios-pilot sim`).
- **Production Diagnostics & Failure Blackbox**: Automatically translates obscure Apple/WDA errors into actionable codes (`DEVICE_LOCKED`, `WDA_SIGNATURE_EXPIRED`, `DEVELOPER_MODE_OFF`, `DEVICE_UNTRUSTED`, `USB_OR_TRANSPORT_DISCONNECTED`) and saves a zero-cost failure blackbox snapshot (`context.json` + last RAM frame) on error.
- **Universal `#if DEBUG` In-App Route & State Bridge (Tier 4 — 20x–100x Setup Speedup)**: Drop [`sdk/IOSPilotDebugBridge.swift`](sdk/IOSPilotDebugBridge.swift) (zero dependencies, completely compiled out in Release) into any own iOS app to jump directly to deep routes and read live state JSON over USB port forwarding in `< 10 ms`.
- **Smart Connection Policy (`auto`: USB-first -> Wi-Fi fallback)**: Automatically prefers USB for maximum speed, stability, and charging; seamlessly falls back to Wi-Fi (`Network`) when unplugged and automatically lowers MJPEG bitrate (`7 FPS`, quality `45`) to prevent wireless stutter and overheating. Lock to `usb` or `wifi` anytime via `--connection`.
- **4-Tier Visual Grounding Funnel + Dual-Layer Cache (Maximum Token Savings)**:
  - `L0a` exact step cache + `L0b` **cross-flow global element memory** (`< 2 ms`, `0 tokens` — reuses UI anchors across different flows even when list content changes)
  - `L1` native macOS Apple Vision OCR (`Fast` first directly on raw JPEG bytes, `~40 ms`, `0 tokens`)
  - `L2` optional warm local VLM (`Qwen3VL-2B`, KV cache enabled, `0 cloud tokens`, auto-unloads after 10 min idle)
  - `L3` host LLM escalation — when local tiers are unavailable or uncertain, MCP automatically attaches **one compressed JPEG** so the host model (Codex/Claude/Gemini) takes over in a single turn.
- **Built-in Universal High-Speed Data Transfer (100% Lossless)**:
  - **Persistent Lockdown + HouseArrest Connection Pool** (60s idle eviction): eliminates repeated TLS/service handshakes on frequent file ops.
  - **SHA-256 Lossless Delta Sync**: automatically skips unchanged files (`0 bytes` transferred, `delta_hit: true`) across repeated push/pull runs with byte-exact integrity.
  - **Smart Selective Lossless Compression** in `IOSPilotDebugBridge.swift` (`/__qa/pull-file`): automatically zlib-compresses compressible text/JSON/log files (~70–90% smaller) while sending `.mp4/.zip/.jpg/.png/.heic` raw with zero wasted CPU.
  - **Filtered Syslog**: drops high-frequency gyro/sensor noise by default (`include_noise=false`).

---

## Real-Device Benchmarks

Measured on a physical iPhone over USB (hot daemon session):

| Operation | Latency / Metric | Notes |
| :--- | :--- | :--- |
| Hot frame fetch (`ScreenStream.fresh`) | **0.01 – 0.04 ms** | Served directly from RAM ring buffer |
| Full `observe_screen(mode="ocr")` | **~43 ms** | Frame + foreground check + Apple Vision Fast OCR (0 cloud tokens) |
| Pure action (`home` / `tap_xy`) | **~45 ms** | `mjpeg_active=false`, 0 settings writes |
| WDA `/appium/settings` writes across session | **1 total** | Written once at session creation |
| Auto cooldown after idle | **<= 3 s** | Drops MJPEG socket automatically (`power_state=COOLDOWN`) |

---

## Quick Start (1-Minute Setup on Any Mac)

### 1. Install
```zsh
uv tool install git+https://github.com/JmoVxia/ios-device-pilot.git
ios-pilot init
ios-pilot doctor
```

Or clone and install editable:
```zsh
git clone https://github.com/JmoVxia/ios-device-pilot.git
cd ios-device-pilot
./install.sh
```

### 2. One-Time Device Prerequisite
- Enable **Developer Mode** on your physical iPhone/iPad and trust the host Mac over USB.
- Install a signed **WebDriverAgentRunner** once on the device (reused across all projects; Apple Developer Program signing lasts 1 year).
- Running `ios-pilot init` automatically discovers installed WDA runners on connected USB devices and saves them to your local `~/.config/ios-pilot/config.json`.

### 3. Connect to Any MCP Client
`ios-pilot init` prints a ready-to-paste MCP block for Codex, Claude Code, Antigravity, Cursor, etc.:

```json
{
  "mcpServers": {
    "ios-device-pilot": {
      "command": "/Users/<your-user>/.local/bin/ios-pilot",
      "args": ["mcp"]
    }
  }
}
```

It also installs a concise cross-agent operating skill (`SKILL.md`) to `~/.codex/skills/ios-device-pilot/` and symlinks `~/.agents/skills/ios-device-pilot`.

---

## MCP Tools (10 High-Cohesion Tools)

| Tool | Description |
| :--- | :--- |
| `device_status` | List connected USB/Wi-Fi iOS devices and inspect (or auto-start with optional `warmup_vlm`) the hot WDA session, thermal power state, and latency metrics. |
| `observe_screen` | Capture screen from the RAM ring buffer. Defaults to `mode="ocr"` (supports `roi` presets for 3–5x faster local OCR); use `mode="image"` or `"both"` when visual inspection is needed. |
| `tap_or_locate` | Tap or long-press by normalized `[x, y]` point (zero MJPEG overhead), visible text (cache/OCR + optional `roi`), `accessibility_id`, or visual description (448px local L2 -> L3 auto handoff). |
| `batch_actions` | Run multiple consecutive steps in one hot call with built-in safety guardrails, W3C tap/swipe merging, and optional `save_macro` auto-compilation. |
| `continuous_scroll` | High-speed local scrolling (`stop_on_end=true` uses `< 5 ms` RAM-frame bottom detection; `stop_on_end=false` compiles all swipes into one W3C `/actions` call). |
| `macro_pilot` | Replay, list, or delete self-healing compiled macros (native speed, 0 cloud tokens, automatic local self-healing on UI drift). |
| `accelerate_test` | Extreme acceleration suite: multi-device parallel execution (`fleet_run`), fast macOS Simulator offload (`simulator`), and `#if DEBUG` in-app route/state bridge (`debug_route`, `debug_state`, `debug_reset`, `debug_seed`, `debug_health`). |
| `transfer_data` | Universal device management & data transfer: `install`, `apps`, `push`, `pull`, `list`, `remove`, `processes`, `launch`, `kill`, `syslog`. |
| `run_flow` | Execute a JSON flow file with optional external project adapter plugin (`adapter`). |
| `power_sleep` | Immediately disconnect MJPEG to cool down the device (`deep=true` also unloads local VLM). |

---

## CLI Usage

```zsh
# Check toolchain, USB devices, WDA runner discovery, Apple Vision OCR, and local VLM
ios-pilot doctor

# Start with smart connection policy + async local VLM background warmup
ios-pilot start --udid <UDID> --connection auto --warmup-vlm

# Fast ROI OCR (3-5x faster than full screen)
ios-pilot observe --udid <UDID> --mode ocr --roi top_bar

# Record a self-healing macro once, replay at native speed with 0 tokens
ios-pilot batch --udid <UDID> --save-macro login_scroll '[{"activate":"com.apple.Preferences"},{"swipe":[[0.5,0.75],[0.5,0.3]],"duration":0.3}]'
ios-pilot macro --udid <UDID> run login_scroll

# Run tasks concurrently across ALL connected physical iPhones
ios-pilot farm '[{"name":"t1","steps":[{"activate":"com.apple.Preferences"},{"home":true}]},{"name":"t2","steps":[{"activate":"com.apple.Preferences"},{"home":true}]}]'

# Offload pure logic checks to fast macOS Simulators
ios-pilot sim list

# Jump directly to deep routes in your own #if DEBUG app (<10ms)
ios-pilot bridge --udid <UDID> route --route editor --params '{"fixture":"sample"}'
ios-pilot bridge --udid <UDID> state

# Check for newer releases / upgrade ios-pilot + Skill on any machine
ios-pilot upgrade --check
ios-pilot upgrade

# Inspect pruned accessibility tree (catches icon-only buttons with zero MJPEG power)
ios-pilot observe --udid <UDID> --mode tree

# Inspect optional local L2 VLM status / clear locator caches
ios-pilot model-setup
ios-pilot cache-clear

# Inspect live thermal power state and metrics
ios-pilot status --udid <UDID>

# Fast OCR screen observation
ios-pilot observe --udid <UDID> --mode ocr

# Execute a continuous batch of actions in one round-trip
ios-pilot batch --udid <UDID> '[{"activate":"com.apple.Preferences"},{"wait_settled":2.0},{"tap":"General"}]'

# Zero-token continuous scroll with automatic bottom detection
ios-pilot scroll --udid <UDID> --direction up --count 6

# Universal sandbox file push/pull (works with any developer-signed app)
ios-pilot transfer --udid <UDID> push --bundle-id com.example.app --local ./seed.json --remote tmp/seed.json
ios-pilot transfer --udid <UDID> pull --bundle-id com.example.app --remote Documents/out.zip --local ./out.zip

# Run a reusable flow (optionally with an external project adapter)
ios-pilot run --udid <UDID> examples/settings_scroll.json --out /tmp/ios-pilot-demo
ios-pilot run --udid <UDID> flow.json --adapter ./my_adapter.py --out /tmp/run1

# Cool down immediately / stop daemon
ios-pilot sleep --udid <UDID> --deep
ios-pilot stop --udid <UDID>
```

---

## Configuration (`~/.config/ios-pilot/config.json`)

All device-specific and machine-local settings live outside the repository:

```json
{
  "default_udid": "<YOUR_DEVICE_UDID>",
  "wda_bundle_id": "<YOUR_SIGNED_WDA_RUNNER_BUNDLE_ID>",
  "connection": "auto",
  "wda_port": 8100,
  "mjpeg_port": 9100,
  "mjpeg_idle_disconnect_sec": 3.0,
  "model_idle_unload_sec": 600.0,
  "session_refresh_actions": 200,
  "session_refresh_sec": 7200.0,
  "enable_cross_flow_cache": true,
  "fast_vision_model": "apple-vision",
  "strong_vision_model": "Qwen3VL-2B-Instruct-Q4_K_M",
  "vision_url": "",
  "allow_remote_vision": false
}
```

### External Project Adapters (Optional)
Standard testing needs no adapter at all. If a specific app has proprietary evidence or verification protocols, keep a small adapter module inside that app's own repository (see [`examples/sample_adapter.py`](examples/sample_adapter.py)) and attach it via `--adapter`.

---

## Development & Tests

```zsh
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
