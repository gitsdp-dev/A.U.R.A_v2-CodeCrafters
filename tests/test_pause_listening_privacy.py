import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from background_assistant import BackgroundController
from core import camera


@pytest.fixture(autouse=True)
def _reset_camera_pause():
    camera.set_camera_paused(False)
    yield
    camera.set_camera_paused(False)


def test_open_camera_blocked_when_paused():
    called = []

    class FakeCap:
        def __init__(self, index, backend):
            called.append((index, backend))

        def isOpened(self):
            return True

        def read(self):
            return True, object()

        def release(self):
            pass

    fake_cv2 = SimpleNamespace(VideoCapture=FakeCap)
    camera.set_camera_paused(True)

    assert camera.open_camera(fake_cv2, (0, 1), backends=(99,)) is None
    assert called == []

    camera.set_camera_paused(False)
    cap = camera.open_camera(fake_cv2, (0,), backends=(99,))
    assert cap is not None
    assert called == [(0, 99)]


def test_open_camera_releases_if_paused_during_warmup():
    released = []

    class FakeCap:
        def __init__(self, _index, _backend):
            pass

        def isOpened(self):
            return True

        def read(self):
            camera.set_camera_paused(True)
            return True, object()

        def release(self):
            released.append(True)

    fake_cv2 = SimpleNamespace(VideoCapture=FakeCap)

    assert camera.open_camera(fake_cv2, (0,), warmup=2, backends=(99,)) is None
    assert released == [True]


def test_vision_capture_camera_blocked_when_paused(monkeypatch):
    from core.vision import capture

    open_mock = MagicMock()
    monkeypatch.setattr(camera, "open_camera", open_mock)
    monkeypatch.setattr(capture, "_HAS_CV2", True)
    fake_ui = SimpleNamespace(pause_room_watch=MagicMock(), resume_room_watch=MagicMock())

    camera.set_camera_paused(True)
    with pytest.raises(capture.CaptureUnavailableError, match="Pause Listening"):
        capture.capture_camera(ui=fake_ui)

    open_mock.assert_not_called()
    fake_ui.pause_room_watch.assert_not_called()
    fake_ui.resume_room_watch.assert_not_called()


def test_screen_processor_camera_blocked_when_paused(monkeypatch):
    from actions import screen_processor

    fake_cv2 = SimpleNamespace(VideoCapture=MagicMock())
    monkeypatch.setattr(screen_processor, "cv2", fake_cv2)
    monkeypatch.setattr(screen_processor, "_CV2", True)

    camera.set_camera_paused(True)
    assert screen_processor._probe_camera(0) is False
    with pytest.raises(RuntimeError, match="Pause Listening"):
        screen_processor._capture_camera()

    fake_cv2.VideoCapture.assert_not_called()


def test_calorie_counter_open_camera_blocked_when_paused(monkeypatch):
    from plugins import calorie_counter

    fake_cv2 = SimpleNamespace(VideoCapture=MagicMock())
    monkeypatch.setattr(calorie_counter, "cv2", fake_cv2)

    camera.set_camera_paused(True)
    assert calorie_counter._open_camera() is None
    fake_cv2.VideoCapture.assert_not_called()


def test_toggle_pause_pauses_and_resumes_mic_and_camera():
    events = []
    controller = SimpleNamespace(
        paused=False,
        _listener_blocked=False,
        pause_action=SimpleNamespace(setText=lambda txt: events.append(("text", txt))),
        aura=SimpleNamespace(
            set_listening_paused=lambda p: events.append(("aura_pause", p)),
            interrupt=lambda log_message=False: events.append(("interrupt", log_message)),
        ),
        ui=SimpleNamespace(set_camera_paused=lambda p: events.append(("ui_cam_pause", p))),
        _stop_wake_listener=lambda: events.append(("stop_wake", True)),
        _dismiss_overlay=lambda reason, cancel_session=True: events.append(("dismiss", reason)),
        _reconcile=lambda: events.append(("reconcile", camera.is_camera_paused())),
    )

    BackgroundController._toggle_pause(controller, True)
    assert controller.paused is True
    assert camera.is_camera_paused() is True
    assert ("text", "Resume Listening") in events
    assert ("aura_pause", True) in events
    assert ("ui_cam_pause", True) in events
    assert ("stop_wake", True) in events
    assert ("reconcile", True) in events

    events.clear()
    BackgroundController._toggle_pause(controller, False)
    assert controller.paused is False
    assert camera.is_camera_paused() is False
    assert controller._listener_blocked is False
    assert ("text", "Pause Listening") in events
    assert ("aura_pause", False) in events
    assert ("ui_cam_pause", False) in events
    assert ("reconcile", False) in events


