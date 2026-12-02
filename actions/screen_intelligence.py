"""A.U.R.A. v2 structured Screen Intelligence tools for both Gemini and Local AI engines."""

from __future__ import annotations

import threading
from typing import Any

from core import outcome

_LOCK = threading.Lock()
_CONTROLLER: Any = None


def _get_controller(player: Any = None, speak: Any = None) -> Any:
    global _CONTROLLER
    with _LOCK:
        if _CONTROLLER is None:
            from core.screen_intelligence.learning import StrategyOptimizer, TaskRecorder
            from core.screen_intelligence.screen_settings import get_settings
            from core.screen_intelligence.task_controller import TaskController

            settings = get_settings()
            recorder = TaskRecorder() if settings.get("enable_learning", True) else None
            optimizer = StrategyOptimizer() if settings.get("enable_learning", True) else None
            _CONTROLLER = TaskController(
                recorder=recorder,
                optimizer=optimizer,
                ui=player,
                speak=speak,
            )
        else:
            if player is not None and _CONTROLLER.ui is None:
                _CONTROLLER.ui = player
            if speak is not None and _CONTROLLER.speak is None:
                _CONTROLLER.speak = speak
        return _CONTROLLER


def _observe(parameters: dict, player=None) -> str:
    ctrl = _get_controller(player)
    snap = ctrl.observe(
        target=str(parameters.get("target") or "auto"),
        window_title=str(parameters.get("window_title") or ""),
        url=str(parameters.get("url") or ""),
    )
    if snap.metadata.get("error"):
        return outcome.failed("observe", str(snap.metadata["error"]))
    return snap.to_compact_text(max_elements=40)


def _find_element(parameters: dict, player=None) -> str:
    ctrl = _get_controller(player)
    desc = str(parameters.get("description") or "").strip()
    if not desc:
        return outcome.failed("find_element", "Element description is required.")
    role_hint = str(parameters.get("role_hint") or "").strip()
    res = ctrl.find_element(desc, role_hint=role_hint)
    if res.candidate is None:
        return outcome.failed("find_element", res.reason)
    if res.ambiguous:
        opts = ", ".join(f"{c.element.ref_id}:{c.element.name}" for c in res.alternatives)
        return outcome.ask("find_element", f"{res.reason} Candidates: {opts}")
    if not res.auto_execute:
        return outcome.unverified(
            "find_element",
            res.reason,
            element_id=res.candidate.element.ref_id,
            confidence=res.candidate.confidence,
        )
    return outcome.done(
        "find_element",
        element_id=res.candidate.element.ref_id,
        name=res.candidate.element.name,
        role=res.candidate.element.role,
        confidence=res.candidate.confidence,
        source=res.source.value,
    )


def _click_element(parameters: dict, player=None, speak=None) -> str:
    ctrl = _get_controller(player, speak)
    eid = str(parameters.get("element_id") or "").strip()
    if not eid:
        return outcome.failed("click_element", "element_id is required.")
    return ctrl.click_element(eid)


def _type_text(parameters: dict, player=None) -> str:
    ctrl = _get_controller(player)
    text = str(parameters.get("text") or "")
    eid = str(parameters.get("element_id") or "").strip()
    clear_first = bool(parameters.get("clear_first", True))
    return ctrl.type_text(text, element_id=eid, clear_first=clear_first)


def _press_key(parameters: dict, player=None) -> str:
    ctrl = _get_controller(player)
    key = str(parameters.get("key") or "").strip()
    if not key:
        return outcome.failed("press_key", "key is required.")
    return ctrl.press_key(key)


def _scroll(parameters: dict, player=None) -> str:
    ctrl = _get_controller(player)
    direction = str(parameters.get("direction") or "down").strip()
    try:
        amount = int(parameters.get("amount", 3))
    except (TypeError, ValueError):
        amount = 3
    eid = str(parameters.get("element_id") or "").strip()
    return ctrl.scroll(direction, amount, element_id=eid)


def _wait_for_state(parameters: dict, player=None) -> str:
    ctrl = _get_controller(player)
    cond = parameters.get("condition")
    if not isinstance(cond, dict):
        return outcome.failed("wait_for_state", "condition must be an object.")
    try:
        timeout = float(parameters.get("timeout", 10.0))
    except (TypeError, ValueError):
        timeout = 10.0
    return ctrl.wait_for_state(cond, timeout=timeout)


def _verify_state(parameters: dict, player=None) -> str:
    ctrl = _get_controller(player)
    expected = parameters.get("expected_state")
    if not isinstance(expected, dict):
        return outcome.failed("verify_state", "expected_state must be an object.")
    return ctrl.verify_state(expected)


TOOLS = [
    {
        "name": "observe",
        "description": "Observe the active browser page or desktop window via accessibility/DOM and return compact element refs.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "target": {"type": "STRING", "description": "auto | browser | desktop"},
                "window_title": {"type": "STRING", "description": "Optional desktop window title"},
                "url": {"type": "STRING", "description": "Optional URL to open in isolated browser"},
            },
        },
        "handler": _observe,
    },
    {
        "name": "find_element",
        "description": "Resolve a UI element by description in the latest observation using structured-first confidence scoring.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "description": {"type": "STRING", "description": "Target element name or description"},
                "role_hint": {"type": "STRING", "description": "Optional role hint (button, textbox, link)"},
            },
            "required": ["description"],
        },
        "handler": _find_element,
    },
    {
        "name": "click_element",
        "description": "Click a fresh element_id from the latest observation without raw coordinates.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "element_id": {"type": "STRING", "description": "Element ref_id from observe()/find_element()"},
            },
            "required": ["element_id"],
        },
        "handler": _click_element,
    },
    {
        "name": "type_text",
        "description": "Type text into a verified focused or targeted element_id.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING", "description": "Text to enter"},
                "element_id": {"type": "STRING", "description": "Target element ref_id (optional if focused)"},
                "clear_first": {"type": "BOOLEAN", "description": "Clear existing text first (default true)"},
            },
            "required": ["text"],
        },
        "handler": _type_text,
    },
    {
        "name": "press_key",
        "description": "Press a key or keyboard shortcut (e.g. 'Enter', 'ctrl+s') on the active surface.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "key": {"type": "STRING", "description": "Key or shortcut"},
            },
            "required": ["key"],
        },
        "handler": _press_key,
    },
    {
        "name": "scroll",
        "description": "Scroll up, down, left, or right on the active page or element.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "direction": {"type": "STRING", "description": "up | down | left | right"},
                "amount": {"type": "INTEGER", "description": "Scroll amount (default 3)"},
                "element_id": {"type": "STRING", "description": "Optional scrollable container ref_id"},
            },
            "required": ["direction"],
        },
        "handler": _scroll,
    },
    {
        "name": "wait_for_state",
        "description": "Wait until a state-checkable condition (url_contains, title_contains, element_present, file_exists) is met.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "condition": {"type": "OBJECT", "description": "Condition map"},
                "timeout": {"type": "NUMBER", "description": "Timeout in seconds (default 10)"},
            },
            "required": ["condition"],
        },
        "handler": _wait_for_state,
    },
    {
        "name": "verify_state",
        "description": "Verify an expected state against a fresh observation or filesystem.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "expected_state": {"type": "OBJECT", "description": "Expected condition map"},
            },
            "required": ["expected_state"],
        },
        "handler": _verify_state,
    },
]
