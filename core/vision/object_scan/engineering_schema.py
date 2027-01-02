"""Strict structured engineering data model for universal 3D CAD reconstruction.

Separates AI engineering analysis from local CAD construction and UI rendering.
Never allows arbitrary executable code — every primitive, dimension, cutout,
transform, component reference, and connection edge is strictly validated.
"""

from __future__ import annotations

import math
import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EvidenceClass(str, Enum):
    """Required evidence classification for every component, dimension, and edge."""

    OBSERVED = "OBSERVED"
    IDENTIFIED = "IDENTIFIED"
    INFERRED = "INFERRED"
    UNKNOWN = "UNKNOWN"

    @property
    def rank(self) -> int:
        return _EVIDENCE_RANK[self]

    @property
    def description(self) -> str:
        return _EVIDENCE_DESC[self]


_EVIDENCE_RANK: dict[EvidenceClass, int] = {
    EvidenceClass.UNKNOWN: 0,
    EvidenceClass.INFERRED: 1,
    EvidenceClass.OBSERVED: 2,
    EvidenceClass.IDENTIFIED: 3,
}

_EVIDENCE_DESC: dict[EvidenceClass, str] = {
    EvidenceClass.OBSERVED: "Directly visible in camera imagery",
    EvidenceClass.IDENTIFIED: "Supported by readable marking, label, or datasheet",
    EvidenceClass.INFERRED: "Estimated from typical engineering architecture (educational)",
    EvidenceClass.UNKNOWN: "Insufficient evidence to establish",
}

_EVIDENCE_ALIASES: dict[str, EvidenceClass] = {
    "observed": EvidenceClass.OBSERVED,
    "visible": EvidenceClass.OBSERVED,
    "directly_visible": EvidenceClass.OBSERVED,
    "identified": EvidenceClass.IDENTIFIED,
    "verified_from_visible_label": EvidenceClass.IDENTIFIED,
    "decoded_from_component_marking": EvidenceClass.IDENTIFIED,
    "identified_from_documentation": EvidenceClass.IDENTIFIED,
    "verified": EvidenceClass.IDENTIFIED,
    "inferred": EvidenceClass.INFERRED,
    "estimated": EvidenceClass.INFERRED,
    "estimated_from_visual_appearance": EvidenceClass.INFERRED,
    "assumed": EvidenceClass.INFERRED,
    "illustrative": EvidenceClass.INFERRED,
    "unknown": EvidenceClass.UNKNOWN,
    "unknown_not_verified": EvidenceClass.UNKNOWN,
    "unverified": EvidenceClass.UNKNOWN,
}


def parse_evidence(raw: Any) -> EvidenceClass:
    if isinstance(raw, EvidenceClass):
        return raw
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _EVIDENCE_ALIASES.get(key, EvidenceClass.UNKNOWN)


class ConnectionType(str, Enum):
    """Supported functional and physical relationship edge types."""

    POWER = "POWER"
    SIGNAL = "SIGNAL"
    DATA = "DATA"
    PHYSICAL = "PHYSICAL"
    MECHANICAL = "MECHANICAL"
    THERMAL = "THERMAL"
    FUNCTIONAL = "FUNCTIONAL"


_CONN_ALIASES: dict[str, ConnectionType] = {
    "power": ConnectionType.POWER,
    "electrical_power": ConnectionType.POWER,
    "supply": ConnectionType.POWER,
    "signal": ConnectionType.SIGNAL,
    "analog": ConnectionType.SIGNAL,
    "control": ConnectionType.SIGNAL,
    "data": ConnectionType.DATA,
    "bus": ConnectionType.DATA,
    "comm": ConnectionType.DATA,
    "communication": ConnectionType.DATA,
    "physical": ConnectionType.PHYSICAL,
    "mounted": ConnectionType.PHYSICAL,
    "structural": ConnectionType.PHYSICAL,
    "mechanical": ConnectionType.MECHANICAL,
    "drive": ConnectionType.MECHANICAL,
    "thermal": ConnectionType.THERMAL,
    "heat": ConnectionType.THERMAL,
    "cooling": ConnectionType.THERMAL,
    "functional": ConnectionType.FUNCTIONAL,
}


