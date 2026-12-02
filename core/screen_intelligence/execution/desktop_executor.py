"""Non-intrusive desktop execution via UIA patterns and Win32 message fallback."""

from __future__ import annotations

import os
from typing import Any

from core.screen_intelligence.models import ActionResult, UIElement

_IS_WINDOWS = os.name == "nt"


def probe_virtual_desktop_support() -> tuple[bool, str]:
    """Probe at runtime whether Windows Virtual Desktop COM interfaces are available.

    Treats virtual desktop isolation as experimental and degrades gracefully.
    """
    if not _IS_WINDOWS:
        return False, "Virtual desktops are only probed on Windows."
    try:
        import comtypes  # noqa: F401
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CLASSES_ROOT,
            r"CLSID\{AA509086-5CA9-4C25-8F95-589D3C07B48A}",
        ):
            return True, "IVirtualDesktopManager CLSID registered."
    except Exception as exc:
        return False, f"Virtual desktop COM interface unavailable: {exc}"


class DesktopExecutor:
    """Execute desktop actions without cursor or focus using UIA patterns first."""

    @staticmethod
    def _find_uia_wrapper(element: UIElement) -> Any | None:
        if not _IS_WINDOWS or not element.hwnd:
            return None
        try:
            from pywinauto import Desktop
        except ImportError:
            return None

        try:
            win = Desktop(backend="uia").window(handle=element.hwnd)
            if element.automation_id:
                matches = win.descendants(auto_id=element.automation_id)
                if matches:
                    return matches[0]
            if element.name and element.control_type:
                matches = win.descendants(
                    title=element.name,
                    control_type=element.control_type,
                )
                if matches:
                    return matches[0]
            if element.name:
                matches = win.descendants(title=element.name)
                if matches:
                    return matches[0]
        except Exception:
            return None
        return None

    def click_element(self, element: UIElement) -> ActionResult:
        """Click/activate via UIA InvokePattern, TogglePattern, SelectionItemPattern, or ExpandCollapse."""
        if not _IS_WINDOWS:
            return ActionResult(
                ok=False,
                channel="uia_pattern",
                error="Windows UIA execution is not available on this OS.",
                requires_physical_input=True,
            )

        wrapper = self._find_uia_wrapper(element)
        if wrapper is not None:
            try:
                if getattr(wrapper, "iface_invoke", None) is not None:
                    wrapper.iface_invoke.Invoke()
                    return ActionResult(ok=True, channel="uia_invoke", detail=f"Invoked '{element.name}'")
                if getattr(wrapper, "iface_toggle", None) is not None:
                    wrapper.iface_toggle.Toggle()
                    return ActionResult(ok=True, channel="uia_toggle", detail=f"Toggled '{element.name}'")
                if getattr(wrapper, "iface_selection_item", None) is not None:
                    wrapper.iface_selection_item.Select()
                    return ActionResult(ok=True, channel="uia_select", detail=f"Selected '{element.name}'")
                if getattr(wrapper, "iface_expand_collapse", None) is not None:
                    wrapper.iface_expand_collapse.Expand()
                    return ActionResult(ok=True, channel="uia_expand", detail=f"Expanded '{element.name}'")
            except Exception as exc:
                return ActionResult(
                    ok=False,
                    channel="uia_pattern",
                    error=f"UIA pattern failed: {exc}",
                    requires_physical_input=True,
                )

        # Classic Win32 PostMessage fallback (only when hwnd & bounds exist)
        if element.hwnd and element.bounds is not None:
            ok, msg = self._post_click_win32(element.hwnd, element.bounds.center)
            if ok:
                return ActionResult(ok=True, channel="win32_postmessage", detail=msg)

        return ActionResult(
            ok=False,
            channel="uia_pattern",
            error=f"No non-intrusive pattern available for '{element.name}'.",
            requires_physical_input=True,
        )

    def set_text(self, element: UIElement, text: str) -> ActionResult:
        """Set text via UIA ValuePattern.SetValue without stealing focus."""
        if not _IS_WINDOWS:
            return ActionResult(
                ok=False,
                channel="uia_value",
                error="Windows UIA ValuePattern is not available on this OS.",
                requires_physical_input=True,
            )

        wrapper = self._find_uia_wrapper(element)
        if wrapper is not None:
            try:
                iface_val = getattr(wrapper, "iface_value", None)
                if iface_val is not None:
                    iface_val.SetValue(str(text))
                    return ActionResult(
                        ok=True,
                        channel="uia_value_pattern",
                        detail=f"SetValue on '{element.name}'",
                    )
            except Exception as exc:
                return ActionResult(
                    ok=False,
                    channel="uia_value_pattern",
                    error=f"ValuePattern.SetValue failed: {exc}",
                    requires_physical_input=True,
                )

        return ActionResult(
            ok=False,
            channel="uia_value_pattern",
            error=f"Element '{element.name}' does not expose UIA ValuePattern.",
            requires_physical_input=True,
        )

    def scroll(self, element: UIElement | None, direction: str, amount: int = 3) -> ActionResult:
        """Scroll via UIA ScrollPattern when supported."""
        if not _IS_WINDOWS or element is None:
            return ActionResult(
                ok=False,
                channel="uia_scroll",
                error="UIA scroll target unavailable.",
                requires_physical_input=True,
            )
        wrapper = self._find_uia_wrapper(element)
        if wrapper is not None:
            try:
                iface_scroll = getattr(wrapper, "iface_scroll", None)
                if iface_scroll is not None:
                    # 0=LargeDecrement, 1=SmallDecrement, 2=NoAmount, 3=LargeIncrement, 4=SmallIncrement
                    d = direction.strip().lower()
                    if d == "up":
                        iface_scroll.Scroll(2, 1)
                    elif d == "down":
                        iface_scroll.Scroll(2, 4)
                    elif d == "left":
                        iface_scroll.Scroll(1, 2)
                    elif d == "right":
                        iface_scroll.Scroll(4, 2)
                    else:
                        return ActionResult(ok=False, channel="uia_scroll", error=f"Invalid direction: {direction}")
                    return ActionResult(ok=True, channel="uia_scroll", detail=f"Scrolled {d}")
            except Exception as exc:
                return ActionResult(
                    ok=False,
                    channel="uia_scroll",
                    error=str(exc),
                    requires_physical_input=True,
                )
        return ActionResult(
            ok=False,
            channel="uia_scroll",
            error="UIA ScrollPattern not supported on target.",
            requires_physical_input=True,
        )

    @staticmethod
    def _post_click_win32(hwnd: int, point: tuple[int, int]) -> tuple[bool, str]:
        """Fallback PostMessage click for classic Win32 controls only."""
        try:
            import win32api
            import win32con
            import win32gui

            cls = (win32gui.GetClassName(hwnd) or "").lower()
            # Do not rely on PostMessage for modern Chromium/Electron/UWP/Qt surfaces
            if any(m in cls for m in ("chrome", "edge", "mozilla", "applicationframe", "qt")):
                return False, "Modern app surface requires UIA or arbiter."
            cx, cy = win32gui.ScreenToClient(hwnd, point)
            lparam = win32api.MAKELONG(cx, cy)
            win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
            win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
            return True, f"Posted Win32 click to hwnd={hwnd}"
        except Exception as exc:
            return False, str(exc)
