"""In-memory screenshot processing, diff detection, and coordinate mapping.

Responsibilities:
- Intelligent downscaling and JPEG optimization in RAM (zero disk writes).
- Optional region cropping while preserving exact bidirectional coordinate
  mapping between processed image space and original desktop coordinates
  (including multi-monitor virtual desktop offsets).
- Screen-difference detection and UI-stabilization waiting using OpenCV
  (with a pure NumPy/Pillow fallback) to eliminate redundant Gemini calls.
"""

from __future__ import annotations

import hashlib
import io
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

from core.vision.privacy_manager import FrameBuffer

LOGGER = logging.getLogger(__name__)

try:
    import PIL.Image
    _HAS_PIL = True
except ImportError:  # pragma: no cover
    PIL = None  # type: ignore[assignment]
    _HAS_PIL = False

try:
    import cv2
    _HAS_CV2 = True
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore[assignment]
    _HAS_CV2 = False


@dataclass(frozen=True)
class CoordinateMapper:
    """Exact bidirectional mapping between processed image and desktop pixels.

    Supports:
    - Full-screen or multi-monitor capture with ``(origin_x, origin_y)``.
    - Optional region crop ``(crop_left, crop_top)`` inside the captured image.
    - Aspect-preserving resize from ``(crop_width, crop_height)`` to
      ``(processed_width, processed_height)``.
    """

    orig_width: int
    orig_height: int
    processed_width: int
    processed_height: int
    origin_x: int = 0
    origin_y: int = 0
    crop_left: int = 0
    crop_top: int = 0
    crop_width: int = 0
    crop_height: int = 0

    def __post_init__(self) -> None:
        if self.orig_width <= 0 or self.orig_height <= 0:
            raise ValueError("Original dimensions must be positive.")
        if self.processed_width <= 0 or self.processed_height <= 0:
            raise ValueError("Processed dimensions must be positive.")
        if self.crop_width <= 0 or self.crop_height <= 0:
            object.__setattr__(self, "crop_width", self.orig_width)
            object.__setattr__(self, "crop_height", self.orig_height)

    @property
    def scale_x(self) -> float:
        return self.crop_width / float(self.processed_width)

    @property
    def scale_y(self) -> float:
        return self.crop_height / float(self.processed_height)

    def to_screen(self, x: float, y: float, *, clamp: bool = True) -> tuple[int, int]:
        """Map processed-image pixel coordinates ``(x, y)`` to desktop coordinates."""
        sx = self.origin_x + self.crop_left + x * self.scale_x
        sy = self.origin_y + self.crop_top + y * self.scale_y
        ix = int(round(sx))
        iy = int(round(sy))
        if clamp:
            min_x = self.origin_x
            min_y = self.origin_y
            max_x = self.origin_x + self.orig_width - 1
            max_y = self.origin_y + self.orig_height - 1
            ix = max(min_x, min(max_x, ix))
            iy = max(min_y, min(max_y, iy))
        return ix, iy

    def normalized_to_screen(
        self, nx: float, ny: float, *, scale: float = 1000.0, clamp: bool = True
    ) -> tuple[int, int]:
        """Map normalized coordinates (default ``0..1000``) to desktop pixels."""
        px = (float(nx) / float(scale)) * self.processed_width
        py = (float(ny) / float(scale)) * self.processed_height
        return self.to_screen(px, py, clamp=clamp)

    def to_processed(self, screen_x: float, screen_y: float) -> tuple[float, float]:
        """Map desktop pixel coordinates back to processed-image coordinates."""
        rel_x = screen_x - self.origin_x - self.crop_left
        rel_y = screen_y - self.origin_y - self.crop_top
        return rel_x / self.scale_x, rel_y / self.scale_y

    def screen_bounds(self) -> tuple[int, int, int, int]:
        """Return ``(left, top, right_inclusive, bottom_inclusive)`` for the capture."""
        return (
            self.origin_x,
            self.origin_y,
            self.origin_x + self.orig_width - 1,
            self.origin_y + self.orig_height - 1,
        )


@dataclass
class FrameDiff:
    """Result of comparing two in-memory screenshots."""

    change_ratio: float
    changed_pixels: int
    total_pixels: int
    bbox: tuple[int, int, int, int] | None = None  # (left, top, right, bottom)
    mean_abs_diff: float = 0.0

    def has_meaningful_change(self, threshold: float = 0.004) -> bool:
        return self.change_ratio >= threshold