def parse_connection_type(raw: Any) -> ConnectionType:
    if isinstance(raw, ConnectionType):
        return raw
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _CONN_ALIASES.get(key, ConnectionType.FUNCTIONAL)


SUPPORTED_PRIMITIVES: frozenset[str] = frozenset({
    "box",
    "rounded_box",
    "hollow_box",
    "cylinder",
    "tube",
    "sphere",
    "cone",
    "torus",
    "custom_profile",
    # Reusable electronic & mechanical component primitives
    "pcb_board",
    "ic_qfp",
    "ic_dip",
    "capacitor_can",
    "resistor_axial",
    "inductor_toroid",
    "battery_cyl",
    "battery_pouch",
    "connector_port",
    "button_cap",
    "display_panel",
    "speaker_driver",
    "motor_body",
    "heatsink_fin",
    "antenna_trace",
    "spring_helix",
    "fan_rotor",
})

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_\-]")


def sanitize_id(raw: Any, fallback_prefix: str = "comp") -> str:
    txt = _SAFE_ID_RE.sub("_", str(raw or "").strip()).strip("_")
    if not txt:
        return f"{fallback_prefix}_{uuid.uuid4().hex[:6]}"
    return txt[:48]


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    return n if math.isfinite(n) else default


def _clamp_mm(val: Any, default: float = 10.0, lo: float = 0.5, hi: float = 1500.0) -> float:
    n = _safe_float(val, default)
    return max(lo, min(hi, round(n, 3)))


def _clamp_pos_mm(raw: Any) -> tuple[float, float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 3:
        return (0.0, 0.0, 0.0)
    return (
        max(-1000.0, min(1000.0, round(_safe_float(raw[0], 0.0), 3))),
        max(-1000.0, min(1000.0, round(_safe_float(raw[1], 0.0), 3))),
        max(-1000.0, min(1000.0, round(_safe_float(raw[2], 0.0), 3))),
    )


def _clamp_rot_deg(raw: Any) -> tuple[float, float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 3:
        return (0.0, 0.0, 0.0)
    return tuple(max(-360.0, min(360.0, round(_safe_float(raw[i], 0.0), 2))) for i in range(3))  # type: ignore[return-value]


def _clamp_conf(raw: Any) -> float:
    c = _safe_float(raw, 0.0)
    if c > 1.0 and c <= 100.0:
        c = c / 100.0
    return max(0.0, min(1.0, round(c, 3)))


def _clean_str(raw: Any, max_len: int = 240) -> str:
    txt = " ".join(str(raw or "").replace("\x00", "").split())
    return txt[: max_len - 1].rstrip() + "…" if len(txt) > max_len else txt


@dataclass
class CutoutSpec:
    """Validated boolean subtraction (hole, slot, or pocket) on an exterior solid."""

    kind: str  # "hole" | "slot" | "pocket"
    position_mm: tuple[float, float, float]
    size_mm: tuple[float, float, float]  # (width/diam, depth, height)
    axis: str = "z"  # "x" | "y" | "z"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "position_mm": list(self.position_mm),
            "size_mm": list(self.size_mm),
            "axis": self.axis,
        }


@dataclass
class GeometrySpec:
    """Validated declarative 3D primitive specification (never executable code)."""

    primitive: str = "box"
    size_mm: tuple[float, float, float] = (20.0, 10.0, 20.0)
    wall_thickness_mm: float = 2.0
    fillet_radius_mm: float = 1.5
    profile_2d: list[tuple[float, float]] = field(default_factory=list)
    cutouts: list[CutoutSpec] = field(default_factory=list)
    pins_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "primitive": self.primitive,
            "size_mm": list(self.size_mm),
            "wall_thickness_mm": self.wall_thickness_mm,
            "fillet_radius_mm": self.fillet_radius_mm,
            "profile_2d": [list(pt) for pt in self.profile_2d],
            "cutouts": [c.to_dict() for c in self.cutouts],
            "pins_count": self.pins_count,
        }


