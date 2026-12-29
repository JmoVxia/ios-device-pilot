"""Global CLI entrypoint for ios-device-pilot (`ios-pilot`)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any

from ios_pilot import __version__
from ios_pilot.config import (
    CACHE_DIR,
    CONFIG_FILE,
    device_lock,
    ensure_daemon,
    find_asset_dir,
    load_config,
    rpc,
    save_config,
    validate_udid,
)
from ios_pilot.transfer import discover_wda_runners, list_usb_devices, unique_udids


def _emit(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2), flush=True)


def _skill_source() -> Path:
    in_pkg = Path(__file__).resolve().parent / "skill" / "SKILL.md"
    if in_pkg.is_file():
        return in_pkg
    in_repo = Path(__file__).resolve().parents[2] / "skill" / "SKILL.md"
    if in_repo.is_file():
        return in_repo
    raise FileNotFoundError("Bundled SKILL.md not found")


def install_skill(*, codex_dir: Path | None = None, agents_dir: Path | None = None) -> dict[str, Any]:
    src = _skill_source()
    codex_root = codex_dir or (Path.home() / ".codex" / "skills" / "ios-device-pilot")
    agents_link = agents_dir or (Path.home() / ".agents" / "skills" / "ios-device-pilot")

    codex_root.mkdir(parents=True, exist_ok=True)
    dst_md = codex_root / "SKILL.md"
    dst_md.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    agents_link.parent.mkdir(parents=True, exist_ok=True)
    if agents_link.is_symlink() or agents_link.exists():
        if agents_link.is_symlink():
            agents_link.unlink()
        elif agents_link.is_dir():
            shutil.rmtree(agents_link)
        else:
            agents_link.unlink()
    agents_link.symlink_to(codex_root)
    return {"skill_file": str(dst_md), "agents_symlink": str(agents_link)}


def mcp_snippet() -> dict[str, Any]:
    cmd = shutil.which("ios-pilot") or str(Path.home() / ".local" / "bin" / "ios-pilot")
    return {
        "mcpServers": {
            "ios-device-pilot": {
                "command": cmd,
                "args": ["mcp"],
            }
        }
    }


def cmd_init(args: argparse.Namespace) -> int:
    updates: dict[str, Any] = {}
    devices = asyncio.run(list_usb_devices())
    udids = unique_udids(devices)
    udid = args.udid
    if not udid and len(udids) == 1:
        udid = udids[0]
    if udid:
        updates["default_udid"] = validate_udid(udid)
    if getattr(args, "connection", None):
        updates["connection"] = args.connection
    if args.runner:
        updates["wda_bundle_id"] = args.runner
    else:
        probe_udids = [udid] if udid else udids
        discovered: list[str] = []
        for dev_udid in probe_udids:
            try:
                for rid in asyncio.run(discover_wda_runners(dev_udid)):
                    if rid not in discovered:
                        discovered.append(rid)
            except Exception:
                pass
        if len(discovered) == 1:
            updates["wda_bundle_id"] = discovered[0]

    cfg_path = save_config(updates)
    skill_info = install_skill() if not args.no_skill else None
    _emit(
        {
            "ok": True,
            "config_file": str(cfg_path),
            "written": updates,
            "detected_devices": devices,
            "skill": skill_info,
            "mcp_config_snippet": mcp_snippet(),
        }
    )
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    cfg = load_config()
    checks: dict[str, Any] = {
        "version": __version__,
        "python": sys.version.split()[0],
        "config_file": str(CONFIG_FILE),
        "config_exists": CONFIG_FILE.is_file(),
        "cache_dir": str(CACHE_DIR),
        "devicectl": bool(shutil.which("xcrun")),
        "go_ios": bool(shutil.which("ios") or shutil.which("go-ios")),
    }

    try:
        import pymobiledevice3
        checks["pymobiledevice3"] = getattr(pymobiledevice3, "__version__", "installed")
    except ImportError:
        checks["pymobiledevice3"] = None

    try:
        vision_dir = find_asset_dir("vision")
        if vision_dir.exists() and str(vision_dir) not in sys.path:
            sys.path.append(str(vision_dir))
        import Vision  # noqa: F401
        checks["apple_vision_ocr"] = True
    except Exception:
        checks["apple_vision_ocr"] = False

    model_dir = find_asset_dir("model")
    checks["local_vlm_dir"] = str(model_dir)
    checks["local_vlm_ready"] = bool(
        list(model_dir.glob("**/llama-server"))
        and list(model_dir.glob("*.gguf"))
        and list(model_dir.glob("mmproj-*.gguf"))
    )

    try:
        devices = asyncio.run(list_usb_devices())
        checks["usb_devices"] = devices
        wda_map = {}
        for dev_udid in unique_udids(devices):
            try:
                wda_map[dev_udid] = asyncio.run(discover_wda_runners(dev_udid))
            except Exception as exc:
                wda_map[dev_udid] = f"error: {exc}"
        checks["discovered_wda_runners"] = wda_map
    except Exception as exc:
        checks["usb_devices_error"] = str(exc)

    checks["configured_default_udid"] = bool(cfg.get("default_udid"))
    checks["configured_wda_bundle_id"] = bool(cfg.get("wda_bundle_id"))
    from ios_pilot.updater import get_update_notice
    update = get_update_notice(force_sync=False)
    if update is not None:
        checks["update_available"] = update
    checks["mcp_config_snippet"] = mcp_snippet()
    _emit(checks)
    return 0


def _pick_udid(udid_arg: str | None) -> str:
    if udid_arg:
        return validate_udid(udid_arg)
    cfg_udid = load_config().get("default_udid")
    if cfg_udid:
        return validate_udid(cfg_udid)
    udids = unique_udids(asyncio.run(list_usb_devices()))
    if len(udids) == 1:
        return validate_udid(udids[0])
    raise ValueError("Pass --udid or run `ios-pilot init` to configure default_udid.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ios-pilot",
        description="High-speed, low-power universal real iOS device automation CLI & MCP server.",
    )
    parser.add_argument("--version", action="version", version=f"ios-device-pilot {__version__}")
    parser.add_argument("--udid", help="Target physical iOS device UDID")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Auto-detect device/WDA, write local config, install Skill, print MCP config")
    p_init.add_argument("--udid", default=argparse.SUPPRESS)
    p_init.add_argument("--runner", help="Explicit WDA Runner bundle ID")
    p_init.add_argument("--connection", choices=["auto", "usb", "wifi"], help="Default connection policy (default: auto)")
    p_init.add_argument("--no-skill", action="store_true")

    sub.add_parser("doctor", help="Check toolchain, connected devices, WDA signing, OCR, and local VLM readiness")
    sub.add_parser("devices", help="List USB and Wi-Fi connected iOS devices")
    sub.add_parser("skill-install", help="Install/update thin SKILL.md into ~/.codex/skills and ~/.agents/skills")
    sub.add_parser("cache-clear", help="Clear step and cross-flow visual locator caches")
    sub.add_parser("model-setup", help="Inspect local L2 VLM status and show optional offline download instructions")
    p_up = sub.add_parser("upgrade", help="Check for newer GitHub releases and upgrade ios-pilot + Skill in one command")
    p_up.add_argument("--check", action="store_true", help="Only check for updates without installing")
    sub.add_parser("mcp", help="Run Stdio JSON-RPC 2.0 MCP server")

    p_start = sub.add_parser("start", help="Start or reuse per-device daemon and hot WDA session")
    p_start.add_argument("--udid", default=argparse.SUPPRESS)
    p_start.add_argument("--runner")
    p_start.add_argument("--port", type=int)
    p_start.add_argument("--mjpeg-port", type=int)
    p_start.add_argument("--connection", choices=["auto", "usb", "wifi"], help="Transport policy: auto (USB first, Wi-Fi fallback), usb, or wifi")
    p_start.add_argument("--warmup-vlm", action="store_true", help="Preload local L2 VLM asynchronously in background")

    p_stop = sub.add_parser("stop", help="Stop daemon, WDA session, and free local resources")
    p_stop.add_argument("--udid", default=argparse.SUPPRESS)

    p_status = sub.add_parser("status", help="Inspect daemon, thermal power state, and WDA metrics")
    p_status.add_argument("--udid", default=argparse.SUPPRESS)

    p_sleep = sub.add_parser("sleep", help="Immediately disconnect MJPEG to cool down device, unload VLM, or shut down daemon")
    p_sleep.add_argument("--udid", default=argparse.SUPPRESS)
    p_sleep.add_argument("--deep", action="store_true", help="Also unload local VLM server")
    p_sleep.add_argument("--shutdown", action="store_true", help="Cleanly terminate daemon, WDA session, and release port leases")

    p_obs = sub.add_parser("observe", help="Fast screen inspection from RAM ring buffer or pruned accessibility tree")
    p_obs.add_argument("--udid", default=argparse.SUPPRESS)
    p_obs.add_argument("--mode", choices=["ocr", "tree", "image", "both"], default="ocr")
    p_obs.add_argument("--roi", help="ROI preset (top/bottom/center/top_bar/bottom_bar) or JSON [x0,y0,x1,y1]")
    p_obs.add_argument("--accurate", action="store_true")
    p_obs.add_argument("--save", dest="save_path")

    p_frame = sub.add_parser("frame", help="Save latest frame from MJPEG ring buffer to PNG/JPG")
    p_frame.add_argument("--udid", default=argparse.SUPPRESS)
    p_frame.add_argument("output")

    p_act = sub.add_parser("act", help="Execute a single step via hot daemon")
    p_act.add_argument("--udid", default=argparse.SUPPRESS)
    p_act.add_argument("step", help="JSON step or shorthand string, e.g. 'tap Settings' or '{\"tap_xy\":[0.5,0.5]}'")
    p_act.add_argument("--no-guard", action="store_true")
    p_act.add_argument("--cold", action="store_true")
    p_act.add_argument("--out")

    p_batch = sub.add_parser("batch", help="Execute multiple steps continuously in one hot round-trip")
    p_batch.add_argument("--udid", default=argparse.SUPPRESS)
    p_batch.add_argument("steps_json", help="JSON array of steps")
    p_batch.add_argument("--save-macro", help="Compile & save successful steps as a self-healing macro")
    p_batch.add_argument("--no-guard", action="store_true")
    p_batch.add_argument("--out")

    p_macro = sub.add_parser("macro", help="Manage and replay self-healing compiled macros (0-token replay)")
    p_macro.add_argument("--udid", default=argparse.SUPPRESS)
    p_macro.add_argument("action", choices=["list", "run", "delete"])
    p_macro.add_argument("name", nargs="?")
    p_macro.add_argument("--no-guard", action="store_true")
    p_macro.add_argument("--out")

    p_farm = sub.add_parser("farm", help="Run flows or step tasks in parallel across all connected physical iOS devices")
    p_farm.add_argument("tasks_json", help="JSON array of task objects [{name, steps|flow_path|macro}] or path to JSON file")
    p_farm.add_argument("--udids", help="Comma-separated UDIDs (defaults to all connected devices)")
    p_farm.add_argument("--connection", choices=["auto", "usb", "wifi"], default="auto")
    p_farm.add_argument("--out", type=Path)

    p_sim = sub.add_parser("sim", help="Fast macOS iOS Simulator offload via simctl")
    p_sim.add_argument("sim_action", choices=["list", "boot", "shutdown", "install", "launch", "open_url", "screenshot"])
    p_sim.add_argument("--sim-udid", default="booted")
    p_sim.add_argument("--bundle-id")
    p_sim.add_argument("--url")
    p_sim.add_argument("--path")
    p_sim.add_argument("--output")

    p_br = sub.add_parser("bridge", help="Call in-app #if DEBUG route/state bridge over USB port forwarding")
    p_br.add_argument("--udid", default=argparse.SUPPRESS)
    p_br.add_argument("bridge_action", choices=["health", "state", "route", "reset", "seed"])
    p_br.add_argument("--route")
    p_br.add_argument("--params", help="JSON object")
    p_br.add_argument("--scope", default="all")
    p_br.add_argument("--port", type=int, default=9200)

    p_scroll = sub.add_parser("scroll", help="Zero-token local continuous scroll with RAM-frame bottom detection")
    p_scroll.add_argument("--udid", default=argparse.SUPPRESS)
    p_scroll.add_argument("--direction", choices=["up", "down", "left", "right"], default="up")
    p_scroll.add_argument("--count", type=int, default=5)
    p_scroll.add_argument("--duration", type=float, default=0.42)
    p_scroll.add_argument("--interval", type=float, default=0.02)
    p_scroll.add_argument("--no-stop-on-end", action="store_true")

    p_run = sub.add_parser("run", help="Run a JSON flow file with optional external adapter")
    p_run.add_argument("--udid", default=argparse.SUPPRESS)
    p_run.add_argument("flow", type=Path)
    p_run.add_argument("--adapter", help="Path to external project adapter .py")
    p_run.add_argument("--out")
    p_run.add_argument("--cold", action="store_true")
    p_run.add_argument("--no-guard", action="store_true")

    p_tr = sub.add_parser("transfer", help="Universal file push/pull, app install/list, process control, or syslog")
    p_tr.add_argument("--udid", default=argparse.SUPPRESS)
    p_tr.add_argument("action", choices=["install", "apps", "push", "pull", "list", "remove", "processes", "launch", "kill", "syslog"])
    p_tr.add_argument("--bundle-id")
    p_tr.add_argument("--local")
    p_tr.add_argument("--remote")
    p_tr.add_argument("--path")
    p_tr.add_argument("--search")
    p_tr.add_argument("--overwrite", action="store_true")
    p_tr.add_argument("--no-delta", action="store_true", help="Disable lossless SHA-256 incremental skip")
    p_tr.add_argument("--include-noise", action="store_true", help="Include high-frequency sensor/motion lines in syslog")
    p_tr.add_argument("--seconds", type=float, default=3.0)
    p_tr.add_argument("--process")
    p_tr.add_argument("--regex")

    args = parser.parse_args(argv)

    if args.cmd == "mcp":
        from ios_pilot.mcp_server import serve_stdio
        return serve_stdio()
    if args.cmd == "init":
        return cmd_init(args)
    if args.cmd == "doctor":
        return cmd_doctor(args)
    if args.cmd == "devices":
        _emit(asyncio.run(list_usb_devices()))
        return 0
    if args.cmd == "skill-install":
        _emit(install_skill())
        return 0
    if args.cmd == "upgrade":
        from ios_pilot.updater import perform_upgrade
        _emit(perform_upgrade(check_only=args.check))
        return 0
    if args.cmd == "cache-clear":
        removed = []
        for sub_name in ("steps", "elements"):
            d = CACHE_DIR / sub_name
            if d.exists():
                shutil.rmtree(d)
                removed.append(str(d))
        _emit({"ok": True, "cleared": removed})
        return 0
    if args.cmd == "model-setup":
        from ios_pilot.vision import ModelManager, _host_memory_gb
        mgr = ModelManager(load_config())
        model_dir = find_asset_dir("model")
        _emit(
            {
                "host_ram_gb": round(_host_memory_gb(), 1),
                "local_vlm_ready": mgr.is_available(),
                "model_dir": str(model_dir),
                "target_model": mgr.strong,
                "note": (
                    "Optional L2 local VLM (0 cloud tokens). Not required for L0 cache + L1 Apple Vision OCR + L3 host LLM fallback. "
                    "To enable on a new Mac (>=16GB RAM), place llama-server, Qwen3VL-2B-Instruct-Q4_K_M.gguf, and mmproj-*.gguf into model_dir, "
                    "or set vision_url in ~/.config/ios-pilot/config.json to any local OpenAI-compatible VLM (e.g. MLX / Ollama / llama-server)."
                ),
            }
        )
        return 0

    if args.cmd == "farm":
        from ios_pilot.farm import run_fleet
        raw_str = args.tasks_json.strip()
        if raw_str.startswith("["):
            tasks = json.loads(raw_str)
        else:
            tasks = json.loads(Path(raw_str).expanduser().read_text(encoding="utf-8"))
        udid_list = [u.strip() for u in args.udids.split(",") if u.strip()] if args.udids else None
        res = run_fleet(tasks, udids=udid_list, connection=args.connection, out_root=args.out)
        _emit(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "sim":
        from ios_pilot.simulator import simulator_action
        _emit(
            simulator_action(
                args.sim_action,
                udid=args.sim_udid,
                bundle_id=args.bundle_id,
                url=args.url,
                path=args.path,
                output=args.output,
            )
        )
        return 0
    if args.cmd == "macro" and args.action in ("list", "delete"):
        from ios_pilot.macros import delete_macro, list_macros
        if args.action == "list":
            _emit({"macros": list_macros()})
        else:
            _emit({"deleted": delete_macro(args.name), "name": args.name})
        return 0

    udid = _pick_udid(getattr(args, "udid", None))

    if args.cmd == "status":
        try:
            _emit(rpc(udid, "status", timeout=3.0))
        except (FileNotFoundError, ConnectionRefusedError):
            _emit({"udid": udid, "running": False})
        return 0

    if args.cmd == "stop":
        try:
            _emit(rpc(udid, "stop", timeout=5.0))
        except (FileNotFoundError, ConnectionRefusedError):
            _emit({"udid": udid, "stopped": True})
            return 0
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with device_lock(udid, "daemon"):
                    return 0
            except RuntimeError:
                time.sleep(0.08)
        raise RuntimeError("Daemon did not exit cleanly within 10s")

    if args.cmd == "start":
        ensure_daemon(udid)
        _emit(
            rpc(
                udid,
                "start",
                timeout=60.0,
                runner=args.runner,
                port=args.port,
                mjpeg_port=args.mjpeg_port,
                connection=args.connection,
                warmup_vlm=args.warmup_vlm,
            )
        )
        return 0

    if args.cmd == "bridge":
        ensure_daemon(udid)
        params_obj = json.loads(args.params) if args.params else {}
        mapping = {
            "health": ("GET", "/__qa/health", None),
            "state": ("GET", "/__qa/state", None),
            "route": ("POST", "/__qa/route", {"route": args.route or "", "params": params_obj}),
            "reset": ("POST", "/__qa/reset", {"scope": args.scope}),
            "seed": ("POST", "/__qa/seed", params_obj),
        }
        method, path, payload = mapping[args.bridge_action]
        _emit(rpc(udid, "debug_bridge", timeout=15.0, method=method, path=path, payload=payload, port=args.port))
        return 0

    if args.cmd == "sleep":
        try:
            res = rpc(udid, "power_sleep", timeout=5.0, deep=args.deep, shutdown=args.shutdown)
        except (FileNotFoundError, ConnectionRefusedError):
            _emit({"udid": udid, "already_stopped": True, "shutting_down": False, "power_state": "STOPPED"})
            return 0
        _emit(res)
        if args.shutdown:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    with device_lock(udid, "daemon"):
                        return 0
                except RuntimeError:
                    time.sleep(0.08)
            raise RuntimeError("Daemon did not exit cleanly within 10s")
        return 0

    if args.cmd == "transfer":
        ensure_daemon(udid)
        params = {
            k: v
            for k, v in {
                "action": args.action,
                "bundle_id": args.bundle_id,
                "local": args.local,
                "remote": args.remote,
                "path": args.path,
                "search": args.search,
                "overwrite": args.overwrite,
                "incremental": not args.no_delta,
                "include_noise": args.include_noise,
                "seconds": args.seconds,
                "process": args.process,
                "regex": args.regex,
            }.items()
            if v is not None
        }
        _emit(rpc(udid, "transfer", timeout=120.0, params=params))
        return 0

    # Ensure hot WDA session is ready for all visual/action commands.
    state = ensure_daemon(udid)
    if state.get("mode") != "wda":
        rpc(udid, "start", timeout=60.0)

    if args.cmd == "observe":
        roi_val = json.loads(args.roi) if args.roi and args.roi.lstrip().startswith("[") else args.roi
        res = rpc(udid, "observe", timeout=15.0, mode=args.mode, roi=roi_val, accurate=args.accurate, save_path=args.save_path)
        if "image_jpeg_b64" in res:
            res["image_jpeg_b64"] = f"<base64:{len(res['image_jpeg_b64'])} chars>"
        _emit(res)
        return 0

    if args.cmd == "frame":
        res = rpc(udid, "observe", timeout=15.0, mode="none", save_path=args.output, include_app=False)
        _emit(res)
        return 0

    if args.cmd == "act":
        raw_step = json.loads(args.step) if args.step.lstrip().startswith("{") else args.step
        res = rpc(
            udid,
            "act",
            timeout=60.0,
            steps=[raw_step],
            guard=not args.no_guard,
            cold=args.cold,
            out=args.out,
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "batch":
        steps = json.loads(args.steps_json)
        res = rpc(
            udid,
            "batch",
            timeout=max(30.0, len(steps) * 12.0),
            steps=steps,
            guard=not args.no_guard,
            save_macro=args.save_macro,
            out=args.out,
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "macro":
        res = rpc(
            udid,
            "run_macro",
            timeout=180.0,
            name=args.name,
            guard=not args.no_guard,
            out=args.out,
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "scroll":
        res = rpc(
            udid,
            "scroll",
            timeout=60.0,
            direction=args.direction,
            count=args.count,
            duration=args.duration,
            interval=args.interval,
            stop_on_end=not args.no_stop_on_end,
        )
        _emit(res)
        return 0

    if args.cmd == "run":
        spec = json.loads(args.flow.read_text(encoding="utf-8"))
        steps = spec.get("步骤") or spec.get("steps")
        if not steps:
            raise ValueError("Flow file missing 'steps' / '步骤'")
        res = rpc(
            udid,
            "run_flow",
            timeout=300.0,
            steps=steps,
            spec=spec,
            adapter=args.adapter,
            out=args.out,
            cold=args.cold,
            guard=not args.no_guard,
            isolated_cache=True,
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    return 2


def entry() -> None:
    try:
        raise SystemExit(main())
    except (Exception, KeyboardInterrupt) as exc:
        print(f"ios-pilot error: {type(exc).__name__}: {exc}", file=sys.stderr)
        if os.getenv("IOS_PILOT_TRACE"):
            raise
        raise SystemExit(1)


if __name__ == "__main__":
    entry()
