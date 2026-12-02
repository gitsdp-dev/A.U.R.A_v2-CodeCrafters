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
from dataclasses import dataclass
from typing import Callable, Optional

# A pending confirmation is abandoned after this long. Chosen to outlast a
# normal "hang on, let me look at the screen" pause without leaving a live
# shutdown button sitting on the HUD for the rest of the day.
TIMEOUT_SECONDS = 90.0


@dataclass
class _Pending:
    key:     str
    title:   str
    detail:  str
    run:     Callable[[], str]
    at:      float


_pending: Optional[_Pending] = None
_lock = threading.Lock()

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


def request(
    key: str,
    title: str,
    detail: str,
    run: Callable[[], str],
    *,
    show_hud: bool = True,
    speak: Optional[Callable[[str], None]] = None,
) -> str:
    """Park an irreversible action behind the confirmation gate.

    When ``show_hud=False`` (e.g. background screen control while another window
    is in front), the HUD banner is NOT raised so it never flashes or disrupts
    screen vision; instead, permission is requested via voice and resolved by
    ``try_resolve_voice(...)``.
    """
    global _pending

    if show_hud and _show_cb is None:
        # No interface bound (headless, or a very early call). Refuse rather
        # than silently performing something irreversible.
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    with _lock:
        _pending = _Pending(key=key, title=title, detail=detail,
                            run=run, at=time.monotonic())

    if show_hud and _show_cb is not None:
        try:
            _show_cb(title, detail)
        except Exception as e:
            with _lock:
                _pending = None
            return f"Could not ask for confirmation: {e}. Nothing was done."
    elif speak is not None:
        try:
            speak(f"Permission required: {title}. Say yes to confirm or no to cancel.")
        except Exception:
            pass

    _log(f"SYS: Awaiting voice confirmation — {title}" if not show_hud else f"SYS: Awaiting confirmation — {title}")
    if not show_hud:
        return (
            f"[CONFIRMATION_PENDING] Permission required for: {title}. "
            f"Ask the user out loud in ONE short sentence to say yes to confirm "
            f"or no to cancel. Do not flash the HUD and do not claim it is done."
        )
    return (
        f"[CONFIRMATION_PENDING] I have put a confirmation on screen for: {title}. "
        f"Say ONE short sentence in the user's own language telling them you need "
        f"them to confirm it on the HUD before you do it. Do not claim it is done."
    )


def resolve(accepted: bool) -> None:
    """Called by the UI when the user presses CONFIRM or CANCEL.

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
        _log(f"SYS: Confirmation expired — {p.title}")
        return

    if not accepted:
        _log(f"SYS: Cancelled — {p.title}")
        return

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


_VOICE_APPROVE_RE = re.compile(
    r"\b(?:yes|yeah|yep|yup|confirm|approved?|go ahead|do it|ok|okay|sure|proceed|allow)\b",
    re.IGNORECASE,
)
_VOICE_DENY_RE = re.compile(
    r"\b(?:no|nope|cancel|stop|deny|denied|don't|do not|abort|never\s*mind|reject)\b",
    re.IGNORECASE,
)


def has_pending() -> bool:
    """Return True if an unexpired confirmation is awaiting user response."""
    return bool(pending_title())


def try_resolve_voice(transcript: str) -> Optional[str]:
    """Resolve a pending confirmation from spoken/typed user input.

    Returns ``'approved'``, ``'denied'``, or ``None`` if no pending confirmation
    exists or the transcript does not clearly approve or deny.
    """
    if not has_pending():
        return None
    text = " ".join(str(transcript or "").split()).strip()
    if not text:
        return None
    denied = bool(_VOICE_DENY_RE.search(text))
    approved = bool(_VOICE_APPROVE_RE.search(text))
    if denied and not approved:
        resolve(False)
        return "denied"
    if approved and not denied:
        resolve(True)
        return "approved"
    return None
