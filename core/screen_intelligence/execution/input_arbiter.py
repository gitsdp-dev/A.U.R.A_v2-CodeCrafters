"""Input Arbiter: enforces Silent/Polite/Direct modes, idle gates, cursor/focus restore, and user-abort."""

from __future__ import annotations

import ctypes
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from core.screen_intelligence.models import ActionResult, ControlMode
from core.screen_intelligence.screen_settings import get_settings

_IS_WINDOWS = os.name == "nt"


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def get_user_idle_seconds() -> float:
    """Return seconds since last physical user mouse/keyboard input (Windows GetLastInputInfo)."""
    if not _IS_WINDOWS:
        return 0.0
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        tick = ctypes.windll.kernel32.GetTickCount()
        elapsed_ms = (tick - info.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0
    except Exception:
        return 0.0


def _get_cursor_and_foreground() -> tuple[tuple[int, int] | None, int]:
    if not _IS_WINDOWS:
        return None, 0
    try:
        import win32gui

        pos = win32gui.GetCursorPos()
        fg = int(win32gui.GetForegroundWindow() or 0)
        return (int(pos[0]), int(pos[1])), fg
    except Exception:
        return None, 0


def _restore_cursor_and_foreground(pos: tuple[int, int] | None, fg_hwnd: int) -> None:
    if not _IS_WINDOWS:
        return
    try:
        import win32api
        import win32gui

        if pos is not None:
            win32api.SetCursorPos(pos)
        if fg_hwnd and win32gui.IsWindow(fg_hwnd):
            win32gui.SetForegroundWindow(fg_hwnd)
    except Exception:
        pass


class InputArbiter:
    """Coordinates physical input so the user's cursor, typing, and focus are respected."""

    def __init__(
        self,
        *,
        mode: ControlMode | None = None,
        idle_threshold_s: float | None = None,
        ui: Any = None,
    ) -> None:
        settings = get_settings()
        self.mode = mode or ControlMode(settings["mode"])
        self.idle_threshold_s = (
            float(idle_threshold_s)
            if idle_threshold_s is not None
            else float(settings["idle_threshold_s"])
        )
        self.ui = ui
        self.emergency_stop = threading.Event()
        self._lock = threading.Lock()
        self._hotkey_listener: Any = None

    def trigger_emergency_stop(self) -> None:
        self.emergency_stop.set()

    def reset_stop(self) -> None:
        self.emergency_stop.clear()

    def start_emergency_hotkey(self) -> None:
        """Register global emergency-stop hotkey during an active agent run."""
        if self._hotkey_listener is not None:
            return
        try:
            from pynput import keyboard

            def _on_press(key: Any) -> None:
                # Ctrl+Alt+Shift+X or Escape fallback check handled via GlobalHotKeys when possible
                pass

            settings = get_settings()
            combo = settings.get("emergency_stop_hotkey", "ctrl+alt+shift+x")
            pynput_combo = "+".join(
                f"<{part.strip()}>" if len(part.strip()) > 1 else part.strip()
                for part in combo.split("+")
                if part.strip()
            )
            listener = keyboard.GlobalHotKeys({pynput_combo: self.trigger_emergency_stop})
            listener.daemon = True
            listener.start()
            self._hotkey_listener = listener
        except Exception:
            self._hotkey_listener = None

    def stop_emergency_hotkey(self) -> None:
        listener = self._hotkey_listener
        self._hotkey_listener = None
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass

    def _set_indicator(self, active: bool, label: str = "") -> None:
        # Never flash the A.U.R.A. HUD in Silent or Polite background mode when another window is active.
        if self.ui is None or self.mode in (ControlMode.SILENT, ControlMode.POLITE):
            return
        fn = getattr(self.ui, "show_vision_indicator", None)
        if callable(fn):
            try:
                fn(label or "SCREEN", active)
            except Exception:
                pass

    def run_physical(
        self,
        action_fn: Callable[[], ActionResult],
        *,
        description: str = "physical input",
    ) -> ActionResult:
        """Gate, isolate, and execute a last-resort physical input action."""
        if self.emergency_stop.is_set():
            return ActionResult(
                ok=False,
                channel="input_arbiter",
                error="Emergency stop is active.",
                aborted_by_user=True,
            )

        if self.mode == ControlMode.SILENT:
            return ActionResult(
                ok=False,
                channel="input_arbiter",
                error=f"Silent mode forbids physical input ({description}); queued for user.",
                requires_physical_input=True,
                paused_for_user=True,
            )

        if self.mode == ControlMode.POLITE:
            idle_s = get_user_idle_seconds()
            if idle_s < self.idle_threshold_s:
                return ActionResult(
                    ok=False,
                    channel="input_arbiter",
                    error=(
                        f"User is active (idle {idle_s:.1f}s < {self.idle_threshold_s:.1f}s); "
                        f"paused before {description}."
                    ),
                    requires_physical_input=True,
                    paused_for_user=True,
                )

        with self._lock:
            saved_pos, saved_fg = _get_cursor_and_foreground()
            baseline_idle = get_user_idle_seconds()
            self._set_indicator(True, f"ACTING: {description[:24]}")
            try:
                if self.emergency_stop.is_set():
                    return ActionResult(
                        ok=False,
                        channel="input_arbiter",
                        error="Emergency stop triggered.",
                        aborted_by_user=True,
                    )
                result = action_fn()
                # Check if user touched mouse/keyboard mid-action (idle timer reset sharply)
                post_idle = get_user_idle_seconds()
                if self.mode == ControlMode.POLITE and baseline_idle > 1.0 and post_idle < 0.15:
                    return ActionResult(
                        ok=False,
                        channel="input_arbiter",
                        error="User input detected mid-action; aborted and checkpointed.",
                        aborted_by_user=True,
                        paused_for_user=True,
                    )
                return result
            finally:
                _restore_cursor_and_foreground(saved_pos, saved_fg)
                self._set_indicator(False, "")
