"""Lightweight iOS Simulator offload helper (Tier 3).

Offloads pure UI/logic verification to fast macOS Simulators via `xcrun simctl`
while keeping physical hardware free for gestures, sensors, ReplayKit, and cross-app tests.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any


def _simctl(*args: str, timeout: float = 30.0) -> str:
    proc = subprocess.run(
        ["xcrun", "simctl", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"simctl {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def list_simulators(*, booted_only: bool = False) -> list[dict[str, Any]]:
    raw = json.loads(_simctl("list", "devices", "-j"))
    out: list[dict[str, Any]] = []
    for runtime, devs in (raw.get("devices") or {}).items():
        if "iOS" not in runtime:
            continue
        for d in devs:
            if not d.get("isAvailable", True):
                continue
            if booted_only and d.get("state") != "Booted":
                continue
            out.append(
                {
                    "udid": d["udid"],
                    "name": d["name"],
                    "state": d["state"],
                    "runtime": runtime.rsplit(".", 1)[-1],
                }
            )
    return out


def simulator_action(action: str, *, udid: str = "booted", **kwargs: Any) -> dict[str, Any]:
    if action == "list":
        return {"simulators": list_simulators(booted_only=bool(kwargs.get("booted_only", False)))}
    if action == "boot":
        _simctl("boot", udid, timeout=45.0)
        return {"booted": udid}
    if action == "shutdown":
        _simctl("shutdown", udid, timeout=30.0)
        return {"shutdown": udid}
    if action == "install":
        app_path = str(Path(kwargs["path"]).expanduser().resolve())
        _simctl("install", udid, app_path, timeout=60.0)
        return {"installed": app_path, "udid": udid}
    if action == "launch":
        out = _simctl("launch", udid, str(kwargs["bundle_id"]), *list(kwargs.get("args") or []), timeout=30.0)
        return {"launched": kwargs["bundle_id"], "output": out.strip()}
    if action == "open_url":
        _simctl("openurl", udid, str(kwargs["url"]), timeout=15.0)
        return {"opened_url": kwargs["url"], "udid": udid}
    if action == "screenshot":
        dst = Path(kwargs["output"]).expanduser().resolve()
        dst.parent.mkdir(parents=True, exist_ok=True)
        _simctl("io", udid, "screenshot", str(dst), timeout=15.0)
        return {"screenshot": str(dst), "udid": udid}
    raise ValueError(f"Unsupported simulator action: {action}")
