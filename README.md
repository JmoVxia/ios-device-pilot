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
- **Smooth Continuous Execution + Safety Guardrails**:
  - `batch_actions` executes consecutive steps in one hot round-trip; pure coordinate tap/wait chains compile into a single W3C `/actions` HTTP call.
  - `continuous_scroll` performs tight local scrolling with `< 5 ms` RAM-frame bottom detection (**0 VLM tokens**).
  - Built-in safety guardrails automatically halt autonomous batches and return live OCR context on system permission prompts, destructive/payment dialogs, or unexpected foreground switches.
- **Smart Connection Policy (`auto`: USB-first -> Wi-Fi fallback)**: Automatically prefers USB for maximum speed, stability, and charging; seamlessly falls back to Wi-Fi (`Network`) when unplugged and automatically lowers MJPEG bitrate (`7 FPS`, quality `45`) to prevent wireless stutter and overheating. Lock to `usb` or `wifi` anytime via `--connection`.
- **4-Tier Visual Grounding Funnel + Dual-Layer Cache (Maximum Token Savings)**:
  - `L0a` exact step cache + `L0b` **cross-flow global element memory** (`< 2 ms`, `0 tokens` — reuses UI anchors across different flows even when list content changes)
  - `L1` native macOS Apple Vision OCR (`Fast` first directly on raw JPEG bytes, `~40 ms`, `0 tokens`)
  - `L2` optional warm local VLM (`Qwen3VL-2B`, KV cache enabled, `0 cloud tokens`, auto-unloads after 10 min idle)
  - `L3` host LLM escalation — when local tiers are unavailable or uncertain, MCP automatically attaches **one compressed JPEG** so the host model (Codex/Claude/Gemini) takes over in a single turn.
- **Built-in Universal Data Transfer**: Install `.app`/`.ipa`, list apps, push/pull/list/remove files in any app's sandbox container, launch/kill processes, and sample real-time `syslog` — zero project-specific glue code needed.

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

## MCP Tools (8 High-Cohesion Tools)

| Tool | Description |
| :--- | :--- |
| `device_status` | List connected USB iOS devices and inspect (or auto-start) the hot WDA session, thermal power state, and latency metrics. |
| `observe_screen` | Capture screen from the RAM ring buffer. Defaults to `mode="ocr"` (compact text + normalized `[0..1]` coordinates) to save tokens; use `mode="image"` or `"both"` when visual inspection is needed. |
| `tap_or_locate` | Tap or long-press by normalized `[x, y]` point (zero MJPEG overhead), visible text (cache/OCR), `accessibility_id`, or visual description. |
| `batch_actions` | Run multiple consecutive steps in one hot call with built-in safety guardrails (`paused_by_guard` on permission/destructive prompts). |
| `continuous_scroll` | High-speed local scrolling with `< 5 ms` RAM-frame bottom detection and 0 VLM tokens. |
| `transfer_data` | Universal device management & data transfer: `install`, `apps`, `push`, `pull`, `list`, `remove`, `processes`, `launch`, `kill`, `syslog`. |
| `run_flow` | Execute a JSON flow file with optional external project adapter plugin (`adapter`). |
| `power_sleep` | Immediately disconnect MJPEG to cool down the device (`deep=true` also unloads local VLM). |

---

## CLI Usage

```zsh
# Check toolchain, USB devices, WDA runner discovery, Apple Vision OCR, and local VLM
ios-pilot doctor

# Start with smart connection policy (auto = USB first, Wi-Fi fallback)
ios-pilot start --udid <UDID> --connection auto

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
