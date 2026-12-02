"""Optional, lazy-loaded OpenCV visual grounding (off by default)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.screen_intelligence.models import Bounds, ResolutionSource, UIElement


class VisualGrounder:
    """Lazy-loaded OpenCV template matcher for custom-drawn UIs."""

    def __init__(self, templates_dir: Path | None = None) -> None:
        self.templates_dir = templates_dir or (Path.cwd() / "memory" / "screen_templates")
        self._cv2: Any = None
        self._np: Any = None

    def _ensure_loaded(self) -> bool:
        if self._cv2 is not None:
            return True
        try:
            import cv2
            import numpy as np

            self._cv2 = cv2
            self._np = np
            return True
        except ImportError:
            return False

    def match_template(
        self,
        screenshot_png: bytes,
        template_png: bytes,
        *,
        label: str,
        epoch: int,
        min_score: float = 0.75,
    ) -> list[UIElement]:
        """Find a template image inside a screenshot using OpenCV normalized cross-correlation."""
        if not screenshot_png or not template_png or not self._ensure_loaded():
            return []
        cv2 = self._cv2
        np = self._np
        try:
            scr = cv2.imdecode(np.frombuffer(screenshot_png, np.uint8), cv2.IMREAD_GRAYSCALE)
            tpl = cv2.imdecode(np.frombuffer(template_png, np.uint8), cv2.IMREAD_GRAYSCALE)
            if scr is None or tpl is None:
                return []
            if tpl.shape[0] > scr.shape[0] or tpl.shape[1] > scr.shape[1]:
                return []
            res = cv2.matchTemplate(scr, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val < min_score:
                return []
            h, w = tpl.shape[:2]
            return [
                UIElement(
                    ref_id=f"vis_{epoch}_1",
                    role="visual_target",
                    name=label,
                    bounds=Bounds(int(max_loc[0]), int(max_loc[1]), int(w), int(h)),
                    source=ResolutionSource.VISUAL,
                    confidence=float(max_val),
                )
            ]
        except Exception:
            return []

    def locate(self, query: str, screenshot_png: bytes, *, epoch: int) -> list[UIElement]:
        """Locate a named template in `templates_dir` if present."""
        if not self.templates_dir.is_dir():
            return []
        slug = "".join(c if c.isalnum() else "_" for c in query.casefold()).strip("_")
        candidate = self.templates_dir / f"{slug}.png"
        if not candidate.is_file():
            return []
        return self.match_template(
            screenshot_png,
            candidate.read_bytes(),
            label=query,
            epoch=epoch,
        )
