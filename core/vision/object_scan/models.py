"""Data models, verification statuses, and strict JSON validation for Vision Scan."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class VerificationStatus(str, Enum):
    """Explicit reliability classification required for every electrical spec."""

    VERIFIED_FROM_LABEL = "verified_from_visible_label"
    DECODED_FROM_MARKING = "decoded_from_component_marking"
    IDENTIFIED_FROM_DOCS = "identified_from_documentation"
    ESTIMATED_FROM_APPEARANCE = "estimated_from_visual_appearance"
    UNKNOWN = "unknown_not_verified"

    @property
    def label(self) -> str:
        return _STATUS_LABELS[self]

    @property
    def rank(self) -> int:
        """Higher rank = stronger evidence (never overwrite stronger with weaker)."""
        return _STATUS_RANKS[self]


_STATUS_LABELS: dict[VerificationStatus, str] = {
    VerificationStatus.VERIFIED_FROM_LABEL: "VERIFIED FROM VISIBLE LABEL",
    VerificationStatus.DECODED_FROM_MARKING: "DECODED FROM COMPONENT MARKING",
    VerificationStatus.IDENTIFIED_FROM_DOCS: "IDENTIFIED FROM DOCUMENTATION",
    VerificationStatus.ESTIMATED_FROM_APPEARANCE: "ESTIMATED FROM VISUAL APPEARANCE",
    VerificationStatus.UNKNOWN: "UNKNOWN / NOT VERIFIED",
}

_STATUS_RANKS: dict[VerificationStatus, int] = {
    VerificationStatus.UNKNOWN: 0,
    VerificationStatus.ESTIMATED_FROM_APPEARANCE: 1,
    VerificationStatus.IDENTIFIED_FROM_DOCS: 2,
    VerificationStatus.DECODED_FROM_MARKING: 3,
    VerificationStatus.VERIFIED_FROM_LABEL: 4,
}

_STATUS_ALIASES: dict[str, VerificationStatus] = {
    "verified_from_visible_label": VerificationStatus.VERIFIED_FROM_LABEL,
    "verified_from_label": VerificationStatus.VERIFIED_FROM_LABEL,
    "visible_label": VerificationStatus.VERIFIED_FROM_LABEL,
    "label": VerificationStatus.VERIFIED_FROM_LABEL,
    "verified": VerificationStatus.VERIFIED_FROM_LABEL,
    "decoded_from_component_marking": VerificationStatus.DECODED_FROM_MARKING,
    "decoded_from_marking": VerificationStatus.DECODED_FROM_MARKING,
    "decoded": VerificationStatus.DECODED_FROM_MARKING,
    "color_band": VerificationStatus.DECODED_FROM_MARKING,
    "colour_band": VerificationStatus.DECODED_FROM_MARKING,
    "identified_from_documentation": VerificationStatus.IDENTIFIED_FROM_DOCS,
    "from_documentation": VerificationStatus.IDENTIFIED_FROM_DOCS,
    "datasheet": VerificationStatus.IDENTIFIED_FROM_DOCS,
    "documentation": VerificationStatus.IDENTIFIED_FROM_DOCS,
    "estimated_from_visual_appearance": VerificationStatus.ESTIMATED_FROM_APPEARANCE,
    "estimated": VerificationStatus.ESTIMATED_FROM_APPEARANCE,
    "inferred": VerificationStatus.ESTIMATED_FROM_APPEARANCE,
    "visual_estimate": VerificationStatus.ESTIMATED_FROM_APPEARANCE,
    "unknown_not_verified": VerificationStatus.UNKNOWN,
    "unknown": VerificationStatus.UNKNOWN,
    "not_verified": VerificationStatus.UNKNOWN,
    "unverified": VerificationStatus.UNKNOWN,
}


def parse_verification_status(raw: Any) -> VerificationStatus:
    """Safely normalize any status string to a VerificationStatus enum."""
    if isinstance(raw, VerificationStatus):
        return raw
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _STATUS_ALIASES.get(key, VerificationStatus.UNKNOWN)


class ScanMode(str, Enum):
    LIVE_VISIBLE = "live_visible"
    EDUCATIONAL_INTERNAL = "educational_internal"


class ScanState(str, Enum):
    IDLE = "idle"
    INITIALIZING = "initializing"
    SCANNING = "scanning"
    PAUSED = "paused"
    STOPPED = "stopped"
    ERROR = "error"


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return num


def _clean_text(val: Any, max_len: int = 240) -> str:
    txt = " ".join(str(val or "").replace("\x00", "").split())
    if len(txt) > max_len:
        return txt[: max_len - 1].rstrip() + "…"
    return txt


def clamp_confidence(val: Any) -> float:
    is_pct_str = isinstance(val, str) and "%" in val
    if isinstance(val, str):
        val = val.replace("%", "").strip()
    c = _safe_float(val, 0.0)
    if is_pct_str or (c > 2.0 and c <= 100.0):
        c = c / 100.0
    return max(0.0, min(1.0, round(c, 4)))


@dataclass(frozen=True)
class BoundingBox:
    """Normalized bounding box with coordinates in [0.0, 1.0]."""

    x: float
    y: float
    width: float
    height: float

    def clamped(self) -> BoundingBox:
        x = max(0.0, min(1.0, _safe_float(self.x, 0.0)))
        y = max(0.0, min(1.0, _safe_float(self.y, 0.0)))
        w = max(0.0, min(1.0 - x, _safe_float(self.width, 0.0)))
        h = max(0.0, min(1.0 - y, _safe_float(self.height, 0.0)))
        return BoundingBox(x=x, y=y, width=w, height=h)

    @property
    def is_valid(self) -> bool:
        return (
            math.isfinite(self.x)
            and math.isfinite(self.y)
            and math.isfinite(self.width)
            and math.isfinite(self.height)
            and 0.0 <= self.x <= 1.0
            and 0.0 <= self.y <= 1.0
            and self.width > 0.004
            and self.height > 0.004
            and self.x + self.width <= 1.001
            and self.y + self.height <= 1.001
        )

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width * 0.5, self.y + self.height * 0.5)

    @property
    def area(self) -> float:
        return max(0.0, self.width) * max(0.0, self.height)

    def to_pixels(self, frame_w: int, frame_h: int) -> tuple[int, int, int, int]:
        """Return clamped (x, y, w, h) in integer pixel coordinates."""
        fw = max(1, int(frame_w))
        fh = max(1, int(frame_h))
        c = self.clamped()
        px = max(0, min(fw - 1, int(round(c.x * fw))))
        py = max(0, min(fh - 1, int(round(c.y * fh))))
        pw = max(1, min(fw - px, int(round(c.width * fw))))
        ph = max(1, min(fh - py, int(round(c.height * fh))))
        return (px, py, pw, ph)

    @classmethod
    def from_pixels(
        cls,
        x: float,
        y: float,
        width: float,
        height: float,
        frame_w: int,
        frame_h: int,
    ) -> BoundingBox:
        fw = max(1.0, float(frame_w))
        fh = max(1.0, float(frame_h))
        return cls(
            x=_safe_float(x) / fw,
            y=_safe_float(y) / fh,
            width=_safe_float(width) / fw,
            height=_safe_float(height) / fh,
        ).clamped()

    def iou(self, other: BoundingBox) -> float:
        ax1, ay1 = self.x, self.y
        ax2, ay2 = self.x + self.width, self.y + self.height
        bx1, by1 = other.x, other.y
        bx2, by2 = other.x + other.width, other.y + other.height
        ix1 = max(ax1, bx1)
        iy1 = max(ay1, by1)
        ix2 = min(ax2, bx2)
        iy2 = min(ay2, by2)
        iw = max(0.0, ix2 - ix1)
        ih = max(0.0, iy2 - iy1)
        inter = iw * ih
        if inter <= 0.0:
            return 0.0
        union = self.area + other.area - inter
        return inter / union if union > 0.0 else 0.0

    def contains_point(self, nx: float, ny: float) -> bool:
        return self.x <= nx <= self.x + self.width and self.y <= ny <= self.y + self.height

    def smoothed(self, target: BoundingBox, alpha: float = 0.35) -> BoundingBox:
        a = max(0.05, min(1.0, float(alpha)))
        return BoundingBox(
            x=self.x + (target.x - self.x) * a,
            y=self.y + (target.y - self.y) * a,
            width=self.width + (target.width - self.width) * a,
            height=self.height + (target.height - self.height) * a,
        ).clamped()


def parse_location_box(
    loc: Any,
    frame_w: int = 0,
    frame_h: int = 0,
) -> BoundingBox | None:
    """Parse a model-returned bounding box safely.

    Accepts:
    - dict with ``x``, ``y``, ``width``, ``height`` (normalized [0,1], 0..1000, or pixels)
    - dict with ``box_2d`` = [ymin, xmin, ymax, xmax] (0..1000 Gemini convention)
    - list/tuple of 4 numbers ``[ymin, xmin, ymax, xmax]`` (0..1000 or [0,1])
    Returns None when coordinates are missing, non-finite, or degenerate.
    """
    if isinstance(loc, (list, tuple)) and len(loc) == 4:
        ymin, xmin, ymax, xmax = (_safe_float(v, math.nan) for v in loc)
        if not all(math.isfinite(v) for v in (ymin, xmin, ymax, xmax)):
            return None
        if max(abs(ymin), abs(xmin), abs(ymax), abs(xmax)) > 1.5:
            scale = 1000.0
            ymin, xmin, ymax, xmax = ymin / scale, xmin / scale, ymax / scale, xmax / scale
        if xmax <= xmin or ymax <= ymin:
            return None
        box = BoundingBox(x=xmin, y=ymin, width=xmax - xmin, height=ymax - ymin).clamped()
        return box if box.is_valid else None

    if not isinstance(loc, dict):
        return None

    if "box_2d" in loc:
        return parse_location_box(loc.get("box_2d"), frame_w=frame_w, frame_h=frame_h)

    if not all(k in loc for k in ("x", "y", "width", "height")):
        return None
    x = _safe_float(loc.get("x"), math.nan)
    y = _safe_float(loc.get("y"), math.nan)
    w = _safe_float(loc.get("width"), math.nan)
    h = _safe_float(loc.get("height"), math.nan)
    if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
        return None

    max_val = max(x + w, y + h, x, y, w, h)
    # Explicit coordinate space tag if supplied
    coord_space = str(loc.get("coord_space", "") or "").strip().lower()
    if coord_space == "normalized" or max_val <= 1.05:
        box = BoundingBox(x=x, y=y, width=w, height=h).clamped()
    elif coord_space == "norm_1000" or (frame_w <= 0 or frame_h <= 0):
        if max_val <= 1000.5:
            box = BoundingBox(x=x / 1000.0, y=y / 1000.0, width=w / 1000.0, height=h / 1000.0).clamped()
        else:
            return None
    else:
        # Pixel coordinates relative to actual analyzed frame dimensions
        box = BoundingBox.from_pixels(x, y, w, h, frame_w, frame_h)

    return box if box.is_valid else None


@dataclass
class SpecificationEntry:
    """Single electrical or physical specification with explicit verification."""

    name: str
    value: str
    status: VerificationStatus = VerificationStatus.UNKNOWN
    evidence: str = ""
    confidence: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "status": self.status.value,
            "status_label": self.status.label,
            "evidence": self.evidence,
            "confidence": self.confidence,
        }


@dataclass
class DetectedComponent:
    """Recognized visible component or sub-assembly."""

    id: str
    name: str
    category: str = "Component"
    box: BoundingBox | None = None
    function: str = ""
    specifications: dict[str, SpecificationEntry] = field(default_factory=dict)
    markings: list[str] = field(default_factory=list)
    confidence: float = 0.0
    source: str = "ai"  # "ai", "local_decoder", "ocr", "hybrid"
    track_id: int | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        loc = None
        if self.box is not None and self.box.is_valid:
            loc = {
                "x": round(self.box.x, 4),
                "y": round(self.box.y, 4),
                "width": round(self.box.width, 4),
                "height": round(self.box.height, 4),
            }
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "location": loc,
            "function": self.function,
            "specifications": {k: v.to_dict() for k, v in self.specifications.items()},
            "markings": list(self.markings),
            "confidence": self.confidence,
            "source": self.source,
            "track_id": self.track_id,
            "notes": self.notes,
        }


@dataclass
class DetectedObject:
    """Top-level object identified in the camera frame."""

    name: str
    category: str = "General"
    confidence: float = 0.0
    box: BoundingBox | None = None
    visible_internals: bool = False
    safety_notes: list[str] = field(default_factory=list)


@dataclass
class InternalLayer:
    """Single illustrative block/layer for Mode B educational diagrams."""

    name: str
    role: str
    layer_index: int = 0
    connections: list[str] = field(default_factory=list)
    typical_components: list[str] = field(default_factory=list)


@dataclass
class InternalStructureGuide:
    """Mode B educational internal architecture representation (never live scan data)."""

    object_name: str
    summary: str
    layers: list[InternalLayer] = field(default_factory=list)
    disclaimer: str = (
        "ILLUSTRATIVE EDUCATIONAL REPRESENTATION — Typical internal architecture. "
        "This does NOT show the actual interior of the scanned device."
    )
    source: str = "template"  # "template" | "gemini_educational"


@dataclass
class ScanAnalysisResult:
    """Validated result of one visual scan analysis pass."""

    ok: bool
    detected_object: DetectedObject | None = None
    components: list[DetectedComponent] = field(default_factory=list)
    overall_description: str = ""
    safety_notes: list[str] = field(default_factory=list)
    model: str = ""
    backend: str = ""
    image_hash: str = ""
    frame_width: int = 0
    frame_height: int = 0
    timestamp: float = field(default_factory=time.time)
    error: str = ""
    error_kind: str = ""  # "", "quota", "timeout", "auth", "privacy", "invalid_json", "network"
    is_detail_pass: bool = False


@dataclass
class CandidateRegion:
    """Local OpenCV candidate region before semantic AI identification."""

    track_id: int
    box: BoundingBox
    area: float
    score: float
    label: str = "Candidate Region"
    source: str = "local_track"  # "local_track" vs "ai_identified"
    confidence: float = 0.0
    missed_frames: int = 0
    age: int = 1
    linked_component_id: str = ""


def _parse_specifications_dict(raw_specs: Any) -> dict[str, SpecificationEntry]:
    """Validate and normalize a component specifications mapping."""
    out: dict[str, SpecificationEntry] = {}
    if not isinstance(raw_specs, dict):
        return out
    for raw_key, raw_val in raw_specs.items():
        key = _clean_text(raw_key, 48).lower().replace(" ", "_")
        if not key:
            continue
        if isinstance(raw_val, dict):
            value = _clean_text(raw_val.get("value", ""), 120)
            if not value or value.lower() in {"none", "null", "n/a", "na", "-"}:
                continue
            status = parse_verification_status(raw_val.get("status"))
            evidence = _clean_text(raw_val.get("evidence", ""), 160)
            conf = clamp_confidence(raw_val.get("confidence", 0.0))
        else:
            value = _clean_text(raw_val, 120)
            if not value or value.lower() in {"none", "null", "n/a", "na", "-"}:
                continue
            # Unqualified plain values from an LLM default to UNKNOWN, never verified
            status = VerificationStatus.UNKNOWN
            evidence = ""
            conf = 0.0
        out[key] = SpecificationEntry(
            name=key,
            value=value,
            status=status,
            evidence=evidence,
            confidence=conf,
        )
    return out


def validate_analysis_payload(
    payload: Any,
    *,
    frame_w: int = 0,
    frame_h: int = 0,
    model: str = "",
    backend: str = "",
    image_hash: str = "",
    is_detail_pass: bool = False,
) -> ScanAnalysisResult:
    """Strictly validate a parsed JSON payload from Gemini into a ScanAnalysisResult."""
    if not isinstance(payload, dict):
        return ScanAnalysisResult(
            ok=False,
            error="Analysis response was not a valid JSON object.",
            error_kind="invalid_json",
            model=model,
            backend=backend,
            image_hash=image_hash,
            frame_width=frame_w,
            frame_height=frame_h,
        )

    raw_obj = payload.get("object")
    if not isinstance(raw_obj, dict):
        return ScanAnalysisResult(
            ok=False,
            error="Analysis response missing required 'object' field.",
            error_kind="invalid_json",
            model=model,
            backend=backend,
            image_hash=image_hash,
            frame_width=frame_w,
            frame_height=frame_h,
        )

    obj_name = _clean_text(raw_obj.get("name", ""), 100)
    if not obj_name:
        return ScanAnalysisResult(
            ok=False,
            error="Analysis response missing object name.",
            error_kind="invalid_json",
            model=model,
            backend=backend,
            image_hash=image_hash,
            frame_width=frame_w,
            frame_height=frame_h,
        )

    obj_box = parse_location_box(
        raw_obj.get("box_2d") if "box_2d" in raw_obj else raw_obj.get("location"),
        frame_w=frame_w,
        frame_h=frame_h,
    )
    raw_safety = payload.get("safety_notes") or raw_obj.get("safety_notes") or []
    safety_notes: list[str] = []
    if isinstance(raw_safety, list):
        safety_notes = [_clean_text(n, 200) for n in raw_safety if _clean_text(n, 200)][:5]

    detected_obj = DetectedObject(
        name=obj_name,
        category=_clean_text(raw_obj.get("category", "General"), 60) or "General",
        confidence=clamp_confidence(raw_obj.get("confidence", 0.0)),
        box=obj_box,
        visible_internals=bool(raw_obj.get("visible_internals", False)),
        safety_notes=safety_notes,
    )

    components: list[DetectedComponent] = []
    raw_comps = payload.get("components")
    if isinstance(raw_comps, list):
        for idx, entry in enumerate(raw_comps[:40]):
            if not isinstance(entry, dict):
                continue
            cname = _clean_text(entry.get("name", ""), 80)
            if not cname:
                continue
            cbox = parse_location_box(entry.get("location"), frame_w=frame_w, frame_h=frame_h)
            if cbox is None and "box_2d" in entry:
                cbox = parse_location_box(entry.get("box_2d"), frame_w=frame_w, frame_h=frame_h)
            specs = _parse_specifications_dict(entry.get("specifications"))
            raw_marks = entry.get("markings")
            markings: list[str] = []
            if isinstance(raw_marks, list):
                markings = [_clean_text(m, 64) for m in raw_marks if _clean_text(m, 64)][:8]
            elif isinstance(raw_marks, str) and _clean_text(raw_marks, 64):
                markings = [_clean_text(raw_marks, 64)]

            components.append(
                DetectedComponent(
                    id=f"comp_{idx + 1}",
                    name=cname,
                    category=_clean_text(entry.get("category", "Component"), 50) or "Component",
                    box=cbox,
                    function=_clean_text(entry.get("function", ""), 260),
                    specifications=specs,
                    markings=markings,
                    confidence=clamp_confidence(entry.get("confidence", 0.0)),
                    source="ai",
                    notes=_clean_text(entry.get("notes", ""), 200),
                )
            )

    overall_desc = _clean_text(payload.get("overall_description", ""), 600)
    if not overall_desc:
        overall_desc = f"Identified {detected_obj.name} ({detected_obj.category})."

    return ScanAnalysisResult(
        ok=True,
        detected_object=detected_obj,
        components=components,
        overall_description=overall_desc,
        safety_notes=safety_notes,
        model=model,
        backend=backend,
        image_hash=image_hash,
        frame_width=frame_w,
        frame_height=frame_h,
        is_detail_pass=is_detail_pass,
    )
