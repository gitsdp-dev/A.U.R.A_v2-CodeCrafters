"""Automated tests for A.U.R.A. Vision universal autonomous computer-use engine.

All Gemini API calls and OS mouse/keyboard actions are mocked so tests consume
zero API quota and never touch the user's real desktop or write screenshot files.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import PIL.Image
import pytest

from core.action_loader import discover_actions
from core.vision.action_executor import VisionActionExecutor
from core.vision.action_validator import (
    ActionValidationError,
    VisionAction,
    validate_action,
)
from core.vision.image_processor import (
    CoordinateMapper,
    compute_frame_diff,
    process_screenshot,
)
from core.vision.intents import match_computer_use_intent, match_vision_intent
from core.vision.privacy_manager import (
    CLOUD_TRANSMISSION_DISCLOSURE,
    CloudVisionDisabledError,
    VisionPrivacyManager,
    redact_sensitive_text,
    sanitize_action_for_log,
)
from core.vision.session_manager import (
    SessionConflictError,
    SessionStatus,
    VisionSessionManager,
)
from core.vision.task_loop import VisionTaskLoop
from core.vision.task_memory import TaskMemory
from core.vision.verification import verify_task_completion
from core.vision.visual_agent import GeminiVisualAgent, VisualAgentError


def _make_image(width: int = 1920, height: int = 1080, color=(20, 40, 80)) -> PIL.Image.Image:
    return PIL.Image.new("RGB", (width, height), color)


def _make_image_with_box(
    width: int = 640,
    height: int = 360,
    bg=(20, 40, 80),
    box=(100, 100, 300, 220),
    box_color=(240, 200, 40),
) -> PIL.Image.Image:
    im = PIL.Image.new("RGB", (width, height), bg)
    patch_img = PIL.Image.new("RGB", (box[2] - box[0], box[3] - box[1]), box_color)
    im.paste(patch_img, (box[0], box[1]))
    return im


class _MockDriver:
    def __init__(self, *, fail_on: str = "") -> None:
        self.events: list[tuple] = []
        self.fail_on = fail_on

    def _maybe_fail(self, name: str) -> None:
        if self.fail_on == name:
            raise RuntimeError(f"Simulated {name} failure")

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self._maybe_fail("click")
        self.events.append(("click", x, y, button, clicks))

    def move(self, x: int, y: int, *, duration: float = 0.15) -> None:
        self._maybe_fail("move")
        self.events.append(("move", x, y))

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", duration: float = 0.35) -> None:
        self._maybe_fail("drag")
        self.events.append(("drag", x1, y1, x2, y2, button))

    def type_text(self, text: str, *, clear_first: bool = False, press_enter: bool = False) -> None:
        self._maybe_fail("type")
        self.events.append(("type", text, clear_first, press_enter))

    def keypress(self, keys: tuple[str, ...]) -> None:
        self._maybe_fail("keypress")
        self.events.append(("keypress", keys))

    def scroll(self, direction: str, amount: int, *, x: int | None = None, y: int | None = None) -> None:
        self._maybe_fail("scroll")
        self.events.append(("scroll", direction, amount, x, y))


# ── 1 & 2. RAM-only screenshot capture & buffer lifecycle ────────────────────

def test_frame_buffer_lifecycle_and_zeroing():
    raw = b"\xff\xd8\xff\xe0" + b"ABCDEFGH" * 20
    mgr = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True})
    buf = mgr.wrap_frame(raw, mime_type="image/jpeg")
    assert not buf.released
    assert buf.size_bytes == len(raw)
    assert buf.as_bytes() == raw
    stream = buf.as_stream()
    assert stream.read(4) == b"\xff\xd8\xff\xe0"
    assert mgr.stats().active_buffers == 1

    mgr.release_frame(buf)
    mgr.release_frame(buf)  # idempotent
    assert buf.released
    assert buf.size_bytes == 0
    assert mgr.stats().frames_captured == 1
    assert mgr.stats().frames_released == 1
    assert mgr.stats().active_buffers == 0
    with pytest.raises(RuntimeError):
        buf.as_bytes()


def test_cloud_vision_disabled_blocks_upload_and_disclosure_is_honest():
    mgr = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": False})
    with pytest.raises(CloudVisionDisabledError):
        mgr.ensure_cloud_vision_allowed()
    assert mgr.stats().cloud_blocks == 1
    disc = CLOUD_TRANSMISSION_DISCLOSURE.lower()
    assert "google" in disc and "gemini" in disc
    assert "does not guarantee" in disc


def test_diagnostic_save_requires_double_opt_in(tmp_path: Path):
    img = _make_image(64, 64)
    target = Path.home() / ".aura_test_should_not_exist.png"
    mgr_off = VisionPrivacyManager(config_loader=lambda: {"save_diagnostic_screenshots": False})
    ok, msg = mgr_off.save_diagnostic_screenshot(img, target, explicit_opt_in=False)
    assert not ok
    assert not target.exists()
    assert "disabled" in msg.lower()

    ok2, _ = mgr_off.save_diagnostic_screenshot(img, target, explicit_opt_in=True)
    assert not ok2
    assert not target.exists()


def test_redaction_and_action_sanitization():
    sample = "Authorization: Bearer supersecrettoken123 and key AIzaSyD123456789012345678901234567"
    redacted = redact_sensitive_text(sample)
    assert "supersecrettoken123" not in redacted
    assert "AIzaSyD" not in redacted

    safe = sanitize_action_for_log({"action": "type", "text": "my-secret-pw", "sensitive": True})
    assert safe["text"] == "[REDACTED_INPUT]"


def test_capture_desktop_frame_ram_only_no_disk_writes():
    from core.vision.capture import capture_desktop_frame

    fake_shot = SimpleNamespace(
        size=(100, 50),
        width=100,
        height=50,
        rgb=b"\x10\x20\x30" * (100 * 50),
    )
    fake_sct = MagicMock()
    fake_sct.monitors = [
        {"left": 0, "top": 0, "width": 100, "height": 50},
        {"left": 0, "top": 0, "width": 100, "height": 50},
    ]
    fake_sct.grab.return_value = fake_shot
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_sct
    fake_cm.__exit__.return_value = None

    with patch("core.vision.capture.mss.mss", return_value=fake_cm):
        img, meta = capture_desktop_frame(monitor_index=1)
    assert img.size == (100, 50)
    assert meta["origin_x"] == 0 and meta["origin_y"] == 0
    img.close()


# ── 3. Image resizing, cropping, diff & coordinate mapping ───────────────────

def test_image_resizing_cropping_and_coordinate_mapping():
    raw = _make_image(2560, 1440)
    frame = process_screenshot(
        raw,
        max_long_side=1280,
        origin_x=1920,
        origin_y=0,
        crop_box=(200, 100, 1800, 1100),
    )
    try:
        assert max(frame.width, frame.height) <= 1280
        # Center of processed image should map back to center of crop + monitor origin
        sx, sy = frame.mapper.to_screen(frame.width / 2.0, frame.height / 2.0)
        assert abs(sx - (1920 + 1000)) <= 2
        assert abs(sy - 600) <= 2

        nx, ny = frame.mapper.normalized_to_screen(500, 500)
        assert abs(nx - (1920 + 1000)) <= 2
        assert abs(ny - 600) <= 2

        px, py = frame.mapper.to_processed(sx, sy)
        assert abs(px - frame.width / 2.0) <= 2
        assert abs(py - frame.height / 2.0) <= 2
    finally:
        frame.release()
    assert frame.released


def test_frame_diff_detects_change_and_static_screen():
    img_a = _make_image_with_box(box=(50, 50, 150, 150))
    img_b = _make_image_with_box(box=(50, 50, 150, 150))
    img_c = _make_image_with_box(box=(250, 150, 420, 300), box_color=(250, 20, 20))
    fa = process_screenshot(img_a, max_long_side=640)
    fb = process_screenshot(img_b, max_long_side=640)
    fc = process_screenshot(img_c, max_long_side=640)
    try:
        same = compute_frame_diff(fa, fb)
        changed = compute_frame_diff(fa, fc)
        assert not same.has_meaningful_change()
        assert changed.has_meaningful_change()
        assert changed.bbox is not None
    finally:
        fa.release()
        fb.release()
        fc.release()


# ── 4, 5 & 6. Structured parsing, validation, invalid coordinates ────────────

def test_action_validation_supported_and_normalized_coords():
    mapper = CoordinateMapper(orig_width=1920, orig_height=1080, processed_width=960, processed_height=540)
    bounds = mapper.screen_bounds()

    click = validate_action(
        {"action": "click", "x": 500, "y": 500, "button": "left", "confidence": 0.92, "step_label": "Open menu"},
        screen_bounds=bounds,
        mapper=mapper,
        default_coord_space="normalized",
    )
    assert click.action == "click"
    assert abs(click.x - 960) <= 1
    assert abs(click.y - 540) <= 1
    assert not click.requires_confirmation

    kp = validate_action(
        {"action": "keypress", "keys": "ctrl+shift+t"},
        screen_bounds=bounds,
    )
    assert kp.keys == ("ctrl", "shift", "t")

    delete_act = validate_action(
        {"action": "click", "x": 100, "y": 100, "step_label": "Delete folder", "reason": "Remove old backup"},
        screen_bounds=bounds,
    )
    assert delete_act.requires_confirmation


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "exec_python", "code": "import os"},
        {"action": "click", "x": 5000, "y": 200},
        {"action": "click", "x": -5, "y": 100},
        {"action": "click", "x": float("nan"), "y": 100},
        {"action": "click", "x": 100, "y": 100, "button": "banana"},
        {"action": "click", "x": 1200, "y": 500, "coord_space": "normalized"},
        {"action": "scroll", "direction": "diagonal", "amount": 3},
        {"action": "scroll", "direction": "down", "amount": 999},
        {"action": "wait", "seconds": 120},
        {"action": "keypress", "keys": "rm -rf /"},
        {"action": "type", "text": "hello", "python": "print(1)"},
        {"action": "ask_user"},
        "not a dict",
    ],
)
def test_action_validation_rejects_malformed_or_unsafe(payload):
    with pytest.raises(ActionValidationError):
        validate_action(payload, screen_bounds=(0, 0, 1919, 1079))


def test_action_validation_rejects_when_cancelled():
    with pytest.raises(ActionValidationError, match="cancelled"):
        validate_action({"action": "wait", "seconds": 1}, screen_bounds=(0, 0, 1919, 1079), cancelled=True)


# ── 7. Mouse & keyboard execution via mocked driver ──────────────────────────

def test_executor_runs_all_actions_and_respects_cancel():
    driver = _MockDriver()
    executor = VisionActionExecutor(driver=driver)
    bounds = (0, 0, 1919, 1079)

    for raw in (
        {"action": "click", "x": 10, "y": 20, "button": "left"},
        {"action": "double_click", "x": 30, "y": 40},
        {"action": "right_click", "x": 50, "y": 60},
        {"action": "move", "x": 70, "y": 80},
        {"action": "drag", "x1": 10, "y1": 10, "x2": 100, "y2": 100},
        {"action": "type", "text": "Python docs", "clear_first": True, "press_enter": True},
        {"action": "keypress", "keys": "ctrl+l"},
        {"action": "scroll", "direction": "down", "amount": 4, "x": 200, "y": 200},
    ):
        act = validate_action(raw, screen_bounds=bounds)
        res = executor.execute(act)
        assert res.ok, res.error

    assert len(driver.events) == 8

    # Cancel event prevents execution
    ev = threading.Event()
    ev.set()
    act = validate_action({"action": "click", "x": 5, "y": 5}, screen_bounds=bounds)
    res_cancel = executor.execute(act, cancel_event=ev)
    assert not res_cancel.ok and res_cancel.cancelled
    assert len(driver.events) == 8


# ── 8, 9, 10, 11 & 14. Task loop, cancel, max steps, loops, verification ─────

def _seq_capture(images: list[PIL.Image.Image]):
    idx = {"i": 0}

    def _cap(**_kwargs):
        cur = images[min(idx["i"], len(images) - 1)]
        idx["i"] += 1
        return cur.copy(), {"origin_x": 0, "origin_y": 0, "label": "mock"}

    return _cap


def test_task_loop_full_progression_and_independent_verification():
    frames = [
        _make_image_with_box(box=(10, 10, 100, 100)),
        _make_image_with_box(box=(180, 120, 420, 260), box_color=(0, 200, 100)),
        _make_image_with_box(box=(200, 140, 500, 300), box_color=(250, 250, 50)),
    ]
    responses = iter([
        (json.dumps({"action": "click", "x": 250, "y": 250, "step_label": "Click search bar"}), "mock-gemini"),
        (json.dumps({"action": "type", "text": "python docs", "press_enter": True, "step_label": "Type query"}), "mock-gemini"),
        (json.dumps({"action": "finish", "summary": "Opened Python documentation"}), "mock-gemini"),
        (json.dumps({"verified": True, "confidence": 0.91, "evidence": "Docs page visible"}), "mock-gemini"),
    ])
    driver = _MockDriver()
    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True})
    agent = GeminiVisualAgent(
        privacy_manager=privacy,
        gemini_call=lambda **_kw: next(responses),
        config_loader=lambda: {"cloud_vision_enabled": True},
    )
    statuses = []
    loop = VisionTaskLoop(
        visual_agent=agent,
        executor=VisionActionExecutor(driver=driver),
        privacy_manager=privacy,
        session_manager=VisionSessionManager(),
        capture_fn=_seq_capture(frames),
        config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True},
        settle_timeout_s=0.0,
        post_action_delay_s=0.0,
    )
    res = loop.run("Search for Python docs", on_status=statuses.append)
    assert res.ok and res.verified and res.status == "done"
    assert res.steps_executed == 2
    assert len(driver.events) == 2
    assert any(s["status"] == "verifying" for s in statuses)
    assert "status=done" in res.to_outcome()


def test_task_loop_rejects_false_finish_and_reports_unverified():
    frame = _make_image_with_box()
    responses = iter([
        (json.dumps({"action": "finish", "summary": "Done!"}), "mock-gemini"),
        (json.dumps({"verified": False, "confidence": 0.85, "reason": "Still on blank desktop"}), "mock-gemini"),
        (json.dumps({"action": "finish", "summary": "Done!"}), "mock-gemini"),
        (json.dumps({"verified": False, "confidence": 0.9, "reason": "Still blank"}), "mock-gemini"),
        (json.dumps({"action": "finish", "summary": "Done!"}), "mock-gemini"),
        (json.dumps({"verified": False, "confidence": 0.9, "reason": "Still blank"}), "mock-gemini"),
    ])
    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True})
    agent = GeminiVisualAgent(privacy_manager=privacy, gemini_call=lambda **_kw: next(responses))
    loop = VisionTaskLoop(
        visual_agent=agent,
        executor=VisionActionExecutor(driver=_MockDriver()),
        privacy_manager=privacy,
        session_manager=VisionSessionManager(),
        capture_fn=_seq_capture([frame]),
        config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True},
        settle_timeout_s=0.0,
        post_action_delay_s=0.0,
    )
    res = loop.run("Open Settings", max_steps=6)
    assert not res.ok and not res.verified and res.status == "unverified"
    assert "status=unverified" in res.to_outcome()


def test_task_loop_max_steps_and_repeated_action_detection():
    # Alternating changed frames so no-change stall doesn't trigger before max_steps
    f_a = _make_image_with_box(box=(20, 20, 200, 200))
    f_b = _make_image_with_box(box=(250, 120, 450, 300), box_color=(200, 40, 200))
    step_counter = {"n": 0}

    def _varied_action(**_kw):
        step_counter["n"] += 1
        x = 100 + step_counter["n"] * 40
        return json.dumps({"action": "click", "x": x, "y": 300, "step_label": f"Step {step_counter['n']}"}), "mock"

    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True})
    agent = GeminiVisualAgent(privacy_manager=privacy, gemini_call=_varied_action)
    loop = VisionTaskLoop(
        visual_agent=agent,
        executor=VisionActionExecutor(driver=_MockDriver()),
        privacy_manager=privacy,
        session_manager=VisionSessionManager(),
        capture_fn=_seq_capture([f_a, f_b, f_a, f_b, f_a]),
        config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True},
        settle_timeout_s=0.0,
        post_action_delay_s=0.0,
    )
    res = loop.run("Keep clicking", max_steps=3)
    assert not res.ok and res.steps_executed == 3
    assert "maximum step limit" in res.error.lower()

    # Repeated identical action triggers loop guard
    mem = TaskMemory("Test loop", max_repeated_actions=3)
    for _ in range(3):
        mem.record_step(action="click", signature="click:left:120,240", summary="same", result="ok", ok=True, screen_changed=True)
    assert mem.is_repeating_action()
    assert "loop" in mem.stall_reason().lower()


def test_task_loop_cancellation_and_pause_resume():
    mgr = VisionSessionManager()
    session = mgr.create_session("Test pause", max_steps=10)
    mgr.pause_active()
    assert session.is_paused
    with pytest.raises(SessionConflictError):
        mgr.create_session("Second session")

    resumed_ok = {"val": False}

    def _waiter():
        resumed_ok["val"] = session.wait_if_paused(poll_s=0.02)

    t = threading.Thread(target=_waiter)
    t.start()
    time.sleep(0.05)
    mgr.resume_active()
    t.join(timeout=1.0)
    assert resumed_ok["val"] is True

    mgr.stop_all("User pressed stop")
    assert session.is_cancelled
    assert session.status == SessionStatus.CANCELLED


def test_task_loop_confirmation_gate_denies_safely():
    frame = _make_image_with_box()
    confirm_calls = []

    def _deny(action: VisionAction, reason: str) -> bool:
        confirm_calls.append((action.action, reason))
        return False

    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True})
    agent = GeminiVisualAgent(
        privacy_manager=privacy,
        gemini_call=lambda **_kw: (
            json.dumps({
                "action": "click",
                "x": 500,
                "y": 500,
                "step_label": "Delete important file",
                "requires_confirmation": True,
                "confirmation_reason": "Permanent file deletion",
            }),
            "mock",
        ),
    )
    driver = _MockDriver()
    loop = VisionTaskLoop(
        visual_agent=agent,
        executor=VisionActionExecutor(driver=driver),
        privacy_manager=privacy,
        session_manager=VisionSessionManager(),
        capture_fn=_seq_capture([frame]),
        confirm_fn=_deny,
        config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True},
        settle_timeout_s=0.0,
        post_action_delay_s=0.0,
    )
    res = loop.run("Clean up files")
    assert confirm_calls and confirm_calls[0][0] == "click"
    assert driver.events == []  # Must NOT execute when denied!
    assert res.status == "ask"


# ── 12 & 13. API timeout & quota exhaustion handling ─────────────────────────

def test_visual_agent_handles_timeout_quota_and_invalid_key():
    frame = process_screenshot(_make_image(320, 180))
    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True})
    try:
        # Timeout
        a_timeout = GeminiVisualAgent(
            privacy_manager=privacy,
            gemini_call=lambda **_kw: (_ for _ in ()).throw(TimeoutError("deadline exceeded")),
        )
        with pytest.raises(VisualAgentError) as exc_t:
            a_timeout.decide_next_action(objective="test", frame=frame, task_context="", step_number=1, max_steps=5)
        assert exc_t.value.code == "TIMEOUT"
        assert exc_t.value.retryable is True

        # Quota exhaustion / 429
        a_quota = GeminiVisualAgent(
            privacy_manager=privacy,
            gemini_call=lambda **_kw: (_ for _ in ()).throw(RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded")),
        )
        with pytest.raises(VisualAgentError) as exc_q:
            a_quota.decide_next_action(objective="test", frame=frame, task_context="", step_number=1, max_steps=5)
        assert exc_q.value.code == "QUOTA_EXHAUSTED"
        assert exc_q.value.retryable is False

        # Invalid API key
        a_key = GeminiVisualAgent(
            privacy_manager=privacy,
            gemini_call=lambda **_kw: (_ for _ in ()).throw(RuntimeError("401 API_KEY_INVALID")),
        )
        with pytest.raises(VisualAgentError) as exc_k:
            a_key.decide_next_action(objective="test", frame=frame, task_context="", step_number=1, max_steps=5)
        assert exc_k.value.code == "INVALID_API_KEY"
        assert exc_k.value.retryable is False
    finally:
        frame.release()


def test_visual_agent_cloud_disabled_never_invokes_gemini():
    called = {"count": 0}
    frame = process_screenshot(_make_image(320, 180))
    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": False})

    def _should_not_run(**_kw):
        called["count"] += 1
        return "{}", "mock"

    try:
        agent = GeminiVisualAgent(privacy_manager=privacy, gemini_call=_should_not_run)
        with pytest.raises(VisualAgentError) as exc:
            agent.decide_next_action(objective="test", frame=frame, task_context="", step_number=1, max_steps=5)
        assert exc.value.code == "CLOUD_VISION_DISABLED"
        assert called["count"] == 0
    finally:
        frame.release()


def test_verify_task_completion_handles_error_as_unverified():
    frame = process_screenshot(_make_image(320, 180))
    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True})
    agent = GeminiVisualAgent(
        privacy_manager=privacy,
        gemini_call=lambda **_kw: (_ for _ in ()).throw(RuntimeError("429 quota")),
    )
    try:
        ver = verify_task_completion(objective="test", frame=frame, memory=TaskMemory("test"), visual_agent=agent)
        assert ver.status == "unverified"
        assert ver.verified is False
    finally:
        frame.release()


# ── 15. Compatibility, intents & action discovery ────────────────────────────

def test_computer_control_screenshot_is_ram_only_by_default():
    import actions.computer_control as cc

    fake_img = _make_image(100, 60)
    fake_img.save = MagicMock(wraps=fake_img.save)
    with patch.object(cc, "_PYAUTOGUI", True), patch.object(cc, "pyautogui") as mock_gui:
        mock_gui.screenshot.return_value = fake_img
        res = cc._screenshot(save_path=None, save_to_disk=False)
    assert "RAM only" in res
    assert "No file was written to disk" in res
    # Ensure save() was only ever called with a BytesIO stream, never a file path!
    assert all(not isinstance(call.args[0], (str, Path)) for call in fake_img.save.call_args_list)


def test_computer_use_intent_routing_preserves_existing_vision_intents():
    assert match_computer_use_intent("open Chrome and search for the latest Python documentation") is not None
    assert match_computer_use_intent("open Spotify and play my favourite playlist") is not None
    assert match_computer_use_intent("find a particular setting in Windows and change it") is not None
    assert match_computer_use_intent("open Notepad") is None
    assert match_computer_use_intent("what's on my screen") is None
    assert match_vision_intent("what's on my screen") is not None


def test_action_loader_discovers_vision_computer_use_and_orchestration_includes_it():
    from core.orchestration.agent_manager import DEFAULT_ROLES
    from core.orchestration.tool_registry import _SERIAL_ONLY_TOOLS

    reg = discover_actions(Path("actions"), logger=lambda _msg: None)
    names = reg.names()
    assert "vision_computer_use" in names
    assert "computer_control" in names
    assert "vision_computer_use" in DEFAULT_ROLES["computer"].allowed_tools
    assert "vision_computer_use" in _SERIAL_ONLY_TOOLS


# ── 16. Sensitive windows, visual redaction, app accuracy, narration & speed ─

def test_sensitive_window_detection_blocks_credentials_and_keys():
    from core.vision.privacy_manager import is_sensitive_window

    assert is_sensitive_window("1Password - Vault") is not None
    assert is_sensitive_window("Bitwarden", "bitwarden.exe") is not None
    assert is_sensitive_window(".env - Visual Studio Code") is not None
    assert is_sensitive_window("api_keys.json - Notepad") is not None
    assert is_sensitive_window("Online Banking - Chrome") is not None
    assert is_sensitive_window("User Account Control", "consent.exe") is not None
    assert is_sensitive_window("Spotify Premium", "Spotify.exe") is None
    assert is_sensitive_window("Python Documentation - Google Chrome") is None


def test_visual_region_redaction_masks_sensitive_boxes_before_encoding():
    from core.vision.privacy_manager import redact_image_regions

    img = _make_image(400, 300, color=(255, 255, 255))
    count = redact_image_regions(img, [(100, 100, 260, 140)], origin_x=0, origin_y=0)
    assert count == 1
    # Interior of redacted password box must be dark (not white)
    r, g, b = img.getpixel((180, 120))
    assert r < 40 and g < 40 and b < 40
    # Outside box remains untouched white
    assert img.getpixel((20, 20)) == (255, 255, 255)


def test_task_loop_blocks_sensitive_window_without_calling_gemini():
    gemini_called = {"n": 0}
    spoken: list[str] = []

    def _cap(**_kw):
        return _make_image(320, 180), {
            "origin_x": 0,
            "origin_y": 0,
            "active_title": "Bitwarden - Passwords",
            "active_app": "bitwarden.exe",
        }

    def _gemini(**_kw):
        gemini_called["n"] += 1
        return "{}", "mock"

    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True})
    agent = GeminiVisualAgent(privacy_manager=privacy, gemini_call=_gemini)
    loop = VisionTaskLoop(
        visual_agent=agent,
        executor=VisionActionExecutor(driver=_MockDriver()),
        privacy_manager=privacy,
        session_manager=VisionSessionManager(),
        capture_fn=_cap,
        speak=spoken.append,
        config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True},
        settle_timeout_s=0.0,
        post_action_delay_s=0.0,
    )
    res = loop.run("check my account")
    assert res.status == "ask"
    assert gemini_called["n"] == 0
    assert any("sensitive window" in res.summary.lower() for _ in [0])
    assert any("privacy" in s.lower() for s in spoken)


def test_deterministic_app_launch_and_wrong_app_self_correction():
    from core.vision.task_loop import extract_target_app

    assert extract_target_app("open Spotify and play my favourite playlist") == "Spotify"
    assert extract_target_app("Open VS Code, inspect the error") == "VS Code"
    assert extract_target_app("open https://example.com and click login") == ""

    launched: list[str] = []
    spoken: list[str] = []
    prompts_seen: list[str] = []
    cap_idx = {"i": 0}
    titles = ["Desktop", "WhatsApp", "Spotify Premium"]

    def _cap(**_kw):
        i = min(cap_idx["i"], len(titles) - 1)
        cap_idx["i"] += 1
        box = (20 + i * 100, 20, 120 + i * 100, 140)
        return _make_image_with_box(box=box), {
            "origin_x": 0,
            "origin_y": 0,
            "active_title": titles[i],
            "active_app": f"{titles[i].split()[0]}.exe",
        }

    responses = iter([
        (json.dumps({"action": "click", "x": 200, "y": 200, "step_label": "Selecting Spotify", "say": "Selecting Spotify, sir."}), "mock"),
        (json.dumps({"action": "finish", "summary": "Spotify is open"}), "mock"),
        (json.dumps({"verified": True, "confidence": 0.92, "evidence": "Spotify Premium visible"}), "mock"),
    ])

    def _gemini(**kw):
        prompts_seen.append(kw["prompt"])
        return next(responses)

    privacy = VisionPrivacyManager(config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True})
    agent = GeminiVisualAgent(privacy_manager=privacy, gemini_call=_gemini)
    loop = VisionTaskLoop(
        visual_agent=agent,
        executor=VisionActionExecutor(driver=_MockDriver()),
        privacy_manager=privacy,
        session_manager=VisionSessionManager(),
        capture_fn=_cap,
        speak=spoken.append,
        app_launcher=lambda name: (launched.append(name) or f"Opened {name}."),
        config_loader=lambda: {"cloud_vision_enabled": True, "screen_enabled": True, "computer_use_enabled": True},
        settle_timeout_s=0.0,
        post_action_delay_s=0.0,
        narration_interval_s=0.0,
    )
    res = loop.run("open Spotify and play my favourite playlist")
    assert launched == ["Spotify"]
    assert res.ok and res.verified
    # Second prompt should contain the WRONG APP warning about WhatsApp!
    assert any("WRONG APP DETECTED" in p and "WhatsApp" in p for p in prompts_seen)
    assert any("whatsapp" in s.lower() and "spotify" in s.lower() for s in spoken)
    assert any("all sorted" in s.lower() for s in spoken)


def test_butler_narrator_throttles_and_redacts():
    from core.vision.task_loop import ButlerNarrator

    spoken: list[str] = []
    n = ButlerNarrator(speak=spoken.append, min_interval_s=10.0)
    n.say("Opening Chrome, sir.")
    n.say("This should be throttled.")
    assert len(spoken) == 1
    n.say("Key AIzaSyD123456789012345678901234567 hidden", force=True)
    assert len(spoken) == 2
    assert "AIzaSyD" not in spoken[1]


def test_desktop_capturer_reuses_single_mss_handle():
    from core.vision.capture import DesktopCapturer

    fake_shot = SimpleNamespace(size=(64, 32), width=64, height=32, rgb=b"\x01\x02\x03" * (64 * 32))
    fake_sct = MagicMock()
    fake_sct.monitors = [
        {"left": 0, "top": 0, "width": 64, "height": 32},
        {"left": 0, "top": 0, "width": 64, "height": 32},
    ]
    fake_sct.grab.return_value = fake_shot

    with patch("core.vision.capture.mss.mss", return_value=fake_sct) as mock_mss:
        with DesktopCapturer() as cap:
            img1, _ = cap.grab()
            img2, _ = cap.grab()
            img1.close()
            img2.close()
    assert mock_mss.call_count == 1
    fake_sct.close.assert_called_once()


def test_universal_natural_phrasing_routes_without_hardcoded_apps():
    from core.vision.task_loop import extract_target_app

    for cmd, expected_app in (
        ("draw a house in paint", "paint"),
        ("draw a smiley face in ms paint", "ms paint"),
        ("in paint draw a star", "paint"),
        ("play Blinding Lights on spotify", "spotify"),
        ("play Blinding Lights in spotify by searching it", "spotify"),
        ("search for cats on chrome", "chrome"),
        ("open Figma and create a rectangle", "Figma"),
        ("in Blender, rotate the cube", "Blender"),
    ):
        assert match_computer_use_intent(cmd) is not None, f"Should route: {cmd}"
        assert extract_target_app(cmd).lower() == expected_app.lower(), f"Bad app for {cmd}"

    # Must NOT hijack non-GUI commands
    for non_gui in (
        "what time is it",
        "what's on my screen",
        "open Chrome",
        "search the web for python",
        "set a timer for 5 minutes",
        "remember that my favorite color is blue",
    ):
        assert match_computer_use_intent(non_gui) is None, f"Should NOT hijack: {non_gui}"


def test_batch_action_validation_and_execution():
    bounds = (0, 0, 1919, 1079)
    act = validate_action(
        {
            "action": "batch",
            "step_label": "Search and submit",
            "steps": [
                {"action": "click", "x": 300, "y": 150},
                {"action": "type", "text": "example query", "press_enter": True},
                {"action": "drag", "x1": 200, "y1": 200, "x2": 600, "y2": 400},
            ],
        },
        screen_bounds=bounds,
    )
    assert act.action == "batch"
    assert len(act.steps) == 3

    driver = _MockDriver()
    res = VisionActionExecutor(driver=driver).execute(act)
    assert res.ok and len(driver.events) == 3
    assert driver.events[0][0] == "click"
    assert driver.events[1][0] == "type"
    assert driver.events[2][0] == "drag"

    # Reject nested batches, finish inside batch, and consequential step inside batch
    for bad in (
        {"action": "batch", "steps": []},
        {"action": "batch", "steps": [{"action": "finish", "summary": "x"}]},
        {"action": "batch", "steps": [{"action": "batch", "steps": [{"action": "wait", "seconds": 0.1}]}]},
        {"action": "batch", "steps": [{"action": "click", "x": 100, "y": 100, "step_label": "Delete file"}]},
    ):
        with pytest.raises(ActionValidationError):
            validate_action(bad, screen_bounds=bounds)


def test_pyautogui_driver_drag_uses_smooth_mousedown_move_mouseup():
    from core.vision.action_executor import PyAutoGUIDriver

    events: list[tuple] = []
    fake_gui = SimpleNamespace(
        moveTo=lambda x, y, duration=0.0: events.append(("move", x, y)),
        mouseDown=lambda x, y, button="left": events.append(("down", x, y, button)),
        mouseUp=lambda x, y, button="left": events.append(("up", x, y, button)),
    )
    drv = PyAutoGUIDriver()
    drv._pyautogui = fake_gui
    drv.drag(100, 100, 400, 300, button="left", duration=0.01)
    assert events[0][0] == "move"
    assert events[1] == ("down", 100, 100, "left")
    assert events[-1] == ("up", 400, 300, "left")
    assert sum(1 for e in events if e[0] == "move") >= 5


