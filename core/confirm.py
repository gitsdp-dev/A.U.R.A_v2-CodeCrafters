"""
core/confirm.py — a confirmation the model cannot forge.

THE PROBLEM WITH THE OLD GATE
    computer_settings guarded shutdown and restart like this:

        confirmed = str(params.get("confirmed", "")).lower()
        if confirmed not in ("yes", "true", "1", "confirm"):
            return "Please confirm by calling again with confirmed=yes."

    `confirmed` is a tool parameter, which means the *model* writes it. Nothing
    stops it from sending confirmed=yes on the first call, and nothing checks
    that a human was ever involved. It is a convention, not a gate — and its
    coverage was two actions, so deleting files and switching off the WiFi the
    assistant is talking over went through with no gate at all.

THE DESIGN HERE
    The confirmation token is issued by the *interface*, never by the model:

      1. An action calls `request(...)` with a callable that does the real work.
      2. This module hands the UI a banner with CONFIRM / CANCEL and returns
         IMMEDIATELY with a sentence for the model to say out loud.
      3. If — and only if — the user presses CONFIRM, the UI calls `resolve()`,
         which runs the stored callable off the Qt thread.

    Nothing blocks. The model keeps talking while the banner is up, so this
    costs no latency at all; in fact it is cheaper than the old gate, which
    burned two tool round trips (reject, then re-call) on every shutdown.

WHAT BELONGS HERE AND WHAT DOES NOT
    Only genuinely irreversible things. Anything that can be reversed should be
    done at once and pushed onto core/undo.py instead — undo is faster than a
    question, and an assistant that asks before every action is one nobody uses.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

# A pending confirmation is abandoned after this long. Chosen to outlast a
# normal "hang on, let me look at the screen" pause without leaving a live
# shutdown button sitting on the HUD for the rest of the day.
TIMEOUT_SECONDS = 90.0

_TRUSTED_SOURCES = frozenset({"user_voice", "user_text", "ui_button"})
_UNTRUSTED_SOURCES = frozenset({
    "webpage", "document", "external_audio", "recording",
    "assistant_echo", "agent", "playback", "tool_output",
})


@dataclass
class _Pending:
    key:        str
    title:      str
    detail:     str
    run:        Callable[[], str]
    at:         float
    risk_level: str = "medium"
    scope:      str = ""
    on_done:    Optional[Callable[[bool], None]] = None


_pending: Optional[_Pending] = None
_lock = threading.Lock()
_history: deque[dict[str, Any]] = deque(maxlen=100)
_last_voice_note: str = ""

# Set once at startup by main.py. Signature: (title, detail) -> None for show,
# and () -> None for hide. Both are marshalled onto the Qt thread by the UI.
_show_cb: Optional[Callable[[str, str], None]] = None
_hide_cb: Optional[Callable[[], None]] = None
_log_cb:  Optional[Callable[[str], None]] = None


def bind(show, hide, log=None) -> None:
    """Wire this module to the HUD. Called once from main.py at startup."""
    global _show_cb, _hide_cb, _log_cb
    _show_cb, _hide_cb, _log_cb = show, hide, log


def _log(msg: str) -> None:
    if _log_cb:
        try:
            _log_cb(msg)
        except Exception:
            pass


def _record_history(
    key: str,
    title: str,
    decision: str,
    *,
    risk_level: str = "medium",
    scope: str = "",
    source: str = "system",
    reason: str = "",
) -> None:
    _history.append({
        "ts": time.time(),
        "key": key,
        "title": title,
        "decision": decision,
        "risk_level": risk_level,
        "scope": scope,
        "source": source,
        "reason": reason,
    })


def permission_history(limit: int = 30) -> list[dict[str, Any]]:
    """Return recent confirmation decisions (newest first)."""
    with _lock:
        items = list(_history)
    return list(reversed(items[-max(1, int(limit)):]))


def last_voice_note() -> str:
    """Return diagnostic reason if the last voice resolution was ignored/ambiguous."""
    with _lock:
        return _last_voice_note


def request(
    key: str,
    title: str,
    detail: str,
    run: Callable[[], str],
    *,
    show_hud: bool = True,
    speak: Optional[Callable[[str], None]] = None,
    risk_level: str = "medium",
    scope: str = "",
    on_done: Optional[Callable[[bool], None]] = None,
) -> str:
    """Park an irreversible or sensitive action behind the confirmation gate.

    When ``show_hud=False`` (e.g. background screen control while another window
    is in front), the HUD banner is NOT raised so it never flashes or disrupts
    screen vision; instead, permission is requested via voice and resolved by
    ``try_resolve_voice(...)``.
    """
    global _pending

    if show_hud and _show_cb is None:
        # No interface bound (headless, or a very early call). Refuse rather
        # than silently performing something irreversible.
        _record_history(key, title, "blocked", risk_level=risk_level, scope=scope, reason="ui_unavailable")
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    with _lock:
        _pending = _Pending(
            key=key,
            title=title,
            detail=detail,
            run=run,
            at=time.monotonic(),
            risk_level=str(risk_level or "medium").lower(),
            scope=str(scope or ""),
            on_done=on_done,
        )

    if show_hud and _show_cb is not None:
        try:
            _show_cb(title, detail)
        except Exception as e:
            with _lock:
                _pending = None
            _record_history(key, title, "error", risk_level=risk_level, scope=scope, reason=str(e))
            return f"Could not ask for confirmation: {e}. Nothing was done."
    elif speak is not None:
        try:
            prompt = (
                f"Sensitive action requires explicit confirmation: {title}. Say 'confirm' or 'yes, proceed' to allow, or 'cancel' to abort."
                if str(risk_level).lower() in {"high", "critical"}
                else f"Permission required: {title}. Say yes to confirm or no to cancel."
            )
            speak(prompt)
        except Exception:
            pass

    _record_history(key, title, "requested", risk_level=risk_level, scope=scope)
    _log(f"SYS: Awaiting voice confirmation — {title}" if not show_hud else f"SYS: Awaiting confirmation — {title}")
    if not show_hud:
        return (
            f"[CONFIRMATION_PENDING] Permission required for: {title}. "
            f"Ask the user out loud in ONE short sentence to confirm explicitly "
            f"or say cancel. Do not flash the HUD and do not claim it is done."
        )
    return (
        f"[CONFIRMATION_PENDING] I have put a confirmation on screen for: {title}. "
        f"Say ONE short sentence in the user's own language telling them you need "
        f"them to confirm it on the HUD before you do it. Do not claim it is done."
    )


def resolve(accepted: bool, *, source: str = "ui_button") -> None:
    """Called by the UI or trusted voice resolver when the user confirms or cancels.

    Runs the stored callable on a worker thread — this is invoked from the Qt
    thread, and shutting the machine down from inside a button handler would
    freeze the interface on its way out."""
    global _pending

    with _lock:
        p, _pending = _pending, None

    if _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass

    if p is None:
        return

    if time.monotonic() - p.at > TIMEOUT_SECONDS:
        _record_history(p.key, p.title, "expired", risk_level=p.risk_level, scope=p.scope, source=source)
        _log(f"SYS: Confirmation expired — {p.title}")
        if p.on_done is not None:
            try:
                p.on_done(False)
            except Exception:
                pass
        return

    if not accepted:
        _record_history(p.key, p.title, "denied", risk_level=p.risk_level, scope=p.scope, source=source)
        _log(f"SYS: Cancelled — {p.title}")
        if p.on_done is not None:
            try:
                p.on_done(False)
            except Exception:
                pass
        return

    _record_history(p.key, p.title, "approved", risk_level=p.risk_level, scope=p.scope, source=source)
    if p.on_done is not None:
        try:
            p.on_done(True)
        except Exception:
            pass

    def _worker():
        try:
            result = p.run() or "Done."
            _log(f"SYS: Confirmed — {p.title}. {result}")
        except Exception as e:
            _log(f"ERR: {p.title} failed — {e}")

    threading.Thread(target=_worker, daemon=True,
                     name=f"confirm-{p.key}").start()


def pending_title() -> str:
    """'' when nothing is waiting. Lets an action avoid stacking two banners."""
    with _lock:
        if _pending is None:
            return ""
        if time.monotonic() - _pending.at > TIMEOUT_SECONDS:
            return ""
        return _pending.title


def pending_info() -> Optional[dict[str, Any]]:
    """Return metadata for the currently pending confirmation, if any."""
    with _lock:
        if _pending is None:
            return None
        remaining = TIMEOUT_SECONDS - (time.monotonic() - _pending.at)
        if remaining <= 0:
            return None
        return {
            "key": _pending.key,
            "title": _pending.title,
            "detail": _pending.detail,
            "risk_level": _pending.risk_level,
            "scope": _pending.scope,
            "expires_in_s": round(remaining, 1),
        }


_VOICE_APPROVE_RE = re.compile(
    r"\b(?:yes|yeah|yep|yup|confirm(?:ed)?|approv(?:e|ed|ing)(?:\s+(?:it|this|that))?|"
    r"go\s+ahead(?:\s+and\s+do\s+it)?|do\s+it|ok|okay|sure|proceed|"
    r"allow(?:\s+(?:it|this|that))?|grant(?:\s+permission)?|give\s+permission|"
    r"permission\s+granted|accept(?:\s+(?:it|this|that))?|authorize|authorise|you\s+may\s+proceed|"
    r"go\s+for\s+it|sounds\s+good|fine\s+do\s+it)\b",
    re.IGNORECASE,
)
_EXPLICIT_APPROVE_RE = re.compile(
    r"\b(?:confirm(?:ed)?|approv(?:e|ed)(?:\s+(?:it|this|that))?|"
    r"allow(?:\s+(?:it|this|that))?|grant\s+permission|give\s+permission|"
    r"authorize|authorise|you\s+have\s+permission|permission\s+granted|"
    r"you\s+may\s+proceed|go\s+ahead|go\s+for\s+it|proceed|"
    r"yes,?\s+(?:confirm|approve|proceed|go\s+ahead|do\s+it|allow|send|delete|create))\b",
    re.IGNORECASE,
)
_BARE_AFFIRMATIVE_RE = re.compile(
    r"^(?:yes|yeah|yep|yup|ok|okay|sure|fine|alright)(?:\s+(?:aura|please|sir))?[.!?]*$",
    re.IGNORECASE,
)
_VOICE_DENY_RE = re.compile(
    r"\b(?:no|nope|cancel(?:\s+(?:it|this|that))?|stop(?:\s+it)?|"
    r"deny(?:\s+(?:it|this|that))?|denied|don't(?:\s+do\s+it)?|do\s+not(?:\s+do\s+it)?|"
    r"abort|never\s*mind|reject(?:\s+(?:it|this|that))?|decline(?:\s+(?:it|this|that))?|"
    r"refuse|block(?:\s+it)?)\b",
    re.IGNORECASE,
)


def has_pending() -> bool:
    """Return True if an unexpired confirmation is awaiting user response."""
    return bool(pending_title())


def try_resolve_voice(
    transcript: str,
    *,
    source: str = "user_voice",
    trusted_context: bool = True,
) -> Optional[str]:
    """Resolve a pending confirmation from spoken/typed user input.

    Security & anti-accidental rules:
    - Rejects untrusted sources (webpages, documents, external audio, echo, agents).
    - Rejects ambiguous mixed approve+deny phrasing or long incidental chatter.
    - For high/critical risk actions, bare single-word 'yes'/'ok' does NOT
      automatically authorize; requires explicit confirmation phrasing.
    """
    global _last_voice_note
    with _lock:
        _last_voice_note = ""

    info = pending_info()
    if info is None:
        return None

    src_norm = str(source or "user_voice").strip().lower()
    if not trusted_context or src_norm in _UNTRUSTED_SOURCES or src_norm not in _TRUSTED_SOURCES:
        with _lock:
            _last_voice_note = f"blocked_untrusted_source:{src_norm}"
        _record_history(
            info["key"], info["title"], "rejected_untrusted",
            risk_level=info["risk_level"], scope=info["scope"],
            source=src_norm, reason="untrusted_context",
        )
        _log(f"SEC: Ignored confirmation attempt from untrusted source '{src_norm}'.")
        return None

    text = " ".join(str(transcript or "").split()).strip()
    if not text:
        return None

    denied = bool(_VOICE_DENY_RE.search(text))
    # Strip negated verbs ("don't do it", "do not proceed") so they read as clean
    # denials rather than colliding with approval verbs as ambiguous.
    cleaned_for_approve = re.sub(
        r"\b(?:don'?t|do\s+not|never)\s+(?:do\s+it|approve|allow|proceed|confirm|go\s+ahead)\b",
        "",
        text,
        flags=re.IGNORECASE,
    )
    approved = bool(_VOICE_APPROVE_RE.search(cleaned_for_approve))

    # Ambiguous utterance containing both yes and no cues -> never approve
    if denied and approved:
        with _lock:
            _last_voice_note = "ambiguous_mixed_response"
        return None

    if denied:
        resolve(False, source=src_norm)
        return "denied"

    if not approved:
        return None

    # Guard against accidental approval buried in long unrelated conversation
    word_count = len(text.split())
    explicit = bool(_EXPLICIT_APPROVE_RE.search(text))
    if word_count > 10 and not explicit:
        with _lock:
            _last_voice_note = "incidental_long_utterance"
        return None

    # Sensitive/high-risk actions must NOT be authorized by a bare "yes" / "ok"
    is_sensitive = info["risk_level"] in {"high", "critical"}
    if is_sensitive and _BARE_AFFIRMATIVE_RE.match(text) and not explicit:
        with _lock:
            _last_voice_note = "bare_yes_insufficient_for_sensitive"
        _record_history(
            info["key"], info["title"], "needs_explicit",
            risk_level=info["risk_level"], scope=info["scope"],
            source=src_norm, reason="bare_yes_blocked",
        )
        return None

    resolve(True, source=src_norm)
    return "approved"
