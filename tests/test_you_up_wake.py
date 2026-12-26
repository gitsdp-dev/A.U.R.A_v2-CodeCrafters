import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aura_clap import (
    DADDYS_HOME_REPLY,
    YOU_UP_REPLY,
    is_daddys_home_partial_prefix,
    is_daddys_home_phrase,
    is_you_up_partial_prefix,
    is_you_up_phrase,
)
from background_assistant import (
    _YOU_UP_GRACE_S,
    BackgroundController,
    _update_wake_detection_state,
)


@pytest.mark.parametrize(
    "phrase",
    [
        "AURA, You Up?",
        "aura you up",
        "Aura, are you up?",
        "Hey AURA, you up?",
        "hey aura u up",
        "ora you up",
        "orra you up",
        "aurora you up",
        "a u r a you up",
        "A.U.R.A., you up?",
    ],
)
def test_is_you_up_phrase_matches_variations(phrase):
    assert is_you_up_phrase(phrase) is True


@pytest.mark.parametrize(
    "phrase",
    [
        "",
        "Hey AURA",
        "aura",
        "you up",
        "are you up",
        "aura open chrome",
        "aura, you up for dinner?",
        "aura are you up to date?",
        "aura you updated the file",
    ],
)
def test_is_you_up_phrase_rejects_non_matches(phrase):
    assert is_you_up_phrase(phrase) is False


def test_you_up_partial_prefix_detection():
    assert is_you_up_partial_prefix("aura") is True
    assert is_you_up_partial_prefix("hey aura") is True
    assert is_you_up_partial_prefix("aura are") is True
    assert is_you_up_partial_prefix("aura you") is True
    assert is_you_up_partial_prefix("aura what time") is False
    assert is_you_up_partial_prefix("open notepad") is False


def test_update_wake_detection_state_prefers_you_up_over_orb():
    # Direct match fires immediately
    kind, since, text = _update_wake_detection_state("aura you up", False, 10.0, None, "")
    assert kind == "you_up"
    assert since is None
    assert text == ""

    # Bare "aura" waits briefly so "you up" doesn't flash the background orb
    kind, since, text = _update_wake_detection_state("aura", False, 10.0, None, "")
    assert kind is None
    assert since == 10.0
    assert text == "aura"

    # Completion arrives after a short pause -> still fires you_up
    kind, since, text = _update_wake_detection_state("you up", False, 10.4, since, text)
    assert kind == "you_up"
    assert since is None

    # Bare "aura" that receives nothing else falls back to normal wake after grace window
    kind, since, text = _update_wake_detection_state("aura", True, 20.0, None, "")
    assert kind is None
    kind, _, _ = _update_wake_detection_state("", False, 20.0 + _YOU_UP_GRACE_S + 0.01, since, text)
    assert kind == "wake"

    # Immediate normal command after wake word does not wait
    kind, _, _ = _update_wake_detection_state("hey aura what time is it", False, 30.0, None, "")
    assert kind == "wake"


def test_background_you_up_opens_main_hud_never_orb_and_arms_engine_first():
    order = []
    overlay_called = []
    controller = SimpleNamespace(
        paused=False,
        app=SimpleNamespace(property=lambda _name: False),
        _show_overlay=lambda: overlay_called.append(True),
        _wake_main_hud_from_controller=lambda: order.append("wake_hud"),
        ui=SimpleNamespace(write_log=lambda msg: order.append(("log", msg))),
        aura=SimpleNamespace(
            wake_from_you_up=lambda: order.append("arm_you_up"),
            wake_from_word=lambda **_kw: order.append("wake_word"),
        ),
    )

    BackgroundController._you_up_detected(controller)

    assert overlay_called == []
    assert order[0] == "arm_you_up"
    assert order[1] == "wake_hud"
    assert any(isinstance(item, tuple) and item[0] == "log" for item in order)


