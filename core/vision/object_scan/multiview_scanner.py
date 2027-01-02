"""Guided multi-view camera observation manager for Vision Scan.

Collects informative, non-duplicate views of any electronic gadget using local
OpenCV contour analysis, ORB feature extraction, sharpness scoring, and scene
change checks. Guides the user to rotate the object for rear/side/top coverage,
and tracks estimated vs user-supplied exterior dimensions cleanly.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import numpy as np

from core.vision.object_scan.engineering_schema import DimensionEstimate, EvidenceClass
from core.vision.object_scan.frame_processor import (
    compute_brightness_score,
    compute_frame_hash,
    compute_frame_signature,
    compute_scene_change_score,
    compute_sharpness_score,
    encode_frame_jpeg,
)
from core.vision.privacy_manager import FrameBuffer

try:
    import cv2  # type: ignore[import-not-found]
    _HAS_CV2 = True
except Exception:  # pragma: no cover
    cv2 = None
    _HAS_CV2 = False


class ViewAngle(str, Enum):
    FRONT = "FRONT"
    BACK = "BACK"
    LEFT = "LEFT"
    RIGHT = "RIGHT"
    TOP = "TOP"
    BOTTOM = "BOTTOM"
    ANGLE = "ANGLE"
    DETAIL = "DETAIL"


_RECOMMENDED_SEQUENCE: tuple[tuple[ViewAngle, str], ...] = (
    (ViewAngle.FRONT, "Hold the front face steadily toward the camera."),
    (ViewAngle.BACK, "Rotate the device to show the rear/back panel (labels or battery bay)."),
    (ViewAngle.LEFT, "Turn the device to show a side edge (ports, buttons, or thickness)."),
    (ViewAngle.TOP, "Tilt the device to show the top/bottom edge (connectors or vents)."),
)


@dataclass
class ViewObservation:
    """Single quality-checked camera observation stored in RAM."""

    view_id: str
    angle: ViewAngle
    frame_hash: str
    timestamp: float
    width: int
    height: int
    sharpness: float
    brightness: float
    aspect_ratio: float
    contour_coverage: float
    feature_count: int
    buffer: FrameBuffer
    signature: np.ndarray
    ocr_text: str = ""

    def jpeg_bytes(self) -> bytes:
        return self.buffer.as_bytes()

    def release(self) -> None:
        self.buffer.release()


def _extract_view_metrics(bgr_frame: np.ndarray) -> tuple[float, float, int]:
    """Return (primary_aspect_ratio, contour_coverage, orb_feature_count)."""
    if not _HAS_CV2 or bgr_frame is None or bgr_frame.size == 0:
        h, w = bgr_frame.shape[:2] if bgr_frame is not None and bgr_frame.ndim >= 2 else (1, 1)
        return round(w / max(1.0, float(h)), 3), 0.0, 0

    h, w = bgr_frame.shape[:2]
    scale = min(1.0, 420.0 / max(1.0, float(max(h, w))))
    small = cv2.resize(bgr_frame, (max(16, int(w * scale)), max(16, int(h * scale)))) if scale < 1.0 else bgr_frame
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small

    # ORB feature count indicates visual detail richness
    feature_count = 0
    try:
        orb = cv2.ORB_create(nfeatures=250)
        kps = orb.detect(gray, None)
        feature_count = len(kps) if kps is not None else 0
    except Exception:
        feature_count = 0

    # Primary foreground contour aspect estimate
    aspect = 1.0
    coverage = 0.0
    try:
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)
        med = float(np.median(blurred))
        edges = cv2.Canny(blurred, int(max(18, med * 0.65)), int(min(220, med * 1.35 + 30)))
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
        closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel, iterations=2)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        frame_area = float(gray.shape[0] * gray.shape[1])
        best_area = 0.0
        for cnt in contours:
            x, y, cw, ch = cv2.boundingRect(cnt)
            a = float(cw * ch)
            if 0.03 * frame_area <= a <= 0.88 * frame_area and a > best_area:
                best_area = a
                aspect = round(cw / max(1.0, float(ch)), 3)
                coverage = round(a / frame_area, 3)
    except Exception:
        pass

    return aspect, coverage, feature_count


class MultiViewSession:
    """Thread-safe RAM-only multi-view observation collector & rotation guide."""

    def __init__(
        self,
        *,
        max_views: int = 6,
        min_scene_change: float = 0.14,
        min_sharpness: float = 20.0,
    ) -> None:
        self.max_views = max(2, min(10, int(max_views)))
        self.min_scene_change = max(0.05, float(min_scene_change))
        self.min_sharpness = max(5.0, float(min_sharpness))
        self._lock = threading.Lock()
        self._views: list[ViewObservation] = []
        self._user_dims: DimensionEstimate | None = None
        self._seq = 0

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._views)

    def captured_angles(self) -> list[ViewAngle]:
        with self._lock:
            return [v.angle for v in self._views]

    def summary_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "view_id": v.view_id,
                    "angle": v.angle.value,
                    "sharpness": v.sharpness,
                    "aspect_ratio": v.aspect_ratio,
                    "features": v.feature_count,
                    "has_ocr": bool(v.ocr_text.strip()),
                }
                for v in self._views
            ]

    def clear(self) -> None:
        with self._lock:
            for v in self._views:
                v.release()
            self._views.clear()
            self._user_dims = None
            self._seq = 0

    def set_user_dimensions(
        self,
        length_mm: float,
        width_mm: float,
        height_mm: float,
    ) -> DimensionEstimate:
        """Store explicit user-measured exterior dimensions (highest priority!)."""
        est = DimensionEstimate(
            length_mm=round(max(1.0, min(1500.0, float(length_mm))), 2),
            width_mm=round(max(1.0, min(1500.0, float(width_mm))), 2),
            height_mm=round(max(1.0, min(1500.0, float(height_mm))), 2),
            source="user_supplied",
            evidence=EvidenceClass.IDENTIFIED,
            confidence=1.0,
        )
        # Keep normalized aspect ratio synced
        m = max(est.length_mm, est.width_mm, est.height_mm)
        est.aspect_ratio = (
            round(est.length_mm / m, 3),
            round(est.height_mm / m, 3),
            round(est.width_mm / m, 3),
        )
        with self._lock:
            self._user_dims = est
        return est

    def estimate_dimensions(self) -> DimensionEstimate:
        """Return user-supplied dimensions if available, else honest aspect ratio estimate."""
        with self._lock:
            if self._user_dims is not None:
                return self._user_dims
            if not self._views:
                return DimensionEstimate(source="unknown", evidence=EvidenceClass.UNKNOWN, confidence=0.0)
            front = next((v for v in self._views if v.angle == ViewAngle.FRONT), self._views[0])
            side = next((v for v in self._views if v.angle in (ViewAngle.LEFT, ViewAngle.RIGHT, ViewAngle.TOP)), None)
            rx = max(0.3, min(3.0, front.aspect_ratio))
            ry = 1.0
            rz = max(0.15, min(2.0, side.aspect_ratio * 0.5)) if side is not None else 0.45
            m = max(rx, ry, rz)
            # Without a known scale reference or user measurement, NEVER invent mm values!
            return DimensionEstimate(
                length_mm=None,
                width_mm=None,
                height_mm=None,
                aspect_ratio=(round(rx / m, 3), round(ry / m, 3), round(rz / m, 3)),
                source="unknown",
                evidence=EvidenceClass.INFERRED if len(self._views) >= 2 else EvidenceClass.UNKNOWN,
                confidence=0.45 if len(self._views) >= 2 else 0.25,
            )

    def next_view_guidance(self) -> tuple[ViewAngle | None, str]:
        """Tell the user which viewpoint will most improve 3D reconstruction."""
        with self._lock:
            have = {v.angle for v in self._views}
        for angle, tip in _RECOMMENDED_SEQUENCE:
            if angle not in have:
                return angle, tip
        return None, "Sufficient viewpoints captured — ready to generate Level 1 + Level 2 3D CAD."

    def capture_view(
        self,
        bgr_frame: np.ndarray,
        *,
        angle: ViewAngle | None = None,
        ocr_text: str = "",
        force: bool = False,
        jpeg_quality: int = 80,
    ) -> tuple[bool, str, ViewObservation | None]:
        """Evaluate and store a distinct informative camera frame in RAM."""
        if bgr_frame is None or bgr_frame.size == 0:
            return False, "No camera frame available to capture.", None

        sharpness = compute_sharpness_score(bgr_frame)
        brightness = compute_brightness_score(bgr_frame)
        if not force:
            if sharpness < self.min_sharpness:
                return False, "Frame is too blurry — hold steady and try again.", None
            if brightness < 22.0:
                return False, "Lighting is too dark — move closer to a light source.", None

        sig = compute_frame_signature(bgr_frame, thumb_size=32)
        fhash = compute_frame_hash(bgr_frame)
        with self._lock:
            if not force:
                for prev in self._views:
                    if prev.frame_hash == fhash:
                        return False, "Duplicate view ignored — rotate the device to a new angle.", None
                    if compute_scene_change_score(prev.signature, sig) < self.min_scene_change:
                        return False, "Angle is too similar to an existing view — rotate further.", None

            if angle is None:
                have = {v.angle for v in self._views}
                chosen = next((a for a, _t in _RECOMMENDED_SEQUENCE if a not in have), ViewAngle.ANGLE)
            else:
                chosen = angle

            h, w = int(bgr_frame.shape[0]), int(bgr_frame.shape[1])
            aspect, coverage, feat_count = _extract_view_metrics(bgr_frame)
            jpg = encode_frame_jpeg(bgr_frame, quality=jpeg_quality)
            self._seq += 1
            obs = ViewObservation(
                view_id=f"view_{self._seq}",
                angle=chosen,
                frame_hash=fhash,
                timestamp=time.time(),
                width=w,
                height=h,
                sharpness=round(sharpness, 1),
                brightness=round(brightness, 1),
                aspect_ratio=aspect,
                contour_coverage=coverage,
                feature_count=feat_count,
                buffer=FrameBuffer(jpg, mime_type="image/jpeg"),
                signature=sig,
                ocr_text=str(ocr_text or "")[:600],
            )
            if len(self._views) >= self.max_views:
                # Drop weakest duplicate/oldest non-front view
                drop_idx = 1 if len(self._views) > 1 else 0
                self._views.pop(drop_idx).release()
            self._views.append(obs)
            _, next_tip = self._next_tip_locked()
            return True, f"Captured {chosen.value} view ({len(self._views)}/{self.max_views}). {next_tip}", obs

    def _next_tip_locked(self) -> tuple[ViewAngle | None, str]:
        have = {v.angle for v in self._views}
        for angle, tip in _RECOMMENDED_SEQUENCE:
            if angle not in have:
                return angle, tip
        return None, "Sufficient viewpoints captured — ready to generate 3D CAD."

    def select_informative_views(self, max_views: int = 3) -> list[ViewObservation]:
        """Select up to *max_views* sharpest, most distinct angles for Gemini Phase C."""
        with self._lock:
            if not self._views:
                return []
            ordered = sorted(
                self._views,
                key=lambda v: (
                    1 if v.angle in (ViewAngle.FRONT, ViewAngle.BACK, ViewAngle.LEFT, ViewAngle.TOP) else 0,
                    v.feature_count,
                    v.sharpness,
                ),
                reverse=True,
            )
            return ordered[: max(1, int(max_views))]

    def combined_ocr_text(self) -> str:
        with self._lock:
            texts = [f"[{v.angle.value}] {v.ocr_text.strip()}" for v in self._views if v.ocr_text.strip()]
        return "\n".join(texts)[:1500]
