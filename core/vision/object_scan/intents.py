"""Semantic voice/text intent classification for A.U.R.A. Vision Scan.

Primary activation intent: ``VISION_SCAN_ACTIVATE``.

Uses multi-signal semantic scoring (action intent × target/engineering concepts
× active scan state) rather than brittle exact literal phrase matching, while
flagging genuinely ambiguous speech and strictly excluding unrelated subsystems
(code, errors, charts, diagrams, PDFs, screens, antivirus, music).
"""

from __future__ import annotations

import re
from dataclasses import dataclass


# Canonical intent name for backward compatibility + new semantic names
VISION_SCAN_ACTIVATE = "VISION_SCAN_ACTIVATE"


@dataclass(frozen=True)
class VisionScanIntent:
    """Parsed semantic Vision Scan intent."""

    action: str  # start | refresh | capture_view | detail | explain | show_specs | show_internal | generate_cad | explode | highlight | connections | power_flow | connected_to | inferred_list | next_object | pause | resume | stop | close
    raw_text: str
    intent_name: str = VISION_SCAN_ACTIVATE
    target_hint: str = ""
    confidence: float = 1.0
    needs_clarification: bool = False


_WAKE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay|yo|please|can\s+you|could\s+you|would\s+you)\s+)*"
    r"(?:(?:a\.?u\.?r\.?a\.?|ora|aurora)(?:[,:\s-]+|$))?"
    r"(?:(?:please|can\s+you|could\s+you|would\s+you|just)\s+)*",
    re.IGNORECASE,
)

# Domains owned by OTHER A.U.R.A. subsystems (never hijack!)
_EXCLUSION_RE = re.compile(
    r"\b(?:for\s+viruses?|virus|malware|antivirus|my\s+pc|my\s+computer|my\s+disk|my\s+system|"
    r"my\s+screen|screenshot|document|pdf|(?:my|the|this|a)\s+resume|contract|invoice|receipt|file|"
    r"chart|graph|plot|histogram|diagram|flowchart|architecture|code|function|method|class|error|"
    r"bug|line|stack\s*trace|email|message|network|ports?|spotify|music|weather|calendar|news)\b",
    re.IGNORECASE,
)

# Semantic concept groups (flexible natural-language composition, NOT rigid exact strings)
_VISUAL_VERBS = re.compile(
    r"\b(?:scan|analy[sz]e|inspect|examine|identify|recogni[sz]e|check|look\s+at|take\s+a\s+look\s+at|"
    r"tell\s+me\s+what|show\s+me\s+what|what(?:'s|\s+is))\b",
    re.IGNORECASE,
)
_DEMONSTRATIVE_TARGET = re.compile(
    r"\b(?:this|that|it|what\s+i(?:'m|\s+am)\s+(?:holding|showing(?:\s+you)?)|"
    r"this\s+(?:object|gadget|device|component|item|part|thing|board|circuit|pcb|module|machine|motor|battery|sensor|tool))\b",
    re.IGNORECASE,
)
_SCANNER_NOUN = re.compile(
    r"\b(?:vision\s+scan(?:ner|ning)?|object\s+scan(?:ner|ning)?|visor|3d\s+scanner|gadget\s+scan(?:ner)?)\b",
    re.IGNORECASE,
)
_ACTIVATE_VERB = re.compile(r"\b(?:activate|open|launch|start|enable|engage|turn\s+on|initiate|begin)\b", re.IGNORECASE)
_CLOSE_VERB = re.compile(r"\b(?:close|exit|hide|dismiss|quit|shut\s+down)\b", re.IGNORECASE)
_STOP_VERB = re.compile(r"\b(?:stop|deactivate|disable|end|halt)\b", re.IGNORECASE)
_PAUSE_VERB = re.compile(r"\b(?:pause|freeze|hold)\b", re.IGNORECASE)
_RESUME_VERB = re.compile(r"\b(?:resume|continue|unpause|restart)\b", re.IGNORECASE)
_HIGHLIGHT_RE = re.compile(r"\bhighlight\s+(?:the\s+)?([a-zA-Z0-9 \-_]{2,36})[\s.!?]*$", re.IGNORECASE)


def _intent(action: str, raw: str, name: str, *, target: str = "", conf: float = 0.92, clarify: bool = False) -> VisionScanIntent:
    return VisionScanIntent(
        action=action,
        raw_text=raw,
        intent_name=name,
        target_hint=target.strip(),
        confidence=conf,
        needs_clarification=clarify,
    )


