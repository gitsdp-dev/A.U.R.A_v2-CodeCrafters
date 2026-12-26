"""Read-only inspection and geographical intelligence tool for OSIRIS."""
from __future__ import annotations

import logging
from typing import Any

import requests

from earth.earth_services import search_places
from earth.osiris_capabilities import CapabilityStatus
from earth.osiris_commands import get_osiris_command_manager, get_osiris_context

_LOGGER = logging.getLogger(__name__)

TOOL = {
    "name": "earth_inspect",
    "description": (
        "Inspect A.U.R.A.'s God's Eye / OSIRIS panel without modifying the map. "
        "Supports status (page readiness and origin trust), capabilities (live "
        "verified controls vs unavailable features), current_view (verified "
        "destination, scale/zoom readouts, active mode/projection), history "
        "(session destinations), and explain_place / describe_region / nearby "
        "(geographical context using verified destination data and reliable "
        "external geographical sources). Never claims internal WebGL canvas "
        "state is readable when OSIRIS does not expose it."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "query_type": {
                "type": "STRING",
                "description": (
                    "One of: status, capabilities, current_view, history, "
                    "explain_place, describe_region, nearby."
                ),
            },
            "place": {
                "type": "STRING",
                "description": "Optional place name to explain; defaults to the current verified OSIRIS destination.",
            },
            "refresh": {
                "type": "BOOLEAN",
                "description": "Force fresh DOM capability discovery on the live OSIRIS page.",
            },
            "detail": {
                "type": "STRING",
                "description": "Optional detail level override: brief, standard, or detailed.",
            },
        },
        "required": ["query_type"],
    },
    "handler": None,
}

_ALLOWED = {
    "status",
    "capabilities",
    "current_view",
    "history",
    "explain_place",
    "describe_region",
    "nearby",
}


def _get_bridge(player: Any):
    getter = getattr(player, "get_osiris_bridge", None)
    if callable(getter):
        try:
            return getter()
        except Exception:
            return None
    return None


def _explain_with_ai(place_label: str, geo_info: dict[str, Any], query_type: str, detail: str) -> str:
    """Use A.U.R.A.'s configured AI helper for concise geographical context if available."""
    try:
        from core import gemini
    except Exception:
        return ""

    coords_note = ""
    if geo_info.get("latitude") is not None and geo_info.get("longitude") is not None:
        coords_note = f" (verified coordinates: {geo_info['latitude']:.4f}, {geo_info['longitude']:.4f})"
    if detail == "brief":
        length_rule = "Answer in 1-2 concise sentences."
    elif detail == "detailed":
        length_rule = "Answer in 4-6 clear, informative sentences covering geography, significance, and surroundings."
    else:
        length_rule = "Answer in 2-4 concise, factual sentences."

    focus = {
        "nearby": "Highlight major nearby cities, landmarks, or geographical features.",
        "describe_region": "Describe the surrounding region, terrain, and key geographical features.",
        "explain_place": "Explain where this place is, which country it belongs to, and what it is known for.",
    }.get(query_type, "Give a brief factual geographical overview.")

    prompt = (
        f"Provide factual geographical information about {place_label}{coords_note}. "
        f"{focus} {length_rule} Do not invent real-time events or claim you can see "
        "live map imagery inside a WebGL canvas."
    )
    try:
        return gemini.text(prompt, tier=gemini.FAST, timeout_ms=10_000, default="")
    except Exception as exc:
        _LOGGER.debug("Geographical AI explanation unavailable: %s", exc)
        return ""


