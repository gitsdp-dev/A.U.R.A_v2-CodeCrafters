"""Local OpenCV/Pillow frame processing for Vision Scan.

Handles frame quality scoring (sharpness, brightness), scene-change detection
for API quota savings, ROI cropping, and RAM-only JPEG encoding reusing
core.vision.imaging.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from typing import Any

import numpy as np

from core.vision.imaging import prepare_image_bytes
from core.vision.models import VisionImage, VisionSource
from core.vision.object_scan.models import BoundingBox

try:
    import cv2  # type: ignore[import-not-found]
    _HAS_CV2 = True
except Exception:  # pragma: no cover
    cv2 = None
    _HAS_CV2 = False


@dataclass(frozen=True)
class FrameMetrics:
    """Lightweight local image quality metrics computed without cloud calls."""

    sharpness: float  # higher = sharper (Laplacian variance)
    brightness: float  # 0..255 mean luminance
    is_blurry: bool
    is_too_dark: bool
    is_overexposed: bool
    signature: bytes  # compact grayscale digest bytes for change comparison


def to_grayscale(bgr_frame: np.ndarray) -> np.ndarray:
    """Convert BGR or RGB 3-channel image to 2D uint8 grayscale."""
    if bgr_frame.ndim == 2:
        return bgr_frame
    if _HAS_CV2:
        return cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)
    # Pure numpy fallback (BGR luminance approximation)
    return np.clip(
        0.114 * bgr_frame[..., 0] + 0.587 * bgr_frame[..., 1] + 0.299 * bgr_frame[..., 2],
        0,
        255,
    ).astype(np.uint8)


def compute_sharpness_score(bgr_frame: np.ndarray) -> float:
    """Estimate image focus sharpness via Laplacian variance."""
    if bgr_frame is None or bgr_frame.size == 0:
        return 0.0
    gray = to_grayscale(bgr_frame)
    # Resize large frames for fast consistent scoring
    h, w = gray.shape[:2]
    if max(h, w) > 480 and _HAS_CV2:
        scale = 480.0 / float(max(h, w))
        gray = cv2.resize(
            gray,
            (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    if _HAS_CV2:
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())
    # Pure numpy 4-neighbor Laplacian
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.0
    g = gray.astype(np.float32)
    lap = g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:] - 4.0 * g[1:-1, 1:-1]
    return float(np.var(lap))


def compute_brightness_score(bgr_frame: np.ndarray) -> float:
    if bgr_frame is None or bgr_frame.size == 0:
        return 0.0
    return float(np.mean(to_grayscale(bgr_frame)))


def compute_frame_signature(bgr_frame: np.ndarray, *, thumb_size: int = 32) -> np.ndarray:
    """Compute a tiny normalized thumbnail array for cheap scene-change checks."""
    gray = to_grayscale(bgr_frame)
    if _HAS_CV2:
        small = cv2.resize(gray, (thumb_size, thumb_size), interpolation=cv2.INTER_AREA)
    else:
        ys = np.linspace(0, gray.shape[0] - 1, thumb_size).astype(int)
        xs = np.linspace(0, gray.shape[1] - 1, thumb_size).astype(int)
        small = gray[np.ix_(ys, xs)]
    return small.astype(np.float32)


def compute_scene_change_score(
    prev_sig: np.ndarray | None,
    curr_sig: np.ndarray | None,
) -> float:
    """Return normalized scene change in [0.0, 1.0]. 1.0 if no previous frame."""
    if prev_sig is None or curr_sig is None:
        return 1.0
    if prev_sig.shape != curr_sig.shape:
        return 1.0
    diff = np.abs(prev_sig - curr_sig)
    # Normalize mean absolute intensity change + proportion of changed pixels
    mean_norm = float(np.mean(diff)) / 255.0
    changed_ratio = float(np.mean(diff > 18.0))
    return max(0.0, min(1.0, 0.55 * mean_norm + 0.45 * changed_ratio))


def compute_frame_hash(bgr_frame: np.ndarray) -> str:
    """Fast SHA-256 hash of a small thumbnail for near-duplicate deduplication."""
    sig = compute_frame_signature(bgr_frame, thumb_size=16).astype(np.uint8)
    # Quantize slightly so sensor noise doesn't break deduplication
    quant = (sig // 8).tobytes()
    return hashlib.sha256(quant).hexdigest()[:24]


def evaluate_frame_metrics(bgr_frame: np.ndarray) -> FrameMetrics:
    sharpness = compute_sharpness_score(bgr_frame)
    brightness = compute_brightness_score(bgr_frame)
    sig = compute_frame_signature(bgr_frame, thumb_size=32).astype(np.uint8).tobytes()
    return FrameMetrics(
        sharpness=round(sharpness, 2),
        brightness=round(brightness, 1),
        is_blurry=sharpness < 32.0,
        is_too_dark=brightness < 28.0,
        is_overexposed=brightness > 235.0,
        signature=sig,
    )


def select_best_frame(frames: list[np.ndarray]) -> np.ndarray | None:
    """Pick the sharpest, properly exposed frame from a short candidate buffer."""
    if not frames:
        return None
    if len(frames) == 1:
        return frames[0]
    best = frames[0]
    best_score = -1.0
    for f in frames:
        if f is None or f.size == 0:
            continue
        sharp = compute_sharpness_score(f)
        bright = compute_brightness_score(f)
        exposure_penalty = 0.0
        if bright < 30.0:
            exposure_penalty = (30.0 - bright) * 2.0
        elif bright > 230.0:
            exposure_penalty = (bright - 230.0) * 2.0
        score = sharp - exposure_penalty
        if score > best_score:
            best_score = score
            best = f
    return best


def crop_region(
    bgr_frame: np.ndarray,
    box: BoundingBox,
    *,
    padding_ratio: float = 0.08,
) -> np.ndarray:
    """Extract a clamped ROI crop around *box* with optional context padding."""
    h, w = bgr_frame.shape[:2]
    px, py, pw, ph = box.to_pixels(w, h)
    pad_x = int(round(pw * max(0.0, padding_ratio)))
    pad_y = int(round(ph * max(0.0, padding_ratio)))
    x1 = max(0, px - pad_x)
    y1 = max(0, py - pad_y)
    x2 = min(w, px + pw + pad_x)
    y2 = min(h, py + ph + pad_y)
    if x2 <= x1 or y2 <= y1:
        return bgr_frame
    return bgr_frame[y1:y2, x1:x2].copy()


def encode_frame_jpeg(
    bgr_frame: np.ndarray,
    *,
    quality: int = 80,
) -> bytes:
    """Encode a BGR frame to JPEG bytes strictly in memory."""
    q = max(35, min(95, int(quality)))
    if _HAS_CV2:
        ok, buf = cv2.imencode(".jpg", bgr_frame, [int(cv2.IMWRITE_JPEG_QUALITY), q])
        if ok:
            return buf.tobytes()
    from PIL import Image
    rgb = bgr_frame[..., ::-1] if bgr_frame.ndim == 3 else bgr_frame
    out = io.BytesIO()
    try:
        Image.fromarray(rgb).save(out, format="JPEG", quality=q)
        return out.getvalue()
    finally:
        out.close()


def prepare_for_ai(
    bgr_frame: np.ndarray,
    *,
    crop_box: BoundingBox | None = None,
    max_long_side: int = 1024,
    jpeg_quality: int = 78,
    max_bytes: int = 180_000,
    source_label: str = "vision_scan_camera",
) -> VisionImage:
    """Crop (optional), resize, and JPEG-compress a frame in RAM for Gemini."""
    target = crop_region(bgr_frame, crop_box, padding_ratio=0.12) if crop_box is not None else bgr_frame
    raw_jpg = encode_frame_jpeg(target, quality=jpeg_quality)
    return prepare_image_bytes(
        raw_jpg,
        source=VisionSource.CAMERA,
        source_label=source_label,
        max_long_side=max_long_side,
        jpeg_quality=jpeg_quality,
        max_bytes=max_bytes,
    )