def match_vision_scan_intent(
    text: str,
    *,
    scan_active: bool = False,
) -> VisionScanIntent | None:
    """Semantically classify natural-language Vision Scan intents."""
    raw = str(text or "").strip()
    if not raw or raw.startswith("["):
        return None

    cleaned = _WAKE_PREFIX_RE.sub("", raw).strip()
    if not cleaned:
        return None

    if _EXCLUSION_RE.search(cleaned):
        return None

    low = cleaned.lower().rstrip(".!? ")

    # 1. Explicit lifecycle controls (close / stop / pause / resume)
    if _SCANNER_NOUN.search(low) and _CLOSE_VERB.search(low):
        return _intent("close", raw, "VISION_SCAN_CLOSE", conf=0.98)
    if re.search(r"\b(?:vision\s+scan(?:ning)?|scanning|scan)\b", low) and _STOP_VERB.search(low):
        return _intent("stop", raw, "VISION_SCAN_STOP", conf=0.98)
    if re.search(r"\b(?:vision\s+scan(?:ning)?|scanning|scan)\b", low) and _PAUSE_VERB.search(low):
        return _intent("pause", raw, "VISION_SCAN_PAUSE", conf=0.96)
    if re.search(r"\b(?:vision\s+scan(?:ning)?|scanning|scan)\b", low) and _RESUME_VERB.search(low):
        return _intent("resume", raw, "VISION_SCAN_RESUME", conf=0.96)

    # 2. CAD / engineering analysis intents
    if re.search(r"\b(?:generate|build|create|construct|reconstruct|show|open)\b.*\bcad\b", low) or re.search(r"\bcad\s+(?:design|model|reconstruction)\b", low):
        return _intent("generate_cad", raw, "VISION_SCAN_GENERATE_CAD", conf=0.96)

    if re.search(r"\bexploded?\s+(?:view|assembly|mode|model)\b", low) or re.search(r"\bexplode\s+(?:the\s+)?(?:view|model|assembly|device)\b", low):
        return _intent("explode", raw, "VISION_SCAN_EXPLODE", conf=0.95)

    if re.search(r"\b(?:internal|inside)\b.*\b(?:structure|components?|assembly|architecture|view|anatomy|layout)\b", low) or re.search(r"\bshow\s+(?:me\s+)?(?:its|the)\s+internals?\b", low):
        return _intent("show_internal", raw, "VISION_SCAN_SHOW_INTERNALS", conf=0.96)

    if re.search(r"\b(?:power\s+flow|power\s+path|how\s+is\s+(?:it|this)\s+powered)\b", low):
        return _intent("power_flow", raw, "VISION_SCAN_POWER_FLOW", conf=0.95)

    if re.search(r"\b(?:which|what)\s+(?:components?|parts?)\s+are\s+(?:inferred|assumed|estimated|guessed)\b", low):
        return _intent("inferred_list", raw, "VISION_SCAN_INFERRED_LIST", conf=0.95)

    if re.search(r"\b(?:what(?:'s|\s+is)\s+connected\s+to|connections?\s+(?:for|of|to))\s+(?:this|that|it)\b", low):
        return _intent("connected_to", raw, "VISION_SCAN_CONNECTED_TO", conf=0.93)

    if re.search(r"\b(?:explain|show|display|trace)\s+(?:the\s+)?connections?\b", low) and (scan_active or "component" in low or "board" in low):
        return _intent("connections", raw, "VISION_SCAN_CONNECTIONS", conf=0.92)

    m_hl = _HIGHLIGHT_RE.match(cleaned)
    if m_hl and (scan_active or any(k in m_hl.group(1).lower() for k in ("board", "pcb", "battery", "processor", "mcu", "ic", "motor", "shell", "enclosure", "sensor", "speaker", "camera"))):
        return _intent("highlight", raw, "VISION_SCAN_HIGHLIGHT", target=m_hl.group(1), conf=0.91)

    if re.search(r"\b(?:capture|add|take|save)\b.*\b(?:angle|view|side|viewpoint|rear|back|top)\b", low) and scan_active:
        return _intent("capture_view", raw, "VISION_SCAN_CAPTURE_VIEW", conf=0.94)

    if re.search(r"\b(?:scan\s+another|next\s+(?:object|component)|switch\s+(?:object|component)|select\s+next)\b", low):
        return _intent("next_object", raw, "VISION_SCAN_NEXT_OBJECT", conf=0.93)

    if re.search(r"\b(?:electrical\s+)?(?:specs|specifications|ratings)\b", low) and (scan_active or "electrical" in low):
        return _intent("show_specs", raw, "VISION_SCAN_SPECS", conf=0.92)

    if re.search(r"\b(?:analy[sz]e|inspect|examine)\s+(?:this|the\s+selected)\s+component\b", low) or re.search(r"\bdetail(?:ed)?\s+analysis\b", low):
        return _intent("detail", raw, "VISION_SCAN_DETAIL", conf=0.94)
    if re.search(r"\bscan\s+(?:this|the\s+selected)\s+component\b", low):
        return _intent("detail" if scan_active else "start", raw, "VISION_SCAN_DETAIL" if scan_active else VISION_SCAN_ACTIVATE, conf=0.94)

    if scan_active and re.search(r"\b(?:explain|describe|tell\s+me\s+about|what\s+does)\s+(?:this|it|how\s+it\s+works?)\b", low):
        return _intent("explain", raw, "VISION_SCAN_EXPLAIN_COMPONENT", conf=0.90)

    # 3. Primary semantic VISION_SCAN_ACTIVATE scoring
    if _SCANNER_NOUN.search(low) and (_ACTIVATE_VERB.search(low) or len(low.split()) <= 4):
        return _intent("refresh" if scan_active else "start", raw, VISION_SCAN_ACTIVATE, conf=0.97)

    if re.search(r"\bstart\s+scanning\b", low):
        return _intent("refresh" if scan_active else "start", raw, VISION_SCAN_ACTIVATE, conf=0.96)

    has_vis_verb = bool(_VISUAL_VERBS.search(low))
    has_demo = bool(_DEMONSTRATIVE_TARGET.search(low))

    # Handle plural component inspection ("analyse the components")
    if has_vis_verb and re.search(r"\b(?:the\s+)?components?\b", low) and len(low.split()) <= 6:
        return _intent("refresh" if scan_active else "start", raw, VISION_SCAN_ACTIVATE, conf=0.91)

    if has_vis_verb and has_demo and len(low.split()) <= 9:
        # Guard against super-generic ambiguous statements like "check this" when inactive
        if not scan_active and re.match(r"^(?:check|look\s+at)\s+(?:this|it)$", low):
            return _intent("start", raw, VISION_SCAN_ACTIVATE, conf=0.55, clarify=True)
        return _intent("refresh" if scan_active else "start", raw, VISION_SCAN_ACTIVATE, conf=0.90)

    return None