def earth_inspect(parameters: dict, player=None, **_ctx) -> str:
    """Inspect OSIRIS readiness, verified capabilities, view state, and geography."""
    params = parameters or {}
    qtype = str(params.get("query_type", "status")).strip().lower()
    if qtype not in _ALLOWED:
        return (
            "Inspection query not recognized. Use status, capabilities, "
            "current_view, history, explain_place, describe_region, or nearby."
        )

    manager = get_osiris_command_manager()
    bridge = _get_bridge(player)
    cfg = manager.apply_settings(bridge)
    ctx = get_osiris_context()
    force_refresh = bool(params.get("refresh", False))
    detail = str(params.get("detail") or cfg.get("explanation_detail", "standard")).strip().lower()
    if detail not in {"brief", "standard", "detailed"}:
        detail = "standard"

    if qtype == "history":
        items = ctx.get_history(limit=8)
        if not items:
            return "No verified OSIRIS destinations have been visited in this session yet."
        return "Session OSIRIS history (most recent first): " + "; ".join(
            entry.resolved_name for entry in items
        ) + "."

    if qtype in {"status", "capabilities", "current_view"}:
        if bridge is None:
            return "God's Eye View is currently unavailable in this UI."
        res, snap = bridge.refresh_capabilities(force=force_refresh)
        if not res.ok:
            extra = ""
            curr = ctx.get_current_destination()
            if curr is not None and qtype == "current_view":
                extra = f" Last verified destination in this session: {curr.resolved_name}."
            return f"{res.message}{extra}"

        if qtype == "status":
            parts = [f"OSIRIS is ready on a trusted HTTPS origin ({snap.page_title or 'OSIRIS'})."]
            if snap.status_text:
                parts.append(f"Site status: {snap.status_text}.")
            if snap.scale_text:
                parts.append(f"Scale: {snap.scale_text}.")
            if snap.active_mode:
                parts.append(f"Mode: {snap.active_mode}.")
            if snap.active_projection:
                parts.append(f"Projection: {snap.active_projection}.")
            parts.append(
                "Note: WebGL canvas contents are rendered by MapLibre and are not directly inspectable as DOM text."
                if snap.has_canvas
                else "No visible WebGL canvas was detected."
            )
            return " ".join(parts)

        if qtype == "capabilities":
            verified = sorted(
                n for n, r in snap.capabilities.items() if r.status == CapabilityStatus.VERIFIED
            )
            unavailable = sorted(
                n for n, r in snap.capabilities.items() if r.status == CapabilityStatus.UNAVAILABLE
            )
            inaccessible = sorted(
                n for n, r in snap.capabilities.items()
                if r.status == CapabilityStatus.TEMPORARILY_INACCESSIBLE
            )
            parts = [f"Verified live OSIRIS capabilities ({len(verified)}): {', '.join(verified) or 'none'}."]
            if inaccessible:
                parts.append(f"Temporarily inaccessible ({len(inaccessible)}): {', '.join(inaccessible)}.")
            if unavailable:
                parts.append(f"Unavailable via DOM ({len(unavailable)}): {', '.join(unavailable)}.")
            return " ".join(parts)

        # current_view
        curr = ctx.get_current_destination()
        parts: list[str] = []
        if curr is not None:
            coord_text = (
                f" ({curr.latitude:.4f}, {curr.longitude:.4f})"
                if curr.latitude is not None and curr.longitude is not None
                else ""
            )
            parts.append(f"Current verified destination: {curr.resolved_name}{coord_text}.")
        else:
            parts.append(
                "No destination has been verified through A.U.R.A. in this session yet."
            )
        if snap.location_text:
            parts.append(f"OSIRIS location readout: {snap.location_text}.")
        if snap.cursor_text:
            parts.append(f"OSIRIS cursor readout: {snap.cursor_text}.")
        if snap.scale_text:
            parts.append(f"Scale: {snap.scale_text}.")
        if snap.zoom_text:
            parts.append(f"Zoom: {snap.zoom_text}.")
        if snap.active_mode:
            parts.append(f"Mode: {snap.active_mode}.")
        if snap.active_projection:
            parts.append(f"Projection: {snap.active_projection}.")
        if getattr(snap, "popup_text", ""):
            parts.append(f"Active popup: {snap.popup_text}.")
        if getattr(snap, "iframe_count", 0):
            cnt = int(snap.iframe_count)
            parts.append(f"{cnt} live embedded preview{'s' if cnt != 1 else ''} active.")
        if not curr and not snap.location_text and not getattr(snap, "popup_text", ""):
            parts.append(
                "OSIRIS does not expose internal WebGL camera coordinates through DOM controls, "
                "so I cannot determine the exact panned location without a verified navigation."
            )
        return " ".join(parts)

    # explain_place / describe_region / nearby
    requested = " ".join(str(params.get("place") or "").strip().split())
    geo_info: dict[str, Any] = {}
    source_note = ""
    if requested:
        try:
            cands = search_places(requested, count=1)
        except (requests.RequestException, ValueError) as exc:
            cands = []
            _LOGGER.debug("Geocoding failed for explain_place %r: %s", requested, exc)
        if cands:
            geo_info = cands[0]
            source_note = "Verified via Open-Meteo geocoding."
        else:
            geo_info = {"display_name": requested, "latitude": None, "longitude": None}
            source_note = "Coordinates could not be verified from the geocoding service."
    else:
        curr = ctx.get_current_destination()
        if curr is None:
            return (
                "I don't have a verified destination in OSIRIS yet, and the WebGL canvas "
                "does not expose camera coordinates directly. Tell me a place to navigate to "
                "or name the place you want explained."
            )
        geo_info = {
            "display_name": curr.resolved_name,
            "admin1": curr.admin1,
            "country": curr.country,
            "latitude": curr.latitude,
            "longitude": curr.longitude,
        }
        source_note = f"Based on verified session destination ({curr.verification_method or 'session'})."

    place_label = str(geo_info.get("display_name") or requested)
    ai_summary = _explain_with_ai(place_label, geo_info, qtype, detail)
    if ai_summary:
        coords = (
            f" Coordinates: {geo_info['latitude']:.4f}, {geo_info['longitude']:.4f}."
            if geo_info.get("latitude") is not None and geo_info.get("longitude") is not None
            else ""
        )
        return f"{ai_summary}{coords} ({source_note})"

    # Grounded fallback when AI generation is offline or unconfigured.
    bits = [f"Verified location: {place_label}."]
    if geo_info.get("country"):
        bits.append(f"Country: {geo_info['country']}.")
    if geo_info.get("admin1"):
        bits.append(f"Region: {geo_info['admin1']}.")
    if geo_info.get("latitude") is not None and geo_info.get("longitude") is not None:
        bits.append(f"Coordinates: {geo_info['latitude']:.4f}, {geo_info['longitude']:.4f}.")
    bits.append(f"({source_note})")
    return " ".join(bits)


TOOL["handler"] = earth_inspect