def test_main_window_camera_controls_respect_pause(monkeypatch):
    from ui import MainWindow

    started_threads = []
    halted = []
    cam_stopped = []
    cam_stream_state = []
    room_box_hidden = []
    synced = []
    alerts_stopped = []

    class FakeThread:
        def __init__(self, target=None, args=(), daemon=None, name=None):
            started_threads.append(name)

        def start(self):
            pass

    monkeypatch.setattr("ui.threading.Thread", FakeThread)

    win = SimpleNamespace(
        _room_enabled=True,
        _room_live=True,
        _room_lock=threading.Lock(),
        _room_thread=None,
        _room_quit=threading.Event(),
        _cam_stop=threading.Event(),
        _cam_relay=False,
        _background_mode=False,
        _face_mode="unlocked",
        _room_box=SimpleNamespace(hide=lambda: room_box_hidden.append(True)),
        _earth_box=None,
        _room_alerts=SimpleNamespace(stop_polling=lambda: alerts_stopped.append(True)),
        _room_halt=lambda join=0.0: halted.append(join),
        stop_camera_stream=lambda: cam_stopped.append(True),
        _on_cam_stream=lambda active: cam_stream_state.append(active),
        _sync_reactor_buttons=lambda: synced.append(True),
        _room_start=lambda: MainWindow._room_start(win),
        _room_loop=lambda _ev: None,
        _cam_loop=lambda: None,
    )

    # Pause: halts room watch, stops cam stream, hides room box, stops alerts polling
    camera.set_camera_paused(True)
    MainWindow._on_camera_paused(win, True)
    assert win._room_live is False
    assert halted == [0.0]
    assert cam_stopped == [True]
    assert cam_stream_state == [False]
    assert room_box_hidden == [True]
    assert alerts_stopped == [True]

    # While paused, neither room watch nor camera stream nor resume_room_watch may start
    MainWindow._room_start(win)
    MainWindow.resume_room_watch(win)
    MainWindow.start_camera_stream(win)
    assert started_threads == []

    # Unpause: room watch starts again automatically because _room_enabled is True
    camera.set_camera_paused(False)
    MainWindow._on_camera_paused(win, False)
    assert started_threads == ["room-watch"]


def test_aura_set_listening_paused_toggles_camera_and_mic_events():
    from main import AuraLive

    calls = []
    fake_aura = SimpleNamespace(
        _manual_pause_event=threading.Event(),
        ui=SimpleNamespace(set_camera_paused=lambda p: calls.append(("ui_cam_pause", p))),
        _end_active_session=lambda reason: calls.append(("end_session", reason)),
    )

    AuraLive.set_listening_paused(fake_aura, True)
    assert fake_aura._manual_pause_event.is_set() is True
    assert camera.is_camera_paused() is True
    assert ("ui_cam_pause", True) in calls
    assert ("end_session", "pause") in calls

    calls.clear()
    AuraLive.set_listening_paused(fake_aura, False)
    assert fake_aura._manual_pause_event.is_set() is False
    assert camera.is_camera_paused() is False
    assert ("ui_cam_pause", False) in calls


def test_listen_audio_skips_opening_mic_when_paused(monkeypatch):
    import main

    opened = []
    monkeypatch.setattr(main, "_open_input_stream", lambda *_a, **_kw: opened.append(True))

    fake_aura = SimpleNamespace(
        _manual_pause_event=threading.Event(),
        _background_idle_mode=False,
        _background_assistant_config={"end_of_speech_ms": 500},
        _speaking_lock=threading.Lock(),
        _is_speaking=False,
        _ptt_enabled=False,
        _ptt_held=False,
        _phone_active=False,
        ui=SimpleNamespace(muted=False, write_log=lambda _m: None),
    )
    fake_aura._manual_pause_event.set()

    asyncio.run(main.AuraLive._listen_audio(fake_aura))
    asyncio.run(main.AuraLive._listen_local_audio(fake_aura))
    assert opened == []


def test_room_loop_does_not_open_camera_or_mark_unavailable_when_paused(monkeypatch):
    from ui import MainWindow

    opened = []
    statuses = []
    face_reported = []

    fake_cv2 = SimpleNamespace()
    monkeypatch.setitem(__import__("sys").modules, "cv2", fake_cv2)

    win = SimpleNamespace(
        _room_gen=0,
        _room_strict_open=False,
        _room_live=False,
        _face_cam_reported=False,
        _room_wake=threading.Event(),
        _room_open=lambda _cv2, allow_fallback=True: opened.append(True),
        _room_status_sig=SimpleNamespace(emit=lambda s, ok: statuses.append((s, ok))),
        _face_cam_sig=SimpleNamespace(emit=lambda ok: face_reported.append(ok)),
        _room_lost_sig=SimpleNamespace(emit=lambda: statuses.append(("LOST", False))),
    )
    camera.set_camera_paused(True)
    MainWindow._room_loop(win, threading.Event())

    assert opened == []
    assert statuses == []
    assert face_reported == []