def test_background_you_up_ignored_when_paused_or_quitting():
    called = []
    paused_ctrl = SimpleNamespace(
        paused=True,
        app=SimpleNamespace(property=lambda _name: False),
        _wake_main_hud_from_controller=lambda: called.append(True),
        aura=SimpleNamespace(wake_from_you_up=lambda: called.append(True)),
    )
    BackgroundController._you_up_detected(paused_ctrl)

    quitting_ctrl = SimpleNamespace(
        paused=False,
        app=SimpleNamespace(property=lambda name: name == "_aura_quitting"),
        _wake_main_hud_from_controller=lambda: called.append(True),
        aura=SimpleNamespace(wake_from_you_up=lambda: called.append(True)),
    )
    BackgroundController._you_up_detected(quitting_ctrl)

    assert called == []


def test_wake_from_you_up_takes_priority_over_regular_wake_greeting():
    from main import AuraLive

    aura = AuraLive.__new__(AuraLive)
    import threading
    aura._shutdown_event = threading.Event()
    aura._manual_pause_event = threading.Event()
    aura._wake_greeting_pending = threading.Event()
    aura._you_up_greeting_pending = threading.Event()
    aura._wake_requested_event = threading.Event()
    aura._loop = None
    aura._wake_async_event = None

    aura._wake_greeting_pending.set()
    aura.wake_from_you_up()
    # A subsequent wake_from_word(greeting=True) must not overwrite you_up
    aura.wake_from_word(greeting=True)

    assert aura._take_you_up_greeting() is True
    assert aura._take_wake_greeting() is False
    assert aura._take_you_up_greeting() is False


def test_local_you_up_speaks_exact_reply_and_opens_main_hud():
    from main import AuraLive

    spoken = []
    logs = []
    hud_woken = []
    idle_modes = []
    aura = AuraLive.__new__(AuraLive)
    aura._asst_name = "A.U.R.A"
    aura._turn_done_event = asyncio.Event()
    aura._local_first_audio_pending = True
    aura._local_brain = object()
    aura._local_mode_active = True
    aura._background_idle_mode = True
    aura.set_background_idle_mode = lambda enabled: idle_modes.append(enabled)
    aura.set_speaking = lambda _s: None
    aura.ui = SimpleNamespace(
        wake_main_hud=lambda: hud_woken.append(True),
        write_log=lambda msg: logs.append(msg),
        show_background_reply=lambda _m: pytest.fail("must not show background orb reply"),
    )

    async def fake_speak(sentence):
        spoken.append(sentence)
        return True

    aura._local_speak_sentence = fake_speak

    asyncio.run(aura._local_turn("AURA, You Up?"))

    assert idle_modes == [False]
    assert hud_woken == [True]
    assert spoken == [YOU_UP_REPLY]
    assert YOU_UP_REPLY == "As Always, Waiting For Your Commands, Sir"
    assert any(YOU_UP_REPLY in line for line in logs)


def test_gemini_receive_audio_intercepts_you_up_suppresses_spontaneous_reply():
    from main import AuraLive

    async def run_test():
        hud_woken = []
        sent_prompts = []
        audio_queue = asyncio.Queue()
        aura = AuraLive.__new__(AuraLive)
        aura._asst_name = "A.U.R.A"
        aura._resume_handle = None
        aura._go_away_reconnect_pending = False
        aura._background_response_started = None
        aura._background_retrying = False
        aura._interrupted = False
        aura._background_idle_mode = True
        aura._background_assistant_config = {"speak_responses": True}
        aura._gemini_local_voice_override = False
        aura._turn_done_event = asyncio.Event()
        aura._jitter_buffer = None
        aura._visemes = SimpleNamespace(feed_text=lambda _t: None, reset=lambda: None)
        aura._play_cursor = 0.0
        aura.audio_in_queue = audio_queue
        aura._last_user_speech = 0.0
        aura._background_state = None
        aura._session_end_event = asyncio.Event()
        aura.set_speaking = lambda _s: None
        aura.set_background_idle_mode = lambda enabled: setattr(aura, "_background_idle_mode", enabled)
        aura._finish_background_response_watch = lambda: None
        aura._set_background_state = lambda *_a: None
        aura._wake_main_hud = lambda: hud_woken.append(True)
        aura.ui = SimpleNamespace(
            write_log=lambda _m: None,
            show_background_transcript=lambda _t: None,
            show_background_reply=lambda _m: None,
            show_background_orb=lambda: pytest.fail("must not open background orb"),
        )

        # Simulate Gemini streaming "AURA," then "you up?" plus a spontaneous reply, then turn_complete
        events = [
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                data=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    output_transcription=None,
                    input_transcription=SimpleNamespace(text="AURA,"),
                    turn_complete=False,
                ),
            ),
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                data=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    output_transcription=None,
                    input_transcription=SimpleNamespace(text="you up?"),
                    turn_complete=False,
                ),
            ),
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                data=b"\x01\x02" * 1200,  # spontaneous Gemini audio must be suppressed
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    output_transcription=SimpleNamespace(text="Yes, I am here!"),
                    input_transcription=None,
                    turn_complete=False,
                ),
            ),
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                data=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    output_transcription=None,
                    input_transcription=None,
                    turn_complete=True,
                ),
            ),
        ]

        class FakeSession:
            def __init__(self):
                self._first = True

            async def receive(self):
                if not self._first:
                    raise asyncio.CancelledError()
                self._first = False
                for ev in events:
                    yield ev

            async def send_client_content(self, turns=None, turn_complete=True):
                sent_prompts.append((turns, turn_complete))
                aura._turn_done_event.set()

        aura.session = FakeSession()
        with pytest.raises(asyncio.CancelledError):
            await aura._receive_audio()

        # Yield once so the scheduled _deliver_wake_greeting task executes
        await asyncio.sleep(0.05)

        assert hud_woken == [True]
        assert audio_queue.empty()  # spontaneous audio was discarded
        assert len(sent_prompts) == 1
        assert YOU_UP_REPLY in sent_prompts[0][0]["parts"][0]["text"]

    asyncio.run(run_test())


