"""Two-stage CPU person + face detection and alert decision engine.

Stage 1: OpenCV HOGDescriptor + default people detector
    - Built into ``opencv-python`` (Apache 2.0 / 3-clause BSD license, MIT-compatible).
    - Zero external model download, runs on CPU-only PCs.
Stage 2: OpenCV YuNet (MIT) + SFace (Apache 2.0)
    - Reuses A.U.R.A's already-downloaded models and enrolled descriptors
      from ``config/face_unlock.json``.
    - Never saves or uploads face embeddings.

Decision rules:
- If the enrolled owner is visible anywhere in the frame, NEVER alert.
- Confirm a person/unknown face across ``confirm_frames`` observations before
  alerting (avoids single-frame flicker / false positives).
- If an unknown usable face is confirmed -> alert with label ``"Unknown person"``.
- If a person is confirmed but no usable face appears for
  ``unidentified_after_seconds`` -> alert with label ``"Unidentified person"``.
- Enforce ``cooldown_seconds`` (default 120 s) between alerts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class AlertDecision:
    label: str  # "Unknown person" | "Unidentified person"
    reason: str


class HogPersonDetector:
    """Lightweight CPU-only person detector backed by OpenCV's built-in HOG."""

    LICENSE = "Apache-2.0 / 3-clause BSD (bundled with opencv-python)"

    def __init__(self, work_width: int = 480, min_height_ratio: float = 0.14) -> None:
        self._work_width = max(160, int(work_width))
        self._min_height_ratio = float(min_height_ratio)
        self._hog: Any = None
        self._ready = False

    def _ensure_ready(self) -> bool:
        if self._ready:
            return self._hog is not None
        self._ready = True
        try:
            import cv2

            hog = cv2.HOGDescriptor()
            hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
            self._hog = hog
            return True
        except Exception:
            self._hog = None
            return False

    def detect_people(self, frame: np.ndarray) -> list[tuple[int, int, int, int]]:
        """Return bounding boxes ``(x, y, w, h)`` in downscaled frame space."""
        if frame is None or not self._ensure_ready():
            return []
        import cv2

        h, w = frame.shape[:2]
        if h <= 0 or w <= 0:
            return []
        work = frame
        if w > self._work_width:
            work = cv2.resize(
                frame,
                (self._work_width, max(1, int(h * self._work_width / w))),
            )
        wh = work.shape[0]
        rects, _weights = self._hog.detectMultiScale(
            work,
            winStride=(8, 8),
            padding=(4, 4),
            scale=1.08,
        )
        min_h = max(36.0, wh * self._min_height_ratio)
        out: list[tuple[int, int, int, int]] = []
        for rect in rects:
            x, y, rw, rh = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
            if rh >= min_h and rw >= 20:
                out.append((x, y, rw, rh))
        return out


class AlertDecisionEngine:
    """Stateful, pure-Python decision engine (no camera or network I/O)."""

    def __init__(
        self,
        *,
        match_threshold: float = 0.38,
        confirm_frames: int = 3,
        unidentified_after_seconds: float = 4.0,
        cooldown_seconds: float = 120.0,
        person_lost_grace_seconds: float = 1.5,
    ) -> None:
        self.match_threshold = float(match_threshold)
        self.confirm_frames = max(1, int(confirm_frames))
        self.unidentified_after_seconds = max(0.5, float(unidentified_after_seconds))
        self.cooldown_seconds = max(10.0, float(cooldown_seconds))
        self.person_lost_grace_seconds = max(0.0, float(person_lost_grace_seconds))

        self._person_streak = 0
        self._unknown_face_streak = 0
        self._first_person_ts: float | None = None
        self._last_person_ts: float | None = None
        self._last_alert_ts: float = -1e9

    def reset_presence(self) -> None:
        self._person_streak = 0
        self._unknown_face_streak = 0
        self._first_person_ts = None
        self._last_person_ts = None

    def update(
        self,
        *,
        now: float,
        person_detected: bool,
        face_embeddings: list[np.ndarray | None],
        enrolled: np.ndarray | None,
    ) -> AlertDecision | None:
        """Process one sampled frame and return an AlertDecision or None."""
        usable_faces = [emb for emb in face_embeddings if emb is not None]
        any_face = len(face_embeddings) > 0
        present = bool(person_detected or any_face)

        # Never alert when the enrolled owner is visible anywhere in the frame.
        if usable_faces and enrolled is not None and len(enrolled) > 0:
            for emb in usable_faces:
                vec = np.asarray(emb, dtype=np.float32).reshape(-1)
                nrm = float(np.linalg.norm(vec))
                if nrm <= 0.0:
                    continue
                unit = vec / nrm
                best_score = float(np.max(enrolled @ unit))
                if best_score >= self.match_threshold:
                    self.reset_presence()
                    return None

        if not present:
            if (
                self._last_person_ts is not None
                and (now - self._last_person_ts) <= self.person_lost_grace_seconds
            ):
                return None
            self.reset_presence()
            return None

        # Cooldown gate — do not accumulate stale streaks during cooldown, so
        # any post-cooldown alert requires fresh confirmation.
        if (now - self._last_alert_ts) < self.cooldown_seconds:
            self.reset_presence()
            return None

        # Person or face is present (and owner was not matched).
        self._last_person_ts = now
        self._person_streak += 1
        if self._first_person_ts is None:
            self._first_person_ts = now

        if usable_faces and enrolled is not None and len(enrolled) > 0:
            self._unknown_face_streak += 1
        else:
            self._unknown_face_streak = 0

        # Path A: confirmed unknown face (enrolled owner exists, face does not match).
        if self._unknown_face_streak >= self.confirm_frames:
            self._last_alert_ts = now
            self.reset_presence()
            return AlertDecision(
                label="Unknown person",
                reason="face_mismatch_confirmed",
            )

        # Path B: person confirmed over several frames, but no usable/matching face
        # appeared within unidentified_after_seconds (or no face enrolled yet).
        elapsed = now - self._first_person_ts
        if (
            self._person_streak >= self.confirm_frames
            and elapsed >= self.unidentified_after_seconds
        ):
            self._last_alert_ts = now
            self.reset_presence()
            return AlertDecision(
                label="Unidentified person",
                reason="no_usable_face_timeout" if enrolled is not None and len(enrolled) > 0 else "no_enrolled_face",
            )

        return None


class RoomWatchDetector:
    """Combines Stage 1 (HOG person) + Stage 2 (reused YuNet + SFace)."""

    def __init__(
        self,
        *,
        person_detector: HogPersonDetector | None = None,
        face_engine: Any = None,
        decision_engine: AlertDecisionEngine | None = None,
    ) -> None:
        self.person_detector = person_detector or HogPersonDetector()
        self.face_engine = face_engine
        self.decision_engine = decision_engine or AlertDecisionEngine()

    def process_frame(
        self,
        frame: np.ndarray,
        *,
        now: float,
        enrolled: np.ndarray | None,
    ) -> AlertDecision | None:
        people = self.person_detector.detect_people(frame)
        person_detected = len(people) > 0

        face_embeddings: list[np.ndarray | None] = []
        eng = self.face_engine
        if eng is not None and getattr(eng, "ready", False) and hasattr(eng, "detect_all_faces"):
            try:
                detected = eng.detect_all_faces(frame)
                face_embeddings = [item[1] for item in detected]
            except Exception:
                face_embeddings = []

        return self.decision_engine.update(
            now=now,
            person_detected=person_detected,
            face_embeddings=face_embeddings,
            enrolled=enrolled,
        )
