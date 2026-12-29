"""Self-healing compiled macros (Tier 1): explore once, replay at native speed with 0 tokens.

A compiled macro stores verified normalized coordinates + compact local visual patches
for each locator step so subsequent runs execute locally in a tight W3C Actions loop.
If UI drift causes a patch check to fail, execution halts at that exact step, attempts
local L1/L2 self-healing (updating the macro in place), or escalates to L3 host vision.
"""
from __future__ import annotations

import base64
import fcntl
import json
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from PIL import Image

from ios_pilot.config import cache_subdir
from ios_pilot.frames import Frame, crop_region, thumb_delta

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _encode_gray(img: Image.Image) -> str:
    return base64.b64encode(img.tobytes()).decode("ascii")


def _patch_distance(img: Image.Image, raw_b64: str) -> float:
    raw = base64.b64decode(raw_b64, validate=True)
    expected = img.size[0] * img.size[1]
    if len(raw) != expected:
        raise ValueError(f"Patch byte length {len(raw)} != expected {expected}")
    return thumb_delta(img, Image.frombytes("L", img.size, raw))


def validate_macro_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or not _NAME_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid macro name {name!r}; use [A-Za-z0-9_.-] (1-80 chars).")
    return cleaned


def macro_path(name: str) -> Path:
    return cache_subdir("macros") / f"{validate_macro_name(name)}.json"


def list_macros() -> list[dict[str, Any]]:
    folder = cache_subdir("macros")
    items = []
    for p in sorted(folder.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            items.append(
                {
                    "name": p.stem,
                    "steps": len(data.get("steps", [])),
                    "updated_at": data.get("updated_at"),
                    "self_heals": data.get("self_heals", 0),
                    "runs": data.get("runs", 0),
                }
            )
        except (OSError, ValueError):
            continue
    return items


def load_macro(name: str) -> dict[str, Any]:
    path = macro_path(name)
    if not path.is_file():
        raise FileNotFoundError(f"Macro '{name}' not found at {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_macro(name: str, payload: dict[str, Any]) -> Path:
    path = macro_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = path.with_suffix(".lock")
    payload = dict(payload)
    payload["name"] = validate_macro_name(name)
    payload["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with lock_file.open("a") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                tmp = Path(fh.name)
            tmp.replace(path)
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    return path


def delete_macro(name: str) -> bool:
    path = macro_path(name)
    lock_file = path.with_suffix(".lock")
    if not path.is_file():
        return False
    with lock_file.open("a") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            removed = path.is_file()
            path.unlink(missing_ok=True)
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    return removed


def build_patch_anchor(frame: Frame, point: tuple[float, float]) -> dict[str, Any]:
    return {
        "point": [round(point[0], 5), round(point[1], 5)],
        "size": list(frame.size),
        "region": _encode_gray(crop_region(frame.image, point[0], point[1])),
    }


def verify_patch_anchor(frame: Frame, anchor: dict[str, Any], *, max_delta: float = 3.2) -> tuple[bool, float]:
    size = anchor.get("size")
    pt = anchor.get("point")
    region_b64 = anchor.get("region")
    if not size or not pt or not region_b64 or list(frame.size) != list(size):
        return False, 999.0
    try:
        dist = _patch_distance(crop_region(frame.image, float(pt[0]), float(pt[1])), str(region_b64))
    except (ValueError, TypeError, OSError):
        return False, 999.0
    return dist <= max_delta, round(dist, 3)
