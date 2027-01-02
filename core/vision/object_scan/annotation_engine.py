"""Render-ready visor annotation builder (pure data, decoupled from Qt)."""

from __future__ import annotations

from dataclasses import dataclass

from core.vision.object_scan.models import (
    BoundingBox,
    CandidateRegion,
    DetectedComponent,
    ScanAnalysisResult,
    VerificationStatus,
)


@dataclass(frozen=True)
class OverlayAnnotation:
    """Validated, pixel-clamped annotation ready for HUD QPainter rendering."""

    key: str
    label: str
    subtitle: str
    box_px: tuple[int, int, int, int]  # (x, y, w, h) clamped to viewport
    marker_px: tuple[int, int]
    callout_anchor_px: tuple[int, int]
    confidence: float
    source: str  # "ai" | "hybrid" | "local_track" | "primary_object"
    selected: bool
    has_verified_spec: bool
    component_id: str = ""
    track_id: int | None = None
    accent_role: str = "component"  # "primary" | "component" | "verified" | "candidate" | "selected"


def _clamp_point(px: int, py: int, vw: int, vh: int) -> tuple[int, int]:
    return (max(0, min(vw - 1, int(px))), max(0, min(vh - 1, int(py))))


def build_overlay_annotations(
    *,
    viewport_w: int,
    viewport_h: int,
    analysis: ScanAnalysisResult | None = None,
    tracks: list[CandidateRegion] | None = None,
    tracked_object_box: BoundingBox | None = None,
    tracked_component_boxes: dict[str, BoundingBox] | None = None,
    selected_component_id: str = "",
    selected_track_id: int | None = None,
    show_candidates: bool = True,
) -> list[OverlayAnnotation]:
    """Compute strictly clamped, live-tracked overlay annotations for the visor."""
    vw = max(1, int(viewport_w))
    vh = max(1, int(viewport_h))
    annotations: list[OverlayAnnotation] = []
    covered_boxes: list[BoundingBox] = []

    # 1. Primary identified object bounding frame (prefer REAL-TIME optical flow box!)
    if analysis and analysis.ok and analysis.detected_object:
        obj = analysis.detected_object
        live_obj_box = (
            tracked_object_box
            if (tracked_object_box is not None and tracked_object_box.is_valid)
            else obj.box
        )
        if live_obj_box is not None and live_obj_box.is_valid:
            x, y, w, h = live_obj_box.to_pixels(vw, vh)
            mx, my = _clamp_point(x + w // 2, y + h // 2, vw, vh)
            cx = min(vw - 12, x + w + 18) if x + w + 90 < vw else max(12, x - 18)
            cy = max(18, min(vh - 18, y + 14))
            annotations.append(
                OverlayAnnotation(
                    key="primary_obj",
                    label=obj.name,
                    subtitle=f"{obj.category.upper()} · {int(round(obj.confidence * 100))}%",
                    box_px=(x, y, w, h),
                    marker_px=(mx, my),
                    callout_anchor_px=(cx, cy),
                    confidence=obj.confidence,
                    source="primary_object",
                    selected=False,
                    has_verified_spec=False,
                    accent_role="primary",
                )
            )

    # 2. Identified components (prefer LIVE optical-flow translated boxes!)
    track_by_comp = {
        tr.linked_component_id: tr
        for tr in (tracks or [])
        if tr.linked_component_id and tr.source == "ai_identified"
    }
    has_ai_components = False
    if analysis and analysis.ok:
        for comp in analysis.components:
            flow_box = tracked_component_boxes.get(comp.id) if tracked_component_boxes else None
            tr = track_by_comp.get(comp.id)
            if flow_box is not None and flow_box.is_valid:
                box = flow_box
            elif tr is not None and tr.box.is_valid:
                box = tr.box
            else:
                box = comp.box
            if box is None or not box.is_valid:
                continue
            # Reject bogus full-frame component boxes that clearly cover background
            if box.area > 0.68:
                continue
            has_ai_components = True
            covered_boxes.append(box)
            x, y, w, h = box.to_pixels(vw, vh)
            mx, my = _clamp_point(x + w // 2, y + h // 2, vw, vh)
            cx = min(vw - 10, x + w + 16) if x + w + 120 < vw else max(10, x - 16)
            cy = max(18, min(vh - 18, y + h // 3))

            has_verified = any(
                s.status in (VerificationStatus.VERIFIED_FROM_LABEL, VerificationStatus.DECODED_FROM_MARKING)
                for s in comp.specifications.values()
            )
            is_sel = bool(selected_component_id and comp.id == selected_component_id)
            role = "selected" if is_sel else ("verified" if has_verified else "component")

            # Compact single-line spec hint in overlay tag (never cluttered)
            spec_hint = ""
            for key in ("resistance", "capacitance", "voltage", "current", "capacity", "power", "rpm"):
                if key in comp.specifications:
                    spec_hint = comp.specifications[key].value
                    break
            sub_parts = [f"{int(round(comp.confidence * 100))}%"]
            if spec_hint:
                sub_parts.insert(0, spec_hint)

            annotations.append(
                OverlayAnnotation(
                    key=f"comp:{comp.id}",
                    label=comp.name,
                    subtitle=" · ".join(sub_parts),
                    box_px=(x, y, w, h),
                    marker_px=(mx, my),
                    callout_anchor_px=(cx, cy),
                    confidence=comp.confidence,
                    source=comp.source,
                    selected=is_sel,
                    has_verified_spec=has_verified,
                    component_id=comp.id,
                    track_id=tr.track_id if tr is not None else comp.track_id,
                    accent_role=role,
                )
            )

    # 3. Unidentified local tracked candidate regions — hide once AI locks real components
    # so background walls/doors/shelves never clutter the live visor.
    if show_candidates and tracks and not has_ai_components:
        shown_cands = 0
        for tr in tracks:
            if shown_cands >= 2:
                break
            if tr.source == "ai_identified" and tr.linked_component_id:
                continue
            if not tr.box.is_valid or tr.box.area > 0.72:
                continue
            if any(tr.box.iou(b) > 0.45 for b in covered_boxes):
                continue
            shown_cands += 1
            x, y, w, h = tr.box.to_pixels(vw, vh)
            mx, my = _clamp_point(x + w // 2, y + h // 2, vw, vh)
            is_sel = selected_track_id is not None and tr.track_id == selected_track_id
            annotations.append(
                OverlayAnnotation(
                    key=f"track:{tr.track_id}",
                    label=f"TRACK #{tr.track_id}",
                    subtitle="LOCAL CANDIDATE",
                    box_px=(x, y, w, h),
                    marker_px=(mx, my),
                    callout_anchor_px=_clamp_point(x + w + 10, y + 10, vw, vh),
                    confidence=tr.confidence,
                    source="local_track",
                    selected=is_sel,
                    has_verified_spec=False,
                    track_id=tr.track_id,
                    accent_role="selected" if is_sel else "candidate",
                )
            )

    return annotations


def hit_test_annotation(
    annotations: list[OverlayAnnotation],
    px: int,
    py: int,
) -> OverlayAnnotation | None:
    """Return the smallest bounding-box annotation containing (px, py)."""
    hits = [
        ann
        for ann in annotations
        if ann.box_px[0] <= px <= ann.box_px[0] + ann.box_px[2]
        and ann.box_px[1] <= py <= ann.box_px[1] + ann.box_px[3]
        and ann.accent_role != "primary"
    ]
    if not hits:
        hits = [
            ann
            for ann in annotations
            if ann.box_px[0] <= px <= ann.box_px[0] + ann.box_px[2]
            and ann.box_px[1] <= py <= ann.box_px[1] + ann.box_px[3]
        ]
    if not hits:
        return None
    hits.sort(key=lambda a: a.box_px[2] * a.box_px[3])
    return hits[0]
