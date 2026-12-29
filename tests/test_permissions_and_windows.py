"""Tests for universal Vision routing, taskbar window restore, and spoken permissions."""

from __future__ import annotations

import os
import threading
from unittest.mock import patch

import pytest

from core import confirm
from core.confirmation import (
    ConfirmationBroker,
    ConfirmationDecision,
    ConfirmationDialog,
    ConfirmationPlan,
    RiskLevel,
)
from core.vision.intents import match_computer_use_intent
from core.vision.task_loop import extract_target_app
from core.window_control import bring_app_to_front


@pytest.mark.parametrize(
    "command,expected_app",
    [
        ("open Spotify and play my favourite playlist", "Spotify"),
        ("open Chrome and search for Python documentation", "Chrome"),
        ("launch Discord and go to the general channel", "Discord"),
        ("Open VS Code, inspect the error and help me fix it", "VS Code"),
        ("switch to Photoshop and remove the background", "Photoshop"),
        ("bring up File Explorer and organize these files", "File Explorer"),
        ("maximize Edge and navigate to GitHub", "Edge"),
        ("restore Notepad to type notes", "Notepad"),
        ("in Slack, check my unread messages", "Slack"),
    ],
)
def test_universal_computer_use_intent_and_app_extraction(command: str, expected_app: str):
    assert match_computer_use_intent(command) is not None
    assert extract_target_app(command) == expected_app


def test_bring_app_to_front_restores_and_maximizes_minimized_window():
    with (
        patch("core.window_control._IS_WINDOWS", True),
        patch("core.window_control.find_windows", return_value=[(12345, "Discord - General", "Discord")]),
        patch("core.window_control.restore_and_focus_hwnd", return_value=True) as mock_restore,
    ):
        ok, msg = bring_app_to_front("Discord", maximize=True)
    assert ok is True
    assert "Restored and maximized" in msg
    assert "Discord" in msg
    mock_restore.assert_called_once_with(12345, maximize=True)


def test_computer_control_maximize_and_restore_window_actions():
    import actions.computer_control as cc

    with patch("core.window_control.bring_app_to_front", return_value=(True, "Restored and maximized window: Visual Studio Code")) as mock_bring:
        out = cc.computer_control({"action": "maximize_window", "title": "VS Code"})
    assert "Restored and maximized" in out
    mock_bring.assert_called_once_with("VS Code", maximize=True)


@pytest.mark.parametrize(
    "phrase,expected",
    [
        ("approve it", "approved"),
        ("yes approve it please", "approved"),
        ("go ahead and do it", "approved"),
        ("allow it", "approved"),
        ("you may proceed", "approved"),
        ("permission granted", "approved"),
        ("deny it", "denied"),
        ("don't do it", "denied"),
        ("no cancel it", "denied"),
        ("reject it", "denied"),
    ],
)
def test_core_confirm_accepts_natural_spoken_phrases(phrase: str, expected: str):
    confirm.bind(lambda _t, _d: None, lambda: None, lambda _m: None)
    confirm.request("test.key", "Delete old file", "Removes temp file", lambda: "ok", risk_level="high")
    result = confirm.try_resolve_voice(phrase, source="user_voice")
    assert result == expected


