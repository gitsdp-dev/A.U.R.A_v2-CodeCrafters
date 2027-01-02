"""Optional local OCR engine wrapper for reading component markings & labels.

Supports RapidOCR (if installed) and Tesseract/pytesseract (if installed with
the Tesseract binary). Degrades cleanly when no local OCR backend is available,
never crashing the scan pipeline.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from typing import Any

import numpy as np

from core.vision.object_scan.frame_processor import to_grayscale

LOGGER = logging.getLogger(__name__)

try:
    import cv2  # type: ignore[import-not-found]
    _HAS_CV2 = True
except Exception:  # pragma: no cover
    cv2 = None
    _HAS_CV2 = False


@dataclass(frozen=True)
class OcrResult:
    """Result from a local OCR pass."""

    ok: bool
    text: str
    lines: tuple[str, ...]
    engine: str
    available: bool = True
    note: str = ""


class LocalOcrEngine:
    """Graceful wrapper over optional local OCR engines."""

    def __init__(self) -> None:
        self._engine_name: str | None = None
        self._rapidocr: Any = None
        self._probed = False

    def _probe(self) -> None:
        if self._probed:
            return
        self._probed = True

        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
            self._rapidocr = RapidOCR()
            self._engine_name = "rapidocr"
            return
        except Exception:
            pass

        try:
            import pytesseract  # type: ignore[import-not-found]
            if shutil.which("tesseract") is not None:
                self._engine_name = "tesseract"
                return
            # Check common Windows install path
            import os
            for cand in (
                r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            ):
                if os.path.isfile(cand):
                    pytesseract.pytesseract.tesseract_cmd = cand
                    self._engine_name = "tesseract"
                    return
        except Exception:
            pass

        self._engine_name = None

    @property
    def available(self) -> bool:
        self._probe()
        return self._engine_name is not None

    @property
    def engine_name(self) -> str:
        self._probe()
        return self._engine_name or "unavailable"

    def preprocess_roi(self, bgr_roi: np.ndarray) -> np.ndarray:
        """Enhance small dark/low-contrast component markings for OCR."""
        if bgr_roi is None or bgr_roi.size == 0:
            return bgr_roi
        gray = to_grayscale(bgr_roi)
        if not _HAS_CV2:
            return gray
        h, w = gray.shape[:2]
        if max(h, w) < 220:
            scale = min(4.0, 220.0 / max(1.0, float(max(h, w))))
            gray = cv2.resize(
                gray,
                (int(round(w * scale)), int(round(h * scale))),
                interpolation=cv2.INTER_CUBIC,
            )
        clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(6, 6))
        enhanced = clahe.apply(gray)
        return enhanced

    def read_text(self, bgr_roi: np.ndarray) -> OcrResult:
        """Extract visible text lines from a frame or cropped component ROI."""
        self._probe()
        if not self._engine_name:
            return OcrResult(
                ok=False,
                text="",
                lines=(),
                engine="unavailable",
                available=False,
                note="Local OCR (Tesseract/RapidOCR) not installed; relying on Gemini visual reading.",
            )
        if bgr_roi is None or bgr_roi.size == 0:
            return OcrResult(ok=False, text="", lines=(), engine=self._engine_name, note="Empty ROI.")

        proc = self.preprocess_roi(bgr_roi)
        try:
            if self._engine_name == "rapidocr" and self._rapidocr is not None:
                result, _ = self._rapidocr(proc)
                lines = tuple(
                    str(item[1]).strip()
                    for item in (result or [])
                    if len(item) >= 2 and str(item[1]).strip()
                )
                return OcrResult(
                    ok=bool(lines),
                    text="\n".join(lines),
                    lines=lines,
                    engine="rapidocr",
                )

            if self._engine_name == "tesseract":
                import pytesseract  # type: ignore[import-not-found]
                from PIL import Image
                raw = pytesseract.image_to_string(
                    Image.fromarray(proc),
                    config="--oem 3 --psm 6",
                )
                lines = tuple(ln.strip() for ln in (raw or "").splitlines() if ln.strip())
                return OcrResult(
                    ok=bool(lines),
                    text="\n".join(lines),
                    lines=lines,
                    engine="tesseract",
                )
        except Exception as exc:
            LOGGER.debug("Local OCR failed (%s): %s", self._engine_name, type(exc).__name__)
            return OcrResult(
                ok=False,
                text="",
                lines=(),
                engine=self._engine_name,
                note=f"OCR read failed ({type(exc).__name__}).",
            )

        return OcrResult(ok=False, text="", lines=(), engine=self._engine_name)
