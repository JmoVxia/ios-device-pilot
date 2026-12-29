"""Zero-dependency Stdio JSON-RPC 2.0 MCP Server for ios-device-pilot.

Talks directly to the per-device hot daemon over local UNIX socket:
- Zero per-call subprocess startup
- Zero per-action WDA settings flips
- Built-in safety guardrails & 3-tier thermal power management
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from typing import Any

from ios_pilot import __version__
from ios_pilot.config import ensure_daemon, load_config, rpc, validate_udid
from ios_pilot.farm import run_fleet
from ios_pilot.macros import delete_macro, list_macros
from ios_pilot.simulator import simulator_action
from ios_pilot.transfer import list_usb_devices, unique_udids
from ios_pilot.updater import get_update_notice

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "device_status",
        "description": (
            "List connected USB iOS devices and inspect (or auto-start) the hot WDA session, "
            "thermal power state (ACTIVE/COOLDOWN/DEEP_IDLE), and latency metrics."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string", "description": "Target device UDID (optional if default_udid configured)."},
                "auto_start": {"type": "boolean", "description": "Start daemon and WDA if not yet running.", "default": False},
                "connection": {"type": "string", "enum": ["auto", "usb", "wifi"], "default": "auto", "description": "Transport policy: auto (USB first, Wi-Fi fallback), usb, or wifi."},
                "warmup_vlm": {"type": "boolean", "default": False, "description": "Asynchronously warm up local L2 VLM in background (0s wait when needed)."},
            },
        },
    },
    {
        "name": "observe_screen",
        "description": (
            "Capture current device screen. Default mode='ocr' returns compact text + [x,y] coordinates (<15ms hot frame, "
            "supports roi presets for ~10-15ms OCR). Use mode='tree' for fast pruned accessibility elements (catches icon-only "
            "buttons with zero MJPEG power and 0 VLM tokens). Use mode='image' or 'both' only when visual layout is needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string"},
                "mode": {"type": "string", "enum": ["ocr", "tree", "image", "both"], "default": "ocr"},
                "roi": {
                    "description": "Optional ROI preset ('top','bottom','center','top_bar','bottom_bar','left','right') or [x0,y0,x1,y1] for ~10-15ms OCR."
                },
                "accurate": {"type": "boolean", "default": False},
                "save_path": {"type": "string", "description": "Optional local path to save the frame."},
            },
        },
    },
    {
        "name": "tap_or_locate",
        "description": (
            "Tap or long-press a UI element by normalized [x,y] point (zero MJPEG/settings overhead), "
            "visible text (OCR/cache), accessibility_id, or visual description."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string"},
                "target": {"type": "string", "description": "Visible text or visual description to locate and tap."},
                "point": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 2,
                    "maxItems": 2,
                    "description": "Direct normalized [x, y] in [0, 1] for zero-frame instant tap.",
                },
                "accessibility_id": {"type": "string"},
                "roi": {"description": "Optional ROI preset or [x0,y0,x1,y1] for ~10-15ms OCR."},
                "long_press": {"type": "boolean", "default": False},
                "duration": {"type": "number", "default": 0.8},
                "visual": {"type": "boolean", "default": False, "description": "Force VLM visual grounding."},
                "allow_guard": {"type": "boolean", "default": False, "description": "Allow tapping system permission/destructive dialogs."},
                "timeout": {"type": "number", "default": 6.0},
            },
        },
    },
    {
        "name": "batch_actions",
        "description": (
            "Execute a sequence of consecutive actions in one hot round-trip (like Skydive continuous execution). "
            "Automatically pauses and returns live OCR context if a system permission prompt, destructive dialog, "
            "or unexpected foreground switch occurs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string"},
                "steps": {
                    "type": "array",
                    "description": (
                        "Ordered action items, e.g. [{'launch':'com.apple.Preferences'}, {'wait_settled':2}, "
                        "{'tap':'General'}, {'tap_xy':[0.5,0.5]}, {'type':'hello'}, {'swipe':[[0.5,0.8],[0.5,0.2]]}]."
                    ),
                },
                "guard": {"type": "boolean", "default": True},
                "save_macro": {"type": "string", "description": "Compile and save successful steps as a self-healing fast macro for 0-token replay."},
                "out": {"type": "string", "description": "Optional output directory for screenshots and run.json."},
            },
            "required": ["steps"],
        },
    },
    {
        "name": "continuous_scroll",
        "description": (
            "Perform smooth, zero-token continuous scrolling with <5ms RAM-frame bottom detection. "
            "Prefer this over repeated single swipes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string"},
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "default": "up"},
                "count": {"type": "integer", "default": 5, "minimum": 1, "maximum": 60},
                "duration": {"type": "number", "default": 0.42},
                "interval": {"type": "number", "default": 0.02},
                "stop_on_end": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "transfer_data",
        "description": (
            "Universal real-device data transfer and management: install .app/.ipa, list installed apps, "
            "push/pull/list/remove files in any app sandbox container, launch/kill processes, or sample syslog."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["install", "apps", "push", "pull", "list", "remove", "processes", "launch", "kill", "syslog"],
                },
                "bundle_id": {"type": "string"},
                "local": {"type": "string"},
                "remote": {"type": "string"},
                "path": {"type": "string", "description": "Local .app/.ipa path for install."},
                "search": {"type": "string"},
                "overwrite": {"type": "boolean", "default": False},
                "incremental": {"type": "boolean", "default": True, "description": "Lossless SHA-256 delta skip for unchanged files."},
                "include_noise": {"type": "boolean", "default": False, "description": "Include high-frequency sensor syslog lines."},
                "seconds": {"type": "number", "default": 3.0},
                "process": {"type": "string"},
                "regex": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "run_flow",
        "description": "Execute a JSON flow file on the real device, with optional external project adapter plugin.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string"},
                "flow_path": {"type": "string"},
                "adapter": {"type": "string", "description": "Optional path to an external project adapter .py file."},
                "out": {"type": "string"},
                "cold": {"type": "boolean", "default": False},
                "guard": {"type": "boolean", "default": True},
            },
            "required": ["flow_path"],
        },
    },
    {
        "name": "power_sleep",
        "description": (
            "Immediately drop the MJPEG video stream to cool down the device. "
            "Set deep=true to also unload local VLM; set shutdown=true to cleanly stop WDA and exit the daemon when finished."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string"},
                "deep": {"type": "boolean", "default": False},
                "shutdown": {"type": "boolean", "default": False, "description": "Fully stop WDA session and exit daemon cleanly."},
            },
        },
    },
    {
        "name": "macro_pilot",
        "description": (
            "Replay, list, or delete self-healing compiled macros (Tier 1). Runs an entire verified multi-step sequence "
            "in one call at native speed with 0 cloud tokens; automatically self-heals locally or escalates if UI drifts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "udid": {"type": "string"},
                "action": {"type": "string", "enum": ["run", "list", "delete"], "default": "run"},
                "name": {"type": "string", "description": "Macro name for run/delete."},
                "guard": {"type": "boolean", "default": True},
                "out": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "accelerate_test",
        "description": (
            "Extreme acceleration utilities (Tier 3 & Tier 4): parallel multi-device execution ('fleet_run'), "
            "fast macOS Simulator offload ('simulator'), and #if DEBUG in-app route/state bridge ('debug_route', "
            "'debug_state', 'debug_reset', 'debug_seed', 'debug_health') for 20x-100x faster test setup."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["fleet_run", "simulator", "debug_health", "debug_route", "debug_state", "debug_reset", "debug_seed"],
                },
                "udid": {"type": "string"},
                "udids": {"type": "array", "items": {"type": "string"}, "description": "Device UDIDs for fleet_run (optional; defaults to all connected)."},
                "tasks": {"type": "array", "description": "Task list for fleet_run ([{name, steps|flow_path|macro}])."},
                "sim_action": {"type": "string", "enum": ["list", "boot", "shutdown", "install", "launch", "open_url", "screenshot"]},
                "sim_udid": {"type": "string", "default": "booted"},
                "bundle_id": {"type": "string"},
                "url": {"type": "string"},
                "path": {"type": "string"},
                "output": {"type": "string"},
                "route": {"type": "string"},
                "params": {"type": "object"},
                "scope": {"type": "string", "default": "all"},
                "payload": {"type": "object"},
                "port": {"type": "integer", "default": 9200},
            },
            "required": ["mode"],
        },
    },
]


def _resolve_udid(args: dict[str, Any]) -> str:
    cfg = load_config()
    candidate = args.get("udid") or cfg.get("default_udid")
    if candidate:
        return validate_udid(candidate)
    udids = unique_udids(asyncio.run(list_usb_devices()))
    if len(udids) == 1:
        return validate_udid(udids[0])
    raise ValueError(
        f"Multiple or zero iOS devices found ({len(udids)}). Pass 'udid' explicitly or run `ios-pilot init`."
    )


def _ensure_wda_ready(udid: str, connection: str | None = None, warmup_vlm: bool = False) -> dict[str, Any]:
    state = ensure_daemon(udid)
    if state.get("mode") != "wda":
        state = rpc(udid, "start", timeout=60.0, connection=connection, warmup_vlm=warmup_vlm)
    elif warmup_vlm:
        rpc(udid, "warmup_vlm", timeout=5.0)
    return state


def _pack_action_result(res: dict[str, Any]) -> list[dict[str, Any]]:
    """Attach compressed live frame automatically when L0/L1/L2 escalate to L3 host LLM."""
    blocks: list[dict[str, Any]] = []
    img_b64: str | None = None
    nhv = res.get("needs_host_vision")
    if isinstance(nhv, dict) and nhv.get("image_jpeg_b64"):
        img_b64 = nhv.pop("image_jpeg_b64")
    blocks.append({"type": "text", "text": json.dumps(res, ensure_ascii=False)})
    if img_b64:
        blocks.append({"type": "image", "data": img_b64, "mimeType": "image/jpeg"})
    return blocks


def handle_tool_call(name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    if name == "device_status":
        devices = asyncio.run(list_usb_devices())
        udids = unique_udids(devices)
        out: dict[str, Any] = {"usb_devices": devices}
        udid = args.get("udid") or load_config().get("default_udid") or (udids[0] if len(udids) == 1 else None)
        if udid:
            try:
                if args.get("auto_start"):
                    out["session"] = _ensure_wda_ready(
                        udid,
                        connection=args.get("connection"),
                        warmup_vlm=bool(args.get("warmup_vlm", False)),
                    )
                else:
                    out["session"] = rpc(udid, "status", timeout=3.0)
            except (FileNotFoundError, ConnectionRefusedError):
                out["session"] = {"udid": udid, "running": False}
        update = get_update_notice(force_sync=False)
        if update is not None:
            out["update_available"] = update
        return [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}]

    if name == "macro_pilot":
        act = str(args.get("action", "run"))
        if act == "list":
            return [{"type": "text", "text": json.dumps({"macros": list_macros()}, ensure_ascii=False, indent=2)}]
        if act == "delete":
            return [{"type": "text", "text": json.dumps({"deleted": delete_macro(str(args["name"]))}, ensure_ascii=False)}]
        udid = _resolve_udid(args)
        _ensure_wda_ready(udid)
        res = rpc(
            udid,
            "run_macro",
            timeout=180.0,
            name=str(args["name"]),
            guard=bool(args.get("guard", True)),
            out=args.get("out"),
            host_vision_fallback=True,
        )
        return _pack_action_result(res)

    if name == "accelerate_test":
        mode = str(args["mode"])
        if mode == "fleet_run":
            res = run_fleet(args.get("tasks") or [], udids=args.get("udids"))
            return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]
        if mode == "simulator":
            res = simulator_action(
                str(args.get("sim_action", "list")),
                udid=str(args.get("sim_udid", "booted")),
                bundle_id=args.get("bundle_id"),
                url=args.get("url"),
                path=args.get("path"),
                output=args.get("output"),
            )
            return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]
        udid = _resolve_udid(args)
        ensure_daemon(udid)
        port = int(args.get("port", 9200))
        route_map = {
            "debug_health": ("GET", "/__qa/health", None),
            "debug_state": ("GET", "/__qa/state", None),
            "debug_route": ("POST", "/__qa/route", {"route": args.get("route", ""), "params": args.get("params") or {}}),
            "debug_reset": ("POST", "/__qa/reset", {"scope": args.get("scope", "all")}),
            "debug_seed": ("POST", "/__qa/seed", args.get("payload") or {}),
        }
        method, path, payload = route_map[mode]
        res = rpc(udid, "debug_bridge", timeout=15.0, method=method, path=path, payload=payload, port=port)
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    udid = _resolve_udid(args)

    if name == "power_sleep":
        try:
            res = rpc(
                udid,
                "power_sleep",
                timeout=5.0,
                deep=bool(args.get("deep", False)),
                shutdown=bool(args.get("shutdown", False)),
            )
        except (FileNotFoundError, ConnectionRefusedError):
            res = {"udid": udid, "already_stopped": True, "shutting_down": False, "power_state": "STOPPED"}
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]

    if name == "transfer_data":
        ensure_daemon(udid)
        params = {k: v for k, v in args.items() if k != "udid" and v is not None}
        res = rpc(udid, "transfer", timeout=float(params.get("timeout", 95.0)) + 5.0, params=params)
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    # All UI / visual tools require a hot WDA session.
    _ensure_wda_ready(udid)

    if name == "observe_screen":
        mode = str(args.get("mode", "ocr"))
        res = rpc(
            udid,
            "observe",
            timeout=15.0,
            mode=mode,
            roi=args.get("roi"),
            accurate=bool(args.get("accurate", False)),
            save_path=args.get("save_path"),
        )
        blocks: list[dict[str, Any]] = []
        img_b64 = res.pop("image_jpeg_b64", None)
        blocks.append({"type": "text", "text": json.dumps(res, ensure_ascii=False)})
        if img_b64:
            blocks.append({"type": "image", "data": img_b64, "mimeType": "image/jpeg"})
        return blocks

    if name == "tap_or_locate":
        if args.get("point"):
            step: dict[str, Any] = {
                "action": "long_press" if args.get("long_press") else "tap_xy",
                "value": args["point"],
                "duration": args.get("duration", 0.8),
            }
        elif args.get("accessibility_id") and not args.get("target"):
            step = {"action": "element", "value": args["accessibility_id"], "timeout": args.get("timeout", 6.0)}
        elif args.get("target"):
            step = {
                "action": "long_press" if args.get("long_press") else "tap",
                "value": args["target"],
                "accessibility_id": args.get("accessibility_id"),
                "roi": args.get("roi"),
                "visual": bool(args.get("visual", False)),
                "duration": args.get("duration", 0.8),
                "timeout": args.get("timeout", 6.0),
                "allow_guard": bool(args.get("allow_guard", False)),
            }
        else:
            raise ValueError("tap_or_locate requires one of: point, target, or accessibility_id")
        res = rpc(
            udid,
            "act",
            timeout=float(args.get("timeout", 6.0)) + 20.0,
            steps=[step],
            guard=not bool(args.get("allow_guard", False)),
            host_vision_fallback=True,
        )
        return _pack_action_result(res)

    if name == "batch_actions":
        steps = args.get("steps") or []
        res = rpc(
            udid,
            "batch",
            timeout=max(30.0, len(steps) * 12.0),
            steps=steps,
            guard=bool(args.get("guard", True)),
            save_macro=args.get("save_macro"),
            out=args.get("out"),
            host_vision_fallback=True,
        )
        return _pack_action_result(res)

    if name == "continuous_scroll":
        res = rpc(
            udid,
            "scroll",
            timeout=60.0,
            direction=args.get("direction", "up"),
            count=int(args.get("count", 5)),
            duration=float(args.get("duration", 0.42)),
            interval=float(args.get("interval", 0.02)),
            stop_on_end=bool(args.get("stop_on_end", True)),
        )
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]

    if name == "run_flow":
        flow_path = Path(args["flow_path"]).expanduser().resolve()
        spec = json.loads(flow_path.read_text(encoding="utf-8"))
        steps = spec.get("步骤") or spec.get("steps")
        if not steps:
            raise ValueError(f"Flow file {flow_path} missing 'steps'/'步骤'")
        res = rpc(
            udid,
            "run_flow",
            timeout=300.0,
            steps=steps,
            spec=spec,
            adapter=args.get("adapter"),
            out=args.get("out"),
            cold=bool(args.get("cold", False)),
            guard=bool(args.get("guard", True)),
            isolated_cache=True,
        )
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_jsonrpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and expect no reply
    if msg_id is None:
        return None

    try:
        if method == "initialize":
            client_proto = params.get("protocolVersion") or PROTOCOL_VERSION
            result = {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ios-device-pilot", "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                content = handle_tool_call(tool_name, tool_args)
                result = {"content": content, "isError": False}
            except Exception as exc:
                from ios_pilot.diagnostics import classify_error

                raw_err = f"{type(exc).__name__}: {exc}"
                diag = classify_error(exc)
                payload = diag.to_dict(raw_err) if diag is not None else {"error": raw_err}
                result = {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "isError": True,
                }
        else:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"},
        }


def serve_stdio() -> int:
    """Run newline-delimited JSON-RPC 2.0 MCP loop on stdin/stdout."""
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        reply = handle_jsonrpc(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
