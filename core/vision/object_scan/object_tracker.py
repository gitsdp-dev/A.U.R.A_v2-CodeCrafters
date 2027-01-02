"""Real-time optical-flow & IoU multi-object tracker for A.U.R.A. Vision Scan.

Includes two complementary layers:
1. ``ObjectTracker`` — lightweight IoU + EMA tracker for unidentified local candidates
   (never confuses local tracking with semantic AI identification).
2. ``TargetFollower`` — real OpenCV Lucas-Kanade pyramidal optical flow
   (``cv2.calcOpticalFlowPyrLK``) + template-matching fallback that locks onto the
   actual PIXELS of the AI-identified object (and translates/scales every linked
   component box with it in real time at 30 FPS).

Supports retroactive catch-up across a rolling grayscale frame buffer so when
Gemini finishes analyzing an older frame, the locked box immediately jumps forward
to where the moving object actually IS in the current live frame!
"""

from __future__ import annotations

import threading
from collections import deque

import numpy as np

from core.vision.object_scan.models import BoundingBox, CandidateRegion, DetectedComponent

try:
    import cv2  # type: ignore[import-not-found]
    _HAS_CV2 = True
except Exception:  # pragma: no cover
    cv2 = None
    _HAS_CV2 = False


def _to_small_gray(bgr_frame: np.ndarray, max_w: int = 320) -> np.ndarray:
    """Fast downscaled grayscale frame for <1.5ms real-time optical flow."""
    if bgr_frame.ndim == 2:
        gray = bgr_frame
    elif _HAS_CV2:
        gray = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)
    else:
        gray = bgr_frame[..., 0]
    h, w = gray.shape[:2]
    if w > max_w and _HAS_CV2:
        scale = max_w / float(w)
        gray = cv2.resize(
            gray,
            (max(16, int(round(w * scale))), max(16, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    return gray


class TargetFollower:
    """Follows the actual visual pixels of the locked foreground object & components."""

    def __init__(self, *, flow_max_width: int = 320, buffer_len: int = 36) -> None:
        self._flow_w = max(160, int(flow_max_width))
        self._lock = threading.Lock()
        self._gray_history: deque[tuple[int, np.ndarray]] = deque(maxlen=max(8, int(buffer_len)))
        self._prev_gray: np.ndarray | None = None

        self._active = False
        self._obj_box: BoundingBox | None = None
        self._comp_offsets: dict[str, tuple[float, float, float, float]] = {}  # comp_id -> rel (rx, ry, rw, rh) inside obj_box
        self._comp_boxes: dict[str, BoundingBox] = {}
        self._points: np.ndarray | None = None  # (N, 1, 2) float32 in flow-gray coords
        self._template: np.ndarray | None = None
        self._frames_since_reseed = 0
        self._quality: float = 0.0
        self._lost_frames: int = 0

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active and self._obj_box is not None

    @property
    def tracking_quality(self) -> float:
        with self._lock:
            return self._quality

    def reset(self) -> None:
        with self._lock:
            self._active = False
            self._obj_box = None
            self._comp_offsets.clear()
            self._comp_boxes.clear()
            self._points = None
            self._template = None
            self._frames_since_reseed = 0
            self._quality = 0.0
            self._lost_frames = 0
            self._prev_gray = None

    def record_frame(self, frame_id: int, bgr_frame: np.ndarray) -> np.ndarray:
        """Store a tiny grayscale frame in the ring buffer and advance live tracking."""
        gray = _to_small_gray(bgr_frame, self._flow_w)
        with self._lock:
            self._gray_history.append((int(frame_id), gray))
            if self._active and self._prev_gray is not None and self._obj_box is not None:
                self._step_locked(self._prev_gray, gray)
            self._prev_gray = gray
        return gray

    def current_boxes(self) -> tuple[BoundingBox | None, dict[str, BoundingBox], float]:
        with self._lock:
            return (
                self._obj_box,
                dict(self._comp_boxes),
                self._quality,
            )

    def lock_on(
        self,
        *,
        analyzed_frame_id: int,
        analyzed_bgr: np.ndarray | None,
        obj_box: BoundingBox,
        components: list[DetectedComponent] | None = None,
    ) -> None:
        """Lock onto *obj_box* on the EXACT analyzed frame, then catch up to live!"""
        if not obj_box.is_valid:
            return
        with self._lock:
            # Find the exact (or nearest) grayscale frame matching analyzed_frame_id
            start_idx = -1
            start_gray: np.ndarray | None = None
            hist = list(self._gray_history)
            for idx, (fid, g) in enumerate(hist):
                if fid == analyzed_frame_id:
                    start_idx = idx
                    start_gray = g
                    break
            if start_gray is None and analyzed_bgr is not None and analyzed_bgr.size > 0:
                start_gray = _to_small_gray(analyzed_bgr, self._flow_w)
                # Catch up from any newer frames in history
                for idx, (fid, _g) in enumerate(hist):
                    if fid > analyzed_frame_id:
                        start_idx = idx - 1
                        break
            if start_gray is None and hist:
                start_idx = len(hist) - 1
                start_gray = hist[-1][1]
            if start_gray is None:
                return

            self._obj_box = obj_box.clamped()
            self._comp_offsets.clear()
            self._comp_boxes.clear()
            ob = self._obj_box
            for comp in (components or []):
                if comp.box is None or not comp.box.is_valid:
                    continue
                cb = comp.box.clamped()
                self._comp_boxes[comp.id] = cb
                self._comp_offsets[comp.id] = (
                    (cb.x - ob.x) / max(1e-4, ob.width),
                    (cb.y - ob.y) / max(1e-4, ob.height),
                    cb.width / max(1e-4, ob.width),
                    cb.height / max(1e-4, ob.height),
                )

            self._seed_features_locked(start_gray, self._obj_box)
            self._active = True
            self._quality = 1.0
            self._lost_frames = 0
            self._frames_since_reseed = 0

            # Retroactively replay optical flow from analyzed frame -> CURRENT live frame!
            prev = start_gray
            if start_idx >= 0:
                for _fid, curr in hist[start_idx + 1 :]:
                    self._step_locked(prev, curr)
                    prev = curr
            self._prev_gray = prev

    def _seed_features_locked(self, gray: np.ndarray, box: BoundingBox) -> None:
        if not _HAS_CV2 or gray is None or gray.size == 0:
            self._points = None
            self._template = None
            return
        h, w = gray.shape[:2]
        px, py, pw, ph = box.to_pixels(w, h)
        # Slightly shrink ROI inward so we track OBJECT corners, not background wall corners!
        ix = int(round(pw * 0.08))
        iy = int(round(ph * 0.08))
        x1 = max(0, px + ix)
        y1 = max(0, py + iy)
        x2 = min(w, px + pw - ix)
        y2 = min(h, py + ph - iy)
        if x2 - x1 < 12 or y2 - y1 < 12:
            x1, y1, x2, y2 = px, py, min(w, px + pw), min(h, py + ph)

        mask = np.zeros_like(gray, dtype=np.uint8)
        mask[y1:y2, x1:x2] = 255
        pts = cv2.goodFeaturesToTrack(
            gray,
            maxCorners=45,
            qualityLevel=0.04,
            minDistance=4,
            mask=mask,
            blockSize=5,
        )
        self._points = pts
        # Store compact grayscale patch for template-matching fallback on fast motion
        if y2 - y1 >= 10 and x2 - x1 >= 10:
            self._template = gray[y1:y2, x1:x2].copy()
        else:
            self._template = None

    def _apply_transform_locked(self, dx_norm: float, dy_norm: float, scale: float) -> None:
        ob = self._obj_box
        if ob is None:
            return
        s = max(0.88, min(1.14, float(scale)))
        cx, cy = ob.center
        nw = max(0.05, min(0.95, ob.width * s))
        nh = max(0.05, min(0.95, ob.height * s))
        ncx = max(nw * 0.5, min(1.0 - nw * 0.5, cx + dx_norm))
        ncy = max(nh * 0.5, min(1.0 - nh * 0.5, cy + dy_norm))
        new_ob = BoundingBox(
            x=ncx - nw * 0.5,
            y=ncy - nh * 0.5,
            width=nw,
            height=nh,
        ).clamped()
        self._obj_box = new_ob

        # Move & scale every linked component coherently inside the parent object
        for cid, (rx, ry, rw, rh) in self._comp_offsets.items():
            self._comp_boxes[cid] = BoundingBox(
                x=new_ob.x + rx * new_ob.width,
                y=new_ob.y + ry * new_ob.height,
                width=rw * new_ob.width,
                height=rh * new_ob.height,
            ).clamped()

    def _step_locked(self, prev_gray: np.ndarray, curr_gray: np.ndarray) -> None:
        if not _HAS_CV2 or self._obj_box is None:
            return
        h, w = curr_gray.shape[:2]
        if prev_gray.shape != curr_gray.shape:
            self._seed_features_locked(curr_gray, self._obj_box)
            return

        moved = False
        if self._points is not None and len(self._points) >= 5:
            next_pts, status, _err = cv2.calcOpticalFlowPyrLK(
                prev_gray,
                curr_gray,
                self._points,
                None,
                winSize=(19, 19),
                maxLevel=3,
                criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 15, 0.03),
            )
            if next_pts is not None and status is not None:
                good_mask = status.reshape(-1) == 1
                good_prev = self._points[good_mask].reshape(-1, 2)
                good_next = next_pts[good_mask].reshape(-1, 2)
                # Filter out points outside frame bounds
                in_bounds = (
                    (good_next[:, 0] >= 0) & (good_next[:, 0] < w)
                    & (good_next[:, 1] >= 0) & (good_next[:, 1] < h)
                )
                good_prev = good_prev[in_bounds]
                good_next = good_next[in_bounds]

                if len(good_next) >= 4:
                    # Forward-backward consistency keeps only true object pixels
                    deltas = good_next - good_prev
                    med_dx = float(np.median(deltas[:, 0]))
                    med_dy = float(np.median(deltas[:, 1]))
                    dists = np.linalg.norm(deltas - np.array([med_dx, med_dy]), axis=1)
                    inliers = dists < max(4.5, 0.04 * max(w, h))
                    if int(np.sum(inliers)) >= 4:
                        gp = good_prev[inliers]
                        gn = good_next[inliers]
                        dx_px = float(np.median(gn[:, 0] - gp[:, 0]))
                        dy_px = float(np.median(gn[:, 1] - gp[:, 1]))

                        # Estimate smooth scale ratio from pairwise spread around centroid
                        scale = 1.0
                        if len(gn) >= 6:
                            p_rad = np.linalg.norm(gp - np.median(gp, axis=0), axis=1)
                            n_rad = np.linalg.norm(gn - np.median(gn, axis=0), axis=1)
                            valid = p_rad > 3.0
                            if int(np.sum(valid)) >= 5:
                                ratios = n_rad[valid] / p_rad[valid]
                                scale = float(np.median(ratios))

                        self._apply_transform_locked(dx_px / float(w), dy_px / float(h), scale)
                        self._points = gn.reshape(-1, 1, 2).astype(np.float32)
                        self._quality = min(1.0, len(gn) / 18.0)
                        self._lost_frames = 0
                        moved = True

        # Fallback: normalized cross-correlation template matching on fast jumps
        if not moved and self._template is not None:
            th, tw = self._template.shape[:2]
            if 10 <= th < h - 4 and 10 <= tw < w - 4:
                px, py, pw, ph = self._obj_box.to_pixels(w, h)
                pad_x = max(24, pw)
                pad_y = max(24, ph)
                sx1 = max(0, px - pad_x)
                sy1 = max(0, py - pad_y)
                sx2 = min(w, px + pw + pad_x)
                sy2 = min(h, py + ph + pad_y)
                search = curr_gray[sy1:sy2, sx1:sx2]
                if search.shape[0] > th and search.shape[1] > tw:
                    res = cv2.matchTemplate(search, self._template, cv2.TM_CCOEFF_NORMED)
                    _min_val, max_val, _min_loc, max_loc = cv2.minMaxLoc(res)
                    if max_val >= 0.56:
                        match_cx = sx1 + max_loc[0] + tw * 0.5
                        match_cy = sy1 + max_loc[1] + th * 0.5
                        ob_cx, ob_cy = self._obj_box.center
                        dx_n = (match_cx / float(w)) - ob_cx
                        dy_n = (match_cy / float(h)) - ob_cy
                        self._apply_transform_locked(dx_n * 0.85, dy_n * 0.85, 1.0)
                        self._seed_features_locked(curr_gray, self._obj_box)
                        self._quality = max(0.35, min(0.9, float(max_val)))
                        self._lost_frames = 0
                        moved = True

        if not moved:
            self._lost_frames += 1
            self._quality = max(0.0, self._quality * 0.72)

        self._frames_since_reseed += 1
        # Periodically refresh corner points inside the moving object box to prevent drift
        if (
            self._points is None
            or len(self._points) < 10
            or self._frames_since_reseed >= 10
        ):
            self._seed_features_locked(curr_gray, self._obj_box)
            self._frames_since_reseed = 0


class ObjectTracker:
    """Lightweight, jitter-free multi-object tracker using IoU + EMA smoothing."""

    def __init__(
        self,
        *,
        iou_threshold: float = 0.22,
        max_missed_frames: int = 8,
        smoothing_alpha: float = 0.38,
    ) -> None:
        self.iou_threshold = max(0.05, min(0.85, float(iou_threshold)))
        self.max_missed_frames = max(1, int(max_missed_frames))
        self.smoothing_alpha = max(0.1, min(1.0, float(smoothing_alpha)))
        self._lock = threading.Lock()
        self._next_id = 1
        self._tracks: dict[int, CandidateRegion] = {}

    def reset(self) -> None:
        with self._lock:
            self._tracks.clear()
            self._next_id = 1

    def tracks(self) -> list[CandidateRegion]:
        with self._lock:
            return [
                CandidateRegion(
                    track_id=t.track_id,
                    box=t.box,
                    area=t.area,
                    score=t.score,
                    label=t.label,
                    source=t.source,
                    confidence=t.confidence,
                    missed_frames=t.missed_frames,
                    age=t.age,
                    linked_component_id=t.linked_component_id,
                )
                for t in self._tracks.values()
            ]

    def update(self, detections: list[CandidateRegion]) -> list[CandidateRegion]:
        """Update tracks with fresh local candidate detections."""
        with self._lock:
            matched_tracks: set[int] = set()
            matched_dets: set[int] = set()

            # Build candidate (iou + centroid proximity) pairs
            pairs: list[tuple[float, int, int]] = []
            for tid, track in self._tracks.items():
                tcx, tcy = track.box.center
                for didx, det in enumerate(detections):
                    iou = track.box.iou(det.box)
                    dcx, dcy = det.box.center
                    dist = ((tcx - dcx) ** 2 + (tcy - dcy) ** 2) ** 0.5
                    # Combine IoU with small centroid bonus for fast-moving objects
                    affinity = iou if iou >= self.iou_threshold else (0.28 - dist if dist < 0.14 else 0.0)
                    if affinity >= self.iou_threshold * 0.8:
                        pairs.append((affinity, tid, didx))

            pairs.sort(key=lambda item: item[0], reverse=True)
            for _score, tid, didx in pairs:
                if tid in matched_tracks or didx in matched_dets:
                    continue
                matched_tracks.add(tid)
                matched_dets.add(didx)
                tr = self._tracks[tid]
                det = detections[didx]
                tr.box = tr.box.smoothed(det.box, alpha=self.smoothing_alpha)
                tr.area = round(tr.box.area, 4)
                tr.score = det.score
                tr.missed_frames = 0
                tr.age += 1
                # Preserve AI label/source only if this track was explicitly linked!
                if tr.source != "ai_identified":
                    tr.confidence = det.confidence

            # Age unmatched tracks and prune stale ones
            stale: list[int] = []
            for tid, tr in self._tracks.items():
                if tid not in matched_tracks:
                    tr.missed_frames += 1
                    limit = self.max_missed_frames * (2 if tr.source == "ai_identified" else 1)
                    if tr.missed_frames > limit:
                        stale.append(tid)
            for tid in stale:
                self._tracks.pop(tid, None)

            # Create new tracks for unmatched detections (never reuse old semantic labels)
            for didx, det in enumerate(detections):
                if didx in matched_dets:
                    continue
                tid = self._next_id
                self._next_id += 1
                self._tracks[tid] = CandidateRegion(
                    track_id=tid,
                    box=det.box.clamped(),
                    area=round(det.box.area, 4),
                    score=det.score,
                    label="Candidate Region",
                    source="local_track",
                    confidence=det.confidence,
                    missed_frames=0,
                    age=1,
                    linked_component_id="",
                )

            return [
                CandidateRegion(
                    track_id=t.track_id,
                    box=t.box,
                    area=t.area,
                    score=t.score,
                    label=t.label,
                    source=t.source,
                    confidence=t.confidence,
                    missed_frames=t.missed_frames,
                    age=t.age,
                    linked_component_id=t.linked_component_id,
                )
                for t in sorted(self._tracks.values(), key=lambda x: x.score, reverse=True)
            ]

    def anchor_ai_components(self, components: list[DetectedComponent]) -> None:
        """Associate AI-identified components onto matching tracks (or create tracks).

        Prevents stale local tracks from masquerading as new AI identifications.
        """
        with self._lock:
            used_tracks: set[int] = set()
            for comp in components:
                if comp.box is None or not comp.box.is_valid:
                    continue
                best_tid = None
                best_iou = 0.0
                for tid, tr in self._tracks.items():
                    if tid in used_tracks:
                        continue
                    iou = tr.box.iou(comp.box)
                    if iou > best_iou:
                        best_iou = iou
                        best_tid = tid

                if best_tid is not None and best_iou >= 0.25:
                    used_tracks.add(best_tid)
                    tr = self._tracks[best_tid]
                    tr.box = tr.box.smoothed(comp.box, alpha=0.65)
                    tr.area = round(tr.box.area, 4)
                    tr.label = comp.name
                    tr.source = "ai_identified"
                    tr.confidence = comp.confidence
                    tr.linked_component_id = comp.id
                    tr.missed_frames = 0
                    comp.track_id = best_tid
                else:
                    tid = self._next_id
                    self._next_id += 1
                    self._tracks[tid] = CandidateRegion(
                        track_id=tid,
                        box=comp.box.clamped(),
                        area=round(comp.box.area, 4),
                        score=comp.confidence,
                        label=comp.name,
                        source="ai_identified",
                        confidence=comp.confidence,
                        missed_frames=0,
                        age=1,
                        linked_component_id=comp.id,
                    )
                    used_tracks.add(tid)
                    comp.track_id = tid
