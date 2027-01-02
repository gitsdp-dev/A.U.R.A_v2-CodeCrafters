"""core/tasks/intent.py — fast, deterministic intent routing for research & butler control.

Zero LLM latency. Distinguishes:
    - start_research   : explicit deep/detailed research, research papers, technical
                         reports, literature reviews, comparative studies
    - status_research  : "how is the research going?", "progress?", "how much is left?"
    - pause_research   : "pause the research", "hold on with the research"
    - resume_research  : "resume the research", "continue with the research"
    - cancel_research  : "stop the research", "cancel the research"
    - finish_research  : "wrap up the research", "finish and write what you have"
    - steer_research   : explicit instruction modifying the active research
    - None             : ordinary conversation, factual question, or independent
                         computer-use task (must NOT cancel or restart research!)
"""
from __future__ import annotations

import re

_START_RESEARCH_RE = re.compile(
    r"\b("
    r"research\s+paper|academic\s+paper|technical\s+report|technical\s+paper|"
    r"literature\s+review|comparative\s+study|executive\s+report|"
    r"detailed\s+report|comprehensive\s+research|detailed\s+research|"
    r"in[- ]depth\s+(?:research|report|analysis|investigation)|"
    r"research\s+.{3,80}\s+(?:in\s+detail|thoroughly|comprehensively|in\s+word|in\s+libreoffice|in\s+openoffice|in\s+notepad)|"
    r"(?:prepare|write|draft|create|produce|generate)\s+(?:a\s+|an\s+)?(?:\w+\s+){0,2}(?:research\s+paper|technical\s+report|detailed\s+report|literature\s+review|comparative\s+study|research\s+document)|"
    r"investigate\s+.{4,80}"
    r")\b",
    re.IGNORECASE,
)

# Simple factual / conversational questions should NOT trigger a 10-minute background research job
_SIMPLE_QUESTION_RE = re.compile(
    r"^\s*(?:what\s+is|what's|who\s+is|who's|when\s+was|where\s+is|why\s+does|how\s+does|can\s+you\s+explain|explain\s+the\s+difference)\b",
    re.IGNORECASE,
)

# Explicit research-task target phrases (so "stop the music" does NOT cancel research!)
_TASK_REF_RE = r"(?:the\s+|my\s+|that\s+|this\s+|current\s+|ongoing\s+)?(?:research(?:\s+paper|\s+task|\s+report)?|report|paper|background\s+task)"

_STATUS_RE = re.compile(
    rf"^\s*(?:how\s+is\s+{_TASK_REF_RE}(?:\s+going|\s+coming(?:\s+along)?)?|"
    rf"(?:what(?:'s|\s+is)\s+the\s+)?(?:status|progress)\s+(?:of|on)\s+{_TASK_REF_RE}|"
    r"how\s+much\s+(?:of\s+the\s+research\s+)?is\s+left|"
    r"research\s+(?:status|progress)|task\s+progress)\s*[?.!]*\s*$",
    re.IGNORECASE,
)

_PAUSE_RE = re.compile(
    rf"^\s*(?:please\s+)?(?:pause|hold|suspend)\s+{_TASK_REF_RE}\s*[.!]*\s*$",
    re.IGNORECASE,
)

_RESUME_RE = re.compile(
    rf"^\s*(?:please\s+)?(?:resume|continue|unpause|carry\s+on\s+with)\s+{_TASK_REF_RE}\s*[.!]*\s*$",
    re.IGNORECASE,
)

_CANCEL_RE = re.compile(
    rf"^\s*(?:please\s+)?(?:stop|cancel|abort|kill)\s+{_TASK_REF_RE}\s*[.!]*\s*$",
    re.IGNORECASE,
)

_FINISH_RE = re.compile(
    rf"^\s*(?:please\s+)?(?:wrap\s+up|finish(?:\s+up)?|write\s+up)\s+{_TASK_REF_RE}\s*(?:now)?\s*[.!]*\s*$",
    re.IGNORECASE,
)