def test_main_window_bring_to_front_preserves_maximized_and_calls_platform(monkeypatch):
    from PyQt6.QtCore import Qt
    from ui import MainWindow

    calls = []
    monkeypatch.setattr(
        "platform_bg.bring_window_to_front",
        lambda w: calls.append(("platform_front", w)),
    )
    monkeypatch.setattr(
        "ui.QTimer.singleShot",
        lambda _ms, _fn: None,
    )

    # Case 1: Maximized & visible behind other windows
    win_max = SimpleNamespace(
        _leave_background_mode=lambda: calls.append("leave_bg"),
        isMinimized=lambda: False,
        isVisible=lambda: True,
        windowState=lambda: Qt.WindowState.WindowMaximized,
        showMaximized=lambda: calls.append("showMaximized"),
        showNormal=lambda: calls.append("showNormal"),
        _apply_state=lambda s: calls.append(("state", s)),
        raise_=lambda: calls.append("raise"),
        activateWindow=lambda: calls.append("activate"),
        _ensure_default_workspace=lambda: None,
        show_cinematic_opening=lambda: calls.append("cinematic"),
    )
    win_max._bring_to_front = lambda: MainWindow._bring_to_front(win_max)

    MainWindow._wake_main_hud(win_max)

    assert "showMaximized" not in calls
    assert "showNormal" not in calls
    assert "cinematic" not in calls
    assert "raise" in calls
    assert "activate" in calls
    assert ("platform_front", win_max) in calls

    # Case 2: Minimized (previously maximized) -> restores maximized + cinematic + front
    calls.clear()
    win_min = SimpleNamespace(
        _leave_background_mode=lambda: calls.append("leave_bg"),
        isMinimized=lambda: True,
        isVisible=lambda: True,
        windowState=lambda: Qt.WindowState.WindowMaximized | Qt.WindowState.WindowMinimized,
        showMaximized=lambda: calls.append("showMaximized"),
        showNormal=lambda: calls.append("showNormal"),
        _apply_state=lambda s: calls.append(("state", s)),
        raise_=lambda: calls.append("raise"),
        activateWindow=lambda: calls.append("activate"),
        _ensure_default_workspace=lambda: None,
        show_cinematic_opening=lambda: calls.append("cinematic"),
    )
    win_min._bring_to_front = lambda: MainWindow._bring_to_front(win_min)

    MainWindow._wake_main_hud(win_min)

    assert "showMaximized" in calls
    assert "cinematic" in calls
    assert ("platform_front", win_min) in calls

    # Case 3: Hidden in background -> shows maximized + cinematic + front
    calls.clear()
    win_bg = SimpleNamespace(
        _leave_background_mode=lambda: calls.append("leave_bg"),
        isMinimized=lambda: False,
        isVisible=lambda: False,
        windowState=lambda: Qt.WindowState.WindowNoState,
        showMaximized=lambda: calls.append("showMaximized"),
        showNormal=lambda: calls.append("showNormal"),
        _apply_state=lambda s: calls.append(("state", s)),
        raise_=lambda: calls.append("raise"),
        activateWindow=lambda: calls.append("activate"),
        _ensure_default_workspace=lambda: None,
        show_cinematic_opening=lambda: calls.append("cinematic"),
    )
    win_bg._bring_to_front = lambda: MainWindow._bring_to_front(win_bg)

    MainWindow._wake_main_hud(win_bg)

    assert "showMaximized" in calls
    assert "cinematic" in calls
    assert ("platform_front", win_bg) in calls


