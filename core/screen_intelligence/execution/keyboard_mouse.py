"""Last-resort physical keyboard and mouse helpers (always gated by InputArbiter)."""

from __future__ import annotations

from core.screen_intelligence.execution.input_arbiter import InputArbiter
from core.screen_intelligence.models import ActionResult


class KeyboardMouseFallback:
    """Physical input fallback. Never called directly without InputArbiter."""

    def __init__(self, arbiter: InputArbiter) -> None:
        self.arbiter = arbiter

    def click_at(self, x: int, y: int) -> ActionResult:
        def _do() -> ActionResult:
            try:
                import pyautogui

                pyautogui.FAILSAFE = True
                pyautogui.click(int(x), int(y))
                return ActionResult(
                    ok=True,
                    channel="physical_mouse",
                    detail=f"Clicked ({x}, {y})",
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="physical_mouse", error=str(exc))

        return self.arbiter.run_physical(_do, description=f"click ({x},{y})")

    def type_text(self, text: str) -> ActionResult:
        def _do() -> ActionResult:
            try:
                import time
                import pyautogui

                pyautogui.FAILSAFE = True
                payload = str(text)
                if payload.isascii() and "\n" not in payload and len(payload) <= 80:
                    pyautogui.write(payload, interval=0.01)
                    channel = "physical_keyboard"
                else:
                    try:
                        import pyperclip

                        prev = pyperclip.paste()
                        try:
                            pyperclip.copy(payload)
                            time.sleep(0.04)
                            pyautogui.hotkey("ctrl", "v")
                            time.sleep(0.04)
                            channel = "physical_clipboard_paste"
                        finally:
                            try:
                                pyperclip.copy(prev)
                            except Exception:
                                pass
                    except Exception:
                        pyautogui.write(payload, interval=0.01)
                        channel = "physical_keyboard"
                return ActionResult(
                    ok=True,
                    channel=channel,
                    detail=f"Typed {len(payload)} chars",
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="physical_keyboard", error=str(exc))

        return self.arbiter.run_physical(_do, description="type text")

    def press_key(self, key: str) -> ActionResult:
        def _do() -> ActionResult:
            try:
                import pyautogui

                pyautogui.FAILSAFE = True
                parts = [p.strip().lower() for p in str(key).split("+") if p.strip()]
                if len(parts) > 1:
                    pyautogui.hotkey(*parts)
                elif parts:
                    pyautogui.press(parts[0])
                else:
                    return ActionResult(ok=False, channel="physical_keyboard", error="Empty key.")
                return ActionResult(
                    ok=True,
                    channel="physical_keyboard",
                    detail=f"Pressed '{key}'",
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="physical_keyboard", error=str(exc))

        return self.arbiter.run_physical(_do, description=f"key '{key}'")

    def scroll(self, direction: str, amount: int = 3) -> ActionResult:
        def _do() -> ActionResult:
            try:
                import pyautogui

                pyautogui.FAILSAFE = True
                clicks = max(1, int(amount)) * 120
                d = direction.strip().lower()
                if d == "up":
                    pyautogui.scroll(clicks)
                elif d == "down":
                    pyautogui.scroll(-clicks)
                elif d == "left":
                    pyautogui.hscroll(-clicks)
                elif d == "right":
                    pyautogui.hscroll(clicks)
                else:
                    return ActionResult(
                        ok=False,
                        channel="physical_mouse",
                        error=f"Invalid scroll direction: {direction}",
                    )
                return ActionResult(
                    ok=True,
                    channel="physical_mouse",
                    detail=f"Scrolled {d} ({amount})",
                )
            except Exception as exc:
                return ActionResult(ok=False, channel="physical_mouse", error=str(exc))

        return self.arbiter.run_physical(_do, description=f"scroll {direction}")