_STEER_RE = re.compile(
    rf"\b(?:in|to|for)\s+{_TASK_REF_RE}\b.*?\b(?:add|include|focus\s+on|also\s+cover|emphasise|emphasize|skip|remove)\b|"
    rf"^\s*(?:add|include|focus\s+on|also\s+cover)\b.*?\b(?:in|to|for)\s+{_TASK_REF_RE}\b",
    re.IGNORECASE,
)


def is_deep_research_request(text: str) -> bool:
    """True when the user is clearly asking for a substantive background research document."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) < 14:
        return False
    # Never misclassify control commands as a brand-new research request
    if any(rx.match(cleaned) for rx in (_STATUS_RE, _PAUSE_RE, _RESUME_RE, _CANCEL_RE, _FINISH_RE)):
        return False
    if _STEER_RE.search(cleaned):
        return False
    # Short definitional questions stay conversational even if they mention "research"
    if _SIMPLE_QUESTION_RE.match(cleaned) and not any(
        tok in cleaned.lower()
        for tok in ("paper", "report", "in detail", "thoroughly", "word", "libreoffice", "openoffice", "notepad")
    ):
        return False
    if _START_RESEARCH_RE.search(cleaned):
        return True
    # "Research <topic>" when substantive and naming a broad topic/deliverable
    low = cleaned.lower()
    if low.startswith(("research ", "compare ")) and len(cleaned.split()) >= 4:
        # Avoid hijacking tiny lookups or multi-verb orchestrated workflows
        if any(tok in low for tok in ("weather", "price", "score", "time in", "lyrics", "meaning of")):
            return False
        if ", compare " in low or ", and prepare a report" in low:
            return False
        if any(tok in low for tok in (
            "in detail", "detailed", "comprehensive", "research paper", "technical report",
            "technologies", "effects of", "impact of", "history", "development",
            "future", "working of", "versus", " vs ", "difference between",
        )):
            return True
    return False


def classify_research_intent(text: str, *, has_active_research: bool = False) -> dict | None:
    """Return an intent dict or None if the message is ordinary conversation / other task."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return None

    if has_active_research:
        if _STATUS_RE.match(cleaned):
            return {"intent": "status_research"}
        if _PAUSE_RE.match(cleaned):
            return {"intent": "pause_research"}
        if _RESUME_RE.match(cleaned):
            return {"intent": "resume_research"}
        if _CANCEL_RE.match(cleaned):
            return {"intent": "cancel_research"}
        if _FINISH_RE.match(cleaned):
            return {"intent": "finish_research"}
        if _STEER_RE.search(cleaned):
            return {"intent": "steer_research", "note": cleaned}

    if is_deep_research_request(cleaned):
        return {"intent": "start_research", "task": cleaned}

    return None


def format_status_reply(summary: dict | None) -> str:
    """Concise, natural butler status reply from real task state (never fabricated)."""
    if not summary:
        return "There is no active research task at the moment, sir."
    stage = str(summary.get("stage") or summary.get("status") or "working").replace("_", " ").lower()
    title = summary.get("title") or "your research"
    parts = [f"Your research on '{title}' is currently in the {stage} stage"]
    if summary.get("subtopics_total"):
        parts.append(f"({summary['subtopics_done']} of {summary['subtopics_total']} subtopics covered")
        if summary.get("sources_read"):
            parts[-1] += f", {summary['sources_read']} full sources read across {summary.get('unique_domains', 0)} domains)"
        else:
            parts[-1] += ")"
    elif summary.get("sources_read"):
        parts.append(f"with {summary['sources_read']} full sources read")
    if summary.get("stale"):
        parts.append("— it has been quiet for a few minutes and may be stalled; say 'pause' or 'cancel' if you'd like")
    elif summary.get("last_update"):
        parts.append(f"— latest update: {summary['last_update']}")
    return " ".join(parts).rstrip(".") + "."
