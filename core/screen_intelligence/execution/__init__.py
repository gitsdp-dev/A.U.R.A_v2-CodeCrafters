"""Execution layer for Screen Intelligence (non-intrusive channels first)."""

from __future__ import annotations

from core.screen_intelligence.execution.action_executor import ActionExecutor
from core.screen_intelligence.execution.browser_executor import BrowserExecutor
from core.screen_intelligence.execution.desktop_executor import (
    DesktopExecutor,
    probe_virtual_desktop_support,
)
from core.screen_intelligence.execution.input_arbiter import InputArbiter

__all__ = [
    "ActionExecutor",
    "BrowserExecutor",
    "DesktopExecutor",
    "InputArbiter",
    "probe_virtual_desktop_support",
]
