"""Structured command parsing, ambiguity handling, and verified execution.

Works with both direct structured tool calls from A.U.R.A.'s AI agent and
flexible natural-language commands (including compound voice commands, spoken
ordinals, and speech-transcription imperfections), while enforcing
configuration preferences, network efficiency, and proactive honest reporting.
"""
from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import requests

from earth.earth_services import is_ambiguous_candidates, search_places
from earth.osiris_bridge import BridgeResult, OsirisBridge
from earth.osiris_context import NavigationEntry, OsirisContextManager

_LOGGER = logging.getLogger(__name__)

_COORDINATE_RE = re.compile(
    r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$"
)
_NAVIGATE_PREFIX_RE = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+|would you\s+|i want to see\s+|"
    r"i'd like to see\s+|let's explore\s+|lets explore\s+|show me\s+|take me to\s+|"
    r"navigate to\s+|go to\s+|head to\s+|move to\s+|find\s+|locate\s+|fly to\s+|"
    r"zoom to\s+|where is\s+|center on\s+|focus on\s+|show\s+)+",
    re.IGNORECASE,
)
_TRAILING_POLITE_RE = re.compile(
    r"(?:,?\s+on the map|,?\s+on osiris|,?\s+in god's eye|,?\s+please|,?\s+now)*[.?!,;\s]*$",
    re.IGNORECASE,
)
_INLINE_VIEW_MODIFIER_RE = re.compile(
    r"\s+(?:in|with|using)\s+(satellite(?:\s+view|\s+mode)?|sat\s+view|"
    r"night\s+mode|dark\s+mode|dark\s+map|standard\s+map|map\s+view|"
    r"3d(?:\s+globe|\s+view|\s+mode)?|2d(?:\s+map|\s+view|\s+mode)?|flat\s+map)\s*$",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(
    r"\s*(?:;\s*|,?\s+and\s+then\s+|,?\s+then\s+|,\s+and\s+|,\s+|\s+and\s+)\s*",
    re.IGNORECASE,
)

# Cues that should bypass deterministic parsing and go straight to the Vision agent.
_AGENT_ONLY_CUES = (
    "dot", "red ", "green ", "blue ", "yellow ", "orange ", "pink ", "purple ",
    "marker", "pin ", "icon", "wion", "bbc", "sky news", "cnn", "click on",
    "click the", "check out", "inspect", "tap ", "hover ", "popup", "what is that",
    "this point", "news article", "expand", "4k earth", "overview cam", "earth view",
    "iss", "live preview", "cctv feed", "show on map",
)

# Common speech-to-text typos normalized safely before parsing.
_STT_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsatt?ell?it?e\b|\bsatellight\b", re.I), "satellite"),
    (re.compile(r"\bzoo?m\s+in\b|\bzom\s+in\b", re.I), "zoom in"),
    (re.compile(r"\bzoo?m\s+out\b|\bzom\s+out\b", re.I), "zoom out"),
    (re.compile(r"\bter+a?in\b", re.I), "terrain"),
    (re.compile(r"\bful+\s*scree?n\b", re.I), "fullscreen"),
    (re.compile(r"\bwhe?ather\b", re.I), "weather"),
    (re.compile(r"\bmaratime\b|\bmaritine\b", re.I), "maritime"),
    (re.compile(r"\baviashun\b|\baviaton\b", re.I), "aviation"),
    (re.compile(r"\bsurv[ae]il+ance\b", re.I), "surveillance"),
    (re.compile(r"\bhazz?ards?\b", re.I), "hazards"),
    (re.compile(r"\balarts?\b", re.I), "alerts"),
    (re.compile(r"\bdierections?\b|\bdirctions?\b", re.I), "directions"),
    (re.compile(r"\bosi?r[iu]s(?:\s*ai)?\b|\boziris\b", re.I), "osiris"),
    (re.compile(r"\breconn?\b", re.I), "recon"),
    (re.compile(r"\bglbe\b", re.I), "globe"),
)

