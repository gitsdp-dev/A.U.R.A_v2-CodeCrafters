"""Platform-abstracted Accessibility (UIA) perception for desktop windows."""

from __future__ import annotations

import contextlib
import os
import re
import time
import uuid
from abc import ABC, abstractmethod
from typing import Any

from core.screen_intelligence.models import (
    Bounds,
    ResolutionSource,
    UIElement,
    UISnapshot,
)

_IS_WINDOWS = os.name == "nt"
_PASSWORD_HINT_RE = re.compile(
    r"\b(?:password|passcode|passphrase|pin\s+code|security\s+code|one.time\s+code|otp)\b",
    re.IGNORECASE,
)


@contextlib.contextmanager
def _com_scope():
    """Initialize COM for worker-thread UIA calls."""
    if not _IS_WINDOWS:
        yield
        return
    initialized = False
    try:
        import pythoncom

        pythoncom.CoInitialize()
        initialized = True
    except Exception:
        initialized = False
    try:
        yield
    finally:
        if initialized:
            try:
                import pythoncom

                pythoncom.CoUninitialize()
            except Exception:
                pass

_ROLE_MAP = {
    "Button": "button",
    "CheckBox": "checkbox",
    "ComboBox": "combobox",
    "Edit": "textbox",
    "Hyperlink": "link",
    "ListItem": "listitem",
    "MenuItem": "menuitem",
    "RadioButton": "radio",
    "Slider": "slider",
    "TabItem": "tab",
    "TreeItem": "treeitem",
    "Window": "window",
    "Dialog": "dialog",
    "Text": "text",
    "Document": "document",
    "ScrollBar": "scrollbar",
}


