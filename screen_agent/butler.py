"""Butler policy layer extending A.U.R.A.'s existing `ProactiveEngine`.

Implements:
- Autonomy levels: `quiet`, `suggest` (default), `routine` (persisted via config_manager)
- Global Off switch + remembered "don't suggest that again" suppressions
- Local-only event triggers (task finished/failed/stalled, dialog/download appeared,
  reminder/calendar event due, interrupted task ready to resume, saved user routine)
- Manners: short & natural wording, no repeated suggestions, cooldowns, suppression
  during fullscreen apps or active typing, one-tap dismiss
- Local-first decisions: zero Gemini calls unless wording or next step truly needs reasoning
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any

from memory.config_manager import get_plugin_config, save_plugin_config

NAMESPACE = "butler"
AUTONOMY_LEVELS = ("quiet", "suggest", "routine")
_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "autonomy": "suggest",
    "cooldown_s": 300,
    "typing_quiet_s": 4.0,
    "suppress_fullscreen": True,
    "muted_triggers": [],
    "saved_routines": [],
}

_LOCAL_TEMPLATES: dict[str, str] = {
    "task_finished": "Your {label} is finished. Shall I open the folder?",
    "task_failed": "{label} stopped before finishing. Shall I take another look?",
    "task_stalled": "{label} has not made progress in a bit. Want me to pause or retry?",
    "download_ready": "Your download {label} has arrived. Shall I open it?",
    "dialog_appeared": "{label} is waiting for your input.",
    "reminder_due": "Reminder: {label}.",
    "calendar_due": "Coming up: {label}.",
    "task_resumable": "Your interrupted task {label} is ready to resume. Shall I continue?",
}


@dataclass(frozen=True)
class ButlerTrigger:
    kind: str
    key: str
    label: str
    user_set: bool = False
    low_risk_action: str = ""
    needs_reasoning: bool = False


@dataclass(frozen=True)
class ButlerDecision:
    action: str  # "silent" | "suggest" | "run_routine" | "speak_reminder"
    message: str = ""
    needs_gemini: bool = False
    reason: str = ""


def get_butler_settings() -> dict[str, Any]:
    raw = get_plugin_config(NAMESPACE)
    cfg = dict(_DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    cfg["enabled"] = bool(cfg.get("enabled", True))
    autonomy = str(cfg.get("autonomy") or "suggest").strip().lower()
    cfg["autonomy"] = autonomy if autonomy in AUTONOMY_LEVELS else "suggest"
    try:
        cfg["cooldown_s"] = max(10, min(3600, int(cfg.get("cooldown_s", 300))))
    except (TypeError, ValueError):
        cfg["cooldown_s"] = 300
    try:
        cfg["typing_quiet_s"] = max(0.0, min(60.0, float(cfg.get("typing_quiet_s", 4.0))))
    except (TypeError, ValueError):
        cfg["typing_quiet_s"] = 4.0
    cfg["suppress_fullscreen"] = bool(cfg.get("suppress_fullscreen", True))
    muted = cfg.get("muted_triggers")
    cfg["muted_triggers"] = [str(x).strip() for x in muted if str(x).strip()] if isinstance(muted, list) else []
    routines = cfg.get("saved_routines")
    cfg["saved_routines"] = [str(x).strip() for x in routines if str(x).strip()] if isinstance(routines, list) else []
    return cfg


def save_butler_settings(values: dict[str, Any]) -> None:
    cfg = get_butler_settings()
    cfg.update(values)
    cfg["enabled"] = bool(cfg.get("enabled", True))
    autonomy = str(cfg.get("autonomy") or "suggest").strip().lower()
    if autonomy not in AUTONOMY_LEVELS:
        raise ValueError("Butler autonomy must be quiet, suggest, or routine.")
    cfg["autonomy"] = autonomy
    save_plugin_config(NAMESPACE, cfg)


def is_user_recently_typing(quiet_s: float = 4.0) -> bool:
    """Best-effort Windows check using GetLastInputInfo (never logs keys)."""
    if os.name != "nt" or quiet_s <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return False
        tick = ctypes.windll.kernel32.GetTickCount()
        idle_ms = (tick - lii.dwTime) & 0xFFFFFFFF
        return (idle_ms / 1000.0) < quiet_s
    except Exception:
        return False


def is_fullscreen_app_active() -> bool:
    """Best-effort check whether the foreground window covers the entire monitor."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False
        # Ignore desktop / shell windows
        cls_buf = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls_buf, 64)
        if cls_buf.value in {"Progman", "WorkerW", "Shell_TrayWnd"}:
            return False
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        sw = user32.GetSystemMetrics(0)
        sh = user32.GetSystemMetrics(1)
        return width >= sw and height >= sh and rect.left <= 0 and rect.top <= 0
    except Exception:
        return False


