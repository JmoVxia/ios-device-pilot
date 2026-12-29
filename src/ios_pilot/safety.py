"""Safety guardrails for continuous autonomous execution.

Pauses batched execution and returns full live context whenever the device
encounters system permission prompts, destructive confirmations, payment gates,
or unexpected foreground app switches.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

# High-confidence multi-word/system phrases safe for substring matching anywhere on screen.
PERMISSION_STRONG_PHRASES: tuple[str, ...] = (
    "使用app时允许",
    "仅使用期间允许",
    "允许一次",
    "要求app不跟踪",
    "想要访问",
    "想要向您发送通知",
    "想要使用蓝牙",
    "想要查找并连接",
    "信任此电脑",
    "allow while using app",
    "allow once",
    "ask app not to track",
    "would like to access",
    "would like to send you notifications",
    "would like to use bluetooth",
    "would like to find and connect",
    "trust this computer",
)

# Short standalone alert button labels must match as exact lines AND appear in an allow/deny pair
# so ordinary words like "Allowed", "Halloween", or Settings labels ("允许后台刷新") never false-positive.
PERMISSION_BUTTON_PAIRS: tuple[tuple[frozenset[str], frozenset[str]], ...] = (
    (frozenset({"允许", "好"}), frozenset({"不允许", "拒绝"})),
    (frozenset({"allow", "ok"}), frozenset({"don'tallow", "dontallow", "disallow"})),
)

# Keep exported alias for backward compatibility.
PERMISSION_KEYWORDS: tuple[str, ...] = PERMISSION_STRONG_PHRASES

DESTRUCTIVE_KEYWORDS: tuple[str, ...] = (
    "确认删除",
    "删除账户",
    "注销账号",
    "永久删除",
    "抹掉所有内容",
    "清空全部",
    "确认付款",
    "确认支付",
    "立即支付",
    "订阅并付款",
    "双击侧边按钮支付",
    "delete permanently",
    "delete account",
    "erase all content",
    "confirm purchase",
    "pay now",
    "double click to pay",
)


@dataclass(frozen=True)
class GuardHit:
    reason: str
    category: str
    matched: str


def _normalize(text: str) -> str:
    return "".join(text.lower().split())


def check_guard(
    *,
    ocr_texts: Iterable[str],
    active_bundle: str | None = None,
    expected_bundle: str | None = None,
    allow_system_prompts: bool = False,
    allow_destructive: bool = False,
) -> GuardHit | None:
    """Inspect current screen texts and foreground app for stop-and-verify conditions."""
    if expected_bundle and active_bundle and active_bundle != expected_bundle:
        if active_bundle == "com.apple.springboard" and not allow_system_prompts:
            return GuardHit(
                reason=f"Foreground switched to SpringBoard while expecting {expected_bundle}",
                category="unexpected_system_overlay",
                matched=active_bundle,
            )
        if active_bundle != "com.apple.springboard":
            return GuardHit(
                reason=f"Foreground app mismatch: active={active_bundle}, expected={expected_bundle}",
                category="foreground_mismatch",
                matched=active_bundle,
            )

    joined = [_normalize(t) for t in ocr_texts if t]
    exact_lines = set(joined)
    if not allow_system_prompts:
        for line in joined:
            for kw in PERMISSION_STRONG_PHRASES:
                if _normalize(kw) in line:
                    return GuardHit(
                        reason=f"Detected system permission/trust prompt containing '{kw}'",
                        category="permission_prompt",
                        matched=kw,
                    )
        for allow_set, deny_set in PERMISSION_BUTTON_PAIRS:
            allow_hit = exact_lines & allow_set
            deny_hit = exact_lines & deny_set
            if allow_hit and deny_hit:
                matched = f"{sorted(allow_hit)[0]}/{sorted(deny_hit)[0]}"
                return GuardHit(
                    reason=f"Detected permission alert button pair ({matched})",
                    category="permission_prompt",
                    matched=matched,
                )

    if not allow_destructive:
        for line in joined:
            for kw in DESTRUCTIVE_KEYWORDS:
                if _normalize(kw) in line:
                    return GuardHit(
                        reason=f"Detected destructive or payment confirmation containing '{kw}'",
                        category="destructive_or_payment",
                        matched=kw,
                    )

    return None
