"""Perception layer for Screen Intelligence (accessibility-first, pixels last)."""

from __future__ import annotations

from core.screen_intelligence.perception.accessibility import (
    AccessibilityBackend,
    WindowsUIABackend,
    get_accessibility_backend,
)
from core.screen_intelligence.perception.dom_inspector import DOMInspector
from core.screen_intelligence.perception.screen_capture import (
    CapturedFrame,
    ScreenCaptureService,
)

__all__ = [
    "AccessibilityBackend",
    "CapturedFrame",
    "DOMInspector",
    "ScreenCaptureService",
    "WindowsUIABackend",
    "get_accessibility_backend",
]
