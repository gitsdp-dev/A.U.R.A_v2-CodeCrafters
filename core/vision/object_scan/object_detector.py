"""Local non-AI candidate region detector using OpenCV edge/contour analysis.

Identifies visually prominent regions between AI passes so the visor can show
responsive targeting brackets and feed the tracker. Never claims a semantic
object identity — regions are explicitly marked as local candidates.
"""

from __future__ import annotations

import numpy as np

from core.vision.object_scan.frame_processor import to_grayscale
from core.vision.object_scan.models import BoundingBox, CandidateRegion

try:
    import cv2  # type: ignore[import-not-found]
    _HAS_CV2 = True
except Exception:  # pragma: no cover
    cv2 = None
    _HAS_CV2 = False


class LocalObjectDetector:
    """Finds salient foreground candidate regions in camera frames."""

    def __init__(
        self,
        *,
        max_regions: int = 3,
        min_area_ratio: float = 0.035,
        max_area_ratio: float = 0.78,
    ) -> None:
        self.max_regions = max(1, int(max_regions))
        self.min_area_ratio = max(0.002, float(min_area_ratio))
        self.max_area_ratio = min(0.98, float(max_area_ratio))

    def detect(self, bgr_frame: np.ndarray) -> list[CandidateRegion]:
        if bgr_frame is None or bgr_frame.size == 0 or not _HAS_CV2:
            return []

        h, w = bgr_frame.shape[:2]
        if h < 32 or w < 32:
            return []

        # Downscale for consistent, low-CPU real-time edge detection
        proc_max = 420.0
        scale = min(1.0, proc_max / float(max(h, w)))
        pw = max(16, int(round(w * scale)))
        ph = max(16, int(round(h * scale)))
        small = cv2.resize(bgr_frame, (pw, ph), interpolation=cv2.INTER_AREA) if scale < 1.0 else bgr_frame

        gray = to_grayscale(small)
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)

        # Adaptive Canny thresholds based on image median luminance
        med = float(np.median(blurred))
        low = int(max(20, min(90, 0.66 * med)))
        high = int(max(low + 30, min(220, 1.33 * med)))
        edges = cv2.Canny(blurred, low, high)

        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
        closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel, iterations=2)
        dilated = cv2.dilate(closed, None, iterations=1)

        contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        frame_area = float(pw * ph)
        candidates: list[tuple[float, BoundingBox, float]] = []

        for cnt in contours:
            x, y, cw, ch = cv2.boundingRect(cnt)
            box_area = float(cw * ch)
            area_ratio = box_area / frame_area
            if area_ratio < self.min_area_ratio or area_ratio > self.max_area_ratio:
                continue

            # Ignore ultra-thin border slivers
            aspect = max(cw / max(1.0, float(ch)), ch / max(1.0, float(cw)))
            if aspect > 8.5:
                continue

            roi_edges = edges[y : y + ch, x : x + cw]
            edge_density = float(np.mean(roi_edges > 0)) if roi_edges.size else 0.0
            if edge_density < 0.025:
                continue

            box = BoundingBox.from_pixels(x, y, cw, ch, pw, ph)
            cx, cy = box.center
            dist_center = ((cx - 0.5) ** 2 + (cy - 0.5) ** 2) ** 0.5
            centrality = max(0.0, 1.0 - dist_center * 1.4)
            # Favor prominent, centered, richly-detailed regions
            score = round(
                min(1.0, 0.45 * min(1.0, area_ratio * 3.0) + 0.35 * centrality + 0.20 * min(1.0, edge_density * 6.0)),
                4,
            )
            candidates.append((score, box, area_ratio))

        # Sort by prominence and suppress heavy overlaps (NMS)
        candidates.sort(key=lambda item: item[0], reverse=True)
        selected: list[CandidateRegion] = []
        for idx, (score, box, area_ratio) in enumerate(candidates):
            if any(box.iou(prev.box) > 0.55 for prev in selected):
                continue
            selected.append(
                CandidateRegion(
                    track_id=-(idx + 1),  # tracker assigns stable positive IDs
                    box=box,
                    area=round(area_ratio, 4),
                    score=score,
                    label="Candidate Region",
                    source="local_track",
                    confidence=score,
                )
            )
            if len(selected) >= self.max_regions:
                break

        return selected
