"""Optional, lazy-loaded local OCR engine (off by default to keep idle RAM low)."""

from __future__ import annotations

from typing import Any

from core.screen_intelligence.models import Bounds, ResolutionSource, UIElement


class OCREngine:
    """Lazy-loaded RapidOCR wrapper; loads onnxruntime only on first use."""

    def __init__(self) -> None:
        self._engine: Any = None
        self._unavailable_reason: str = ""

    def _ensure_loaded(self) -> bool:
        if self._engine is not None:
            return True
        if self._unavailable_reason:
            return False
        try:
            from rapidocr_onnxruntime import RapidOCR

            self._engine = RapidOCR()
            return True
        except Exception as exc:
            self._unavailable_reason = str(exc)
            return False

    def extract_elements(
        self,
        png_bytes: bytes,
        *,
        epoch: int,
        nearby_elements: list[UIElement] | None = None,
    ) -> list[UIElement]:
        """Extract text boxes from PNG bytes and tie them to nearby structured controls."""
        if not png_bytes or not self._ensure_loaded():
            return []
        try:
            result, _ = self._engine(png_bytes)
        except Exception:
            return []
        if not result:
            return []

        elements: list[UIElement] = []
        for idx, item in enumerate(result[:80], start=1):
            box, text, conf = item[0], str(item[1] or "").strip(), float(item[2] or 0.0)
            if not text:
                continue
            xs = [int(pt[0]) for pt in box]
            ys = [int(pt[1]) for pt in box]
            bounds = Bounds(min(xs), min(ys), max(1, max(xs) - min(xs)), max(1, max(ys) - min(ys)))
            role = "text"
            # Tie OCR text to a nearby structured control if one overlaps/is close
            if nearby_elements:
                cx, cy = bounds.center
                for nel in nearby_elements:
                    if nel.bounds is None:
                        continue
                    nb = nel.bounds
                    if (nb.x - 12 <= cx <= nb.x + nb.width + 12) and (nb.y - 12 <= cy <= nb.y + nb.height + 12):
                        role = nel.role
                        break
            elements.append(
                UIElement(
                    ref_id=f"ocr_{epoch}_{idx}",
                    role=role,
                    name=text[:120],
                    bounds=bounds,
                    source=ResolutionSource.OCR,
                    confidence=min(1.0, max(0.0, conf)),
                )
            )
        return elements