class AccessibilityBackend(ABC):
    """Abstract desktop accessibility backend."""

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if the platform accessibility backend is usable."""

    @abstractmethod
    def list_windows(self) -> list[dict[str, Any]]:
        """List visible top-level windows with handle, title, and process name."""

    @abstractmethod
    def snapshot(
        self,
        *,
        epoch: int,
        window_title: str = "",
        window_handle: int = 0,
        max_elements: int = 80,
        max_depth: int = 6,
    ) -> UISnapshot:
        """Capture a compact accessibility snapshot of the target or foreground window."""


class UnsupportedAccessibilityBackend(AccessibilityBackend):
    """Graceful fallback on non-Windows OSes or when UIA dependencies are missing."""

    def __init__(self, reason: str = "Desktop UIA is only supported on Windows.") -> None:
        self.reason = reason

    def is_available(self) -> bool:
        return False

    def list_windows(self) -> list[dict[str, Any]]:
        return []

    def snapshot(
        self,
        *,
        epoch: int,
        window_title: str = "",
        window_handle: int = 0,
        max_elements: int = 80,
        max_depth: int = 6,
    ) -> UISnapshot:
        return UISnapshot(
            snapshot_id=uuid.uuid4().hex[:12],
            epoch=epoch,
            source=ResolutionSource.UIA,
            metadata={"error": self.reason},
        )


class WindowsUIABackend(AccessibilityBackend):
    """Windows UI Automation backend powered by pywinauto + win32gui (no focus required)."""

    def __init__(self) -> None:
        self._app_cache: dict[int, dict[str, Any]] = {}

    def is_available(self) -> bool:
        if not _IS_WINDOWS:
            return False
        try:
            import pywinauto  # noqa: F401
            import win32gui  # noqa: F401
            return True
        except ImportError:
            return False

    def list_windows(self) -> list[dict[str, Any]]:
        if not self.is_available():
            return []
        import win32gui
        import win32process

        windows: list[dict[str, Any]] = []

        def _enum(hwnd: int, _extra: Any) -> bool:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return True
            rect = win32gui.GetWindowRect(hwnd)
            if rect[2] - rect[0] < 20 or rect[3] - rect[1] < 20:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            windows.append(
                {
                    "hwnd": hwnd,
                    "title": title,
                    "pid": pid,
                    "minimized": bool(win32gui.IsIconic(hwnd)),
                    "bounds": {
                        "x": rect[0],
                        "y": rect[1],
                        "width": rect[2] - rect[0],
                        "height": rect[3] - rect[1],
                    },
                }
            )
            return True

        win32gui.EnumWindows(_enum, None)
        return windows

    def _resolve_hwnd(self, window_title: str = "", window_handle: int = 0) -> int:
        import win32gui

        if window_handle and win32gui.IsWindow(window_handle):
            return window_handle
        if window_title:
            needle = window_title.strip().casefold()
            for win in self.list_windows():
                if needle in win["title"].casefold():
                    return int(win["hwnd"])
        return int(win32gui.GetForegroundWindow() or 0)

    def _app_meta(self, hwnd: int) -> dict[str, Any]:
        cached = self._app_cache.get(hwnd)
        if cached and time.monotonic() - cached["ts"] < 30.0:
            return cached
        import win32gui
        import win32process

        title = (win32gui.GetWindowText(hwnd) or "").strip()
        cls = (win32gui.GetClassName(hwnd) or "").strip()
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        app_name = cls or title
        try:
            import psutil

            app_name = psutil.Process(pid).name()
        except Exception:
            pass
        meta = {"app_name": app_name, "title": title, "class": cls, "pid": pid, "ts": time.monotonic()}
        self._app_cache[hwnd] = meta
        return meta

    def snapshot(
        self,
        *,
        epoch: int,
        window_title: str = "",
        window_handle: int = 0,
        max_elements: int = 80,
        max_depth: int = 6,
    ) -> UISnapshot:
        if not self.is_available():
            return UnsupportedAccessibilityBackend().snapshot(
                epoch=epoch,
                window_title=window_title,
                window_handle=window_handle,
            )

        import win32gui
        from pywinauto import Desktop

        hwnd = self._resolve_hwnd(window_title=window_title, window_handle=window_handle)
        if not hwnd:
            return UISnapshot(
                snapshot_id=uuid.uuid4().hex[:12],
                epoch=epoch,
                source=ResolutionSource.UIA,
                metadata={"error": "No matching window found."},
            )

        meta = self._app_meta(hwnd)
        is_min = bool(win32gui.IsIconic(hwnd))
        elements: list[UIElement] = []

        try:
            with _com_scope():
                wrapper = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
                queue: list[tuple[Any, int]] = [(wrapper, 0)]
                idx = 0
                visited = 0
                effective_depth = max(max_depth, 8)
                while queue and len(elements) < max_elements and visited < 500:
                    ctrl, depth = queue.pop(0)
                    visited += 1
                    if depth > effective_depth:
                        continue
                    try:
                        info = ctrl.element_info
                        raw_type = str(getattr(info, "control_type", "") or "")
                        role = _ROLE_MAP.get(raw_type, raw_type.casefold() or "control")
                        name = " ".join(str(getattr(info, "name", "") or "").split())
                        auto_id = str(getattr(info, "automation_id", "") or "")
                        rect = getattr(info, "rectangle", None)
                        bounds = (
                            Bounds(
                                int(rect.left),
                                int(rect.top),
                                max(0, int(rect.right - rect.left)),
                                max(0, int(rect.bottom - rect.top)),
                            )
                            if rect is not None
                            else None
                        )
                        states: list[str] = []
                        try:
                            if not ctrl.is_enabled():
                                states.append("disabled")
                        except Exception:
                            pass
                        try:
                            if not ctrl.is_visible():
                                states.append("hidden")
                        except Exception:
                            pass
                        try:
                            if ctrl.has_keyboard_focus():
                                states.append("focused")
                        except Exception:
                            pass
                        is_password = False
                        try:
                            is_password = bool(getattr(info, "is_password", False))
                        except Exception:
                            pass
                        if not is_password and _PASSWORD_HINT_RE.search(f"{name} {auto_id}"):
                            is_password = True
                        if is_password:
                            role = "password"
                        value = ""
                        patterns: list[str] = []
                        try:
                            iface_val = getattr(ctrl, "iface_value", None)
                            if iface_val is not None:
                                patterns.append("Value")
                                if not is_password:
                                    value = str(iface_val.CurrentValue or "")
                        except Exception:
                            pass
                        for pat_attr, pat_name in (
                            ("iface_invoke", "Invoke"),
                            ("iface_toggle", "Toggle"),
                            ("iface_selection_item", "SelectionItem"),
                            ("iface_expand_collapse", "ExpandCollapse"),
                            ("iface_scroll", "Scroll"),
                        ):
                            try:
                                if getattr(ctrl, pat_attr, None) is not None:
                                    patterns.append(pat_name)
                            except Exception:
                                pass

                        if depth > 0 and (name or auto_id or patterns or "focused" in states) and "hidden" not in states:
                            idx += 1
                            elements.append(
                                UIElement(
                                    ref_id=f"uia_{epoch}_{idx}",
                                    role=role,
                                    name=name or auto_id or role,
                                    state=tuple(states),
                                    bounds=bounds,
                                    value=value,
                                    source=ResolutionSource.UIA,
                                    patterns=tuple(patterns),
                                    automation_id=auto_id,
                                    control_type=raw_type,
                                    hwnd=hwnd,
                                    confidence=1.0,
                                )
                            )
                        if depth < effective_depth:
                            for child in ctrl.children():
                                queue.append((child, depth + 1))
                    except Exception:
                        continue
        except Exception as exc:
            return UISnapshot(
                snapshot_id=uuid.uuid4().hex[:12],
                epoch=epoch,
                source=ResolutionSource.UIA,
                app_name=meta["app_name"],
                window_title=meta["title"],
                window_handle=hwnd,
                is_minimized=is_min,
                metadata={"error": str(exc)},
            )

        return UISnapshot(
            snapshot_id=uuid.uuid4().hex[:12],
            epoch=epoch,
            source=ResolutionSource.UIA,
            app_name=meta["app_name"],
            window_title=meta["title"],
            window_handle=hwnd,
            elements=elements,
            is_minimized=is_min,
        )


def get_accessibility_backend() -> AccessibilityBackend:
    """Return the platform-appropriate accessibility backend."""
    if _IS_WINDOWS:
        backend = WindowsUIABackend()
        if backend.is_available():
            return backend
        return UnsupportedAccessibilityBackend("pywinauto/win32gui not available.")
    return UnsupportedAccessibilityBackend()
