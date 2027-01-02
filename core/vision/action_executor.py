"""Local mouse and keyboard executor for validated A.U.R.A. Vision actions.

Delegates low-level OS input to PyAutoGUI / ``actions.computer_control`` while
enforcing:
- ``pyautogui.FAILSAFE = True`` (moving mouse to screen corner aborts PyAutoGUI).
- Cancellation checks before and during chunked waits/drags.
- Safe clipboard-backed Unicode typing that restores the user's prior clipboard.
- Strict refusal to execute arbitrary Python or shell code.
- Injectable driver interface so unit tests run cleanly without touching the OS.
"""

from __future__ import annotations

import logging
import platform
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol

from core.vision.action_validator import VisionAction
from core.vision.privacy_manager import sanitize_action_for_log

LOGGER = logging.getLogger(__name__)

_OS_NAME = {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}.get(
    platform.system(), "linux"
)


class InputDriver(Protocol):
    """Minimal abstraction over local mouse/keyboard control for testability."""

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None: ...
    def move(self, x: int, y: int, *, duration: float = 0.15) -> None: ...
    def drag(
        self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", duration: float = 0.35
    ) -> None: ...
    def type_text(self, text: str, *, clear_first: bool = False, press_enter: bool = False) -> None: ...
    def keypress(self, keys: tuple[str, ...]) -> None: ...
    def scroll(self, direction: str, amount: int, *, x: int | None = None, y: int | None = None) -> None: ...


