"""Tests for the BUADive Rust sidecar bridge, schema validation, and Butler layer."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from screen_agent.aura_engine import (
    AuraEngineClient,
    PROTOCOL_VERSION,
    validate_model_decision,
)
from screen_agent.butler import ButlerPolicy, ButlerTrigger


# ── Model decision validation (zero real quota) ──────────────────────────────


def test_validate_model_decision_accepts_done_and_allowed_steps():
    ok, out = validate_model_decision('{"done": "Calculated 6 times 7."}')
    assert ok is True
    assert json.loads(out)["done"] == "Calculated 6 times 7."

    ok2, out2 = validate_model_decision(
        '```json\n{"steps": [{"tool": "click", "args": {"id": "e3"}}]}\n```'
    )
    assert ok2 is True
    assert json.loads(out2)["steps"][0]["tool"] == "click"


def test_validate_model_decision_rejects_malformed_and_disallowed_tools():
    assert validate_model_decision("")[0] is False
    assert validate_model_decision("not json at all")[0] is False
    assert validate_model_decision('{"foo": "bar"}')[0] is False
    assert validate_model_decision('{"tool": "run_shell", "args": {"cmd": "rm -rf /"}}')[0] is False
    assert validate_model_decision('{"steps": [{"tool": "powershell", "args": {}}]}')[0] is False
    assert validate_model_decision('{"steps": [{"tool": "click", "args": "bad"}]}')[0] is False


def test_prompt_injection_in_model_response_cannot_invoke_shell():
    injected = '{"steps": [{"tool": "exec", "args": {"command": "whoami"}}]}'
    ok, reason = validate_model_decision(injected)
    assert ok is False
    assert "Disallowed tool" in reason


# ── Bridge message handling, confirmation gates & quota errors (fake engine) ─


def test_bridge_handles_model_request_quota_error_and_confirmation_deny():
    sent: list[dict] = []

    def fake_model(req: dict) -> dict:
        return {
            "error": {
                "code": "quota_exhausted",
                "message": "429 RESOURCE_EXHAUSTED",
                "retryable": True,
                "retry_after_s": 60,
            }
        }

    def fake_confirm(req: dict) -> bool:
        return False  # Always deny in this test

    client = AuraEngineClient(
        binary_path=Path("nonexistent-aura-engine.exe"),
        model_handler=fake_model,
        confirm_handler=fake_confirm,
    )
    client._write_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
    client._ensure_started = lambda: None  # type: ignore[method-assign]

    # Simulate Rust sending a model_request; dispatch thread sends model_error back.
    client._handle_message({
        "protocol": PROTOCOL_VERSION,
        "type": "model_request",
        "task_id": "t1",
        "data": {"request_id": "mr-1", "prompt": "open calc"},
    })
    # Wait briefly for daemon dispatch thread to record the request in sent.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not any(m.get("method") == "model_error" for m in sent):
        time.sleep(0.01)

    model_errs = [m for m in sent if m.get("method") == "model_error"]
    assert len(model_errs) == 1
    assert model_errs[0]["protocol"] == PROTOCOL_VERSION
    assert model_errs[0]["task_id"] == "t1"
    assert model_errs[0]["params"]["code"] == "quota_exhausted"
    assert client.model_calls_for_task("t1") == 1

    # Simulate Rust sending a confirmation_request; handler denies -> emits "deny".
    client._handle_message({
        "protocol": PROTOCOL_VERSION,
        "type": "confirmation_request",
        "task_id": "t1",
        "data": {"request_id": "cfm-1", "title": "Delete file", "target": "notes.txt", "reason": "destructive"},
    })
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not any(m.get("method") == "deny" for m in sent):
        time.sleep(0.01)
    assert any(m.get("method") == "deny" and m["params"]["request_id"] == "cfm-1" for m in sent)


def test_bridge_fail_pending_on_crash_does_not_replay():
    client = AuraEngineClient(binary_path=Path("nonexistent-aura-engine.exe"))
    ev = threading.Event()
    box: dict = {}
    client._pending["req-1"] = (ev, box)
    client._task_events["task-1"] = threading.Event()

    client._fail_all_pending("engine crashed")
    assert ev.is_set()
    assert box["ok"] is False
    assert box["error"]["code"] == "engine_exited"
    assert box["error"]["retryable"] is False
    assert client._task_events["task-1"].is_set()
    assert client._task_results["task-1"]["data"]["code"] == "engine_exited"


# ── Butler policy layer: autonomy, off switch, cooldowns, manners ────────────


def test_butler_autonomy_off_switch_and_manners():
    clock_val = [1000.0]
    cfg = {
        "enabled": True,
        "autonomy": "suggest",
        "cooldown_s": 300,
        "typing_quiet_s": 4.0,
        "suppress_fullscreen": True,
        "muted_triggers": [],
        "saved_routines": ["open_downloads"],
    }
    policy = ButlerPolicy(settings_loader=lambda: dict(cfg), clock=lambda: clock_val[0])

    trig = ButlerTrigger(
        kind="task_finished",
        key="export:1",
        label="export",
        low_risk_action="open_downloads",
    )

    # Suppress during fullscreen and typing.
    assert policy.evaluate(trig, user_typing=True, fullscreen=False).reason == "user_typing"
    assert policy.evaluate(trig, user_typing=False, fullscreen=True).reason == "fullscreen_active"

    # Suggest mode emits natural short wording with zero Gemini call.
    dec = policy.evaluate(trig, user_typing=False, fullscreen=False)
    assert dec.action == "suggest"
    assert dec.needs_gemini is False
    assert "export is finished" in dec.message

    # Cooldown suppresses immediate repeat.
    assert policy.evaluate(trig, user_typing=False, fullscreen=False).reason == "cooldown"

    # After cooldown, routine mode auto-runs only pre-approved low-risk actions.
    clock_val[0] += 400.0
    cfg["autonomy"] = "routine"
    assert policy.evaluate(trig, user_typing=False, fullscreen=False).action == "run_routine"

    # Unapproved routine stays a suggestion.
    clock_val[0] += 400.0
    unapproved = ButlerTrigger(
        kind="download_ready",
        key="dl:2",
        label="report.pdf",
        low_risk_action="unapproved_action",
    )
    assert policy.evaluate(unapproved, user_typing=False, fullscreen=False).action == "suggest"

    # Quiet mode suppresses suggestions but allows user-set reminders.
    clock_val[0] += 400.0
    cfg["autonomy"] = "quiet"
    assert policy.evaluate(trig, user_typing=False, fullscreen=False).reason == "quiet_mode"
    reminder = ButlerTrigger(kind="reminder_due", key="rem:1", label="Stand up", user_set=True)
    assert policy.evaluate(reminder, user_typing=True, fullscreen=True).action == "speak_reminder"

    # Off switch silences everything.
    cfg["enabled"] = False
    assert policy.evaluate(reminder, user_typing=False, fullscreen=False).reason == "butler_off"

    # One-tap dismiss blocks trigger for the session.
    cfg["enabled"] = True
    cfg["autonomy"] = "suggest"
    clock_val[0] += 400.0
    policy.dismiss("dl:3")
    dismissed = ButlerTrigger(kind="download_ready", key="dl:3", label="clip.mp4")
    assert policy.evaluate(dismissed, user_typing=False, fullscreen=False).reason == "dismissed"


# ── Three provider modes & theme color support ───────────────────────────────


def test_three_provider_modes_schema_and_validation(monkeypatch):
    from screen_agent import config as sa_config
    from screen_agent.fastpath import is_screen_agent_request

    saved: dict = {}
    monkeypatch.setattr(sa_config, "get_plugin_config", lambda ns: dict(saved))
    monkeypatch.setattr(sa_config, "save_plugin_config", lambda ns, vals: saved.update(vals))

    assert sa_config.PROVIDER_MODES == ("aura_gemini", "dedicated_gemini", "coding_agent")
    assert sa_config.CODING_AGENTS == ("antigravity", "claude", "codex")

    # Save each of the 3 provider modes cleanly.
    sa_config.save_settings({"provider_mode": "aura_gemini"})
    assert sa_config.get_settings()["provider_mode"] == "aura_gemini"

    sa_config.save_settings({
        "provider_mode": "dedicated_gemini",
        "dedicated_gemini_api_key": "fake-screen-only-key",
        "dedicated_gemini_model": "gemini-2.5-flash-lite",
    })
    got = sa_config.get_settings()
    assert got["provider_mode"] == "dedicated_gemini"
    assert got["dedicated_gemini_model"] == "gemini-2.5-flash-lite"

    sa_config.save_settings({
        "provider_mode": "coding_agent",
        "coding_agent": "claude",
        "reasoning_effort": "medium",
    })
    got2 = sa_config.get_settings()
    assert got2["provider_mode"] == "coding_agent"
    assert got2["coding_agent"] == "claude"
    assert got2["reasoning_effort"] == "medium"

    # Reject invalid provider mode or coding agent.
    with pytest.raises(ValueError):
        sa_config.save_settings({"provider_mode": "paid_unknown"})
    with pytest.raises(ValueError):
        sa_config.save_settings({"coding_agent": "unknown_cli"})

    # Settings UI section exposes password field & both action buttons.
    sec = sa_config.settings_section()
    by_key = {f["key"]: f for f in sec["fields"]}
    assert by_key["provider_mode"]["options"] == ["aura_gemini", "dedicated_gemini", "coding_agent"]
    assert by_key["coding_agent"]["options"] == ["antigravity", "claude", "codex"]
    assert by_key["dedicated_gemini_api_key"]["type"] == "password"
    assert len(sec["actions"]) == 2

    # Explicit screen control phrases route immediately.
    assert is_screen_agent_request("use screen control to open calculator and press 7")
    assert is_screen_agent_request("control my screen to scroll down")
    assert is_screen_agent_request("use buadive to inspect this window")


def test_dedicated_gemini_mode_rejects_missing_key_without_touching_main_key(monkeypatch):
    from screen_agent import aura_engine, config as sa_config

    monkeypatch.setattr(
        sa_config,
        "get_settings",
        lambda: {"provider_mode": "dedicated_gemini", "dedicated_gemini_api_key": "", "dedicated_gemini_model": "gemini-2.5-flash"},
    )
    reply = aura_engine._default_model_handler({"prompt": "open notepad", "task_id": "t-ded"})
    assert "error" in reply
    assert reply["error"]["code"] == "missing_api_key"
    assert aura_engine.get_aura_ui_color().startswith("#")


def test_default_backend_is_rust_and_jsonl_allowed_and_cancel_fenced(monkeypatch):
    from screen_agent import config as sa_config

    monkeypatch.setattr(sa_config, "get_plugin_config", lambda ns: {})
    assert sa_config.get_settings()["backend"] == "rust"

    # Multi-record JSONL from BUADive passes validation; forbidden shell stays blocked.
    jsonl = '{"thought": "Clicking 7"}\n{"tool": "click", "args": {"id": "e4"}}'
    ok, _ = validate_model_decision(jsonl)
    assert ok is True
    assert validate_model_decision('{"tool": "powershell", "args": {"cmd": "dir"}}')[0] is False

    # Cancel fencing drops late model_request and progress events for a cancelled task.
    sent: list[dict] = []
    hud: list[dict] = []
    client = AuraEngineClient(
        binary_path=Path("nonexistent-aura-engine.exe"),
        model_handler=lambda req: {"raw_text": '{"done": "should never fire"}'},
    )
    client._write_json = lambda payload: sent.append(payload)  # type: ignore[method-assign]
    client.set_hud_callback(lambda msg: hud.append(msg))
    client._active_task_id = "task-canceled"
    client.cancel("stop test")
    client._handle_message({
        "protocol": PROTOCOL_VERSION,
        "type": "model_request",
        "task_id": "task-canceled",
        "data": {"request_id": "mr-late", "prompt": "stale"},
    })
    client._handle_message({
        "protocol": PROTOCOL_VERSION,
        "type": "progress",
        "task_id": "task-canceled",
        "data": {"state": "running", "message": "should be dropped"},
    })
    time.sleep(0.05)
    assert client.model_calls_for_task("task-canceled") == 0
    assert hud == []


def test_gemini_modes_share_pooled_client_json_mode_and_isolated_cooldowns(monkeypatch):
    from screen_agent import aura_engine, config as sa_config

    # Default effort matches BUADive Dive 5 (`none`).
    monkeypatch.setattr(sa_config, "get_plugin_config", lambda ns: {})
    assert sa_config.get_settings()["reasoning_effort"] == "none"

    # Reset pool state for deterministic isolation test.
    aura_engine._GEMINI_CLIENTS.clear()
    aura_engine._GEMINI_COOLDOWNS.clear()

    created_keys: list[str] = []
    calls: list[tuple[str, str, dict]] = []

    class FakeResp:
        text = '{"done": "ok"}'

    class FakeModels:
        def __init__(self, key: str):
            self._key = key

        def generate_content(self, *, model, contents, config):
            calls.append((self._key, model, {"mime": config.response_mime_type, "temp": config.temperature}))
            if self._key == "key-A" and model == "gemini-2.5-flash":
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return FakeResp()

    class FakeClient:
        def __init__(self, key: str):
            created_keys.append(key)
            self.models = FakeModels(key)

    # Key A hits 429 on gemini-2.5-flash -> falls back to gemini-2.5-flash-lite & cools down 2.5-flash ONLY for Key A.
    r1 = aura_engine._call_fast_gemini(
        ["click 7"],
        system_prompt="plan",
        api_key="key-A",
        model_name="gemini-2.5-flash",
        effort="none",
        client_factory=FakeClient,
    )
    assert r1["model_used"] == "gemini-2.5-flash-lite"

    # Second call on Key A reuses the pooled client AND skips cooled gemini-2.5-flash immediately.
    calls.clear()
    r2 = aura_engine._call_fast_gemini(
        ["click 8"],
        system_prompt="plan",
        api_key="key-A",
        model_name="gemini-2.5-flash",
        effort="none",
        client_factory=FakeClient,
    )
    assert r2["model_used"] == "gemini-2.5-flash-lite"
    assert [m for (_k, m, _c) in calls] == ["gemini-2.5-flash-lite"]
    assert calls[0][2]["mime"] == "application/json"
    assert calls[0][2]["temp"] == 0.0

    # Key B gets its OWN client and is NOT affected by Key A's 429 cooldown!
    r3 = aura_engine._call_fast_gemini(
        ["click 9"],
        system_prompt="plan",
        api_key="key-B",
        model_name="gemini-2.5-flash",
        effort="none",
        client_factory=FakeClient,
    )
    assert r3["model_used"] == "gemini-2.5-flash"
    assert created_keys == ["key-A", "key-B"]


def test_maximize_policy_and_friendly_screen_control_explanations():
    from core.window_control import explicit_maximize_requested
    from screen_agent.agent import _friendly_step_explanation

    assert explicit_maximize_requested("open chrome and maximize it") is True
    assert explicit_maximize_requested("maximise notepad") is True
    assert explicit_maximize_requested("open youtube in fullscreen") is True
    assert explicit_maximize_requested("open calculator") is False
    assert explicit_maximize_requested("open notepad and write hello") is False

    assert "Paused" in _friendly_step_explanation("", "paused")
    assert "Stopped" in _friendly_step_explanation("", "cancelled")
    assert "Thinking through the next step" in _friendly_step_explanation("Model turn 2", "running")
    assert "approval" in _friendly_step_explanation("Needs approval", "running").lower()
