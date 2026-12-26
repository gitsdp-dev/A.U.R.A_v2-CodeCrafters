"""Dynamic capability discovery and validation for the remote OSIRIS web UI.

This module inspects only accessible, visible DOM controls and safe status
readouts reported by the live OSIRIS webpage. It never embeds OSIRIS source
code, never reads cookies or storage, and never assumes internal WebGL canvas
state is accessible.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

OSIRIS_HOST = "osirisai.live"
OSIRIS_ORIGIN_URL = "https://osirisai.live/"


class CapabilityStatus:
    VERIFIED = "verified"
    UNAVAILABLE = "unavailable"
    TEMPORARILY_INACCESSIBLE = "temporarily_inaccessible"
    UNVERIFIED = "unverified"


def is_trusted_osiris_url(url: str) -> bool:
    """Return True strictly for HTTPS URLs on osirisai.live or its subdomains."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host == OSIRIS_HOST or host.endswith("." + OSIRIS_HOST)


def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return cleaned[:48]


@dataclass(frozen=True)
class CapabilityRecord:
    """A single discovered or tracked OSIRIS capability."""

    name: str
    category: str
    status: str
    tag: str = ""
    role: str = ""
    label: str = ""
    title: str = ""
    text: str = ""
    placeholder: str = ""
    pressed: bool | None = None
    expanded: bool | None = None
    disabled: bool = False
    last_verified_at: float = 0.0
    reason: str = ""
    match: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "status": self.status,
            "tag": self.tag,
            "role": self.role,
            "label": self.label,
            "title": self.title,
            "text": self.text,
            "pressed": self.pressed,
            "expanded": self.expanded,
            "disabled": self.disabled,
            "reason": self.reason,
        }


@dataclass
class CapabilitySnapshot:
    """Point-in-time snapshot of the live OSIRIS page and its verified controls."""

    page_url: str = ""
    page_title: str = ""
    origin_trusted: bool = False
    ready_state: str = ""
    has_canvas: bool = False
    status_text: str = ""
    scale_text: str = ""
    zoom_text: str = ""
    location_text: str = ""
    cursor_text: str = ""
    active_mode: str = ""
    active_projection: str = ""
    search_open: bool = False
    popup_text: str = ""
    iframe_count: int = 0
    suggestions: list[dict[str, str]] = field(default_factory=list)
    discovered_at: float = 0.0
    capabilities: dict[str, CapabilityRecord] = field(default_factory=dict)

    def is_stale(self, max_age_seconds: float) -> bool:
        if self.discovered_at <= 0:
            return True
        return (time.monotonic() - self.discovered_at) >= max(1.0, float(max_age_seconds))

    def to_dict(self) -> dict[str, Any]:
        verified = sorted(
            name for name, rec in self.capabilities.items()
            if rec.status == CapabilityStatus.VERIFIED
        )
        inaccessible = sorted(
            name for name, rec in self.capabilities.items()
            if rec.status == CapabilityStatus.TEMPORARILY_INACCESSIBLE
        )
        unavailable = sorted(
            name for name, rec in self.capabilities.items()
            if rec.status == CapabilityStatus.UNAVAILABLE
        )
        return {
            "page_url": self.page_url,
            "page_title": self.page_title,
            "origin_trusted": self.origin_trusted,
            "ready_state": self.ready_state,
            "has_canvas": self.has_canvas,
            "status_text": self.status_text,
            "scale_text": self.scale_text,
            "zoom_text": self.zoom_text,
            "location_text": self.location_text,
            "cursor_text": self.cursor_text,
            "active_mode": self.active_mode,
            "active_projection": self.active_projection,
            "search_open": self.search_open,
            "popup_text": self.popup_text,
            "iframe_count": self.iframe_count,
            "suggestion_count": len(self.suggestions),
            "verified_capabilities": verified,
            "temporarily_inaccessible": inaccessible,
            "unavailable_capabilities": unavailable,
        }