_ORDINAL_MAP = {
    "1": 0, "one": 0, "first": 0, "1st": 0,
    "2": 1, "two": 1, "second": 1, "2nd": 1,
    "3": 2, "three": 2, "third": 2, "3rd": 2,
    "4": 3, "four": 3, "fourth": 3, "4th": 3,
    "5": 4, "five": 4, "fifth": 4, "5th": 4,
}

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "a": 1, "once": 1, "twice": 2,
}

_LAYER_PHRASES: tuple[tuple[str, str], ...] = (
    ("natural hazards", "natural hazards"),
    ("ground transit", "ground transit"),
    ("space tracking", "space tracking"),
    ("threats and intel", "threats intel"),
    ("threats & intel", "threats intel"),
    ("network intel", "network intel"),
    ("surveillance", "surveillance"),
    ("wildfires", "natural hazards"),
    ("wildfire", "natural hazards"),
    ("earthquakes", "natural hazards"),
    ("earthquake", "natural hazards"),
    ("hazards", "natural hazards"),
    ("weather", "weather"),
    ("storms", "weather"),
    ("radar", "weather"),
    ("aviation", "aviation"),
    ("flights", "aviation"),
    ("planes", "aviation"),
    ("aircraft", "aviation"),
    ("maritime", "maritime"),
    ("vessels", "maritime"),
    ("ships", "maritime"),
    ("cctv", "surveillance"),
    ("cameras", "surveillance"),
    ("transit", "ground transit"),
    ("traffic", "ground transit"),
    ("threats", "threats intel"),
    ("intel", "threats intel"),
    ("cyber", "network intel"),
    ("outages", "network intel"),
)

_TOOL_PHRASES: tuple[tuple[str, str], ...] = (
    ("live from space", "live from space"),
    ("space live", "live from space"),
    ("live alerts", "live alerts"),
    ("osint recon", "osint recon"),
    ("world remote", "world remote"),
    ("directions", "directions"),
    ("terrain", "terrain"),
    ("markets", "markets"),
    ("arcgis", "arcgis"),
    ("recon", "osint recon"),
    ("draw", "draw"),
)


@dataclass(frozen=True)
class ParsedMapCommand:
    command: str
    destination: str = ""
    origin: str = ""
    mode: str = ""
    projection: str = ""
    layer: str = ""
    tool: str = ""
    steps: int = 1
    disambiguation_choice: str = ""


def _load_osiris_settings() -> dict[str, Any]:
    defaults = {
        "response_verbosity": "standard",
        "spoken_confirmation": "standard",
        "navigation_mode": "auto",
        "context_retention_minutes": 60,
        "capability_rediscovery_seconds": 60,
        "operation_timeout_seconds": 12.0,
        "explanation_detail": "standard",
        "preferred_interaction_mode": "auto",
    }
    try:
        from memory.config_manager import get_osiris_config

        cfg = get_osiris_config()
        if isinstance(cfg, dict):
            defaults.update(cfg)
    except Exception:
        pass
    return defaults


def _normalize_stt(text: str) -> str:
    cleaned = " ".join(str(text or "").strip().split())
    for pat, repl in _STT_REPLACEMENTS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def _parse_zoom_steps(amount: Any, default: int = 1) -> int:
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        return max(1, min(5, int(round(amount))))
    text = str(amount or "").strip().lower()
    if not text:
        return default
    if any(tok in text for tok in ("all the way", "max", "maximum", "super close")):
        return 4
    if any(tok in text for tok in ("slight", "little", "bit", "touch", "gentle", "small")):
        return 1
    if any(tok in text for tok in ("lot", "significan", "far", "way", "deep", "much")):
        return 3
    m = re.search(r"\b([1-5])\b", text)
    if m:
        return int(m.group(1))
    for word, val in _NUMBER_WORDS.items():
        if re.search(rf"\b{word}\s+(?:step|steps|level|levels|time|times)?\b", text):
            return val
    return default


def _requires_vision_agent(raw: str, low: str) -> bool:
    if any(ord(ch) > 127 for ch in raw):
        return True
    padded = f" {low} "
    return any(cue in padded for cue in _AGENT_ONLY_CUES)


