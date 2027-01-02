"""Intent matching for A.U.R.A.'s Advanced Vision System."""

from __future__ import annotations

import re

from core.vision.models import VisionIntent, VisionSource, VisionTaskType

_RE_DIAGRAM = re.compile(
    r"\b(?:explain|analyze|describe|break\s+down)\s+(?:this|the)\s+"
    r"(?:architecture|diagram|flowchart|system\s+design|schematic)\b",
    re.IGNORECASE,
)
_RE_CHART = re.compile(
    r"\b(?:explain|analyze|read|summarize|interpret)\s+(?:this|the)\s+"
    r"(?:chart|graph|plot|histogram|bar\s+chart|line\s+chart|pie\s+chart)\b",
    re.IGNORECASE,
)
_RE_DOCUMENT = re.compile(
    r"\b(?:read\s+(?:this|the)\s+(?:page|document|pdf|form|receipt)"
    r"(?:\s+and\s+summarize(?:\s+it)?)?|"
    r"summarize\s+(?:this|the)\s+(?:page|document|pdf|form|receipt)|"
    r"what(?:'s|\s+is)\s+in\s+(?:this|the)\s+(?:document|pdf|page|receipt))\b",
    re.IGNORECASE,
)
_RE_OCR = re.compile(
    r"\b(?:extract\s+(?:the\s+)?text\s+(?:from|in)\s+(?:this|the)\s+"
    r"(?:image|screenshot|screen|page|photo|picture)|"
    r"ocr\s+(?:this|the\s+(?:image|screen|page))|"
    r"copy\s+text\s+from\s+(?:this|the)\s+(?:image|screen|screenshot))\b",
    re.IGNORECASE,
)
_RE_CAMERA = re.compile(
    r"\b(?:what\s+(?:is\s+this\s+object|am\s+i\s+holding|is\s+in\s+my\s+hand)|"
    r"identify\s+this\s+(?:object|item|thing)|"
    r"(?:look\s+at|check)\s+this\s+(?:with|on|via)\s+(?:the\s+)?camera)\b",
    re.IGNORECASE,
)
_RE_SCREEN = re.compile(
    r"\b(?:what(?:'s|\s+is)\s+on\s+(?:my\s+)?screen|"
    r"(?:read|describe|explain|analyze)\s+(?:my\s+|this\s+)?screen(?:shot)?)\b",
    re.IGNORECASE,
)
_RE_REMEMBER_DOC = re.compile(
    r"\bremember\s+what(?:'s|\s+is)\s+in\s+(?:this|the)\s+(?:document|page|image|screenshot|note)\b",
    re.IGNORECASE,
)
_RE_FOLLOWUP = re.compile(
    r"\b(?:about\s+(?:this|that)\s+(?:image|photo|picture|screenshot|diagram|chart)|"
    r"follow[\s-]?up\s+(?:on|about)\s+(?:this|that)\s+(?:image|screenshot))\b",
    re.IGNORECASE,
)


def match_vision_intent(text: str, *, has_selected_file: bool = False) -> VisionIntent | None:
    """Return a VisionIntent if *text* clearly asks for an on-demand vision task."""
    raw = (text or "").strip()
    if not raw or raw.startswith("["):
        return None

    remember = bool(_RE_REMEMBER_DOC.search(raw))

    if _RE_FOLLOWUP.search(raw):
        return VisionIntent(
            task=VisionTaskType.VQA,
            source=VisionSource.CACHED,
            prompt=raw,
            remember_summary=remember,
            is_followup=True,
        )

    if _RE_CAMERA.search(raw):
        return VisionIntent(
            task=VisionTaskType.CAMERA_OBJECT,
            source=VisionSource.CAMERA,
            prompt=raw,
            remember_summary=remember,
        )

    default_source = VisionSource.FILE if has_selected_file else VisionSource.SCREEN

    if _RE_DIAGRAM.search(raw):
        return VisionIntent(
            task=VisionTaskType.DIAGRAM,
            source=default_source,
            prompt=raw,
            remember_summary=remember,
        )
    if _RE_CHART.search(raw):
        return VisionIntent(
            task=VisionTaskType.CHART,
            source=default_source,
            prompt=raw,
            remember_summary=remember,
        )
    if _RE_OCR.search(raw):
        return VisionIntent(
            task=VisionTaskType.OCR,
            source=default_source,
            prompt=raw,
            remember_summary=remember,
        )
    if _RE_DOCUMENT.search(raw) or remember:
        return VisionIntent(
            task=VisionTaskType.DOCUMENT,
            source=default_source,
            prompt=raw,
            remember_summary=remember,
        )
    if _RE_SCREEN.search(raw):
        return VisionIntent(
            task=VisionTaskType.SCREENSHOT,
            source=VisionSource.SCREEN,
            prompt=raw,
            remember_summary=remember,
        )
    return None