# Read-only DOM discovery script. Never touches cookies, storage, globals, or network.
_DISCOVERY_JS = r"""
(() => {
  try {
    const clean = (s, maxLen = 96) =>
      String(s || "").replace(/\s+/g, " ").trim().slice(0, maxLen);

    const isVisible = (el) => {
      if (!el || !el.getBoundingClientRect) return false;
      const style = window.getComputedStyle(el);
      if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") === 0) {
        return false;
      }
      const rect = el.getBoundingClientRect();
      return rect.width >= 2 && rect.height >= 2;
    };

    const parseTriState = (val) => {
      if (val === "true") return true;
      if (val === "false") return false;
      return null;
    };

    const selector = [
      "button",
      "input",
      "select",
      "textarea",
      "[role='button']",
      "[role='combobox']",
      "[role='switch']",
      "[role='tab']",
      "[role='listbox']",
    ].join(",");

    const nodes = Array.from(document.querySelectorAll(selector));
    const controls = [];
    for (const el of nodes) {
      if (controls.length >= 140) break;
      if (!isVisible(el)) continue;
      const tag = (el.tagName || "").toLowerCase();
      const inputType = tag === "input" ? clean(el.getAttribute("type") || "text", 24).toLowerCase() : "";
      if (inputType === "password" || inputType === "hidden") continue;
      const role = clean(el.getAttribute("role") || "", 32).toLowerCase();
      const ariaLabel = clean(el.getAttribute("aria-label") || "", 96);
      const title = clean(el.getAttribute("title") || "", 96);
      const placeholder = clean(el.getAttribute("placeholder") || "", 96);
      const text = (tag === "input" || tag === "textarea" || tag === "select")
        ? ""
        : clean(el.innerText || el.textContent || "", 80);
      if (!ariaLabel && !title && !placeholder && !text && role !== "listbox" && role !== "combobox") {
        continue;
      }
      controls.push({
        tag,
        role,
        inputType,
        ariaLabel,
        title,
        placeholder,
        text,
        disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true"),
        ariaPressed: parseTriState(el.getAttribute("aria-pressed")),
        ariaExpanded: parseTriState(el.getAttribute("aria-expanded")),
        hasValue: (tag === "input" || tag === "textarea") ? Boolean(el.value) : false,
      });
    }

    const suggestions = [];
    const listboxes = Array.from(document.querySelectorAll("[role='listbox']")).filter(isVisible);
    for (const lb of listboxes) {
      const opts = Array.from(lb.querySelectorAll("[role='option']"));
      for (const opt of opts) {
        if (suggestions.length >= 12) break;
        if (!isVisible(opt)) continue;
        suggestions.push({
          text: clean(opt.innerText || opt.textContent || "", 160),
          ariaLabel: clean(opt.getAttribute("aria-label") || "", 160),
        });
      }
    }

    const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";
    const statusMatch = bodyText.match(/STATUS:\s*[A-Z0-9_]+(?:\s*[·•|]\s*V[\d.]+)?/i);
    const scaleMatch = bodyText.match(/\b\d+(?:\.\d+)?\s*(?:km|m|mi|ft|nm)\b/i);
    const zoomMatch = bodyText.match(/\bZOOM\s*[·•:|]?\s*(\d+(?:\.\d+)?)\b/i);
    const locMatch = bodyText.match(/\bLOCATION\s*[·•:|]?\s*([^\n·•|]{2,52})/i);
    const cursorMatch = bodyText.match(/\bCURSOR\s*[·•:|]?\s*([^\n·•|]{2,40})/i);

    let popupText = "";
    const popupEl = document.querySelector(".maplibregl-popup-content, [role='dialog']");
    if (popupEl && isVisible(popupEl)) {
      const pt = clean(popupEl.innerText || popupEl.textContent || "", 240);
      if (pt.length >= 4) popupText = pt;
    }
    const iframeCount = Array.from(document.querySelectorAll("iframe")).filter(isVisible).length;

    const canvases = Array.from(document.querySelectorAll("canvas")).filter(isVisible);
    const rawLocation = locMatch ? clean(locMatch[1], 52).split(/\s+ZOOM\b/i)[0].trim() : "";
    const rawCursor = cursorMatch ? clean(cursorMatch[1], 40).split(/\s+LOCATION\b/i)[0].trim() : "";

    return {
      url: clean(window.location.href || "", 320),
      title: clean(document.title || "", 160),
      readyState: clean(document.readyState || "", 24),
      hasCanvas: canvases.length > 0,
      statusText: statusMatch ? clean(statusMatch[0], 64) : "",
      scaleText: scaleMatch ? clean(scaleMatch[0], 24) : "",
      zoomText: zoomMatch ? clean(zoomMatch[1], 16) : "",
      locationText: /^hover\s+map$/i.test(rawLocation) ? "" : rawLocation,
      cursorText: /^[—–\-]+$/.test(rawCursor) ? "" : rawCursor,
      popupText,
      iframeCount,
      controls,
      suggestions,
    };
  } catch (err) {
    return { error: String(err && err.message ? err.message : err) };
  }
})()
""".strip()