def _parse_single_clause(raw_clause: str) -> list[ParsedMapCommand]:
    """Parse one natural-language clause into 1+ structured commands (supports inline style)."""
    raw = _normalize_stt(raw_clause)
    if not raw:
        return []
    low = raw.lower().rstrip(".!?")

    # Quick confirmation / cancellation commands
    if low in {"yes", "confirm", "proceed", "go ahead", "do it", "yes proceed", "yes please"}:
        return [ParsedMapCommand(command="confirm")]
    if low in {"no", "cancel", "stop", "never mind", "nevermind", "abort"}:
        return [ParsedMapCommand(command="cancel")]

    # Spoken history / context navigation
    if any(p in low for p in (
        "go back", "previous location", "previous destination",
        "return to previous", "back to last", "last place", "last location",
    )):
        return [ParsedMapCommand(command="history_back")]
    if any(p in low for p in (
        "repeat navigation", "repeat last", "go there again", "revisit last", "repeat that",
    )):
        return [ParsedMapCommand(command="history_repeat")]
    if any(p in low for p in (
        "recent destinations", "navigation history", "history list",
        "where have we been", "places we visited",
    )):
        return [ParsedMapCommand(command="history_list")]

    # Panel sizing / visibility
    if "full screen" in low or "fullscreen" in low:
        return [ParsedMapCommand(command="fullscreen")]
    if low in {"maximize", "maximize osiris", "expand osiris", "make osiris bigger", "expand map", "maximize map"}:
        return [ParsedMapCommand(command="maximize")]
    if low in {"minimize", "minimize osiris", "collapse osiris", "compact osiris", "shrink osiris", "minimize map"}:
        return [ParsedMapCommand(command="minimize")]
    if low in {"hide osiris", "close osiris", "hide god's eye", "close god's eye", "hide map"}:
        return [ParsedMapCommand(command="hide")]
    if low in {"show osiris", "open osiris", "show god's eye", "open god's eye", "show map"}:
        return [ParsedMapCommand(command="show")]
    if low in {"toggle osiris", "toggle god's eye"}:
        return [ParsedMapCommand(command="toggle")]

    if "clear search" in low or "reset search" in low:
        return [ParsedMapCommand(command="clear_search")]

    # Inline trailing style/projection modifier: "go to Tokyo in satellite view"
    trailing_mods: list[ParsedMapCommand] = []
    mod_match = _INLINE_VIEW_MODIFIER_RE.search(raw)
    if mod_match:
        mod_text = mod_match.group(1).lower()
        base_part = raw[: mod_match.start()].strip()
        if "satellite" in mod_text or "sat" in mod_text:
            trailing_mods.append(ParsedMapCommand(command="set_mode", mode="satellite"))
        elif any(k in mod_text for k in ("night", "dark", "standard", "map")):
            trailing_mods.append(ParsedMapCommand(command="set_mode", mode="standard"))
        elif "3d" in mod_text or "globe" in mod_text:
            trailing_mods.append(ParsedMapCommand(command="set_projection", projection="3d"))
        elif "2d" in mod_text or "flat" in mod_text:
            trailing_mods.append(ParsedMapCommand(command="set_projection", projection="2d"))
        if base_part:
            raw = base_part
            low = raw.lower().rstrip(".!?")

    # Zoom commands
    if "zoom in" in low or "closer" in low:
        default_steps = 2 if ("significan" in low or "lot" in low) else 1
        return [ParsedMapCommand(command="zoom_in", steps=_parse_zoom_steps(low, default_steps)), *trailing_mods]
    if "zoom out" in low or "pull back" in low or "further out" in low or "farther out" in low:
        default_steps = 2 if ("significan" in low or "lot" in low) else 1
        return [ParsedMapCommand(command="zoom_out", steps=_parse_zoom_steps(low, default_steps)), *trailing_mods]

    # Mode & projection commands
    if "satellite" in low or re.search(r"\bsat\s+view\b", low):
        if not _NAVIGATE_PREFIX_RE.match(raw) or "satellite" in low:
            return [ParsedMapCommand(command="set_mode", mode="satellite"), *trailing_mods]
    if any(p in low for p in ("standard map", "night mode", "dark mode", "dark map", "map view", "normal map", "street map")):
        return [ParsedMapCommand(command="set_mode", mode="standard"), *trailing_mods]
    if "3d" in low or "globe view" in low or "globe mode" in low:
        return [ParsedMapCommand(command="set_projection", projection="3d"), *trailing_mods]
    if "2d" in low or "flat map" in low or "flat view" in low:
        return [ParsedMapCommand(command="set_projection", projection="2d"), *trailing_mods]

    # Tool panels (open/show terrain, live alerts, live from space, etc.)
    wants_tool_or_layer = any(
        verb in low for verb in ("open ", "show ", "enable ", "turn on ", "turn off ", "disable ", "hide ", "toggle ", "switch on ", "switch off ")
    )
    for phrase, tool_name in _TOOL_PHRASES:
        if low == phrase or (wants_tool_or_layer and re.search(rf"\b{re.escape(phrase)}\b", low)):
            return [ParsedMapCommand(command="open_tool", tool=tool_name), *trailing_mods]

    # Legacy single-word "terrain" still maps cleanly for existing callers/tests.
    if "terrain" in low:
        return [ParsedMapCommand(command="set_mode", mode="terrain"), *trailing_mods]

    # Layer toggles (weather, aviation, maritime, surveillance, natural hazards, etc.)
    for phrase, layer_name in _LAYER_PHRASES:
        if low == phrase or low == f"{phrase} layer" or (wants_tool_or_layer and re.search(rf"\b{re.escape(phrase)}\b", low)):
            return [ParsedMapCommand(command="toggle_layer", layer=layer_name), *trailing_mods]

    # Navigation expressions
    stripped = _NAVIGATE_PREFIX_RE.sub("", raw).strip()
    stripped = _TRAILING_POLITE_RE.sub("", stripped).strip()
    if stripped and stripped != raw:
        return [ParsedMapCommand(command="navigate", destination=stripped), *trailing_mods]

    # Direct coordinate entry ("28.6139, 77.2090")
    if _COORDINATE_RE.match(raw):
        return [ParsedMapCommand(command="navigate", destination=raw), *trailing_mods]

    return trailing_mods