_RE_COMPUTER_USE_ACTION = re.compile(
    r"(?:"
    # "open/launch/go to/switch to/bring up/maximize/restore <app> and/then/to/, <task>"
    r"\b(?:open|launch|start|go\s+to|switch\s+to|bring\s+up|maximi[sz]e|restore)\s+[^,;.]+?(?:,\s*|\s+(?:and|then|to)\s+)\S+|"
    # "visit <url/site> ... navigate/click/download/find/..."
    r"\bvisit\s+(?:this\s+website|https?://|\S+\.\S+).*?\b(?:navigate|click|download|find|open|go\s+to|search|check|read)\b|"
    # "in/on/using <app>, <any task>" (comma guarantees explicit app target)
    r"^\s*(?:(?:hey|hi|ok|okay)\s+)?(?:aura[,:\s]+)?(?:please\s+)?(?:in|on|using)\s+(?:the\s+)?[A-Za-z][A-Za-z0-9 ._-]{1,30},\s+\S|"
    # "in/on/using <app> <verb> ..." (no comma: require clear action verb)
    r"^\s*(?:(?:hey|hi|ok|okay)\s+)?(?:aura[,:\s]+)?(?:please\s+)?(?:in|on|using)\s+(?:the\s+)?[A-Za-z][A-Za-z0-9 ._-]{1,30}\s+(?:click|open|find|search|play|send|navigate|scroll|inspect|fix|remove|edit|download|organi[sz]e|change|select|switch|check|draw|paint|sketch|write|type|create|make|delete|rename|move|save|export|upload|post|commit|push|run|build|close|press|hit|drag|rotate|resize|crop|zoom|copy|paste|undo|redo)\b|"
    # "<verb> ... in/on/using <app>" (e.g. "draw a house in paint", "play X on spotify", "search cats on chrome")
    r"^\s*(?:(?:hey|hi|ok|okay)\s+)?(?:aura[,:\s]+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?(?:draw|paint|sketch|design|create|make|play|search|find|click|select|navigate|go\s+to|edit|remove|organi[sz]e|inspect|fix|check|send|post|upload|download|change|open|browse|scroll)\s+.{2,80}?\s+(?:in|on|using|inside)\s+(?:the\s+)?(?:ms\s+|microsoft\s+|adobe\s+|google\s+|visual\s+studio\s+)?[A-Za-z][A-Za-z0-9 ._-]{1,30}\s*[.!?]*$|"
    # Settings / explicit vision keywords
    r"\bfind\s+(?:a|the)\s+(?:particular\s+)?setting\s+in\s+(?:windows|settings)|"
    r"\buse\s+vision\s+to\s+.+|"
    r"\bvisually\s+(?:navigate|click|operate|control|interact|find|open|play|search|inspect|draw|paint|sketch)\s+.+"
    r")",
    re.IGNORECASE,
)

# Phrases that belong to dedicated non-GUI handlers (never hijack these).
_RE_NOT_COMPUTER_USE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)\s+)?(?:aura[,:\s]+)?(?:please\s+)?"
    r"(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:time|date|weather|news|temperature)|"
    r"what(?:'s|\s+is)\s+on\s+(?:my\s+)?screen|"
    r"remember\s+(?:that|this|what)|"
    r"search\s+(?:the\s+web|google|online)\s+for\b|"
    r"send\s+(?:a\s+)?(?:whatsapp|telegram|email)\s+to\b|"
    r"set\s+(?:a\s+)?(?:timer|alarm|reminder)\b)",
    re.IGNORECASE,
)


def match_computer_use_intent(text: str) -> str | None:
    """Return the cleaned objective if *text* asks for multi-step visual computer use.

    Works universally across ANY desktop app, browser, or website (not limited
    to any single app). Leaves simple single-step commands (like 'open Chrome',
    'what's on my screen', weather, timers, reminders) on A.U.R.A.'s faster
    dedicated handlers.
    """
    raw = (text or "").strip()
    if not raw or raw.startswith("["):
        return None
    if _RE_NOT_COMPUTER_USE.search(raw):
        return None
    if _RE_COMPUTER_USE_ACTION.search(raw):
        return raw
    return None
