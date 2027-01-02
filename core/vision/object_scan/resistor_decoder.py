"""Deterministic IEC 60062 resistor colour-band & SMD code decoder.

Never guesses or invents values when bands are ambiguous or unreadable.
Always explicitly labels decoded resistance as DECODED_FROM_MARKING, and never
claims operating voltage or power ratings from resistance bands alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np

from core.vision.object_scan.models import SpecificationEntry, VerificationStatus

try:
    import cv2  # type: ignore[import-not-found]
    _HAS_CV2 = True
except Exception:  # pragma: no cover
    cv2 = None
    _HAS_CV2 = False

# Significant digit values (IEC 60062)
_DIGIT: dict[str, int] = {
    "black": 0,
    "brown": 1,
    "red": 2,
    "orange": 3,
    "yellow": 4,
    "green": 5,
    "blue": 6,
    "violet": 7,
    "purple": 7,
    "grey": 8,
    "gray": 8,
    "white": 9,
}

# Multiplier values (ohms)
_MULTIPLIER: dict[str, float] = {
    "black": 1.0,
    "brown": 10.0,
    "red": 100.0,
    "orange": 1_000.0,
    "yellow": 10_000.0,
    "green": 100_000.0,
    "blue": 1_000_000.0,
    "violet": 10_000_000.0,
    "purple": 10_000_000.0,
    "grey": 100_000_000.0,
    "gray": 100_000_000.0,
    "white": 1_000_000_000.0,
    "gold": 0.1,
    "silver": 0.01,
}

# Tolerance (%)
_TOLERANCE: dict[str, float] = {
    "brown": 1.0,
    "red": 2.0,
    "orange": 0.05,
    "yellow": 0.02,
    "green": 0.5,
    "blue": 0.25,
    "violet": 0.1,
    "purple": 0.1,
    "grey": 0.05,
    "gray": 0.05,
    "gold": 5.0,
    "silver": 10.0,
}

_COLOR_ALIASES: dict[str, str] = {
    "blk": "black",
    "brn": "brown",
    "org": "orange",
    "yel": "yellow",
    "grn": "green",
    "blu": "blue",
    "vio": "violet",
    "pur": "violet",
    "purple": "violet",
    "gry": "grey",
    "gray": "grey",
    "wht": "white",
    "gld": "gold",
    "slv": "silver",
}


@dataclass(frozen=True)
class ResistorDecodeResult:
    """Deterministic result from decoding resistor colour bands or SMD codes."""

    resistance_ohms: float
    formatted: str
    tolerance_pct: float | None
    bands: tuple[str, ...]
    method: str  # "color_band_4" | "color_band_5" | "color_band_3" | "smd_code"
    confidence: float = 1.0
    note: str = ""

    def to_specification_entries(self) -> dict[str, SpecificationEntry]:
        val = self.formatted
        if self.tolerance_pct is not None:
            tol_str = f"{self.tolerance_pct:g}%"
            val = f"{self.formatted} ±{tol_str}"
        evidence = (
            f"Bands: {', '.join(self.bands)}" if self.bands else f"SMD code ({self.note})"
        )
        entries = {
            "resistance": SpecificationEntry(
                name="resistance",
                value=val,
                status=VerificationStatus.DECODED_FROM_MARKING,
                evidence=evidence,
                confidence=self.confidence,
            )
        }
        if self.tolerance_pct is not None:
            entries["tolerance"] = SpecificationEntry(
                name="tolerance",
                value=f"±{self.tolerance_pct:g}%",
                status=VerificationStatus.DECODED_FROM_MARKING,
                evidence=evidence,
                confidence=self.confidence,
            )
        return entries


def format_ohms(ohms: float) -> str:
    """Format a resistance value in ohms with clean SI prefixes."""
    if ohms >= 1_000_000_000.0:
        return f"{ohms / 1_000_000_000.0:g} GΩ"
    if ohms >= 1_000_000.0:
        return f"{ohms / 1_000_000.0:g} MΩ"
    if ohms >= 1_000.0:
        return f"{ohms / 1_000.0:g} kΩ"
    return f"{ohms:g} Ω"


def _norm_color(name: str) -> str:
    c = str(name or "").strip().lower()
    return _COLOR_ALIASES.get(c, c)


def decode_color_bands(bands: list[str] | tuple[str, ...]) -> ResistorDecodeResult | None:
    """Deterministically decode 3-, 4-, or 5-band IEC 60062 resistor colour codes.

    Returns None when the band count or colour sequence is invalid.
    """
    norm = tuple(_norm_color(b) for b in bands if str(b or "").strip())
    if len(norm) not in (3, 4, 5):
        return None

    if len(norm) == 3:
        b1, b2, mult = norm
        if b1 not in _DIGIT or b2 not in _DIGIT or mult not in _MULTIPLIER:
            return None
        ohms = (_DIGIT[b1] * 10 + _DIGIT[b2]) * _MULTIPLIER[mult]
        return ResistorDecodeResult(
            resistance_ohms=ohms,
            formatted=format_ohms(ohms),
            tolerance_pct=20.0,
            bands=norm,
            method="color_band_3",
            confidence=0.95,
        )

    if len(norm) == 4:
        b1, b2, mult, tol = norm
        if b1 not in _DIGIT or b2 not in _DIGIT or mult not in _MULTIPLIER:
            return None
        tol_val = _TOLERANCE.get(tol)
        if tol_val is None:
            return None
        ohms = (_DIGIT[b1] * 10 + _DIGIT[b2]) * _MULTIPLIER[mult]
        return ResistorDecodeResult(
            resistance_ohms=ohms,
            formatted=format_ohms(ohms),
            tolerance_pct=tol_val,
            bands=norm,
            method="color_band_4",
            confidence=0.98,
        )

    # 5-band resistor
    b1, b2, b3, mult, tol = norm
    if b1 not in _DIGIT or b2 not in _DIGIT or b3 not in _DIGIT or mult not in _MULTIPLIER:
        return None
    tol_val = _TOLERANCE.get(tol)
    if tol_val is None:
        return None
    ohms = (_DIGIT[b1] * 100 + _DIGIT[b2] * 10 + _DIGIT[b3]) * _MULTIPLIER[mult]
    return ResistorDecodeResult(
        resistance_ohms=ohms,
        formatted=format_ohms(ohms),
        tolerance_pct=tol_val,
        bands=norm,
        method="color_band_5",
        confidence=0.98,
    )


_RE_SMD_R = re.compile(r"^(\d+)([RKM])(\d*)$", re.IGNORECASE)
_RE_SMD_3 = re.compile(r"^(\d{2})(\d)$")
_RE_SMD_4 = re.compile(r"^(\d{3})(\d)$")


def decode_smd_code(code: str) -> ResistorDecodeResult | None:
    """Decode common SMD resistor markings (e.g. '103', '4702', '4R7', '1K2')."""
    token = str(code or "").strip().upper()
    if not token or len(token) > 6:
        return None

    m = _RE_SMD_R.match(token)
    if m:
        whole, unit, frac = m.groups()
        val = float(f"{whole}.{frac or '0'}")
        mult = {"R": 1.0, "K": 1_000.0, "M": 1_000_000.0}[unit.upper()]
        ohms = val * mult
        return ResistorDecodeResult(
            resistance_ohms=ohms,
            formatted=format_ohms(ohms),
            tolerance_pct=None,
            bands=(),
            method="smd_code",
            confidence=0.95,
            note=token,
        )

    m4 = _RE_SMD_4.match(token)
    if m4:
        sig, exp = int(m4.group(1)), int(m4.group(2))
        if exp <= 7:
            ohms = sig * (10.0 ** exp)
            return ResistorDecodeResult(
                resistance_ohms=ohms,
                formatted=format_ohms(ohms),
                tolerance_pct=1.0,
                bands=(),
                method="smd_code",
                confidence=0.9,
                note=token,
            )

    m3 = _RE_SMD_3.match(token)
    if m3:
        sig, exp = int(m3.group(1)), int(m3.group(2))
        if exp <= 7:
            ohms = sig * (10.0 ** exp)
            return ResistorDecodeResult(
                resistance_ohms=ohms,
                formatted=format_ohms(ohms),
                tolerance_pct=5.0,
                bands=(),
                method="smd_code",
                confidence=0.9,
                note=token,
            )

    return None


def _classify_hsv_band(h: float, s: float, v: float) -> str | None:
    """Classify one OpenCV HSV pixel mean (H:0..179, S:0..255, V:0..255) to a band color."""
    if v < 48:
        return "black"
    if s < 42:
        if v > 205:
            return "white"
        if v > 95:
            return "grey"
        return "black"
    if h < 8 or h >= 168:
        return "red" if v > 85 and s > 95 else "brown"
    if 8 <= h < 20:
        return "orange" if v > 125 and s > 110 else "brown"
    if 20 <= h < 34:
        return "gold" if v < 185 and s < 165 else "yellow"
    if 34 <= h < 82:
        return "green"
    if 82 <= h < 128:
        return "blue"
    if 128 <= h < 168:
        return "violet"
    return None


def detect_and_decode_from_roi(bgr_roi: np.ndarray) -> ResistorDecodeResult | None:
    """Best-effort OpenCV colour-band extraction on a cropped resistor ROI.

    Conservative by design: returns None unless 4 or 5 distinct high-contrast
    bands are found against the body colour. Never guesses on noisy frames.
    """
    if bgr_roi is None or bgr_roi.size == 0 or not _HAS_CV2:
        return None
    h, w = bgr_roi.shape[:2]
    if w < 30 or h < 12:
        return None
    # Orient horizontally
    roi = bgr_roi if w >= h else cv2.rotate(bgr_roi, cv2.ROTATE_90_CLOCKWISE)
    rh, rw = roi.shape[:2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)

    # Sample the middle horizontal strip to avoid lead wires & background
    y1, y2 = int(rh * 0.35), int(rh * 0.65)
    if y2 <= y1:
        return None
    strip = hsv[y1:y2, :, :]
    col_means = np.mean(strip, axis=0)  # (rw, 3)

    # Estimate dominant resistor body color via median HSV along the strip
    body_hsv = np.median(col_means, axis=0)
    diffs = np.linalg.norm(
        (col_means - body_hsv) * np.array([1.8, 0.7, 0.6]),
        axis=1,
    )
    threshold = max(28.0, float(np.percentile(diffs, 65)))
    mask = diffs > threshold

    # Group contiguous column runs exceeding the contrast threshold
    bands: list[str] = []
    min_run = max(2, rw // 45)
    in_run = False
    start = 0
    for x in range(rw):
        if mask[x] and not in_run:
            in_run = True
            start = x
        elif not mask[x] and in_run:
            in_run = False
            if (x - start) >= min_run:
                mean_hsv = np.mean(col_means[start:x], axis=0)
                col_name = _classify_hsv_band(float(mean_hsv[0]), float(mean_hsv[1]), float(mean_hsv[2]))
                if col_name and (not bands or bands[-1] != col_name):
                    bands.append(col_name)
    if in_run and (rw - start) >= min_run:
        mean_hsv = np.mean(col_means[start:rw], axis=0)
        col_name = _classify_hsv_band(float(mean_hsv[0]), float(mean_hsv[1]), float(mean_hsv[2]))
        if col_name and (not bands or bands[-1] != col_name):
            bands.append(col_name)

    if len(bands) not in (4, 5):
        return None

    res = decode_color_bands(bands)
    if res is None:
        # Try reversed orientation (gold/silver tolerance band on the left)
        res = decode_color_bands(list(reversed(bands)))
    if res is None:
        return None
    # Visual auto-extraction carries moderate confidence so user can verify visually
    return ResistorDecodeResult(
        resistance_ohms=res.resistance_ohms,
        formatted=res.formatted,
        tolerance_pct=res.tolerance_pct,
        bands=res.bands,
        method=res.method,
        confidence=0.72,
        note="auto-sampled from ROI",
    )