class ButlerPolicy:
    """Evaluates local triggers against autonomy level, cooldowns, and user manners."""

    def __init__(self, *, settings_loader=get_butler_settings, clock=time.monotonic) -> None:
        self._load_settings = settings_loader
        self._clock = clock
        self._last_spoken_at = -1e9
        self._dismissed_keys: set[str] = set()
        self._seen_keys: dict[str, float] = {}

    def dismiss(self, key: str) -> None:
        """One-tap dismiss for the current session."""
        if key:
            self._dismissed_keys.add(str(key).strip())

    def never_suggest_again(self, key: str) -> None:
        """Persist 'don't suggest that again' for a trigger key or kind."""
        cleaned = str(key or "").strip()
        if not cleaned:
            return
        cfg = self._load_settings()
        muted = list(dict.fromkeys([*cfg.get("muted_triggers", []), cleaned]))
        save_butler_settings({**cfg, "muted_triggers": muted})

    def evaluate(
        self,
        trigger: ButlerTrigger,
        *,
        user_typing: bool | None = None,
        fullscreen: bool | None = None,
    ) -> ButlerDecision:
        cfg = self._load_settings()
        if not cfg.get("enabled", True):
            return ButlerDecision("silent", reason="butler_off")

        autonomy = cfg.get("autonomy", "suggest")
        muted = set(cfg.get("muted_triggers") or [])
        if trigger.key in muted or trigger.kind in muted:
            return ButlerDecision("silent", reason="muted_by_user")
        if trigger.key in self._dismissed_keys:
            return ButlerDecision("silent", reason="dismissed")

        # Quiet mode: answer only when asked, plus reminders explicitly set by the user.
        if autonomy == "quiet" and not trigger.user_set:
            return ButlerDecision("silent", reason="quiet_mode")

        # Manners: do not interrupt fullscreen apps or active typing (except urgent user reminders).
        if not trigger.user_set:
            if fullscreen is None:
                fullscreen = is_fullscreen_app_active() if cfg.get("suppress_fullscreen", True) else False
            if fullscreen:
                return ButlerDecision("silent", reason="fullscreen_active")
            if user_typing is None:
                user_typing = is_user_recently_typing(float(cfg.get("typing_quiet_s", 4.0)))
            if user_typing:
                return ButlerDecision("silent", reason="user_typing")

        # Cooldown & repeat suppression.
        now = self._clock()
        cooldown = float(cfg.get("cooldown_s", 300))
        if not trigger.user_set:
            if (now - self._last_spoken_at) < cooldown:
                return ButlerDecision("silent", reason="cooldown")
            last_seen = self._seen_keys.get(trigger.key)
            if last_seen is not None and (now - last_seen) < cooldown:
                return ButlerDecision("silent", reason="duplicate_suggestion")

        template = _LOCAL_TEMPLATES.get(trigger.kind)
        message = (
            template.format(label=trigger.label.strip() or "task")
            if template
            else trigger.label.strip()
        )
        self._last_spoken_at = now
        self._seen_keys[trigger.key] = now

        # Routine mode: execute ONLY pre-approved, low-risk saved routines.
        if autonomy == "routine" and trigger.low_risk_action:
            saved = set(cfg.get("saved_routines") or [])
            if trigger.low_risk_action in saved:
                return ButlerDecision(
                    "run_routine",
                    message=message,
                    needs_gemini=False,
                    reason="approved_routine",
                )

        if trigger.user_set:
            return ButlerDecision(
                "speak_reminder",
                message=message,
                needs_gemini=False,
                reason="user_reminder",
            )

        return ButlerDecision(
            "suggest",
            message=message,
            needs_gemini=bool(trigger.needs_reasoning),
            reason="local_trigger",
        )