@dataclass
class SpecItem:
    """Technical specification entry with explicit evidence provenance."""

    name: str
    value: str
    evidence: EvidenceClass = EvidenceClass.UNKNOWN
    source: str = ""
    confidence: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "evidence": self.evidence.value,
            "source": self.source,
            "confidence": self.confidence,
        }


@dataclass
class DimensionEstimate:
    """Exterior object bounding dimensions distinguishing measured vs estimated vs unknown."""

    length_mm: float | None = None
    width_mm: float | None = None
    height_mm: float | None = None
    aspect_ratio: tuple[float, float, float] = (1.0, 0.5, 0.8)
    source: str = "unknown"  # "unknown" | "estimated_visual" | "user_supplied"
    evidence: EvidenceClass = EvidenceClass.UNKNOWN
    confidence: float = 0.0

    @property
    def has_dimensions(self) -> bool:
        return (
            self.length_mm is not None
            and self.width_mm is not None
            and self.height_mm is not None
            and self.length_mm > 0
            and self.width_mm > 0
            and self.height_mm > 0
        )

    def resolved_mm(self) -> tuple[float, float, float]:
        """Return concrete mm tuple for CAD rendering (uses normalized ratio if unknown)."""
        if self.has_dimensions:
            return (float(self.length_mm), float(self.height_mm), float(self.width_mm))  # type: ignore[arg-type]
        rx, ry, rz = self.aspect_ratio
        base = 100.0
        m = max(0.05, rx, ry, rz)
        return (
            round((rx / m) * base, 2),
            round((ry / m) * base, 2),
            round((rz / m) * base, 2),
        )

    def label(self) -> str:
        if not self.has_dimensions:
            return "Unknown (aspect-estimated only)"
        tag = "USER-SUPPLIED" if self.source == "user_supplied" else "ESTIMATED"
        return f"{self.length_mm:g} × {self.width_mm:g} × {self.height_mm:g} mm ({tag})"

    def to_dict(self) -> dict[str, Any]:
        return {
            "length_mm": self.length_mm,
            "width_mm": self.width_mm,
            "height_mm": self.height_mm,
            "aspect_ratio": list(self.aspect_ratio),
            "source": self.source,
            "evidence": self.evidence.value,
            "confidence": self.confidence,
        }


@dataclass
class EngineeringComponent:
    """One validated component node inside a universal EngineeringAssembly."""

    id: str
    name: str
    category: str
    description: str = ""
    function: str = ""
    parent_assembly_id: str = "root"
    geometry: GeometrySpec = field(default_factory=GeometrySpec)
    position_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
    rotation_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)
    explode_offset_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
    specifications: dict[str, SpecItem] = field(default_factory=dict)
    evidence: EvidenceClass = EvidenceClass.INFERRED
    confidence: float = 0.0
    supporting_observations: list[str] = field(default_factory=list)
    is_exterior: bool = False
    visible: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "function": self.function,
            "parent_assembly_id": self.parent_assembly_id,
            "geometry": self.geometry.to_dict(),
            "position_mm": list(self.position_mm),
            "rotation_deg": list(self.rotation_deg),
            "explode_offset_mm": list(self.explode_offset_mm),
            "specifications": {k: v.to_dict() for k, v in self.specifications.items()},
            "evidence": self.evidence.value,
            "confidence": self.confidence,
            "supporting_observations": list(self.supporting_observations),
            "is_exterior": self.is_exterior,
            "visible": self.visible,
        }