def build_discovery_js() -> str:
    """Return the audited, read-only DOM capability discovery script."""
    return _DISCOVERY_JS


_LAYER_NAMES = (
    "weather",
    "aviation",
    "maritime",
    "ground transit",
    "space tracking",
    "surveillance",
    "natural hazards",
    "threats & intel",
    "threats and intel",
    "network intel",
    "display",
)

_CONTROL_SYNONYMS: dict[str, tuple[str, ...]] = {
    "weather": ("radar", "storm", "storms", "rain", "clouds", "wind", "climate", "forecast"),
    "aviation": ("flight", "flights", "plane", "planes", "aircraft", "air_traffic", "air"),
    "maritime": ("ship", "ships", "vessel", "vessels", "boat", "boats", "marine", "shipping", "ais"),
    "ground_transit": ("transit", "train", "trains", "rail", "subway", "bus", "traffic", "ground"),
    "space_tracking": ("satellite_tracking", "satellites", "orbit", "orbital", "space_track"),
    "surveillance": ("cctv", "camera", "cameras", "cam", "cams", "webcam", "webcams", "live_cams", "street_cam"),
    "natural_hazards": ("hazard", "hazards", "earthquake", "earthquakes", "quake", "quakes", "fire", "fires", "wildfire", "wildfires", "volcano", "disaster", "disasters"),
    "threats_intel": ("threat", "threats", "intel", "intelligence", "conflict", "conflicts", "military"),
    "network_intel": ("network", "cyber", "outage", "outages", "bgp", "internet"),
    "live_alerts": ("alert", "alerts", "warning", "warnings", "breaking", "news_alerts"),
    "live_from_space": ("iss", "space_cam", "space_live", "earth_live", "earth_cam", "nasa_live"),
    "osint_recon": ("recon", "osint"),
    "directions": ("route", "routing", "navigation", "path"),
    "layer_menu": ("layers",),
}


def _strip_badge(text: str) -> str:
    """Drop trailing OSIRIS count badges like 'MARITIME — 2 active' while keeping hyphens."""
    parts = re.split(r"\s*[—–]\s*|\s+-\s+", text, maxsplit=1)
    return parts[0].strip()


def _match_criteria(ctrl: dict[str, Any]) -> dict[str, str]:
    """Build stable, non-positional match criteria for revalidating a control."""
    criteria: dict[str, str] = {}
    for src_key, dst_key in (
        ("tag", "tag"),
        ("role", "role"),
        ("ariaLabel", "ariaLabel"),
        ("title", "title"),
        ("placeholder", "placeholder"),
    ):
        val = _norm(ctrl.get(src_key))
        if val:
            criteria[dst_key] = val
    text = _norm(ctrl.get("text"))
    if text and not criteria.get("ariaLabel") and not criteria.get("title"):
        criteria["text"] = text
    return criteria


