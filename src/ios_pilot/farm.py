"""Multi-device parallel fleet runner (Tier 3).

Runs flows or action batches concurrently across all connected physical iOS devices
with automatic per-device port isolation (8100+i / 9100+i) and aggregated speedup metrics.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import time
from typing import Any

from ios_pilot.config import ensure_daemon, load_config, rpc
from ios_pilot.transfer import list_usb_devices


def _unique_connected_udids() -> list[str]:
    devices = asyncio.run(list_usb_devices())
    seen: list[str] = []
    for d in devices:
        u = d["udid"]
        if u not in seen:
            seen.append(u)
    return seen


def _ensure_device_ready(udid: str, slot: int, connection: str) -> dict[str, Any]:
    """Reuse an already-running WDA session if active; otherwise start on isolated ports."""
    cfg = load_config()
    base_wda = int(cfg.get("wda_port", 8100))
    base_mjpeg = int(cfg.get("mjpeg_port", 9100))
    state = ensure_daemon(udid)
    if state.get("mode") == "wda":
        return state
    return rpc(
        udid,
        "start",
        timeout=65.0,
        port=base_wda + slot,
        mjpeg_port=base_mjpeg + slot,
        connection=connection,
    )


def run_fleet(
    tasks: list[dict[str, Any]],
    *,
    udids: list[str] | None = None,
    connection: str = "auto",
    guard: bool = True,
    out_root: Path | None = None,
) -> dict[str, Any]:
    """Execute `tasks` in parallel across multiple real iOS devices.

    Each task dict supports:
    - {"name": "...", "flow_path": "..."} OR {"name": "...", "steps": [...]}
    - optional "adapter", "cold", "udid" (pin to specific device)
    """
    if not tasks:
        raise ValueError("tasks must be a non-empty list")

    fleet = list(udids) if udids else _unique_connected_udids()
    if not fleet:
        raise RuntimeError("No connected physical iOS devices found for fleet execution.")

    wall_start = time.monotonic()

    # Step 1: Ensure all devices in the fleet are hot in parallel.
    ready_states: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(fleet)) as pool:
        futs = {
            pool.submit(_ensure_device_ready, u, idx, connection): u
            for idx, u in enumerate(fleet)
        }
        for fut in as_completed(futs):
            u = futs[fut]
            ready_states[u] = fut.result()

    # Step 2: Partition tasks across devices (respecting pinned udid, round-robin otherwise).
    queues: dict[str, list[tuple[int, dict[str, Any]]]] = {u: [] for u in fleet}
    rr = 0
    for idx, task in enumerate(tasks):
        pinned = task.get("udid")
        if pinned and pinned in queues:
            queues[pinned].append((idx, task))
        else:
            queues[fleet[rr % len(fleet)]].append((idx, task))
            rr += 1

    def _run_device_queue(u: str, items: list[tuple[int, dict[str, Any]]]) -> list[dict[str, Any]]:
        results = []
        for idx, task in items:
            t0 = time.monotonic()
            name = str(task.get("name") or f"task-{idx + 1}")
            task_out = str((out_root / f"{u[-6:]}-{name}").resolve()) if out_root else None
            try:
                if task.get("macro"):
                    res = rpc(
                        u,
                        "run_macro",
                        timeout=180.0,
                        name=task["macro"],
                        guard=guard,
                        out=task_out,
                    )
                elif task.get("flow_path"):
                    fp = Path(task["flow_path"]).expanduser().resolve()
                    spec = json.loads(fp.read_text(encoding="utf-8"))
                    steps = spec.get("步骤") or spec.get("steps")
                    res = rpc(
                        u,
                        "run_flow",
                        timeout=300.0,
                        steps=steps,
                        spec=spec,
                        adapter=task.get("adapter"),
                        out=task_out,
                        cold=bool(task.get("cold", False)),
                        guard=guard,
                        isolated_cache=True,
                    )
                else:
                    steps = task.get("steps") or []
                    res = rpc(
                        u,
                        "batch",
                        timeout=max(30.0, len(steps) * 12.0),
                        steps=steps,
                        guard=guard,
                        out=task_out,
                    )
                results.append(
                    {
                        "index": idx,
                        "name": name,
                        "udid": u,
                        "ok": bool(res.get("ok")),
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                        "report": res,
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "index": idx,
                        "name": name,
                        "udid": u,
                        "ok": False,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
        return results

    all_results: list[dict[str, Any]] = []
    active_devices = [u for u, q in queues.items() if q]
    with ThreadPoolExecutor(max_workers=max(1, len(active_devices))) as pool:
        futs = {pool.submit(_run_device_queue, u, queues[u]): u for u in active_devices}
        for fut in as_completed(futs):
            all_results.extend(fut.result())

    all_results.sort(key=lambda r: r["index"])
    wall_ms = round((time.monotonic() - wall_start) * 1000.0, 2)
    serial_sum_ms = round(sum(r["elapsed_ms"] for r in all_results), 2)
    speedup = round(serial_sum_ms / wall_ms, 2) if wall_ms > 0 else 1.0

    return {
        "ok": all(r["ok"] for r in all_results),
        "devices_used": active_devices,
        "task_count": len(all_results),
        "wall_ms": wall_ms,
        "serial_sum_ms": serial_sum_ms,
        "parallel_speedup": speedup,
        "results": all_results,
    }