def test_platform_bring_window_to_front_noop_non_windows(monkeypatch):
    import platform_bg

    monkeypatch.setattr(platform_bg.sys, "platform", "linux")
    platform_bg.bring_window_to_front(SimpleNamespace(winId=lambda: 123))
    platform_bg.bring_window_to_front(None)


def test_platform_bring_window_to_front_calls_win32_topmost_and_foreground(monkeypatch):
    import ctypes
    import platform_bg

    if sys.platform != "win32":
        pytest.skip("Windows-specific Win32 test")

    order = []
    fake_user32 = MagicMock()
    fake_user32.IsIconic.return_value = True
    fake_user32.GetForegroundWindow.return_value = 999
    fake_user32.GetWindowThreadProcessId.return_value = 42
    fake_user32.AttachThreadInput.return_value = True
    fake_user32.ShowWindow.side_effect = lambda _h, cmd: order.append(("ShowWindow", cmd)) or True
    fake_user32.SetWindowPos.side_effect = lambda _h, after, *_a: order.append(("SetWindowPos", after.value)) or True
    fake_user32.BringWindowToTop.side_effect = lambda _h: order.append(("BringWindowToTop",)) or True
    fake_user32.SetForegroundWindow.side_effect = lambda _h: order.append(("SetForegroundWindow",)) or True

    fake_kernel32 = MagicMock()
    fake_kernel32.GetCurrentThreadId.return_value = 7

    def fake_windll(name, use_last_error=True):
        return fake_user32 if name == "user32" else fake_kernel32

    scheduled = []
    monkeypatch.setattr(ctypes, "WinDLL", fake_windll)
    monkeypatch.setattr("PyQt6.QtCore.QTimer.singleShot", lambda ms, fn: scheduled.append((ms, fn)))

    fake_widget = SimpleNamespace(winId=lambda: 12345, windowState=lambda: 0x00000002)
    platform_bg.bring_window_to_front(fake_widget)

    from ctypes import wintypes

    assert order[0] == ("ShowWindow", 3)  # SW_SHOWMAXIMIZED
    assert order[1] == ("SetWindowPos", wintypes.HWND(-1).value)  # HWND_TOPMOST
    assert ("BringWindowToTop",) in order
    assert ("SetForegroundWindow",) in order
    assert len(scheduled) == 1
    scheduled[0][1]()
    assert order[-1] == ("SetWindowPos", wintypes.HWND(-2).value)  # HWND_NOTOPMOST


@pytest.mark.parametrize(
    "phrase",
    [
        "Wake Up, Daddy's Home",
        "wake up daddy's home",
        "wake up daddys home",
        "wake up daddy is home",
        "wake up daddy home",
        "AURA, wake up, daddy's home!",
        "Hey AURA wake up daddy's home",
    ],
)
def test_is_daddys_home_phrase_matches_variations(phrase):
    assert is_daddys_home_phrase(phrase) is True


@pytest.mark.parametrize(
    "phrase",
    [
        "",
        "daddy's home",
        "wake up",
        "wake up time",
        "hey aura",
        "aura you up",
    ],
)
def test_is_daddys_home_phrase_rejects_non_matches(phrase):
    assert is_daddys_home_phrase(phrase) is False