class ProcessedFrame:
    """A processed, RAM-only screenshot frame with exact coordinate mapping."""

    def __init__(
        self,
        *,
        buffer: FrameBuffer,
        width: int,
        height: int,
        mapper: CoordinateMapper,
        sha256: str,
        mime_type: str = "image/jpeg",
        grayscale_thumb: np.ndarray | None = None,
        source_label: str = "",
        captured_at: float | None = None,
    ) -> None:
        self._buffer: FrameBuffer | None = buffer
        self.width = width
        self.height = height
        self.mapper = mapper
        self.sha256 = sha256
        self.mime_type = mime_type
        self._grayscale_thumb: np.ndarray | None = grayscale_thumb
        self.source_label = source_label
        self.captured_at = captured_at if captured_at is not None else time.monotonic()

    @property
    def released(self) -> bool:
        return self._buffer is None or self._buffer.released

    @property
    def size_bytes(self) -> int:
        return 0 if self._buffer is None else self._buffer.size_bytes

    def payload_bytes(self) -> bytes:
        if self._buffer is None or self._buffer.released:
            raise RuntimeError("ProcessedFrame has already been released.")
        return self._buffer.as_bytes()

    def thumbnail(self) -> np.ndarray | None:
        return self._grayscale_thumb

    def release(self) -> None:
        """Drop image bytes and grayscale comparison thumbnail from this frame."""
        if self._buffer is not None:
            self._buffer.release()
            self._buffer = None
        self._grayscale_thumb = None

    def __enter__(self) -> ProcessedFrame:
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()


def _build_grayscale_thumb(rgb_image: PIL.Image.Image, thumb_width: int = 320) -> np.ndarray:
    """Create a tiny grayscale numpy array for fast local diff detection."""
    w, h = rgb_image.size
    if w > thumb_width and thumb_width > 0:
        new_h = max(1, int(round(h * (thumb_width / float(w)))))
        small = rgb_image.resize((thumb_width, new_h), PIL.Image.Resampling.BILINEAR)
    else:
        small = rgb_image
    arr = np.asarray(small, dtype=np.uint8)
    if _HAS_CV2:
        if arr.ndim == 3:
            return cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
        return arr
    if arr.ndim == 3:
        # Standard luminance conversion
        return (
            0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        ).astype(np.uint8)
    return arr


def _normalize_crop_box(
    crop_box: tuple[int, int, int, int] | None,
    orig_w: int,
    orig_h: int,
) -> tuple[int, int, int, int]:
    if crop_box is None:
        return 0, 0, orig_w, orig_h
    left, top, right, bottom = (int(v) for v in crop_box)
    left = max(0, min(orig_w - 1, left))
    top = max(0, min(orig_h - 1, top))
    right = max(left + 1, min(orig_w, right))
    bottom = max(top + 1, min(orig_h, bottom))
    return left, top, right, bottom


def process_screenshot(
    image: PIL.Image.Image | bytes,
    *,
    max_long_side: int = 1280,
    jpeg_quality: int = 78,
    max_bytes: int = 240_000,
    crop_box: tuple[int, int, int, int] | None = None,
    origin_x: int = 0,
    origin_y: int = 0,
    source_label: str = "",
    keep_thumb: bool = True,
    fast_encode: bool = False,
    redaction_boxes: list[tuple[int, int, int, int]] | None = None,
) -> ProcessedFrame:
    """Process a screenshot purely in memory and preserve exact coordinate mapping."""
    if not _HAS_PIL:
        raise RuntimeError("Pillow is required for screenshot processing.")

    owns_pil = False
    if isinstance(image, (bytes, bytearray)):
        if not image:
            raise ValueError("Screenshot bytes are empty.")
        pil_img = PIL.Image.open(io.BytesIO(image))
        owns_pil = True
    else:
        pil_img = image

    try:
        rgb = pil_img.convert("RGB")
        if redaction_boxes:
            from core.vision.privacy_manager import redact_image_regions
            redact_image_regions(rgb, redaction_boxes, origin_x=origin_x, origin_y=origin_y)
        orig_w, orig_h = rgb.size
        left, top, right, bottom = _normalize_crop_box(crop_box, orig_w, orig_h)
        if (left, top, right, bottom) != (0, 0, orig_w, orig_h):
            working = rgb.crop((left, top, right, bottom))
        else:
            working = rgb
        crop_w, crop_h = working.size

        long_side = max(crop_w, crop_h)
        if max_long_side > 0 and long_side > max_long_side:
            scale = max_long_side / float(long_side)
            new_w = max(1, int(round(crop_w * scale)))
            new_h = max(1, int(round(crop_h * scale)))
            resample = PIL.Image.Resampling.BILINEAR if fast_encode else PIL.Image.Resampling.LANCZOS
            processed = working.resize((new_w, new_h), resample)
        else:
            processed = working

        proc_w, proc_h = processed.size
        quality = max(40, min(95, int(jpeg_quality)))
        optimize_flag = not fast_encode
        buf = io.BytesIO()
        try:
            processed.save(buf, format="JPEG", quality=quality, optimize=optimize_flag)
            encoded = buf.getvalue()
        finally:
            buf.close()

        if max_bytes > 0 and len(encoded) > max_bytes:
            for q in (min(quality - 10, 68), 58, 48):
                if q < 40:
                    continue
                tmp = io.BytesIO()
                try:
                    processed.save(tmp, format="JPEG", quality=q, optimize=optimize_flag)
                    encoded = tmp.getvalue()
                finally:
                    tmp.close()
                if len(encoded) <= max_bytes:
                    break

            if len(encoded) > max_bytes and max(proc_w, proc_h) > 896:
                scale = 896.0 / float(max(proc_w, proc_h))
                small_w = max(1, int(round(proc_w * scale)))
                small_h = max(1, int(round(proc_h * scale)))
                smaller = processed.resize((small_w, small_h), PIL.Image.Resampling.LANCZOS)
                tmp = io.BytesIO()
                try:
                    smaller.save(tmp, format="JPEG", quality=56, optimize=True)
                    encoded = tmp.getvalue()
                    proc_w, proc_h = small_w, small_h
                finally:
                    tmp.close()
                    smaller.close()

        thumb = _build_grayscale_thumb(working) if keep_thumb else None
        mapper = CoordinateMapper(
            orig_width=orig_w,
            orig_height=orig_h,
            processed_width=proc_w,
            processed_height=proc_h,
            origin_x=int(origin_x),
            origin_y=int(origin_y),
            crop_left=left,
            crop_top=top,
            crop_width=crop_w,
            crop_height=crop_h,
        )
        digest = hashlib.sha256(encoded).hexdigest()
        return ProcessedFrame(
            buffer=FrameBuffer(encoded, mime_type="image/jpeg"),
            width=proc_w,
            height=proc_h,
            mapper=mapper,
            sha256=digest,
            mime_type="image/jpeg",
            grayscale_thumb=thumb,
            source_label=source_label,
        )
    finally:
        if owns_pil:
            try:
                pil_img.close()
            except Exception:
                pass


