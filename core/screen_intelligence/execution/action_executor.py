"""Unified ActionExecutor selecting the least intrusive channel per target."""

from __future__ import annotations

from core.screen_intelligence.execution.browser_executor import BrowserExecutor
from core.screen_intelligence.execution.desktop_executor import DesktopExecutor
from core.screen_intelligence.execution.input_arbiter import InputArbiter
from core.screen_intelligence.execution.keyboard_mouse import KeyboardMouseFallback
from core.screen_intelligence.models import ActionResult, ResolutionSource, UIElement


class ActionExecutor:
    """Dispatch actions in strict non-intrusive order: DOM -> UIA -> Win32 -> Arbiter physical."""

    def __init__(
        self,
        *,
        browser: BrowserExecutor | None = None,
        desktop: DesktopExecutor | None = None,
        arbiter: InputArbiter | None = None,
    ) -> None:
        self.browser = browser or BrowserExecutor()
        self.desktop = desktop or DesktopExecutor()
        self.arbiter = arbiter or InputArbiter()
        self.physical = KeyboardMouseFallback(self.arbiter)

    def click(self, element: UIElement) -> ActionResult:
        if element.source == ResolutionSource.DOM:
            res = self.browser.click_element(element)
            if res.ok or not res.requires_physical_input:
                return res
        if element.source == ResolutionSource.UIA:
            res = self.desktop.click_element(element)
            if res.ok or not res.requires_physical_input:
                return res
        if element.bounds is not None:
            cx, cy = element.bounds.center
            return self.physical.click_at(cx, cy)
        return ActionResult(
            ok=False,
            channel="action_executor",
            error=f"Cannot click '{element.name}': no selector, UIA pattern, or bounds.",
        )

    def type_text(self, element: UIElement, text: str, *, clear_first: bool = True) -> ActionResult:
        if element.source == ResolutionSource.DOM:
            return self.browser.type_into(element, text, clear_first=clear_first)
        if element.source == ResolutionSource.UIA:
            res = self.desktop.set_text(element, text)
            if res.ok or not res.requires_physical_input:
                return res
        if element.bounds is not None:
            cx, cy = element.bounds.center
            click_res = self.physical.click_at(cx, cy)
            if not click_res.ok:
                return click_res
            return self.physical.type_text(text)
        return ActionResult(
            ok=False,
            channel="action_executor",
            error=f"Cannot type into '{element.name}': no DOM selector, ValuePattern, or bounds.",
        )

    def press_key(self, key: str, *, target_source: ResolutionSource = ResolutionSource.UIA) -> ActionResult:
        if target_source == ResolutionSource.DOM and self.browser.is_open:
            return self.browser.press_key(key)
        return self.physical.press_key(key)

    def scroll(
        self,
        direction: str,
        amount: int = 3,
        *,
        element: UIElement | None = None,
        target_source: ResolutionSource = ResolutionSource.UIA,
    ) -> ActionResult:
        if target_source == ResolutionSource.DOM and self.browser.is_open:
            return self.browser.scroll(direction, amount)
        if element is not None and element.source == ResolutionSource.UIA:
            res = self.desktop.scroll(element, direction, amount)
            if res.ok or not res.requires_physical_input:
                return res
        return self.physical.scroll(direction, amount)