@dataclass
class ConnectionEdge:
    """Validated relationship edge between two component IDs."""

    id: str
    source_id: str
    target_id: str
    conn_type: ConnectionType
    description: str = ""
    evidence: EvidenceClass = EvidenceClass.INFERRED
    confidence: float = 0.0
    supporting_info: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source_id": self.source_id,
            "target_id": self.target_id,
            "conn_type": self.conn_type.value,
            "description": self.description,
            "evidence": self.evidence.value,
            "confidence": self.confidence,
            "supporting_info": self.supporting_info,
        }


@dataclass
class EngineeringAssembly:
    """Complete universal Level 1 + Level 2 engineering data model."""

    object_id: str
    name: str
    category: str
    description: str
    exterior_dimensions: DimensionEstimate = field(default_factory=DimensionEstimate)
    evidence: EvidenceClass = EvidenceClass.OBSERVED
    confidence: float = 0.0
    components: list[EngineeringComponent] = field(default_factory=list)
    connections: list[ConnectionEdge] = field(default_factory=list)
    hierarchy: dict[str, list[str]] = field(default_factory=dict)
    recommended_views: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    safety_notes: list[str] = field(default_factory=list)
    view_count: int = 1
    model_used: str = ""
    manufacturing_warning: str = (
        "EDUCATIONAL LEVEL 1 + LEVEL 2 APPROXIMATION — NOT manufacturing-verified, "
        "NOT a verified schematic, and NOT a live X-ray of hidden internals."
    )

    def component_map(self) -> dict[str, EngineeringComponent]:
        return {c.id: c for c in self.components}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "object": {
                "object_id": self.object_id,
                "name": self.name,
                "category": self.category,
                "description": self.description,
                "exterior_dimensions": self.exterior_dimensions.to_dict(),
                "evidence": self.evidence.value,
                "confidence": self.confidence,
            },
            "components": [c.to_dict() for c in self.components],
            "connections": [e.to_dict() for e in self.connections],
            "hierarchy": self.hierarchy,
            "recommended_views": list(self.recommended_views),
            "notes": list(self.notes),
            "safety_notes": list(self.safety_notes),
            "view_count": self.view_count,
            "model_used": self.model_used,
            "manufacturing_warning": self.manufacturing_warning,
        }


# ── Strict Validation & Deserialization ──────────────────────────────────────

_FORBIDDEN_CODE_KEYS = frozenset({"code", "python", "script", "exec", "eval", "cad_code", "cadquery_code"})


def _parse_cutout(raw: Any) -> CutoutSpec | None:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind", "hole")).strip().lower()
    if kind not in {"hole", "slot", "pocket"}:
        kind = "hole"
    axis = str(raw.get("axis", "z")).strip().lower()
    if axis not in {"x", "y", "z"}:
        axis = "z"
    raw_sz = raw.get("size_mm") or [6.0, 6.0, 6.0]
    if not isinstance(raw_sz, (list, tuple)) or len(raw_sz) < 3:
        raw_sz = [6.0, 6.0, 6.0]
    sz = (
        _clamp_mm(raw_sz[0], 6.0, 1.0, 400.0),
        _clamp_mm(raw_sz[1], 6.0, 1.0, 400.0),
        _clamp_mm(raw_sz[2], 6.0, 1.0, 400.0),
    )
    return CutoutSpec(kind=kind, position_mm=_clamp_pos_mm(raw.get("position_mm")), size_mm=sz, axis=axis)