def compute_frame_diff(
    frame_a: ProcessedFrame | np.ndarray,
    frame_b: ProcessedFrame | np.ndarray,
    *,
    pixel_delta_threshold: int = 18,
) -> FrameDiff:
    """Compare two frames locally without calling Gemini."""
    arr_a = frame_a.thumbnail() if isinstance(frame_a, ProcessedFrame) else frame_a
    arr_b = frame_b.thumbnail() if isinstance(frame_b, ProcessedFrame) else frame_b

    if arr_a is None or arr_b is None:
        return FrameDiff(change_ratio=1.0, changed_pixels=0, total_pixels=0, mean_abs_diff=255.0)

    if arr_a.shape != arr_b.shape:
        if _HAS_CV2:
            arr_b = cv2.resize(arr_b, (arr_a.shape[1], arr_a.shape[0]))
        elif _HAS_PIL:
            im = PIL.Image.fromarray(arr_b).resize(
                (arr_a.shape[1], arr_a.shape[0]), PIL.Image.Resampling.BILINEAR
            )
            arr_b = np.asarray(im, dtype=np.uint8)
        else:
            return FrameDiff(change_ratio=1.0, changed_pixels=0, total_pixels=0, mean_abs_diff=255.0)

    if _HAS_CV2:
        diff = cv2.absdiff(arr_a, arr_b)
        _, mask = cv2.threshold(diff, int(pixel_delta_threshold), 255, cv2.THRESH_BINARY)
        changed = int(cv2.countNonZero(mask))
        mean_abs = float(np.mean(diff))
        bbox = None
        if changed > 0:
            coords = cv2.findNonZero(mask)
            if coords is not None:
                x, y, w, h = cv2.boundingRect(coords)
                bbox = (int(x), int(y), int(x + w), int(y + h))
    else:
        diff = np.abs(arr_a.astype(np.int16) - arr_b.astype(np.int16))
        mask = diff > int(pixel_delta_threshold)
        changed = int(np.count_nonzero(mask))
        mean_abs = float(np.mean(diff))
        bbox = None
        if changed > 0:
            ys, xs = np.nonzero(mask)
            bbox = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)

    total = int(arr_a.size)
    ratio = (changed / float(total)) if total > 0 else 0.0
    return FrameDiff(
        change_ratio=ratio,
        changed_pixels=changed,
        total_pixels=total,
        bbox=bbox,
        mean_abs_diff=mean_abs,
    )


def wait_for_screen_stable(
    capture_fn: Callable[[], ProcessedFrame],
    *,
    initial_frame: ProcessedFrame | None = None,
    timeout_s: float = 2.5,
    poll_interval_s: float = 0.25,
    stable_threshold: float = 0.004,
    cancel_event: threading.Event | None = None,
) -> ProcessedFrame:
    """Wait briefly until UI transitions settle, releasing intermediate frames."""
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    prev = initial_frame
    owns_prev = False
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return prev if prev is not None else capture_fn()
            if prev is None:
                prev = capture_fn()
                owns_prev = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                owns_prev = False
                return prev
            wait_s = min(max(0.05, float(poll_interval_s)), remaining)
            if cancel_event is not None:
                if cancel_event.wait(wait_s):
                    owns_prev = False
                    return prev
            else:
                time.sleep(wait_s)
            nxt = capture_fn()
            diff = compute_frame_diff(prev, nxt)
            if owns_prev and prev is not None:
                prev.release()
            prev = nxt
            owns_prev = True
            if not diff.has_meaningful_change(threshold=stable_threshold):
                owns_prev = False
                return prev
    except Exception:
        if owns_prev and prev is not None:
            prev.release()
        raise