def parse_natural_commands(text: str) -> list[ParsedMapCommand]:
    """Parse single or compound natural-language commands into an ordered list.

    Returns an empty list for complex, visual-marker, or multilingual requests
    that should be handled by the Vision-guided OSIRIS agent.
    """
    raw = _normalize_stt(text)
    if not raw:
        return []
    low = raw.lower().rstrip(".!?")
    if _requires_vision_agent(raw, low):
        return []

    # First try as a single command to avoid splitting coordinates or "threats and intel".
    if _COORDINATE_RE.match(raw) or "threats and intel" in low:
        return _parse_single_clause(raw)

    parts = [p.strip() for p in _CLAUSE_SPLIT_RE.split(raw) if p.strip()]
    if len(parts) <= 1:
        return _parse_single_clause(raw)

    commands: list[ParsedMapCommand] = []
    for part in parts[:4]:  # cap compound chain length for safety/responsiveness
        parsed = _parse_single_clause(part)
        if not parsed:
            # If any clause is unparseable (e.g. a nuanced visual request), let the agent handle the whole goal.
            return []
        commands.extend(parsed)
    return commands[:4]


def parse_natural_command(text: str) -> ParsedMapCommand | None:
    """Parse flexible natural-language map instructions into a single structured command."""
    cmds = parse_natural_commands(text)
    return cmds[0] if cmds else None


def _format_candidate_label(cand: dict[str, Any]) -> str:
    return str(cand.get("display_name") or cand.get("name") or "").strip()


def _resolve_clarification_choice(
    choice: str,
    candidates: tuple[dict[str, Any], ...],
) -> dict[str, Any] | None:
    text = " ".join(str(choice or "").strip().split()).lower().rstrip(".!?")
    if not text or not candidates:
        return None
    if text == "last" or text == "the last one":
        return candidates[-1]
    cleaned = re.sub(r"^(?:the|option|number|choice|#)\s+", "", text)
    cleaned = re.sub(r"\s+one$", "", cleaned).strip()
    if cleaned in _ORDINAL_MAP:
        idx = _ORDINAL_MAP[cleaned]
        if 0 <= idx < len(candidates):
            return candidates[idx]
    if cleaned.isdigit():
        idx = int(cleaned) - 1
        if 0 <= idx < len(candidates):
            return candidates[idx]
    for cand in candidates:
        haystack = " ".join(
            str(cand.get(k, "") or "") for k in ("display_name", "name", "admin1", "country")
        ).lower()
        if text in haystack or (cleaned and cleaned in haystack):
            return cand
    return None


