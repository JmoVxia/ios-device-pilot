"""Lazy persistent MJPEG ring buffer (latest-frame only), zero-copy JPEG & fast OCR.

Thermal & latency guarantees:
- Pure coordinate taps NEVER connect to MJPEG.
- When visual inspection is requested, opens ONE persistent MJPEG TCP connection and
  keeps ONLY the newest frame in RAM (old frames dropped immediately -> zero backlog).
- Calling disconnect() drops the TCP socket so WDA stops encoding frames immediately
  with ZERO /appium/settings HTTP writes.
"""
from __future__ import annotations

import base64
import contextlib
import io
import socket
import sys
import threading
import time
from typing import Any

from PIL import Image, ImageChops, ImageStat

from ios_pilot.config import find_asset_dir


def read_next_jpeg(stream: Any) -> bytes:
    """Read a single JPEG payload from a continuous MJPEG multipart stream."""
    size = 0
    for _ in range(64):
        row = stream.readline(4096)
        if not row:
            raise EOFError("MJPEG stream closed")
        low = row.lower()
        if low.startswith(b"content-length:"):
            size = int(row.split(b":", 1)[1].strip())
        elif row in (b"\r\n", b"\n") and size > 0:
            break
    if not 0 < size <= 24 * 1024 * 1024:
        raise IOError(f"Invalid MJPEG frame size: {size}")
    data = stream.read(size)
    if len(data) != size or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise IOError("Incomplete or corrupted MJPEG JPEG frame")
    return data


