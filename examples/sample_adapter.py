"""Example external project adapter template for `ios-pilot run --adapter`.

Keep project-specific verification logic inside your own app repository —
never inside ios-device-pilot.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


class Adapter:
    def __init__(self, out: Path | None, device: str, spec: dict[str, Any]):
        self.out = out
        self.device = device
        self.spec = spec
        # Optional cache context string/list mixed into step locator cache keys
        self.cache_context = [spec.get("name", "default")]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def before_run(self, flow: Any) -> None:
        """Called once before the first step runs."""

    def checkpoint(self, label: str, flow: Any) -> None:
        """Called when a flow executes {'checkpoint': '<label>'} / '取证 <label>'."""
        if self.out is not None:
            frame = flow.screen.fresh(max_age_ms=100.0)
            frame.image.save(self.out / f"checkpoint-{label}.png", format="PNG")

    def after_run(self, flow: Any) -> None:
        """Called once after all steps succeed (e.g. pull artifacts and validate)."""