def test_daddys_home_partial_prefix_detection():
    assert is_daddys_home_partial_prefix("wake") is True
    assert is_daddys_home_partial_prefix("wake up") is True
    assert is_daddys_home_partial_prefix("wake up daddy") is True
    assert is_daddys_home_partial_prefix("wake up daddy's") is True
    assert is_daddys_home_partial_prefix("hey aura wake up") is True
    assert is_daddys_home_partial_prefix("wake up time") is False
    assert is_daddys_home_partial_prefix("open notepad") is False


def test_update_wake_detection_state_handles_daddys_home():
    # Direct match fires immediately
    kind, since, text = _update_wake_detection_state(
        "Wake Up, Daddy's Home", False, 10.0, None, ""
    )
    assert kind == "daddys_home"
    assert since is None
    assert text == ""

    # Prefixed with "aura" holds the grace window instead of flashing orb
    kind, since, text = _update_wake_detection_state("hey aura", False, 10.0, None, "")
    assert kind is None
    kind, since, text = _update_wake_detection_state("wake up", False, 10.3, since, text)
    assert kind is None
    kind, since, text = _update_wake_detection_state("daddy's home", False, 10.6, since, text)
    assert kind == "daddys_home"
    assert since is None


def test_background_daddys_home_opens_main_hud_never_orb_and_arms_engine_first():
    order = []
    overlay_called = []
    controller = SimpleNamespace(
        paused=False,
        app=SimpleNamespace(property=lambda _name: False),
        _show_overlay=lambda: overlay_called.append(True),
        _wake_main_hud_from_controller=lambda: order.append("wake_hud"),
        ui=SimpleNamespace(write_log=lambda msg: order.append(("log", msg))),
        aura=SimpleNamespace(
            wake_from_daddys_home=lambda: order.append("arm_daddys_home"),
            wake_from_word=lambda **_kw: order.append("wake_word"),
        ),
    )

    BackgroundController._daddys_home_detected(controller)

    assert overlay_called == []
    assert order[0] == "arm_daddys_home"
    assert order[1] == "wake_hud"
    assert any(isinstance(item, tuple) and item[0] == "log" for item in order)


def _make_wake_aura():
    import threading
    from main import AuraLive

    aura = AuraLive.__new__(AuraLive)
    aura._shutdown_event = threading.Event()
    aura._manual_pause_event = threading.Event()
    aura._wake_greeting_pending = threading.Event()
    aura._you_up_greeting_pending = threading.Event()
    aura._daddys_home_greeting_pending = threading.Event()
    aura._wake_briefing_pending = threading.Event()
    aura._briefing_lock = threading.Lock()
    aura._briefing_sent = False
    aura._wake_requested_event = threading.Event()
    aura._loop = None
    aura._wake_async_event = None
    aura.session = None
    aura._local_mode_active = False
    aura._local_brain = None
    return aura


def test_morning_briefing_fires_only_on_first_wake_from_you_up(monkeypatch):
    monkeypatch.setattr("main.get_brief_enabled", lambda: True)
    aura = _make_wake_aura()

    # 1st wake via "AURA, You Up?" -> reply AND briefing
    assert aura.wake_from_you_up() is True
    aura.wake_from_word(greeting=True)  # must not overwrite
    assert aura._take_you_up_greeting() is True
    assert aura._take_wake_briefing() is True
    assert aura._take_wake_greeting() is False

    # 2nd wake via "AURA, You Up?" -> reply ONLY, no briefing
    assert aura.wake_from_you_up() is False
    assert aura._take_you_up_greeting() is True
    assert aura._take_wake_briefing() is False

    # Subsequent wake via clap or Daddy's Home -> no briefing (Daddy's Home still gets its reply)
    assert aura.wake_from_clap() is False
    assert aura._take_wake_briefing() is False
    assert aura.wake_from_daddys_home() is False
    assert aura._take_you_up_greeting() is False
    assert aura._take_daddys_home_greeting() is True
    assert aura._take_wake_briefing() is False


