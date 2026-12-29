"""Tests verifying text commands route and recover seamlessly like voice commands."""

from __future__ import annotations

import asyncio
import threading
import time
import types

import main


def _make_stub_aura():
    obj = main.AuraLive.__new__(main.AuraLive)
    obj._pending_system_change = None
    obj._background_idle_mode = False
    obj._local_mode_active = False
    obj._local_brain = None
    obj._asst_name = "A.U.R.A"
    obj._orchestrator = None
    obj._pending_text_commands = []
    obj._pending_text_lock = threading.Lock()
    obj._session_log = []
    obj._last_user_speech = 0.0
    obj._last_out_logged = ""
    obj._interrupted = True  # simulate prior interrupt / stop
    obj._turn_spoke_before_tool = True
    obj._turn_done_event = asyncio.Event()
    obj._turn_done_event.set()
    obj._background_response_started = None
    obj._background_response_watch = None
    obj._background_retrying = False
    obj._notification_read_active = lambda: False
    obj._cad_hooks = types.SimpleNamespace(handle_text=lambda _t, speak=None: False)
    obj._memory_service = types.SimpleNamespace(resolve_protocol=lambda _t: None)
    obj._try_route_project_build = lambda _t: False
    obj._action_registry = types.SimpleNamespace(run=lambda name, params, ctx: f"ran:{name}")

    logs: list[str] = []
    states: list[str] = []
    obj.ui = types.SimpleNamespace(
        current_file=lambda: None,
        write_log=logs.append,
        set_state=states.append,
        show_background_reply=logs.append,
        muted=False,
    )
    obj.speak = lambda m: logs.append("SPEAK:" + m)
    return obj, logs, states


def test_text_command_uses_realtime_input_and_clears_interrupt_state():
    obj, logs, states = _make_stub_aura()
    calls: list[tuple[str, object]] = []

    class _RealtimeSession:
        async def send_realtime_input(self, **kw):
            calls.append(("realtime", kw))

        async def send_client_content(self, **kw):
            calls.append(("client_content", kw))

    obj.session = _RealtimeSession()
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    obj._loop = loop
    try:
        obj._on_text_command("hello aura")
        time.sleep(0.25)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2.0)

    assert calls == [("realtime", {"text": "hello aura"})]
    assert obj._interrupted is False
    assert obj._turn_spoke_before_tool is False
    assert "THINKING" in states
    assert not any(line.startswith("ERR:") for line in logs)


def test_text_command_falls_back_to_client_content_when_realtime_text_rejected():
    obj, _logs, _states = _make_stub_aura()
    calls: list[tuple[str, object]] = []

    class _LegacySession:
        async def send_realtime_input(self, **_kw):
            raise TypeError("text unsupported")

        async def send_client_content(self, **kw):
            calls.append(("client_content", kw))

    obj.session = _LegacySession()
    asyncio.run(obj._send_text_to_session("what time is it"))
    assert len(calls) == 1
    assert calls[0][0] == "client_content"
    assert calls[0][1]["turn_complete"] is True
    assert obj._interrupted is False


def test_text_command_surfaces_errors_instead_of_failing_silently():
    obj, logs, states = _make_stub_aura()
    obj._cad_hooks = types.SimpleNamespace(
        handle_text=lambda _t, speak=None: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    obj._on_text_command("hello")
    assert any("ERR:" in line and "boom" in line for line in logs)
    assert "LISTENING" in states


def test_text_command_queues_safely_when_loop_is_closed():
    obj, logs, _states = _make_stub_aura()
    obj.session = object()
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    obj._loop = closed_loop

    obj._on_text_command("tell me a joke")
    assert obj._pending_text_commands == ["tell me a joke"]
    assert any("queued" in line.lower() for line in logs)


def test_vision_computer_use_text_command_logs_start_and_finish():
    obj, logs, _states = _make_stub_aura()
    obj._on_text_command("open Chrome and search for Python docs")
    time.sleep(0.2)
    assert any("Starting A.U.R.A. Vision task" in line for line in logs)
    assert any("Vision task finished" in line for line in logs)