def _format_by_verbosity(
    concise: str,
    standard: str,
    detailed: str,
    verbosity: str,
) -> str:
    if verbosity == "concise":
        return concise
    if verbosity == "detailed":
        return detailed
    return standard


def _proactive_hint_for(command: str, label: str = "", verbosity: str = "standard") -> str:
    """Return a concise, non-noisy proactive follow-up hint when helpful."""
    if verbosity == "concise":
        return ""
    low = label.lower()
    if command == "toggle_layer":
        if "surveillance" in low:
            return " Say 'check out a camera dot' to inspect any live feed."
        if "natural_hazards" in low or "hazard" in low:
            return " Say 'open live alerts' to jump straight to recent earthquakes or warnings."
        if "weather" in low:
            return " You can also zoom in or switch to satellite view for contrast."
    if command == "open_tool":
        if "live alerts" in low:
            return " Ask to check the latest earthquake or weather warning anytime."
        if "live from space" in low:
            return " Ask for 4K Earth, Earth View, or Overview Cam to start a live stream."
    return ""


class OsirisCommandManager:
    """Validates, disambiguates, executes, and verifies OSIRIS map commands."""

    def __init__(
        self,
        context_manager: OsirisContextManager | None = None,
        *,
        geocoder=search_places,
    ):
        self.context = context_manager or OsirisContextManager()
        self._geocoder = geocoder

    def apply_settings(self, bridge: OsirisBridge | None = None) -> dict[str, Any]:
        cfg = _load_osiris_settings()
        self.context.set_retention_seconds(int(cfg["context_retention_minutes"]) * 60)
        if bridge is not None:
            bridge.configure(
                timeout_seconds=float(cfg["operation_timeout_seconds"]),
                rediscovery_interval_seconds=float(cfg["capability_rediscovery_seconds"]),
            )
        return cfg

    def execute_batch(
        self,
        commands: list[ParsedMapCommand],
        bridge: OsirisBridge | None,
        *,
        session_id: str | None = None,
        session_memory: Any = None,
        confirmed: bool = False,
    ) -> str:
        """Execute a sequence of parsed commands cleanly and summarize them together."""
        if not commands:
            return "No OSIRIS command was recognized."
        if len(commands) == 1:
            return self.execute(
                commands[0], bridge, session_id=session_id,
                session_memory=session_memory, confirmed=confirmed,
            )
        parts: list[str] = []
        for parsed in commands:
            msg = self.execute(
                parsed, bridge, session_id=session_id,
                session_memory=session_memory, confirmed=confirmed,
            )
            parts.append(msg)
            # Stop chaining if waiting for user disambiguation/confirmation or unavailable.
            if any(
                marker in msg
                for marker in (
                    "Which ",
                    "Confirmation required",
                    "unavailable",
                    "still loading",
                )
            ):
                break
        return " ".join(p for p in parts if p)

    def execute(
        self,
        parsed: ParsedMapCommand,
        bridge: OsirisBridge | None,
        *,
        session_id: str | None = None,
        session_memory: Any = None,
        confirmed: bool = False,
    ) -> str:
        cfg = self.apply_settings(bridge)
        verbosity = str(cfg.get("response_verbosity", "standard"))
        cmd = parsed.command.strip().lower()

        if bridge is None:
            return "God's Eye View is currently unavailable in this UI."

        self.context.set_active_operation(cmd, session_id=session_id)
        try:
            if cmd == "confirm":
                pending_conf = self.context.get_pending_confirmation(session_id=session_id)
                if pending_conf is None:
                    return "There is no pending OSIRIS navigation to confirm."
                self.context.clear_pending_confirmation(session_id=session_id)
                return self._handle_navigate(
                    ParsedMapCommand(command="navigate", destination=pending_conf.destination),
                    bridge, cfg, session_id=session_id,
                    session_memory=session_memory, confirmed=True,
                )
            if cmd == "cancel":
                pending_conf = self.context.get_pending_confirmation(session_id=session_id)
                pending_clar = self.context.get_pending_clarification(session_id=session_id)
                self.context.clear_pending_confirmation(session_id=session_id)
                self.context.clear_pending_clarification(session_id=session_id)
                if pending_conf is not None or pending_clar is not None:
                    return "Cancelled the pending OSIRIS navigation."
                return "Nothing pending to cancel on OSIRIS."
            if cmd == "navigate":
                return self._handle_navigate(
                    parsed, bridge, cfg, session_id=session_id,
                    session_memory=session_memory, confirmed=confirmed,
                )
            if cmd in {"zoom_in", "zoom_out"}:
                direction = "in" if cmd == "zoom_in" else "out"
                res = bridge.zoom(direction, steps=parsed.steps)
                self.context.set_last_command(f"{cmd} ({parsed.steps})", res.message, session_id=session_id)
                if not res.ok:
                    self.context.record_error(res.message, session_id=session_id)
                return self._present_result(res, verbosity)
            if cmd == "set_mode":
                res = bridge.set_mode(parsed.mode)
                # Proactive recovery: if user said "terrain", automatically open Terrain tool when available.
                if not res.ok and res.data.get("suggested_tool"):
                    tool_res = bridge.toggle_named_control("tool:", str(res.data["suggested_tool"]), "tool")
                    if tool_res.ok:
                        self.context.record_ui_state(tool="terrain", session_id=session_id)
                        self.context.set_last_command("open_tool terrain", tool_res.message, session_id=session_id)
                        return f"OSIRIS exposes Terrain as a tool panel, so I opened it for you. {tool_res.message}"
                if res.ok:
                    self.context.record_ui_state(mode=parsed.mode, session_id=session_id)
                else:
                    self.context.record_error(res.message, session_id=session_id)
                self.context.set_last_command(f"set_mode {parsed.mode}", res.message, session_id=session_id)
                return self._present_result(res, verbosity)
            if cmd == "set_projection":
                res = bridge.set_projection(parsed.projection)
                if res.ok:
                    self.context.record_ui_state(projection=parsed.projection, session_id=session_id)
                else:
                    self.context.record_error(res.message, session_id=session_id)
                self.context.set_last_command(f"set_projection {parsed.projection}", res.message, session_id=session_id)
                return self._present_result(res, verbosity)
            if cmd == "toggle_layer":
                res = bridge.toggle_named_control("layer:", parsed.layer, "layer")
                if res.ok:
                    enabled = res.data.get("expanded")
                    if enabled is None:
                        enabled = res.data.get("pressed")
                    self.context.record_ui_state(
                        layer=parsed.layer,
                        layer_enabled=enabled if isinstance(enabled, bool) else None,
                        session_id=session_id,
                    )
                else:
                    self.context.record_error(res.message, session_id=session_id)
                self.context.set_last_command(f"toggle_layer {parsed.layer}", res.message, session_id=session_id)
                hint = _proactive_hint_for("toggle_layer", parsed.layer, verbosity) if res.ok else ""
                return self._present_result(res, verbosity) + hint
            if cmd == "open_tool":
                res = bridge.toggle_named_control("tool:", parsed.tool, "tool")
                if res.ok:
                    self.context.record_ui_state(tool=parsed.tool, session_id=session_id)
                else:
                    self.context.record_error(res.message, session_id=session_id)
                self.context.set_last_command(f"open_tool {parsed.tool}", res.message, session_id=session_id)
                hint = _proactive_hint_for("open_tool", parsed.tool, verbosity) if res.ok else ""
                return self._present_result(res, verbosity) + hint
            if cmd == "clear_search":
                res = bridge.clear_search()
                self.context.set_last_command("clear_search", res.message, session_id=session_id)
                return self._present_result(res, verbosity)
            if cmd == "history_back":
                prev = self.context.get_previous_destination(session_id=session_id)
                if prev is None:
                    return "There is no previous verified destination in this session."
                return self._handle_navigate(
                    ParsedMapCommand(command="navigate", destination=prev.resolved_name),
                    bridge, cfg, session_id=session_id,
                    session_memory=session_memory, confirmed=True,
                    known_entry=prev,
                )
            if cmd == "history_repeat":
                curr = self.context.get_current_destination(session_id=session_id)
                if curr is None:
                    return "There is no previous verified destination to repeat in this session."
                return self._handle_navigate(
                    ParsedMapCommand(command="navigate", destination=curr.resolved_name),
                    bridge, cfg, session_id=session_id,
                    session_memory=session_memory, confirmed=True,
                    known_entry=curr,
                )
            if cmd == "history_list":
                items = self.context.get_history(session_id=session_id, limit=8)
                if not items:
                    return "No verified OSIRIS destinations have been visited in this session yet."
                names = [e.resolved_name for e in items]
                return f"Recent OSIRIS destinations: {'; '.join(names)}."
            return f"Unsupported OSIRIS command: {cmd}."
        finally:
            self.context.set_active_operation("", session_id=session_id)

    def _handle_navigate(
        self,
        parsed: ParsedMapCommand,
        bridge: OsirisBridge,
        cfg: dict[str, Any],
        *,
        session_id: str | None = None,
        session_memory: Any = None,
        confirmed: bool = False,
        known_entry: NavigationEntry | None = None,
    ) -> str:
        verbosity = str(cfg.get("response_verbosity", "standard"))
        destination = " ".join(str(parsed.destination or "").strip().split())

        # Resolve pending clarification if the user answered with a choice/ordinal.
        # Reuse the already-geocoded candidate metadata to skip a redundant network call!
        pending = self.context.get_pending_clarification(session_id=session_id)
        if pending is not None and (parsed.disambiguation_choice or destination):
            pick = _resolve_clarification_choice(
                parsed.disambiguation_choice or destination, pending.candidates
            )
            if pick is not None:
                destination = _format_candidate_label(pick)
                known_entry = NavigationEntry(
                    query=destination,
                    resolved_name=destination,
                    latitude=pick.get("latitude"),
                    longitude=pick.get("longitude"),
                    admin1=str(pick.get("admin1") or ""),
                    country=str(pick.get("country") or ""),
                )
                self.context.clear_pending_clarification(session_id=session_id)

        if not destination:
            return "Please specify which place or coordinates you would like to locate."

        if len(destination) > 160:
            return "That destination query is too long. Please provide a shorter place name."

        # Direct coordinate validation (never guesses invalid coordinates).
        coord_match = _COORDINATE_RE.match(destination)
        resolved_meta: dict[str, Any] = {
            "display_name": destination,
            "latitude": None,
            "longitude": None,
            "admin1": "",
            "country": "",
        }
        preferred_hint = ""
        canonical_fallback = ""

        if known_entry is not None:
            # Skip geocoding completely for history_back / history_repeat!
            resolved_meta = {
                "display_name": known_entry.resolved_name,
                "latitude": known_entry.latitude,
                "longitude": known_entry.longitude,
                "admin1": known_entry.admin1,
                "country": known_entry.country,
            }
            preferred_hint = known_entry.country or known_entry.admin1
        elif coord_match:
            lat, lon = map(float, coord_match.groups())
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return "Those coordinates are out of range. Latitude must be -90 to 90 and longitude -180 to 180."
            resolved_meta["latitude"] = lat
            resolved_meta["longitude"] = lon
        else:
            # Run geocoder concurrently with bridge capability pre-warm if bridge cache is stale.
            candidates: list[dict[str, Any]] = []
            bridge_caps = getattr(bridge, "capabilities", None)
            should_prewarm = (
                bridge_caps is not None
                and hasattr(bridge_caps, "is_stale")
                and bridge_caps.is_stale()
                and hasattr(bridge, "refresh_capabilities")
            )
            if should_prewarm:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    geo_future = pool.submit(self._geocoder, destination, count=5)
                    cap_future = pool.submit(bridge.refresh_capabilities, force=False)
                    try:
                        candidates = geo_future.result()
                    except (requests.RequestException, ValueError) as exc:
                        _LOGGER.debug("Geocoding lookup unavailable for %r: %s", destination, exc)
                        candidates = []
                    try:
                        cap_future.result()
                    except Exception:
                        pass
            else:
                try:
                    candidates = self._geocoder(destination, count=5)
                except (requests.RequestException, ValueError) as exc:
                    _LOGGER.debug("Geocoding lookup unavailable for %r: %s", destination, exc)
                    candidates = []

            if candidates:
                ambiguous, choices = is_ambiguous_candidates(destination, candidates)
                if ambiguous and not parsed.disambiguation_choice:
                    self.context.set_pending_clarification(
                        destination, choices, session_id=session_id
                    )
                    labels = [f"{i + 1}) {_format_candidate_label(c)}" for i, c in enumerate(choices[:4])]
                    return (
                        f"Which {destination} do you mean? "
                        f"{'; '.join(labels)}. Say a number or region."
                    )
                top = choices[0] if choices else candidates[0]
                resolved_meta = top
                preferred_hint = top.get("country", "") or top.get("admin1", "")
                cand_name = str(top.get("name") or "").strip()
                if cand_name and cand_name.lower() != destination.lower():
                    canonical_fallback = cand_name

        # Optional user-configured confirmation before navigating.
        if str(cfg.get("navigation_mode", "auto")) == "confirm" and not confirmed:
            label = str(resolved_meta.get("display_name") or destination)
            self.context.set_pending_confirmation(destination, label, session_id=session_id)
            return (
                f"Confirmation required before navigating to {label}. "
                "Say yes to proceed or cancel."
            )

        res = bridge.navigate_to(destination, preferred_hint=preferred_hint)
        # Proactive single retry with geocoder's canonical short name if OSIRIS returned no suggestions.
        if not res.ok and res.status == "failed" and canonical_fallback and "no matching location suggestions" in res.message.lower():
            res = bridge.navigate_to(canonical_fallback, preferred_hint=preferred_hint)

        self.context.set_last_command(f"navigate {destination}", res.message, session_id=session_id)

        if res.ok and res.verified:
            selected_name = str(res.data.get("selected") or resolved_meta.get("display_name") or destination)
            short_display = str(resolved_meta.get("display_name") or selected_name)
            entry = NavigationEntry(
                query=destination,
                resolved_name=short_display,
                latitude=resolved_meta.get("latitude"),
                longitude=resolved_meta.get("longitude"),
                admin1=str(resolved_meta.get("admin1") or ""),
                country=str(resolved_meta.get("country") or ""),
                verified_at=time.monotonic(),
                verification_method=res.verification_method,
                scale_text=str(res.data.get("scale_text") or ""),
            )
            self.context.record_navigation(
                entry, session_id=session_id, session_memory=session_memory
            )
            scale = str(res.data.get("scale_text") or "")
            scale_note = f" Scale is now {scale}." if scale else ""
            popup_text = str(res.data.get("popup_text") or "").strip()
            popup_note = f" Active popup: {popup_text}." if popup_text and verbosity != "concise" else ""
            return _format_by_verbosity(
                f"Showing {short_display}.",
                f"OSIRIS is now showing {short_display}.{scale_note}{popup_note}",
                (
                    f"OSIRIS navigated to {short_display} "
                    f"(selected suggestion: {selected_name}; verification: {res.verification_method})."
                    f"{scale_note}{popup_note} "
                    "You can ask for satellite view, 3D globe, weather layer, or details about this place."
                ),
                verbosity,
            )

        self.context.record_error(res.message, session_id=session_id)
        return self._present_result(res, verbosity)

    @staticmethod
    def _present_result(res: BridgeResult, verbosity: str) -> str:
        if res.ok:
            if verbosity == "detailed" and res.verification_method:
                return f"{res.message} (verification: {res.verification_method})"
            return res.message
        return res.message


_DEFAULT_CONTEXT = OsirisContextManager()
_DEFAULT_COMMANDS = OsirisCommandManager(context_manager=_DEFAULT_CONTEXT)


def get_osiris_context() -> OsirisContextManager:
    """Return the shared session-isolated OSIRIS context manager."""
    return _DEFAULT_CONTEXT


def get_osiris_command_manager() -> OsirisCommandManager:
    """Return the shared OSIRIS command manager."""
    return _DEFAULT_COMMANDS