def _parse_geometry(raw: Any) -> GeometrySpec:
    if not isinstance(raw, dict):
        return GeometrySpec()
    prim = str(raw.get("primitive", "box")).strip().lower().replace("-", "_").replace(" ", "_")
    if prim not in SUPPORTED_PRIMITIVES:
        prim = "box"
    raw_sz = raw.get("size_mm") or raw.get("dimensions_mm") or [24.0, 10.0, 24.0]
    if not isinstance(raw_sz, (list, tuple)) or len(raw_sz) < 3:
        raw_sz = [24.0, 10.0, 24.0]
    size_mm = (
        _clamp_mm(raw_sz[0], 24.0, 1.0, 800.0),
        _clamp_mm(raw_sz[1], 10.0, 0.8, 800.0),
        _clamp_mm(raw_sz[2], 24.0, 1.0, 800.0),
    )
    wall = _clamp_mm(raw.get("wall_thickness_mm", 2.0), 2.0, 0.6, min(size_mm) * 0.35)
    fillet = _clamp_mm(raw.get("fillet_radius_mm", 1.5), 1.5, 0.0, min(size_mm) * 0.3)

    profile: list[tuple[float, float]] = []
    raw_prof = raw.get("profile_2d")
    if isinstance(raw_prof, list):
        for pt in raw_prof[:24]:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                profile.append((
                    max(-400.0, min(400.0, _safe_float(pt[0], 0.0))),
                    max(-400.0, min(400.0, _safe_float(pt[1], 0.0))),
                ))

    cutouts: list[CutoutSpec] = []
    raw_cuts = raw.get("cutouts")
    if isinstance(raw_cuts, list):
        for item in raw_cuts[:10]:
            cut = _parse_cutout(item)
            if cut is not None:
                cutouts.append(cut)

    try:
        pins = max(0, min(64, int(raw.get("pins_count", 0))))
    except (TypeError, ValueError):
        pins = 0

    return GeometrySpec(
        primitive=prim,
        size_mm=size_mm,
        wall_thickness_mm=wall,
        fillet_radius_mm=fillet,
        profile_2d=profile,
        cutouts=cutouts,
        pins_count=pins,
    )


def _parse_specs(raw: Any) -> dict[str, SpecItem]:
    out: dict[str, SpecItem] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        name = _clean_str(k, 48).lower().replace(" ", "_")
        if not name:
            continue
        if isinstance(v, dict):
            val = _clean_str(v.get("value", ""), 120)
            if not val or val.lower() in {"none", "null", "n/a", "-"}:
                continue
            out[name] = SpecItem(
                name=name,
                value=val,
                evidence=parse_evidence(v.get("evidence") or v.get("status")),
                source=_clean_str(v.get("source", ""), 120),
                confidence=_clamp_conf(v.get("confidence", 0.0)),
            )
        else:
            val = _clean_str(v, 120)
            if not val or val.lower() in {"none", "null", "n/a", "-"}:
                continue
            out[name] = SpecItem(name=name, value=val, evidence=EvidenceClass.UNKNOWN, confidence=0.0)
    return out