def _classify_control(ctrl: dict[str, Any]) -> tuple[str, str] | None:
    """Map a discovered control dict to (logical_name, category) or None."""
    tag = _norm(ctrl.get("tag")).lower()
    role = _norm(ctrl.get("role")).lower()
    label = _norm(ctrl.get("ariaLabel"))
    title = _norm(ctrl.get("title"))
    placeholder = _norm(ctrl.get("placeholder"))
    text = _norm(ctrl.get("text"))
    combined = f"{label} {title} {placeholder} {text}".lower()
    label_l = label.lower()
    title_l = title.lower()
    text_l = text.lower()

    if role == "listbox":
        return ("search_results", "navigation")

    if tag == "input" or role == "combobox":
        if any(tok in combined for tok in ("search", "places", "address", "coordinate")):
            return ("search_input", "navigation")
        return None

    if tag not in {"button", "a"} and role not in {"button", "switch", "tab"}:
        return None

    if "clear" in combined and "search" in combined:
        return ("search_clear", "navigation")
    if "zoom in" in combined:
        return ("zoom_in", "camera")
    if "zoom out" in combined:
        return ("zoom_out", "camera")
    if "pan north" in combined:
        return ("pan_north", "camera")
    if "pan south" in combined:
        return ("pan_south", "camera")
    if "pan east" in combined:
        return ("pan_east", "camera")
    if "pan west" in combined:
        return ("pan_west", "camera")
    if "reset view" in combined or "reset camera" in combined:
        return ("reset_view", "camera")
    if "fullscreen" in combined or "full screen" in combined:
        return ("fullscreen", "display")
    if "3d globe" in combined or text_l == "3d":
        return ("projection_3d", "projection")
    if "2d map" in combined or text_l == "2d":
        return ("projection_2d", "projection")
    if "satellite view" in combined or label_l == "satellite" or text_l in {"sat", "satellite"} or "switch to satellite" in label_l:
        return ("mode_satellite", "map_style")
    if (
        "night mode" in combined
        or "dark mode" in combined
        or "dark map" in combined
        or "standard map" in combined
        or "street map" in combined
        or text_l == "map"
    ):
        return ("mode_standard", "map_style")
    if (
        label_l == "search"
        or title_l == "search"
        or text_l == "search"
        or "search places" in label_l
    ):
        return ("search_open", "navigation")
    if (label_l == "directions" or title_l == "directions" or text_l == "directions"
            or label_l == "route" or title_l == "route" or text_l == "route"):
        return ("directions", "navigation")
    if text_l == "layers" or label_l == "layers":
        return ("layer_menu", "layer")

    # Layer bar toggles (identified by known layer name or active count badge)
    base_label = _strip_badge(label or title or text)
    base_l = base_label.lower()
    if any(layer in base_l for layer in _LAYER_NAMES):
        slug = _slug(base_label)
        if slug:
            return (f"layer:{slug}", "layer")

    # Avoid indexing monetary/support promo buttons as map tools
    if base_l.startswith("$") or base_l in {"support", "privacy", "docs"}:
        return None

    # Ignore unlabeled or overly long text nodes
    short_name = _strip_badge(label or title or text)
    if short_name and len(short_name) <= 32:
        slug = _slug(short_name)
        if slug:
            return (f"tool:{slug}", "tool")

    return None


# Capabilities we explicitly report as unavailable when not discovered on the live page.
_EXPECTED_OPTIONAL_CAPABILITIES = (
    ("search_open", "navigation", "No search toggle button was detected on the current page."),
    ("search_input", "navigation", "Search input is closed or not currently visible."),
    ("zoom_in", "camera", "No zoom-in button was detected on the current page."),
    ("zoom_out", "camera", "No zoom-out button was detected on the current page."),
    ("mode_satellite", "map_style", "No satellite view toggle was detected on the current page."),
    ("mode_standard", "map_style", "No standard/night map toggle was detected on the current page."),
    ("projection_3d", "projection", "No 3D globe toggle was detected on the current page."),
    ("projection_2d", "projection", "No 2D map toggle was detected on the current page."),
    ("fullscreen", "display", "OSIRIS does not expose a visible DOM fullscreen button; use A.U.R.A.'s panel fullscreen instead."),
    ("reset_view", "camera", "No visible reset-view button was detected on the current page."),
    ("distance_measurement", "analysis", "No verified DOM distance-measurement control was detected on OSIRIS."),
    ("globe_rotation", "camera", "Direct globe rotation occurs inside the WebGL canvas and has no verified DOM control."),
)


