"""Deterministic natural-language command recognition for desktop operations."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class FastIntent:
    """A parsed, deterministic desktop operation."""

    action: str
    app: str = ""
    text: str = ""
    key: str = ""
    direction: str = ""
    label: str = ""
    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None


_PREFIX = r"^(?:(?:hey|hi|ok|okay)\s+)?(?:aura[:,]?\s*)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
_WEB_TARGET = re.compile(
    r"^(?:https?://|www\.)|^[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:[:/]|$)",
    re.IGNORECASE,
)
_LABEL_NOISE = re.compile(
    r"^(?:the\s+)?(.+?)(?:\s+(?:button|link|tab|icon|option|menu\s+item|checkbox|field|box))?$",
    re.IGNORECASE,
)
_COMMON_SHORTCUTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(_PREFIX + r"save(?:\s+(?:this|the)\s+(?:file|document|page))?[.!?]*$", re.I), "CTRL+S"),
    (re.compile(_PREFIX + r"select\s+all(?:\s+text)?[.!?]*$", re.I), "CTRL+A"),
    (re.compile(_PREFIX + r"copy\s+(?:this|that|selected|it)[.!?]*$", re.I), "CTRL+C"),
    (re.compile(_PREFIX + r"paste(?:\s+(?:it|that|here))?[.!?]*$", re.I), "CTRL+V"),
    (re.compile(_PREFIX + r"new\s+tab[.!?]*$", re.I), "CTRL+T"),
    (re.compile(_PREFIX + r"close\s+(?:this|the|current)\s+tab[.!?]*$", re.I), "CTRL+W"),
    (re.compile(_PREFIX + r"(?:refresh|reload)\s+(?:this|the|current)\s+(?:page|window|tab)[.!?]*$", re.I), "CTRL+R"),
    (re.compile(_PREFIX + r"go\s+back(?:\s+in\s+(?:the\s+)?(?:browser|window))?[.!?]*$", re.I), "ALT+LEFT"),
    (re.compile(_PREFIX + r"go\s+forward(?:\s+in\s+(?:the\s+)?(?:browser|window))?[.!?]*$", re.I), "ALT+RIGHT"),
)


def _clean_label(raw: str) -> str:
    cleaned = raw.strip().strip("\"'.,!?")
    match = _LABEL_NOISE.match(cleaned)
    return (match.group(1) if match else cleaned).strip()


def _clean_app(raw: str) -> str:
    return re.sub(r"^(?:the|my|app|software|window|program)\s+", "", raw.strip().strip("\"'.,!?"), flags=re.I).strip()


def match_fast_path(text: str) -> FastIntent | None:
    """Parse common natural-language desktop commands without consulting an LLM."""
    command = " ".join(text.strip().split())
    if not command:
        return None

    # Compound: "in Chrome, click Sign In" / "in Notepad type hello"
    match = re.match(
        _PREFIX + r"in\s+(?:the\s+)?(.+?)[,:]?\s+(?:and\s+)?(click|tap|press|hit|type|write|scroll)\s+(.+)$",
        command, re.IGNORECASE,
    )
    if match:
        app = _clean_app(match.group(1))
        verb = match.group(2).casefold()
        rest = match.group(3).strip().rstrip(".!?")
        if verb in {"click", "tap"}:
            return FastIntent("click", app=app, label=_clean_label(rest))
        if verb in {"press", "hit"}:
            return FastIntent("key", app=app, key=rest)
        if verb in {"type", "write"}:
            return FastIntent("type", app=app, text=rest)
        if verb == "scroll":
            dm = re.match(r"^(up|down|left|right)(?:\s+(.+))?$", rest, re.I)
            if dm:
                return FastIntent("scroll", app=app, direction=dm.group(1).lower(), label=(dm.group(2) or "").strip())

    # Compound: "open Notepad and type/write hello"
    match = re.match(
        _PREFIX + r"(?:open|launch|start)\s+(?:the\s+)?(.+?)\s+and\s+"
        r"(?:then\s+)?(?:type|write)\s+(.+)$",
        command, re.IGNORECASE,
    )
    if match:
        return FastIntent("launch_type", app=match.group(1).strip(), text=match.group(2))

    # Compound: "write/type <text> in/into <app>"
    match = re.match(
        _PREFIX + r"(?:type|write)\s+[\"']?(.+?)[\"']?\s+(?:in|into)\s+(?:the\s+)?([a-zA-Z0-9 ._-]{2,40})[.!?]*$",
        command, re.IGNORECASE,
    )
    if match:
        target = _clean_app(match.group(2))
        if target.casefold() not in {"here", "it", "this", "current window", "active window", "search box", "box", "field"}:
            return FastIntent("type", app=target, text=match.group(1).strip())

    # Clipboard
    match = re.match(
        _PREFIX + r"(?:copy|set)\s+(?:(.+?)\s+to\s+clipboard|"
        r"(?:to\s+)?clipboard(?:\s+to)?\s+(.+))$",
        command, re.IGNORECASE,
    )
    if match:
        return FastIntent("clipboard_set", text=match.group(1) or match.group(2))
    match = re.match(_PREFIX + r"(?:read|get|what(?:'s| is) on)\s+(?:the\s+)?clipboard[.!?]*$", command, re.IGNORECASE)
    if match:
        return FastIntent("clipboard_get")

    # Standalone common keyboard shortcuts (zero LLM cost).
    for pattern, shortcut in _COMMON_SHORTCUTS:
        if pattern.fullmatch(command):
            return FastIntent("key", key=shortcut)

    # Launch app
    match = re.match(_PREFIX + r"(?:open|launch|start)\s+(?:the\s+)?(.+)$", command, re.IGNORECASE)
    if match and " and " not in match.group(1).casefold():
        return FastIntent("launch", app=match.group(1).strip())

    # Focus / switch to window
    match = re.match(
        _PREFIX + r"(?:focus|switch\s+to|bring\s+up|activate|show\s+(?:me\s+)?(?:the\s+)?window\s+(?:for\s+)?)\s*(?:(?:the\s+)?(?:window|app)\s+)?(.+?)[.!?]*$",
        command, re.IGNORECASE,
    )
    if match and match.group(1).strip().casefold() not in {"open apps", "open windows", "apps", "windows"}:
        return FastIntent("focus", app=match.group(1).strip())

    # Close app/window
    match = re.match(_PREFIX + r"close\s+(?:(?:the\s+)?(?:window|app)\s+)?(.+?)[.!?]*$", command, re.IGNORECASE)
    if match and match.group(1).strip().casefold() not in {"this tab", "the tab", "current tab"}:
        return FastIntent("close", app=match.group(1).strip())

    # Click control
    match = re.match(
        _PREFIX + r"(?:click|tap)\s+(?:on\s+)?(.+?)(?:\s+in\s+(?:the\s+)?(?:current|active)\s+window)?[.!?]*$",
        command, re.IGNORECASE,
    )
    if match:
        return FastIntent("click", label=_clean_label(match.group(1)))

    # Type text
    match = re.match(_PREFIX + r"(?:type|write)\s+(.+)$", command, re.IGNORECASE)
    if match:
        return FastIntent("type", text=match.group(1))

    # Press key
    match = re.match(_PREFIX + r"(?:press|hit)\s+(?:the\s+)?(.+?)[.!?]*$", command, re.IGNORECASE)
    if match:
        return FastIntent("key", key=match.group(1).strip())

    # Scroll
    match = re.match(_PREFIX + r"scroll\s+(up|down|left|right)(?:\s+(.+))?$", command, re.IGNORECASE)
    if match:
        return FastIntent("scroll", direction=match.group(1).lower(), label=(match.group(2) or "").strip())

    # Window geometry
    match = re.match(_PREFIX + r"(?:maximize|maximise)\s+(?:the\s+)?(?:current\s+)?window[.!?]*$", command, re.IGNORECASE)
    if match:
        return FastIntent("maximize")
    match = re.match(
        _PREFIX + r"(?:minimize|minimise)\s+(?:the\s+)?(?:current\s+)?window[.!?]*$",
        command, re.IGNORECASE,
    )
    if match:
        return FastIntent("minimize")

    match = re.match(_PREFIX + r"move\s+(?:the\s+)?window\s+to\s+(-?\d+)\s*[, ]\s*(-?\d+)[.!?]*$", command, re.IGNORECASE)
    if match:
        return FastIntent("move", x=int(match.group(1)), y=int(match.group(2)))
    match = re.match(_PREFIX + r"resize\s+(?:the\s+)?window\s+to\s+(\d+)\s*(?:by|x|×)\s*(\d+)[.!?]*$", command, re.IGNORECASE)
    if match:
        return FastIntent("resize", width=int(match.group(1)), height=int(match.group(2)))

    if re.fullmatch(_PREFIX + r"(?:list|show)\s+(?:open\s+)?apps[.!?]*", command, re.IGNORECASE):
        return FastIntent("list_apps")
    if re.fullmatch(_PREFIX + r"(?:list|show)\s+(?:open\s+)?windows[.!?]*", command, re.IGNORECASE):
        return FastIntent("list_windows")
    return None


_EXPLICIT_SCREEN_CONTROL = re.compile(
    _PREFIX + r"(?:use\s+(?:screen\s+control|screen\s+agent|buadive)\s+(?:to\s+)?|control\s+(?:my\s+)?screen\s+(?:to\s+)?)(.+)$",
    re.IGNORECASE,
)


def is_screen_agent_request(text: str) -> bool:
    """Return whether a command is an unambiguous desktop-control request.

    Standalone app launches remain on A.U.R.A.'s existing ``open_app`` route,
    which also handles websites and the project's platform-specific app aliases.
    """
    if _EXPLICIT_SCREEN_CONTROL.match(" ".join(str(text or "").strip().split())):
        return True
    intent = match_fast_path(text)
    if intent is None or intent.action == "launch":
        return False
    return not (
        intent.action == "launch_type" and _WEB_TARGET.search(intent.app.strip())
    )