def read_single_http_jpeg(port: int, timeout: float = 3.0) -> bytes:
    """Fallback one-shot JPEG read when persistent streaming is disabled."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(b"GET / HTTP/1.0\r\n\r\n")
        with sock.makefile("rb") as stream:
            header = stream.readline(2048)
            if not header.startswith(b"HTTP/1.") or header.split()[1] != b"200":
                raise IOError("MJPEG server did not return HTTP 200")
            return read_next_jpeg(stream)


class Frame:
    """Lazy-decoded frame container preserving raw JPEG bytes to avoid re-encoding."""

    __slots__ = ("raw_jpeg", "timestamp", "seq", "_image", "_thumb")

    def __init__(self, raw_jpeg: bytes, timestamp: float, seq: int = 0):
        self.raw_jpeg = raw_jpeg
        self.timestamp = timestamp
        self.seq = seq
        self._image: Image.Image | None = None
        self._thumb: Image.Image | None = None

    @property
    def image(self) -> Image.Image:
        if self._image is None:
            with Image.open(io.BytesIO(self.raw_jpeg), formats=["JPEG"]) as img:
                img.load()
                self._image = img.convert("RGB")
        return self._image

    @property
    def size(self) -> tuple[int, int]:
        return self.image.size

    @property
    def thumb(self) -> Image.Image:
        if self._thumb is None:
            self._thumb = self.image.convert("L").resize((48, 88), Image.Resampling.BOX)
        return self._thumb

    def jpeg_for_model(self, max_short_side: int = 720, quality: int = 60) -> bytes:
        img = self.image
        short_side = min(img.size)
        if short_side <= max_short_side and len(self.raw_jpeg) <= 180_000:
            return self.raw_jpeg
        scale = min(1.0, max_short_side / short_side)
        if scale < 1.0:
            new_size = (max(1, round(img.size[0] * scale)), max(1, round(img.size[1] * scale)))
            img = img.resize(new_size, Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()


def thumb_delta(a: Image.Image, b: Image.Image) -> float:
    diff = ImageChops.difference(a, b)
    return float(ImageStat.Stat(diff).mean[0])


def encode_gray_patch(img: Image.Image) -> str:
    return base64.b64encode(img.tobytes()).decode("ascii")


def gray_patch_distance(img: Image.Image, raw_b64: str) -> float:
    try:
        raw = base64.b64decode(raw_b64, validate=True)
        expected = img.size[0] * img.size[1]
        if len(raw) != expected:
            return 999.0
        return thumb_delta(img, Image.frombytes("L", img.size, raw))
    except (ValueError, TypeError, OSError):
        return 999.0


def has_cjk_language(languages: list[str] | tuple[str, ...]) -> bool:
    return any(str(lang).lower().startswith(("zh", "ja", "ko")) for lang in (languages or ()))


def needs_accurate_ocr(languages: list[str] | tuple[str, ...], targets: list[str] | None = None) -> bool:
    """Apple Vision Fast OCR does not support CJK scripts (emits garbled Latin chars).

    - When explicit targets are given: use Accurate immediately if any target has non-ASCII chars;
      keep 30ms Fast OCR for pure-ASCII targets.
    - When inspecting full screen (observe / guardrails): use Accurate when CJK languages are configured.
    """
    if targets is not None:
        return any(any(ord(ch) > 127 for ch in str(t)) for t in targets)
    return has_cjk_language(languages)


def crop_region(image: Image.Image, x: float, y: float) -> Image.Image:
    w, h = image.size
    left = max(0, int(w * (x - 0.14)))
    top = max(0, int(h * (y - 0.035)))
    right = min(w, int(w * (x + 0.14)))
    bottom = min(h, int(h * (y + 0.035)))
    if right <= left or bottom <= top:
        return image.convert("L").resize((44, 16), Image.Resampling.BOX)
    return image.crop((left, top, right, bottom)).convert("L").resize((44, 16), Image.Resampling.BOX)


class ScreenStream:
    """Lazy persistent MJPEG reader storing only the newest frame in memory."""

    def __init__(self, port: int):
        self.port = port
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._latest: Frame | None = None
        self._seq = 0
        self._error: Exception | None = None
        self.last_used: float = 0.0
        self.connected = False
        self.frames_received = 0
        self.recent_ms: list[float] = []

    def _record_ms(self, ms: float) -> None:
        self.recent_ms.append(round(ms, 2))
        if len(self.recent_ms) > 100:
            self.recent_ms = self.recent_ms[-100:]

    def _reader_loop(self) -> None:
        while not self._stop.is_set():
            sock: socket.socket | None = None
            try:
                sock = socket.create_connection(("127.0.0.1", self.port), timeout=4.0)
                sock.settimeout(4.0)
                with self._cond:
                    self._sock = sock
                    self.connected = True
                    self._error = None
                sock.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n")
                with sock.makefile("rb") as stream:
                    status_line = stream.readline(2048)
                    if not status_line.startswith(b"HTTP/1.") or status_line.split()[1] != b"200":
                        raise IOError(f"MJPEG bad status: {status_line!r}")
                    # Consume HTTP response headers up to blank line
                    for _ in range(40):
                        hdr = stream.readline(2048)
                        if not hdr or hdr in (b"\r\n", b"\n"):
                            break
                    while not self._stop.is_set():
                        raw = read_next_jpeg(stream)
                        now = time.monotonic()
                        with self._cond:
                            self._seq += 1
                            self.frames_received += 1
                            self._latest = Frame(raw, now, self._seq)
                            self._error = None
                            self._cond.notify_all()
            except Exception as exc:
                if self._stop.is_set():
                    break
                with self._cond:
                    self._error = exc
                    self.connected = False
                    self._cond.notify_all()
                time.sleep(0.15)
            finally:
                with self._cond:
                    if self._sock is sock:
                        self._sock = None
                    self.connected = False
                if sock is not None:
                    with contextlib.suppress(Exception):
                        sock.close()

    def connect(self) -> None:
        with self._cond:
            self.last_used = time.monotonic()
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._error = None
            self._thread = threading.Thread(target=self._reader_loop, name=f"mjpeg-{self.port}", daemon=True)
            self._thread.start()

    def disconnect(self) -> bool:
        """Immediately tear down the MJPEG socket so WDA halts GPU frame encoding."""
        was_running = False
        with self._cond:
            was_running = self._thread is not None and self._thread.is_alive()
            self._stop.set()
            sock = self._sock
            self._sock = None
            self.connected = False
            self._latest = None
            self._cond.notify_all()
        if sock is not None:
            with contextlib.suppress(Exception):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(Exception):
                sock.close()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        self._thread = None
        return was_running

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def peek_latest(self) -> Frame | None:
        """Zero-cost RAM peek for failure blackbox capture — NEVER wakes an idle MJPEG stream."""
        with self._cond:
            return self._latest

    def fresh(self, max_age_ms: float = 120.0, timeout: float = 3.5, require_new: bool = False) -> Frame:
        """Return the latest frame from RAM (<15ms hot), lazily connecting if idle."""
        begin = time.monotonic()
        self.connect()
        deadline = begin + timeout

        with self._cond:
            min_seq = self._seq + 1 if require_new else 0
            while True:
                now = time.monotonic()
                latest = self._latest
                if latest is not None and latest.seq >= min_seq:
                    age_ms = (now - latest.timestamp) * 1000.0
                    if age_ms <= max_age_ms or not require_new and age_ms <= max(max_age_ms, 180.0):
                        self.last_used = now
                        self._record_ms((now - begin) * 1000.0)
                        return latest
                remaining = deadline - now
                if remaining <= 0:
                    err = self._error
                    raise TimeoutError(f"Timed out waiting for fresh MJPEG frame ({err or 'no frame received'})")
                self._cond.wait(timeout=min(remaining, 0.2))

    def wait_settled(
        self,
        *,
        baseline: Frame | None = None,
        min_change: float = 1.5,
        quiet_delta: float = 0.9,
        quiet_ms: float = 120.0,
        timeout: float = 3.0,
    ) -> tuple[Frame, bool]:
        """Event-driven wait: return immediately once screen changes and stays quiet for quiet_ms.

        When baseline is omitted, waits a brief onset window (~0.25s) before concluding a static
        screen is already settled so an animation that has not started its first frame yet is not
        skipped prematurely. Thresholds tolerate subtle MJPEG compression jitter.
        """
        start = time.monotonic()
        deadline = start + timeout
        prev = baseline or self.fresh(max_age_ms=150.0)
        changed = False
        onset_deadline = start + min(0.25, timeout * 0.25) if baseline is None else deadline
        quiet_since: float | None = None

        while time.monotonic() < deadline:
            time.sleep(0.035)
            cur = self.fresh(max_age_ms=120.0)
            now = time.monotonic()
            diff = thumb_delta(prev.thumb, cur.thumb)
            if not changed:
                if diff >= min_change:
                    changed = True
                    quiet_since = None
                elif baseline is None and now >= onset_deadline:
                    if diff <= quiet_delta:
                        if quiet_since is None:
                            quiet_since = now
                        elif (now - quiet_since) * 1000.0 >= quiet_ms:
                            return cur, False
                    else:
                        quiet_since = None
            else:
                if diff <= quiet_delta:
                    if quiet_since is None:
                        quiet_since = now
                    elif (now - quiet_since) * 1000.0 >= quiet_ms:
                        return cur, True
                else:
                    quiet_since = None
            prev = cur

        return self.fresh(max_age_ms=150.0), changed


# Named normalized ROI presets [x0, y0, x1, y1] for 3-4x faster local OCR.
ROI_PRESETS: dict[str, tuple[float, float, float, float]] = {
    "top": (0.0, 0.0, 1.0, 0.25),
    "bottom": (0.0, 0.72, 1.0, 1.0),
    "center": (0.05, 0.25, 0.95, 0.75),
    "left": (0.0, 0.0, 0.5, 1.0),
    "right": (0.5, 0.0, 1.0, 1.0),
    "top_bar": (0.0, 0.0, 1.0, 0.14),
    "bottom_bar": (0.0, 0.84, 1.0, 1.0),
}


def resolve_roi(roi: Any) -> tuple[float, float, float, float] | None:
    if roi is None:
        return None
    if isinstance(roi, str):
        key = roi.strip().lower()
        if key not in ROI_PRESETS:
            raise ValueError(f"Unknown ROI preset {roi!r}; valid: {sorted(ROI_PRESETS)}")
        return ROI_PRESETS[key]
    if isinstance(roi, (list, tuple)) and len(roi) == 4:
        x0, y0, x1, y1 = (float(v) for v in roi)
        if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
            raise ValueError(f"Invalid ROI bounds: {roi!r}")
        return (x0, y0, x1, y1)
    raise ValueError(f"Invalid ROI specification: {roi!r}")


def recognize_ocr(
    raw_jpeg: bytes,
    languages: list[str],
    *,
    accurate: bool = False,
    roi: Any = None,
    frame: Frame | None = None,
) -> list[tuple[str, float, float, float, float]]:
    """Run native macOS Vision OCR directly on raw JPEG bytes (or cropped ROI for ~10-15ms speed)."""
    vision_dir = find_asset_dir("vision")
    if vision_dir.exists() and str(vision_dir) not in sys.path:
        sys.path.append(str(vision_dir))

    box_roi = resolve_roi(roi)
    ocr_bytes = raw_jpeg
    if box_roi is not None:
        img = frame.image if frame is not None else Frame(raw_jpeg, 0.0).image
        w, h = img.size
        crop_px = (
            max(0, int(round(w * box_roi[0]))),
            max(0, int(round(h * box_roi[1]))),
            min(w, int(round(w * box_roi[2]))),
            min(h, int(round(h * box_roi[3]))),
        )
        cropped = img.crop(crop_px)
        buf = io.BytesIO()
        cropped.save(buf, format="JPEG", quality=75)
        ocr_bytes = buf.getvalue()

    import objc
    import Vision
    from Foundation import NSData, NSDictionary

    with objc.autorelease_pool():
        req = Vision.VNRecognizeTextRequest.alloc().init()
        level = (
            Vision.VNRequestTextRecognitionLevelAccurate
            if accurate
            else Vision.VNRequestTextRecognitionLevelFast
        )
        req.setRecognitionLevel_(level)
        req.setUsesLanguageCorrection_(False)
        req.setRecognitionLanguages_(languages)
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(
            NSData.dataWithBytes_length_(ocr_bytes, len(ocr_bytes)),
            NSDictionary.dictionary(),
        )
        ok, err = handler.performRequests_error_([req], None)
        if not ok:
            raise RuntimeError(f"macOS Vision OCR failed: {err}")
        results: list[tuple[str, float, float, float, float]] = []
        rx0, ry0, rx1, ry1 = box_roi if box_roi is not None else (0.0, 0.0, 1.0, 1.0)
        rw, rh = rx1 - rx0, ry1 - ry0
        for obs in req.results() or []:
            candidates = obs.topCandidates_(1)
            if candidates:
                box = obs.boundingBox()
                cx_local = float(box.origin.x + box.size.width / 2.0)
                cy_local = float(1.0 - box.origin.y - box.size.height / 2.0)
                results.append(
                    (
                        str(candidates[0].string()),
                        rx0 + cx_local * rw,
                        ry0 + cy_local * rh,
                        float(box.size.width) * rw,
                        float(box.size.height) * rh,
                    )
                )
        return results