def validate_engineering_assembly(
    payload: Any,
    *,
    view_count: int = 1,
    model_used: str = "",
) -> tuple[EngineeringAssembly | None, list[str]]:
    """Strictly validate a structured engineering JSON payload.

    Returns ``(assembly_or_none, warnings)``. Rejects arbitrary code keys,
    deduplicates IDs, removes dangling connection edges, clamps geometry bounds,
    and breaks any parent-child hierarchy cycles.
    """
    warnings: list[str] = []
    if not isinstance(payload, dict):
        return None, ["Engineering payload is not a JSON object."]

    # Refuse arbitrary executable code if a model ever tries to emit it
    bad_keys = _FORBIDDEN_CODE_KEYS.intersection({str(k).lower() for k in payload.keys()})
    if bad_keys:
        warnings.append(f"Stripped forbidden code field(s): {', '.join(sorted(bad_keys))}")

    raw_obj = payload.get("object")
    if not isinstance(raw_obj, dict):
        return None, ["Missing required 'object' section."]

    obj_name = _clean_str(raw_obj.get("name", ""), 90)
    if not obj_name:
        return None, ["Missing required object name."]

    obj_id = sanitize_id(raw_obj.get("object_id") or obj_name.lower(), "obj")
    obj_cat = _clean_str(raw_obj.get("category", "Electronic Device"), 60) or "Electronic Device"
    obj_desc = _clean_str(raw_obj.get("description", ""), 400) or f"Scanned object: {obj_name}."

    raw_dim = raw_obj.get("exterior_dimensions") or raw_obj.get("dimensions") or {}
    if isinstance(raw_dim, dict):
        def _opt_mm(val: Any) -> float | None:
            if val is None or val == "":
                return None
            n = _safe_float(val, -1.0)
            return round(min(1500.0, n), 2) if n > 0.5 else None

        ar_raw = raw_dim.get("aspect_ratio")
        ar = (1.0, 0.5, 0.8)
        if isinstance(ar_raw, (list, tuple)) and len(ar_raw) >= 3:
            ar = (
                max(0.1, min(10.0, _safe_float(ar_raw[0], 1.0))),
                max(0.1, min(10.0, _safe_float(ar_raw[1], 0.5))),
                max(0.1, min(10.0, _safe_float(ar_raw[2], 0.8))),
            )
        src = str(raw_dim.get("source", "unknown")).strip().lower()
        if src not in {"unknown", "estimated_visual", "user_supplied"}:
            src = "estimated_visual" if any(_opt_mm(raw_dim.get(k)) for k in ("length_mm", "width_mm", "height_mm")) else "unknown"
        dim_est = DimensionEstimate(
            length_mm=_opt_mm(raw_dim.get("length_mm")),
            width_mm=_opt_mm(raw_dim.get("width_mm")),
            height_mm=_opt_mm(raw_dim.get("height_mm")),
            aspect_ratio=ar,
            source=src,
            evidence=parse_evidence(raw_dim.get("evidence", "INFERRED" if src == "estimated_visual" else "UNKNOWN")),
            confidence=_clamp_conf(raw_dim.get("confidence", 0.0)),
        )
    else:
        dim_est = DimensionEstimate()

    components: list[EngineeringComponent] = []
    seen_ids: set[str] = set()
    raw_comps = payload.get("components")
    if isinstance(raw_comps, list):
        for idx, item in enumerate(raw_comps[:40]):
            if not isinstance(item, dict):
                continue
            cname = _clean_str(item.get("name", ""), 80)
            if not cname:
                continue
            cid = sanitize_id(item.get("id") or f"c_{idx + 1}_{cname.lower()}", f"c{idx + 1}")
            if cid in seen_ids:
                cid = f"{cid}_{idx + 1}"
            seen_ids.add(cid)

            geom = _parse_geometry(item.get("geometry"))
            ev = parse_evidence(item.get("evidence") or item.get("evidence_class"))
            parent = sanitize_id(item.get("parent_assembly_id") or "root", "root")
            obs_raw = item.get("supporting_observations") or []
            obs = [_clean_str(o, 140) for o in obs_raw[:5] if _clean_str(o, 140)] if isinstance(obs_raw, list) else []

            components.append(
                EngineeringComponent(
                    id=cid,
                    name=cname,
                    category=_clean_str(item.get("category", "Component"), 50) or "Component",
                    description=_clean_str(item.get("description", ""), 260),
                    function=_clean_str(item.get("function", ""), 260),
                    parent_assembly_id=parent,
                    geometry=geom,
                    position_mm=_clamp_pos_mm(item.get("position_mm")),
                    rotation_deg=_clamp_rot_deg(item.get("rotation_deg")),
                    explode_offset_mm=_clamp_pos_mm(item.get("explode_offset_mm")),
                    specifications=_parse_specs(item.get("specifications")),
                    evidence=ev,
                    confidence=_clamp_conf(item.get("confidence", 0.0)),
                    supporting_observations=obs,
                    is_exterior=bool(item.get("is_exterior", False)),
                )
            )

    if not components:
        warnings.append("No valid components supplied; caller should inject minimal exterior shell.")

    # Normalize parent references and prevent cycles
    valid_ids = {c.id for c in components}
    for c in components:
        if c.parent_assembly_id != "root" and (c.parent_assembly_id not in valid_ids or c.parent_assembly_id == c.id):
            c.parent_assembly_id = "root"

    parent_map = {c.id: c.parent_assembly_id for c in components}
    for c in components:
        cur = c.parent_assembly_id
        visited = {c.id}
        while cur != "root":
            if cur in visited:
                c.parent_assembly_id = "root"
                parent_map[c.id] = "root"
                warnings.append(f"Broke hierarchy cycle involving '{c.id}'.")
                break
            visited.add(cur)
            cur = parent_map.get(cur, "root")

    hierarchy: dict[str, list[str]] = {"root": []}
    for c in components:
        hierarchy.setdefault(c.parent_assembly_id, []).append(c.id)

    # Validate connection edges (drop self-loops and dangling references!)
    connections: list[ConnectionEdge] = []
    seen_edges: set[tuple[str, str, ConnectionType]] = set()
    raw_conns = payload.get("connections")
    if isinstance(raw_conns, list):
        for idx, item in enumerate(raw_conns[:60]):
            if not isinstance(item, dict):
                continue
            src = sanitize_id(item.get("source_id") or item.get("source"), "")
            dst = sanitize_id(item.get("target_id") or item.get("target") or item.get("destination_id"), "")
            if not src or not dst or src == dst:
                continue
            if src not in valid_ids or dst not in valid_ids:
                warnings.append(f"Dropped dangling connection '{src}' -> '{dst}'.")
                continue
            ctype = parse_connection_type(item.get("conn_type") or item.get("type") or item.get("relationship_type"))
            sig = (src, dst, ctype)
            if sig in seen_edges:
                continue
            seen_edges.add(sig)
            connections.append(
                ConnectionEdge(
                    id=sanitize_id(item.get("id") or f"e_{idx + 1}", f"e{idx + 1}"),
                    source_id=src,
                    target_id=dst,
                    conn_type=ctype,
                    description=_clean_str(item.get("description", ""), 200),
                    evidence=parse_evidence(item.get("evidence") or item.get("evidence_class")),
                    confidence=_clamp_conf(item.get("confidence", 0.0)),
                    supporting_info=_clean_str(item.get("supporting_info", ""), 140),
                )
            )

    rec_views_raw = payload.get("recommended_views") or []
    rec_views = [_clean_str(v, 100) for v in rec_views_raw[:4] if _clean_str(v, 100)] if isinstance(rec_views_raw, list) else []
    notes_raw = payload.get("notes") or []
    notes = [_clean_str(n, 200) for n in notes_raw[:6] if _clean_str(n, 200)] if isinstance(notes_raw, list) else []
    safety_raw = payload.get("safety_notes") or []
    safety = [_clean_str(n, 200) for n in safety_raw[:4] if _clean_str(n, 200)] if isinstance(safety_raw, list) else []

    if not any("certified" in s.lower() or "powered" in s.lower() for s in safety):
        safety.insert(
            0,
            "Educational Level 1/2 approximation only — do not open powered enclosures or treat inferred wiring as repair instructions.",
        )

    return EngineeringAssembly(
        object_id=obj_id,
        name=obj_name,
        category=obj_cat,
        description=obj_desc,
        exterior_dimensions=dim_est,
        evidence=parse_evidence(raw_obj.get("evidence", "OBSERVED")),
        confidence=_clamp_conf(raw_obj.get("confidence", 0.0)),
        components=components,
        connections=connections,
        hierarchy=hierarchy,
        recommended_views=rec_views,
        notes=notes,
        safety_notes=safety,
        view_count=max(1, int(view_count)),
        model_used=_clean_str(model_used, 64),
    ), warnings


def load_engineering_assembly_dict(data: dict[str, Any]) -> tuple[EngineeringAssembly | None, list[str]]:
    """Reload a previously saved ``.aura_cad.json`` assembly description cleanly."""
    if not isinstance(data, dict):
        return None, ["File does not contain a JSON object."]
    return validate_engineering_assembly(
        data,
        view_count=int(data.get("view_count", 1) or 1),
        model_used=str(data.get("model_used", "") or ""),
    )