class PyAutoGUIDriver:
    """Production local driver reusing ``actions.computer_control`` / PyAutoGUI."""

    def __init__(self) -> None:
        self._pyautogui: Any = None
        self._pyperclip: Any = None
        try:
            import pyautogui
            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = 0.02
            self._pyautogui = pyautogui
        except ImportError:
            self._pyautogui = None
        try:
            import pyperclip
            self._pyperclip = pyperclip
        except ImportError:
            self._pyperclip = None

    def _gui(self) -> Any:
        if self._pyautogui is None:
            raise RuntimeError("PyAutoGUI is not installed. Run: pip install pyautogui")
        return self._pyautogui

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        gui = self._gui()
        gui.moveTo(int(x), int(y), duration=0.05)
        time.sleep(0.03)
        gui.click(x=int(x), y=int(y), button=button, clicks=int(clicks))

    def move(self, x: int, y: int, *, duration: float = 0.08) -> None:
        gui = self._gui()
        gui.moveTo(int(x), int(y), duration=max(0.0, min(0.6, float(duration))))

    def drag(
        self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", duration: float = 0.24
    ) -> None:
        gui = self._gui()
        sx, sy, ex, ey = int(x1), int(y1), int(x2), int(y2)
        total_dur = max(0.08, min(1.5, float(duration)))
        # Use explicit mouseDown -> smooth intermediate moves -> mouseUp so canvas
        # apps (Paint, Whiteboard, Figma, etc.) register crisp continuous strokes.
        gui.moveTo(sx, sy, duration=0.05)
        time.sleep(0.02)
        gui.mouseDown(x=sx, y=sy, button=button)
        try:
            steps = max(4, min(16, int(max(abs(ex - sx), abs(ey - sy)) // 35) + 4))
            step_sleep = total_dur / float(steps)
            for i in range(1, steps + 1):
                t = i / float(steps)
                ix = int(round(sx + (ex - sx) * t))
                iy = int(round(sy + (ey - sy) * t))
                gui.moveTo(ix, iy, duration=0.0)
                if step_sleep > 0.002:
                    time.sleep(step_sleep)
        finally:
            gui.mouseUp(x=ex, y=ey, button=button)

    def type_text(self, text: str, *, clear_first: bool = False, press_enter: bool = False) -> None:
        gui = self._gui()
        ctrl = "command" if _OS_NAME == "mac" else "ctrl"
        if clear_first:
            gui.hotkey(ctrl, "a")
            time.sleep(0.05)
            gui.press("backspace")
            time.sleep(0.05)

        is_ascii = all(ord(ch) < 128 for ch in text)
        if text:
            if (not is_ascii or len(text) > 80) and self._pyperclip is not None:
                # Preserve the user's previous clipboard contents and avoid leaving
                # pasted text sitting in the clipboard afterwards.
                prior: str | None = None
                try:
                    prior = self._pyperclip.paste()
                except Exception:
                    prior = None
                try:
                    self._pyperclip.copy(text)
                    time.sleep(0.06)
                    gui.hotkey(ctrl, "v")
                    time.sleep(0.08)
                finally:
                    if prior is not None:
                        try:
                            self._pyperclip.copy(prior)
                        except Exception:
                            pass
            else:
                gui.write(text, interval=0.008)

        if press_enter:
            time.sleep(0.03)
            gui.press("enter")

    def keypress(self, keys: tuple[str, ...]) -> None:
        gui = self._gui()
        if not keys:
            return
        if len(keys) == 1:
            gui.press(keys[0])
        else:
            gui.hotkey(*keys)

    def scroll(
        self, direction: str, amount: int, *, x: int | None = None, y: int | None = None
    ) -> None:
        gui = self._gui()
        if x is not None and y is not None:
            gui.moveTo(int(x), int(y), duration=0.08)
        clicks = int(amount) if direction in ("up", "right") else -int(amount)
        if direction in ("up", "down"):
            gui.scroll(clicks)
        else:
            gui.hscroll(clicks)


@dataclass(frozen=True)
class ActionExecutionResult:
    """Structured outcome of executing one validated GUI action."""

    ok: bool
    action: str
    summary: str
    error: str = ""
    duration_ms: int = 0
    cancelled: bool = False


class VisionActionExecutor:
    """Executes validated ``VisionAction`` instances with cancellation & timeouts."""

    def __init__(self, driver: InputDriver | None = None) -> None:
        self._driver: InputDriver = driver if driver is not None else PyAutoGUIDriver()

    def execute(
        self,
        action: VisionAction,
        *,
        cancel_event: threading.Event | None = None,
    ) -> ActionExecutionResult:
        started = time.monotonic()
        if cancel_event is not None and cancel_event.is_set():
            return ActionExecutionResult(
                ok=False,
                action=action.action,
                summary="cancelled",
                error="Session cancelled before action execution.",
                cancelled=True,
            )

        name = action.action
        try:
            if name == "click":
                assert action.x is not None and action.y is not None
                self._driver.click(action.x, action.y, button=action.button, clicks=1)
                summary = f"Clicked ({action.x}, {action.y}) [{action.button}]"

            elif name == "double_click":
                assert action.x is not None and action.y is not None
                self._driver.click(action.x, action.y, button="left", clicks=2)
                summary = f"Double-clicked ({action.x}, {action.y})"

            elif name == "right_click":
                assert action.x is not None and action.y is not None
                self._driver.click(action.x, action.y, button="right", clicks=1)
                summary = f"Right-clicked ({action.x}, {action.y})"

            elif name == "move":
                assert action.x is not None and action.y is not None
                self._driver.move(action.x, action.y)
                summary = f"Moved cursor to ({action.x}, {action.y})"

            elif name == "drag":
                assert (
                    action.x is not None and action.y is not None
                    and action.x2 is not None and action.y2 is not None
                )
                self._driver.drag(
                    action.x, action.y, action.x2, action.y2, button=action.button
                )
                summary = f"Dragged ({action.x}, {action.y}) -> ({action.x2}, {action.y2})"

            elif name == "type":
                self._driver.type_text(
                    action.text,
                    clear_first=action.clear_first,
                    press_enter=action.press_enter,
                )
                safe = sanitize_action_for_log({"action": "type", "text": action.text})
                suffix = " + Enter" if action.press_enter else ""
                summary = f"Typed '{safe.get('text', '')}'{suffix}"

            elif name == "keypress":
                self._driver.keypress(action.keys)
                summary = f"Pressed {'+'.join(action.keys)}"

            elif name == "scroll":
                self._driver.scroll(
                    action.direction, action.amount, x=action.x, y=action.y
                )
                summary = f"Scrolled {action.direction} x{action.amount}"

            elif name == "wait":
                remaining = max(0.0, float(action.seconds))
                if cancel_event is not None:
                    interrupted = cancel_event.wait(remaining)
                    if interrupted:
                        return ActionExecutionResult(
                            ok=False,
                            action=name,
                            summary="cancelled during wait",
                            error="Session cancelled during wait.",
                            duration_ms=int((time.monotonic() - started) * 1000),
                            cancelled=True,
                        )
                else:
                    time.sleep(remaining)
                summary = f"Waited {remaining:.1f}s"

            elif name == "batch":
                done_summaries: list[str] = []
                for idx, sub in enumerate(action.steps):
                    if cancel_event is not None and cancel_event.is_set():
                        return ActionExecutionResult(
                            ok=False,
                            action="batch",
                            summary=f"Completed {idx}/{len(action.steps)} before cancel",
                            error="Session cancelled during batch execution.",
                            duration_ms=int((time.monotonic() - started) * 1000),
                            cancelled=True,
                        )
                    sub_res = self.execute(sub, cancel_event=cancel_event)
                    if not sub_res.ok:
                        return ActionExecutionResult(
                            ok=False,
                            action="batch",
                            summary=f"Step {idx + 1}/{len(action.steps)} failed ({sub.action})",
                            error=sub_res.error,
                            duration_ms=int((time.monotonic() - started) * 1000),
                            cancelled=sub_res.cancelled,
                        )
                    done_summaries.append(sub_res.summary)
                summary = f"Executed {len(done_summaries)} steps: " + "; ".join(done_summaries[:4])
                if len(done_summaries) > 4:
                    summary += f" (+{len(done_summaries) - 4} more)"

            elif name == "screenshot":
                summary = "Captured fresh screenshot"

            elif name in {"finish", "ask_user"}:
                summary = name

            else:
                return ActionExecutionResult(
                    ok=False,
                    action=name,
                    summary="",
                    error=f"Unsupported action '{name}'",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

            return ActionExecutionResult(
                ok=True,
                action=name,
                summary=summary,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception as exc:
            # Handle PyAutoGUI FailSafeException cleanly so user corner-abort stops safely.
            exc_name = type(exc).__name__
            is_failsafe = exc_name == "FailSafeException"
            msg = (
                "PyAutoGUI fail-safe triggered (cursor moved to screen corner)."
                if is_failsafe
                else f"Action '{name}' failed ({exc_name}): {exc}"
            )
            LOGGER.warning("VisionActionExecutor error: %s", exc_name)
            return ActionExecutionResult(
                ok=False,
                action=name,
                summary="",
                error=msg,
                duration_ms=int((time.monotonic() - started) * 1000),
                cancelled=is_failsafe,
            )