def test_morning_briefing_fires_only_on_first_wake_from_clap_then_never_repeats(monkeypatch):
    monkeypatch.setattr("main.get_brief_enabled", lambda: True)
    aura = _make_wake_aura()

    # 1st wake via clap -> briefing claimed, no generic wake greeting
    assert aura.wake_from_clap() is True
    aura.wake_from_word(greeting=True)
    assert aura._take_wake_briefing() is True
    assert aura._take_wake_greeting() is False
    assert aura._take_you_up_greeting() is False
    assert aura._take_daddys_home_greeting() is False

    # Subsequent wake via "AURA, You Up?" -> reply ONLY, no briefing
    assert aura.wake_from_you_up() is False
    assert aura._take_you_up_greeting() is True
    assert aura._take_daddys_home_greeting() is False
    assert aura._take_wake_briefing() is False

    # Subsequent wake via "Wake Up, Daddy's Home" -> hardcoded reply ONLY, no briefing
    assert aura.wake_from_daddys_home() is False
    assert aura._take_you_up_greeting() is False
    assert aura._take_daddys_home_greeting() is True
    assert aura._take_wake_briefing() is False


def test_morning_briefing_fires_only_on_first_wake_from_daddys_home_with_hardcoded_reply(monkeypatch):
    monkeypatch.setattr("main.get_brief_enabled", lambda: True)
    aura = _make_wake_aura()

    assert DADDYS_HOME_REPLY == "Welcome Home, Sir"

    # 1st wake via "Wake Up, Daddy's Home" -> hardcoded reply AND briefing
    assert aura.wake_from_daddys_home() is True
    aura.wake_from_word(greeting=True)
    assert aura._take_you_up_greeting() is False
    assert aura._take_daddys_home_greeting() is True
    assert aura._take_wake_greeting() is False
    assert aura._take_wake_briefing() is True

    # 2nd wake via "Wake Up, Daddy's Home" -> hardcoded reply ONLY, NO briefing
    assert aura.wake_from_daddys_home() is False
    assert aura._take_you_up_greeting() is False
    assert aura._take_daddys_home_greeting() is True
    assert aura._take_wake_greeting() is False
    assert aura._take_wake_briefing() is False

    # Subsequent wake via "AURA, You Up?" -> reply ONLY, no briefing
    assert aura.wake_from_you_up() is False
    assert aura._take_you_up_greeting() is True
    assert aura._take_daddys_home_greeting() is False
    assert aura._take_wake_briefing() is False


def test_clap_first_wake_skips_competing_butler_greeting():
    from aura_features import FeatureRegistry

    registry = FeatureRegistry()
    spoken = []
    logs = []
    order = []

    ui = SimpleNamespace(
        _win=SimpleNamespace(
            hud=SimpleNamespace(_tmr=SimpleNamespace(isActive=lambda: True, start=lambda: None)),
            _presence_card_sig=SimpleNamespace(emit=lambda *a: order.append(("card", a[2]))),
        ),
        show_cinematic_opening=lambda: order.append("cinematic"),
        set_state=lambda _s: None,
        write_log=lambda m: logs.append(m),
        show_background_reply=lambda m: spoken.append(("bg", m)),
    )
    aura = SimpleNamespace(
        wake_from_clap=lambda: (order.append("wake_from_clap") or True),
        set_background_idle_mode=lambda _e: None,
        is_waiting_for_wake=lambda: True,
        wake_from_word=lambda: order.append("wake_from_word"),
        warmup_engine=lambda: None,
        speak_presence_reply=lambda text, **_kw: spoken.append(("speak", text)),
    )
    bg_controller = SimpleNamespace(
        _stop_wake_listener=lambda: None,
        _show_main_window=lambda: order.append("show_main"),
    )

    registry._on_double_clap(None, ui, aura, bg_controller)

    assert order[0] == "wake_from_clap"
    assert order[1] == "show_main"
    assert spoken == []
    assert any("morning briefing" in line.lower() for line in logs)
    assert ("card", "BRIEFING") in order


def test_clap_subsequent_wake_keeps_butler_greeting():
    from aura_features import FeatureRegistry

    registry = FeatureRegistry()
    spoken = []

    ui = SimpleNamespace(
        _win=SimpleNamespace(
            hud=SimpleNamespace(_tmr=SimpleNamespace(isActive=lambda: True, start=lambda: None)),
            _presence_card_sig=SimpleNamespace(emit=lambda *_a: None),
        ),
        show_cinematic_opening=lambda: None,
        set_state=lambda _s: None,
        write_log=lambda _m: None,
        show_background_reply=lambda _m: None,
    )
    aura = SimpleNamespace(
        wake_from_clap=lambda: False,
        set_background_idle_mode=lambda _e: None,
        is_waiting_for_wake=lambda: False,
        warmup_engine=lambda: None,
        speak_presence_reply=lambda text, **_kw: spoken.append(text),
    )
    bg_controller = SimpleNamespace(
        _stop_wake_listener=lambda: None,
        _show_main_window=lambda: None,
    )

    registry._on_double_clap(None, ui, aura, bg_controller)

    assert len(spoken) == 1
    assert "Welcome home" in spoken[0]


