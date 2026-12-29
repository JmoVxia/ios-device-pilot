"""Structured diagnostic classification for common real-device iOS failures.

Maps raw Apple/WDA/usbmux errors into stable machine-readable error codes and
one-line human/agent remediation hints so AI agents never waste retries on
non-recoverable states like a locked screen or expired signing profile.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Diagnostic:
    code: str
    retryable: bool
    summary: str
    hint: str

    def to_dict(self, raw_error: str) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "retryable": self.retryable,
            "summary": self.summary,
            "hint": self.hint,
            "raw_error": raw_error[:400],
        }


_RULES: tuple[tuple[tuple[str, ...], Diagnostic], ...] = (
    (
        ("code=41", "not authorized for performing ui testing", "device is locked", "手机已锁定", "passcode"),
        Diagnostic(
            code="DEVICE_LOCKED",
            retryable=False,
            summary="iOS device screen is locked.",
            hint="Unlock the iPhone/iPad screen and keep it awake, then retry.",
        ),
    ),
    (
        ("developer mode", "enable developer mode", "disabled developer mode"),
        Diagnostic(
            code="DEVELOPER_MODE_OFF",
            retryable=False,
            summary="Developer Mode is disabled on the iOS device.",
            hint="Enable Settings -> Privacy & Security -> Developer Mode and reboot the device.",
        ),
    ),
    (
        ("code signature", "provisioning profile", "validity period", "untrusted developer", "has expired", "0xe8008015", "0xe8008016"),
        Diagnostic(
            code="WDA_SIGNATURE_EXPIRED",
            retryable=False,
            summary="WebDriverAgent signing certificate or provisioning profile expired / untrusted.",
            hint="Re-sign and reinstall WebDriverAgentRunner via Xcode (or trust the developer cert in Settings -> General -> VPN & Device Management).",
        ),
    ),
    (
        ("not trusted", "not paired", "pairing record", "pair record", "invalidhostid", "user denied pairing", "pairingdialog"),
        Diagnostic(
            code="DEVICE_UNTRUSTED",
            retryable=False,
            summary="Device has not trusted this Mac.",
            hint="Unlock the device, tap 'Trust This Computer', and enter the passcode.",
        ),
    ),
    (
        ("no such device", "device not found", "muxerror", "usbmux", "broken pipe", "connection refused", "usb disconnect", "device disconnected"),
        Diagnostic(
            code="USB_OR_TRANSPORT_DISCONNECTED",
            retryable=True,
            summary="USB/network transport disconnected or device unplugged.",
            hint="Check the USB cable / Wi-Fi connection, then call device_status(auto_start=true) to reconnect.",
        ),
    ),
    (
        ("address already in use", "port forward"),
        Diagnostic(
            code="PORT_CONFLICT",
            retryable=True,
            summary="Local TCP forwarding port is already in use.",
            hint="Let ios-pilot auto-allocate free ports (omit --port) or stop the conflicting process.",
        ),
    ),
)


def classify_error(exc_or_msg: BaseException | str) -> Diagnostic | None:
    text = f"{type(exc_or_msg).__name__}: {exc_or_msg}" if isinstance(exc_or_msg, BaseException) else str(exc_or_msg)
    low = text.lower()
    for needles, diag in _RULES:
        if any(n in low for n in needles):
            return diag
    return None