class OsirisCapabilityManager:
    """Thread-safe registry of dynamically discovered OSIRIS capabilities."""

    def __init__(self, rediscovery_interval_seconds: float = 60.0):
        self._lock = threading.RLock()
        self._rediscovery_interval = max(10.0, float(rediscovery_interval_seconds))
        self._snapshot = CapabilitySnapshot()

    @property
    def rediscovery_interval_seconds(self) -> float:
        with self._lock:
            return self._rediscovery_interval

    def set_rediscovery_interval(self, seconds: float) -> None:
        with self._lock:
            self._rediscovery_interval = max(10.0, min(600.0, float(seconds)))

    def invalidate(self) -> None:
        """Clear cached capability verification (e.g. on reload or layout shift)."""
        with self._lock:
            self._snapshot = CapabilitySnapshot()

    def snapshot(self) -> CapabilitySnapshot:
        with self._lock:
            return CapabilitySnapshot(
                page_url=self._snapshot.page_url,
                page_title=self._snapshot.page_title,
                origin_trusted=self._snapshot.origin_trusted,
                ready_state=self._snapshot.ready_state,
                has_canvas=self._snapshot.has_canvas,
                status_text=self._snapshot.status_text,
                scale_text=self._snapshot.scale_text,
                zoom_text=self._snapshot.zoom_text,
                location_text=self._snapshot.location_text,
                cursor_text=self._snapshot.cursor_text,
                active_mode=self._snapshot.active_mode,
                active_projection=self._snapshot.active_projection,
                search_open=self._snapshot.search_open,
                popup_text=self._snapshot.popup_text,
                iframe_count=self._snapshot.iframe_count,
                suggestions=list(self._snapshot.suggestions),
                discovered_at=self._snapshot.discovered_at,
                capabilities=dict(self._snapshot.capabilities),
            )

    def is_stale(self) -> bool:
        with self._lock:
            return self._snapshot.is_stale(self._rediscovery_interval)

    def get(self, name: str) -> CapabilityRecord | None:
        with self._lock:
            return self._snapshot.capabilities.get(name)

    def is_verified(self, name: str) -> bool:
        rec = self.get(name)
        return rec is not None and rec.status == CapabilityStatus.VERIFIED

    def update_from_probe(self, payload: Any) -> CapabilitySnapshot:
        """Parse a raw DOM discovery payload into a fresh CapabilitySnapshot."""
        now = time.monotonic()
        if not isinstance(payload, dict) or payload.get("error"):
            err = payload.get("error", "invalid probe payload") if isinstance(payload, dict) else "invalid probe payload"
            snap = CapabilitySnapshot(
                origin_trusted=False,
                discovered_at=now,
                capabilities={
                    name: CapabilityRecord(
                        name=name,
                        category=cat,
                        status=CapabilityStatus.TEMPORARILY_INACCESSIBLE,
                        reason=f"DOM discovery failed: {err}",
                    )
                    for name, cat, _ in _EXPECTED_OPTIONAL_CAPABILITIES
                },
            )
            with self._lock:
                self._snapshot = snap
            return self.snapshot()

        page_url = _norm(payload.get("url"))
        origin_trusted = is_trusted_osiris_url(page_url)
        capabilities: dict[str, CapabilityRecord] = {}
        active_mode = ""
        active_projection = ""
        search_open = False

        if origin_trusted:
            raw_controls = payload.get("controls") or []
            if isinstance(raw_controls, list):
                for ctrl in raw_controls:
                    if not isinstance(ctrl, dict):
                        continue
                    classified = _classify_control(ctrl)
                    if classified is None:
                        continue
                    logical_name, category = classified
                    disabled = bool(ctrl.get("disabled", False))
                    pressed = ctrl.get("ariaPressed") if isinstance(ctrl.get("ariaPressed"), bool) else None
                    expanded = ctrl.get("ariaExpanded") if isinstance(ctrl.get("ariaExpanded"), bool) else None
                    status = (
                        CapabilityStatus.TEMPORARILY_INACCESSIBLE
                        if disabled
                        else CapabilityStatus.VERIFIED
                    )
                    rec = CapabilityRecord(
                        name=logical_name,
                        category=category,
                        status=status,
                        tag=_norm(ctrl.get("tag")).lower(),
                        role=_norm(ctrl.get("role")).lower(),
                        label=_norm(ctrl.get("ariaLabel")),
                        title=_norm(ctrl.get("title")),
                        text=_norm(ctrl.get("text")),
                        placeholder=_norm(ctrl.get("placeholder")),
                        pressed=pressed,
                        expanded=expanded,
                        disabled=disabled,
                        last_verified_at=now,
                        reason="Control is disabled." if disabled else "",
                        match=_match_criteria(ctrl),
                    )
                    # Prefer an enabled/verified control if duplicates exist.
                    existing = capabilities.get(logical_name)
                    if existing is None or (
                        existing.status != CapabilityStatus.VERIFIED
                        and rec.status == CapabilityStatus.VERIFIED
                    ):
                        capabilities[logical_name] = rec

                    if logical_name == "search_input" and not disabled:
                        search_open = True
                    elif logical_name == "mode_satellite" and pressed is True:
                        active_mode = "satellite"
                    elif logical_name == "mode_standard" and pressed is True:
                        active_mode = "standard"
                    elif logical_name == "projection_3d" and pressed is True:
                        active_projection = "3d"
                    elif logical_name == "projection_2d" and pressed is True:
                        active_projection = "2d"

        for name, category, reason in _EXPECTED_OPTIONAL_CAPABILITIES:
            if name not in capabilities:
                capabilities[name] = CapabilityRecord(
                    name=name,
                    category=category,
                    status=CapabilityStatus.UNAVAILABLE,
                    reason=reason if origin_trusted else "Untrusted or non-OSIRIS origin.",
                )

        suggestions: list[dict[str, str]] = []
        raw_suggestions = payload.get("suggestions") or []
        if isinstance(raw_suggestions, list):
            for item in raw_suggestions[:12]:
                if isinstance(item, dict):
                    txt = _norm(item.get("text"))
                    albl = _norm(item.get("ariaLabel"))
                    if txt or albl:
                        suggestions.append({"text": txt, "ariaLabel": albl})

        snap = CapabilitySnapshot(
            page_url=page_url,
            page_title=_norm(payload.get("title")),
            origin_trusted=origin_trusted,
            ready_state=_norm(payload.get("readyState")).lower(),
            has_canvas=bool(payload.get("hasCanvas", False)),
            status_text=_norm(payload.get("statusText")),
            scale_text=_norm(payload.get("scaleText")),
            zoom_text=_norm(payload.get("zoomText")),
            location_text=_norm(payload.get("locationText")),
            cursor_text=_norm(payload.get("cursorText")),
            active_mode=active_mode,
            active_projection=active_projection,
            search_open=search_open,
            popup_text=_norm(payload.get("popupText")),
            iframe_count=int(payload.get("iframeCount") or 0),
            suggestions=suggestions,
            discovered_at=now,
            capabilities=capabilities,
        )
        with self._lock:
            self._snapshot = snap
        return self.snapshot()

    def list_layers(self) -> list[CapabilityRecord]:
        with self._lock:
            return sorted(
                (rec for name, rec in self._snapshot.capabilities.items() if name.startswith("layer:")),
                key=lambda r: r.name,
            )

    def list_tools(self) -> list[CapabilityRecord]:
        with self._lock:
            return sorted(
                (rec for name, rec in self._snapshot.capabilities.items() if name.startswith("tool:")),
                key=lambda r: r.name,
            )

    def find_by_keyword(self, prefix: str, keyword: str) -> CapabilityRecord | None:
        """Find a verified layer or tool control matching a user-supplied name or synonym."""
        key_slug = _slug(keyword)
        if not key_slug:
            return None
        candidate_slugs = [key_slug]
        for canonical, aliases in _CONTROL_SYNONYMS.items():
            if key_slug == canonical or key_slug in aliases:
                if canonical not in candidate_slugs:
                    candidate_slugs.insert(0, canonical)
                break

        with self._lock:
            for cand in candidate_slugs:
                exact = self._snapshot.capabilities.get(f"{prefix}{cand}")
                if exact is not None:
                    return exact
                # Top-level controls classified without prefix (e.g. 'directions', 'layer_menu').
                top = self._snapshot.capabilities.get(cand)
                if top is not None and cand in {"directions", "layer_menu"}:
                    return top

            key_tokens: set[str] = set()
            for cand in candidate_slugs:
                key_tokens.update(cand.split("_"))

            best: tuple[int, CapabilityRecord] | None = None
            for name, rec in self._snapshot.capabilities.items():
                if not name.startswith(prefix):
                    continue
                target_slug = name[len(prefix):]
                score = 0
                for cand in candidate_slugs:
                    if cand in target_slug or target_slug in cand:
                        s = 100 - abs(len(target_slug) - len(cand))
                        if s > score:
                            score = s
                if score == 0:
                    target_tokens = set(target_slug.split("_"))
                    overlap = len(key_tokens & target_tokens)
                    if not overlap:
                        continue
                    score = overlap * 20
                if best is None or score > best[0]:
                    best = (score, rec)
            return best[1] if best is not None else None