def test_windows_autostart_creates_silent_non_admin_background_shortcut(monkeypatch, tmp_path):
    import sys
    from types import ModuleType
    import platform_bg

    if sys.platform != "win32":
        pytest.skip("Windows-specific shortcut test")

    saved = {}

    class FakeShortcut:
        def Save(self):
            saved["saved"] = True
            saved["TargetPath"] = self.TargetPath
            saved["Arguments"] = self.Arguments
            saved["WorkingDirectory"] = self.WorkingDirectory
            saved["WindowStyle"] = self.WindowStyle

    class FakeShell:
        def CreateShortcut(self, path):
            saved["path"] = path
            return FakeShortcut()

    fake_win32 = ModuleType("win32com")
    fake_client = ModuleType("win32com.client")
    fake_client.Dispatch = lambda _name: FakeShell()
    fake_win32.client = fake_client
    monkeypatch.setitem(sys.modules, "win32com", fake_win32)
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(platform_bg, "APP_ROOT", tmp_path / "aura")
    monkeypatch.setattr(platform_bg.sys, "frozen", False, raising=False)
    monkeypatch.setattr(platform_bg.sys, "executable", str(tmp_path / "python.exe"))
    (tmp_path / "pythonw.exe").write_text("", encoding="utf-8")

    platform_bg.autostart_enable()

    assert saved["saved"] is True
    assert saved["TargetPath"].endswith("pythonw.exe")
    assert "--background" in saved["Arguments"]
    assert saved["WindowStyle"] == 7
    assert "runas" not in saved["Arguments"].lower()


def test_local_you_up_first_wake_speaks_reply_then_briefing(monkeypatch):
    from main import AuraLive

    monkeypatch.setattr("main.get_brief_enabled", lambda: True)
    order = []
    aura = _make_wake_aura()
    aura._asst_name = "A.U.R.A"
    aura._turn_done_event = asyncio.Event()
    aura._local_first_audio_pending = True
    aura._local_brain = object()
    aura._local_mode_active = True
    aura._background_idle_mode = True
    aura.set_background_idle_mode = lambda _e: None
    aura.set_speaking = lambda _s: None
    aura.ui = SimpleNamespace(
        wake_main_hud=lambda: order.append("wake_hud"),
        write_log=lambda _m: None,
    )

    async def fake_speak(sentence):
        order.append(("speak", sentence))
        return True

    async def fake_briefing():
        order.append("briefing")

    aura._local_speak_sentence = fake_speak
    aura._send_local_morning_briefing = fake_briefing

    asyncio.run(aura._local_turn("AURA, You Up?"))
    assert order == ["wake_hud", ("speak", YOU_UP_REPLY), "briefing"]

    # Second call: speaks reply only, NO briefing
    order.clear()
    asyncio.run(aura._local_turn("AURA, You Up?"))
    assert order == ["wake_hud", ("speak", YOU_UP_REPLY)]

    # Subsequent Daddy's Home: hardcoded reply ONLY, NO briefing
    order.clear()
    asyncio.run(aura._local_turn("Wake Up, Daddy's Home"))
    assert order == ["wake_hud", ("speak", DADDYS_HOME_REPLY)]