def test_broker_spoken_approval_denial_and_critical_protection(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert app is not None

    spoken: list[str] = []
    before_calls: list[str] = []
    broker = ConfirmationBroker(
        timeout=5.0,
        audit_path=tmp_path / "audit.jsonl",
        accent_provider=lambda: "#ff9224",
        speak_provider=spoken.append,
        before_present=lambda: before_calls.append("restored"),
    )

    plan = ConfirmationPlan(
        action_id="vision.test",
        title="Send message to team",
        summary="Send a reply in Discord.",
        risk_level=RiskLevel.MEDIUM,
    )
    decision_box: dict[str, ConfirmationDecision] = {}

    def _worker():
        decision_box["d"] = broker.request_confirmation(plan, timeout=5.0)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    import time

    # Pump Qt events until dialog appears
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        app.processEvents()
        if broker.has_pending():
            break
        time.sleep(0.01)

    assert broker.has_pending()
    assert before_calls == ["restored"]
    assert any("approve it" in s.lower() for s in spoken)

    # Speak natural approval phrase
    assert broker.try_resolve_voice("Sure, approve it", source="user_voice") == "approved"
    deadline = time.monotonic() + 2.0
    while t.is_alive() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    t.join(timeout=2.0)
    assert decision_box["d"] is ConfirmationDecision.APPROVE

    # Critical risk MUST ignore spoken approval
    crit_plan = ConfirmationPlan(
        action_id="sys.crit",
        title="Format drive",
        summary="Irreversible disk format.",
        risk_level=RiskLevel.CRITICAL,
    )
    crit_box: dict[str, ConfirmationDecision] = {}
    t2 = threading.Thread(target=lambda: crit_box.__setitem__("d", broker.request_confirmation(crit_plan, timeout=5.0)), daemon=True)
    t2.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        app.processEvents()
        if broker.has_pending():
            break
        time.sleep(0.01)
    assert broker.try_resolve_voice("approve it", source="user_voice") is None
    broker.shutdown()
    deadline = time.monotonic() + 2.0
    while t2.is_alive() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    t2.join(timeout=2.0)
    assert crit_box["d"] is ConfirmationDecision.DENY


def test_confirmation_dialog_uses_aura_hud_style_and_stays_on_top():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert app is not None

    plan = ConfirmationPlan(
        action_id="vision.click",
        title="Delete Backup",
        summary="Remove backup folder.",
        risk_level=RiskLevel.HIGH,
    )
    dlg = ConfirmationDialog(plan, accent="#ff9224")
    try:
        flags = dlg.windowFlags()
        assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
        assert bool(flags & Qt.WindowType.FramelessWindowHint)
        assert "border-radius: 0px" in dlg.styleSheet()
        assert dlg.approve_button.text().startswith("APPROVE")
        assert dlg.deny_button.text() == "DENY"
    finally:
        dlg.close()
        dlg.deleteLater()


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "click", "x": 100, "y": 100, "step_label": "Open Settings"},
        {"action": "click", "x": 100, "y": 100, "step_label": "Open Settings", "requires_confirmation": True},
        {"action": "click", "x": 200, "y": 100, "step_label": "Open Chrome"},
        {"action": "type", "text": "python documentation", "step_label": "Type search query", "requires_confirmation": True},
        {"action": "screenshot", "requires_confirmation": True},
        {"action": "scroll", "direction": "down", "amount": 4, "requires_confirmation": True},
    ],
)
def test_routine_actions_never_trigger_permission_popups(payload: dict):
    from core.vision.action_validator import validate_action

    act = validate_action(payload, screen_bounds=(0, 0, 1919, 1079))
    assert act.requires_confirmation is False


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "click", "x": 500, "y": 500, "step_label": "Commit changes in VS Code"},
        {"action": "type", "text": "git push origin main", "step_label": "Push code"},
        {"action": "click", "x": 600, "y": 400, "step_label": "Post video to YouTube"},
        {"action": "click", "x": 600, "y": 400, "step_label": "Post to Instagram"},
        {"action": "click", "x": 600, "y": 400, "step_label": "Publish video"},
        {"action": "click", "x": 600, "y": 400, "step_label": "Send email reply"},
        {"action": "click", "x": 600, "y": 400, "step_label": "Delete folder"},
        {"action": "click", "x": 600, "y": 400, "step_label": "Buy now"},
        {"action": "click", "x": 600, "y": 400, "step_label": "Disable firewall"},
    ],
)
def test_consequential_actions_always_require_permission(payload: dict):
    from core.vision.action_validator import validate_action

    act = validate_action(payload, screen_bounds=(0, 0, 1919, 1079))
    assert act.requires_confirmation is True


def test_default_vision_config_is_seamless_for_screen_and_file():
    from core.vision.models import VisionCapability
    from core.vision.permissions import VisionPermissionManager
    from memory.config_manager import get_vision_config

    cfg = get_vision_config()
    assert cfg["ask_every_time"] is False
    assert cfg["remember_for_session"] is True
    assert cfg["preview_before_send"] is False

    mgr = VisionPermissionManager(
        config_loader=lambda: {
            "screen_enabled": True,
            "file_enabled": True,
            "camera_enabled": True,
            "ask_every_time": False,
            "remember_for_session": True,
        },
        broker_provider=lambda: None,  # Must NOT even invoke broker for screen/file!
    )
    assert mgr.ensure_allowed(VisionCapability.SCREEN, source_label="Screen 1", task_label="computer_use") is True
    assert mgr.ensure_allowed(VisionCapability.FILE, source_label="notes.png", task_label="ocr") is True