def test_local_daddys_home_first_wake_speaks_reply_then_briefing(monkeypatch):
    monkeypatch.setattr("main.get_brief_enabled", lambda: True)
    order = []
    aura = _make_wake_aura()
    aura._asst_name = "A.U.R.A"
    aura._turn_done_event = asyncio.Event()
    aura._local_first_audio_pending = True
    aura._local_brain = object()
    aura._local_mode_active = True
    aura._background_idle_mode = True
    aura.set_background_idle_mode = lambda _e: None
    aura.set_speaking = lambda _s: None
    aura.ui = SimpleNamespace(
        wake_main_hud=lambda: order.append("wake_hud"),
        write_log=lambda _m: None,
    )

    async def fake_speak(sentence):
        order.append(("speak", sentence))
        return True

    async def fake_briefing():
        order.append("briefing")

    aura._local_speak_sentence = fake_speak
    aura._send_local_morning_briefing = fake_briefing

    # First wake: speaks "Welcome Home, Sir" BEFORE morning briefing
    asyncio.run(aura._local_turn("Wake Up, Daddy's Home"))
    assert order == ["wake_hud", ("speak", "Welcome Home, Sir"), "briefing"]

    # Second wake: speaks "Welcome Home, Sir" ONLY, no briefing
    order.clear()
    asyncio.run(aura._local_turn("Wake Up, Daddy's Home"))
    assert order == ["wake_hud", ("speak", "Welcome Home, Sir")]


def test_gemini_receive_audio_intercepts_daddys_home_speaks_reply_then_briefing(monkeypatch):
    from main import AuraLive

    monkeypatch.setattr("main.get_brief_enabled", lambda: True)

    async def run_test():
        hud_woken = []
        briefings = []
        sent_prompts = []
        audio_queue = asyncio.Queue()
        aura = _make_wake_aura()
        aura._asst_name = "A.U.R.A"
        aura._resume_handle = None
        aura._go_away_reconnect_pending = False
        aura._background_response_started = None
        aura._background_retrying = False
        aura._interrupted = False
        aura._background_idle_mode = True
        aura._background_assistant_config = {"speak_responses": True}
        aura._gemini_local_voice_override = False
        aura._turn_done_event = asyncio.Event()
        aura._jitter_buffer = None
        aura._visemes = SimpleNamespace(feed_text=lambda _t: None, reset=lambda: None)
        aura._play_cursor = 0.0
        aura.audio_in_queue = audio_queue
        aura._last_user_speech = 0.0
        aura._background_state = None
        aura._session_end_event = asyncio.Event()
        aura.set_speaking = lambda _s: None
        aura.set_background_idle_mode = lambda enabled: setattr(aura, "_background_idle_mode", enabled)
        aura._finish_background_response_watch = lambda: None
        aura._set_background_state = lambda *_a: None
        aura._wake_main_hud = lambda: hud_woken.append(True)
        aura.ui = SimpleNamespace(
            write_log=lambda _m: None,
            show_background_transcript=lambda _t: None,
            show_background_reply=lambda _m: None,
            show_background_orb=lambda: pytest.fail("must not open background orb"),
        )

        async def fake_briefing():
            briefings.append("briefing")

        aura._send_startup_briefing = fake_briefing

        events = [
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                data=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    output_transcription=None,
                    input_transcription=SimpleNamespace(text="Wake Up,"),
                    turn_complete=False,
                ),
            ),
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                data=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    output_transcription=None,
                    input_transcription=SimpleNamespace(text="Daddy's Home"),
                    turn_complete=False,
                ),
            ),
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                data=b"\x01\x02" * 600,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    output_transcription=SimpleNamespace(text="Hey there!"),
                    input_transcription=None,
                    turn_complete=False,
                ),
            ),
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                data=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    output_transcription=None,
                    input_transcription=None,
                    turn_complete=True,
                ),
            ),
        ]

        class FakeSession:
            def __init__(self):
                self._first = True

            async def receive(self):
                if not self._first:
                    raise asyncio.CancelledError()
                self._first = False
                for ev in events:
                    yield ev

            async def send_client_content(self, turns=None, turn_complete=True):
                sent_prompts.append((turns, turn_complete))
                briefings.append("reply")
                aura._turn_done_event.set()

        aura.session = FakeSession()
        with pytest.raises(asyncio.CancelledError):
            await aura._receive_audio()

        await asyncio.sleep(0.65)
        assert hud_woken == [True]
        assert audio_queue.empty()
        assert len(sent_prompts) == 1
        assert DADDYS_HOME_REPLY in sent_prompts[0][0]["parts"][0]["text"]
        assert briefings == ["reply", "briefing"]

    asyncio.run(run_test())
