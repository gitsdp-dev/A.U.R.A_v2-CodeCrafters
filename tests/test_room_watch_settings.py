import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QByteArray, QBuffer, QIODevice
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from core import camera
from memory import config_manager


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def _jpeg_bytes(w: int = 64, h: int = 48) -> bytes:
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(0x00FFAA00)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "JPEG")
    return bytes(ba)


def test_camera_indices_and_resolve():
    assert camera.camera_indices(2, fallback=False) == (2,)
    assert camera.camera_indices(2, fallback=True, max_devices=4) == (2, 0, 1, 3)

    cams = [
        {"index": 0, "name": "Integrated Camera", "id": "a"},
        {"index": 1, "name": "Logi C270 HD WebCam", "id": "b"},
    ]
    assert camera.resolve_camera_index(0, "Logi C270 HD WebCam", cameras=cams) == 1
    assert camera.resolve_camera_index(0, "logi c270 hd webcam", cameras=cams) == 1
    assert camera.resolve_camera_index(3, "Missing Camera", cameras=cams) == 3
    assert camera.resolve_camera_index(-2, "", cameras=cams) == 0


def test_open_camera_uses_custom_backends():
    calls = []

    class FakeCap:
        def __init__(self, idx, backend):
            calls.append((idx, backend))
            self._ok = (idx == 1 and backend == 77)

        def isOpened(self):
            return self._ok

        def read(self):
            return (True, object()) if self._ok else (False, None)

        def release(self):
            pass

    fake_cv2 = SimpleNamespace(VideoCapture=FakeCap)
    cap = camera.open_camera(fake_cv2, (1,), backends=(99, 77))
    assert cap is not None
    assert calls == [(1, 99), (1, 77)]


def test_config_manager_camera_helpers():
    with patch.object(
        config_manager,
        "load_api_keys",
        return_value={"camera_index": "2", "camera_name": "USB Cam"},
    ):
        assert config_manager.get_camera_device() == (2, "USB Cam")

    with patch.object(
        config_manager,
        "load_api_keys",
        return_value={"camera_index": "bad"},
    ):
        assert config_manager.get_camera_device() == (0, "")

    with patch.object(config_manager, "_patch_config") as mock_patch:
        config_manager.save_camera_device(-3, "  USB Cam  ")
        mock_patch.assert_called_once_with(camera_index=0, camera_name="USB Cam")


def test_room_watch_box_header_order_and_callbacks(app):
    import ui

    box = ui._RoomWatchBox()
    hdr_w = box.findChild(ui._DragHeader)
    assert hdr_w is not None
    hdr_layout = hdr_w.layout()
    items = []
    for i in range(hdr_layout.count()):
        w = hdr_layout.itemAt(i).widget()
        if isinstance(w, (QLabel, QPushButton)):
            items.append(w.text())

    live_idx = items.index("● LIVE")
    gear_idx = items.index("⚙")
    close_idx = items.index("✕")
    assert live_idx < gear_idx < close_idx

    called = []
    box.on_settings = lambda: called.append("settings")
    box._settings_btn.click()
    assert called == ["settings"]

    box.set_status("SWITCHING…", is_live=False)
    assert box._live_lbl.text() == "● OFF"
    assert box._img.text() == "SWITCHING…"

    assert box.set_frame(_jpeg_bytes()) is not None
    assert box._live_lbl.text() == "● LIVE"


def test_room_watch_settings_overlay_camera_only_does_not_touch_audio(app):
    import ui
    from core import audio_devices

    fake_cams = [
        {"index": 0, "name": "Built-in Cam", "id": "c0"},
        {"index": 1, "name": "Logi C270 HD WebCam", "id": "c1"},
    ]
    fake_cache = {"input": ["Mic A", "Mic B"], "output": []}

    with (
        patch("core.camera.list_cameras", return_value=fake_cams),
        patch.object(audio_devices, "_cache", fake_cache),
        patch("memory.config_manager.get_camera_device", return_value=(0, "Built-in Cam")),
        patch("memory.config_manager.get_input_device", return_value="Mic A"),
        patch("memory.config_manager.save_camera_device") as save_cam,
        patch("memory.config_manager.save_input_device") as save_mic,
    ):
        ov = ui.RoomWatchSettingsOverlay()
        emitted = []
        ov.applied.connect(lambda c, m: emitted.append((c, m)))

        # Select camera 1 only, leave mic on Mic A.
        ov._cam_box.setCurrentIndex(1)
        assert not ov.grab().isNull()
        ov._apply()

        save_cam.assert_called_once_with(1, "Logi C270 HD WebCam")
        save_mic.assert_not_called()
        assert emitted == [(True, False)]


def test_room_watch_settings_overlay_mic_only_and_noop(app):
    import ui
    from core import audio_devices

    fake_cams = [{"index": 0, "name": "Built-in Cam", "id": "c0"}]
    fake_cache = {"input": ["Mic A", "Mic B"], "output": []}

    with (
        patch("core.camera.list_cameras", return_value=fake_cams),
        patch.object(audio_devices, "_cache", fake_cache),
        patch("memory.config_manager.get_camera_device", return_value=(0, "Built-in Cam")),
        patch("memory.config_manager.get_input_device", return_value="Mic A"),
        patch("memory.config_manager.save_camera_device") as save_cam,
        patch("memory.config_manager.save_input_device") as save_mic,
    ):
        ov = ui.RoomWatchSettingsOverlay()
        emitted = []
        ov.applied.connect(lambda c, m: emitted.append((c, m)))

        # No-op Apply
        ov._apply()
        save_cam.assert_not_called()
        save_mic.assert_not_called()
        assert emitted == []

        # Mic change only
        mic_b_idx = ov._mic_box.findData("Mic B")
        assert mic_b_idx >= 0
        ov._mic_box.setCurrentIndex(mic_b_idx)
        ov._apply()
        save_cam.assert_not_called()
        save_mic.assert_called_once_with("Mic B")
        assert emitted == [(False, True)]


def test_main_window_room_settings_routing_keeps_voice_untouched():
    import ui

    calls = []
    stub = SimpleNamespace(
        _apply_room_camera_change=lambda: calls.append("camera"),
        _on_audio_devices_applied=lambda: calls.append("audio"),
    )
    ui.MainWindow._on_room_settings_applied(stub, True, False)
    assert calls == ["camera"]

    calls.clear()
    ui.MainWindow._on_room_settings_applied(stub, False, True)
    assert calls == ["audio"]

    calls.clear()
    ui.MainWindow._on_room_settings_applied(stub, True, True)
    assert calls == ["camera", "audio"]


def test_room_loop_hot_swaps_camera_without_exit():
    import ui

    opened = []
    released = []
    second_opened = threading.Event()
    quit_ev = threading.Event()

    class FakeFrame:
        shape = (48, 64, 3)

    class FakeCap:
        def __init__(self, label):
            self.label = label
            self.reads = 0

        def read(self):
            self.reads += 1
            return True, FakeFrame()

        def release(self):
            released.append(self.label)

    def fake_open(_cv2, *, allow_fallback=True):
        idx = len(opened)
        label = f"cam{idx}"
        opened.append((label, allow_fallback))
        if idx == 1:
            second_opened.set()
        return FakeCap(label)

    stub = SimpleNamespace(
        _room_gen=0,
        _room_wake=threading.Event(),
        _room_strict_open=False,
        _room_live=False,
        _face_cam_reported=True,
        _face_mode="off",
        _cam_relay=False,
        _cam_stop=threading.Event(),
        _room_frame_sig=SimpleNamespace(emit=lambda _b: None),
        _cam_frame_sig=SimpleNamespace(emit=lambda _b: None),
        _room_lost_sig=SimpleNamespace(emit=lambda: None),
        _room_status_sig=SimpleNamespace(emit=lambda _t, _l: None),
        _face_cam_sig=SimpleNamespace(emit=lambda _b: None),
        _face_on_frame=lambda _f: None,
        _room_open=fake_open,
    )

    fake_cv2 = SimpleNamespace(
        IMWRITE_JPEG_QUALITY=1,
        resize=lambda f, _sz: f,
        imencode=lambda _ext, _f, _p: (True, SimpleNamespace(tobytes=lambda: b"jpg")),
    )

    with patch.dict(sys.modules, {"cv2": fake_cv2}):
        t = threading.Thread(target=ui.MainWindow._room_loop, args=(stub, quit_ev), daemon=True)
        t.start()
        time.sleep(0.08)
        assert opened == [("cam0", True)]

        # Trigger live hot-swap (strict camera selection).
        stub._room_strict_open = True
        stub._room_gen += 1
        stub._room_wake.set()
        assert second_opened.wait(1.0)
        quit_ev.set()
        stub._room_wake.set()
        t.join(1.0)

    assert opened == [("cam0", True), ("cam1", False)]
    assert "cam0" in released
    assert "cam1" in released


def test_cam_loop_hot_swaps_camera_without_exit():
    import ui

    opened = []
    released = []
    second_opened = threading.Event()

    class FakeCap:
        def __init__(self, label):
            self.label = label

        def read(self):
            return True, object()

        def release(self):
            released.append(self.label)

    def fake_open(_cv2, *, allow_fallback=True):
        label = f"cam{len(opened)}"
        opened.append((label, allow_fallback))
        if len(opened) == 2:
            second_opened.set()
        return FakeCap(label)

    stub = SimpleNamespace(
        _cam_stop=threading.Event(),
        _cam_gen=0,
        _room_strict_open=False,
        _open_selected_camera=fake_open,
        _cam_frame_sig=SimpleNamespace(emit=lambda _b: None),
        _cam_stream_sig=SimpleNamespace(emit=lambda _b: None),
    )
    fake_cv2 = SimpleNamespace(
        IMWRITE_JPEG_QUALITY=1,
        imencode=lambda _ext, _f, _p: (True, SimpleNamespace(tobytes=lambda: b"jpg")),
    )

    with patch.dict(sys.modules, {"cv2": fake_cv2}):
        t = threading.Thread(target=ui.MainWindow._cam_loop, args=(stub,), daemon=True)
        t.start()
        time.sleep(0.08)
        assert opened == [("cam0", True)]

        stub._room_strict_open = True
        stub._cam_gen += 1
        assert second_opened.wait(1.0)
        stub._cam_stop.set()
        t.join(1.0)

    assert opened == [("cam0", True), ("cam1", False)]
    assert "cam0" in released
    assert "cam1" in released


def test_neural_map_window_hud_frame_and_mask(app):
    import ui

    view = QWidget()
    view.set_active = lambda _on: None
    view.cancel_scan = lambda: None
    win = ui._NeuralMapWindow(view)
    try:
        win.present()
        app.processEvents()
        assert not win.mask().isEmpty()
        assert win._outer.contentsMargins().left() == 8
        assert not win.grab().isNull()
        assert win._max_btn.text() == "▢"
    finally:
        win.hide()
        win.deleteLater()


def test_earth_cover_applies_to_expanded_and_fullscreen_modes():
    import ui

    stub = SimpleNamespace(
        _earth_box=SimpleNamespace(isVisible=lambda: True, _maximized=False, _fullscreen=False)
    )
    assert ui.MainWindow._earth_is_covering(stub) is False

    stub._earth_box._maximized = True
    assert ui.MainWindow._earth_is_covering(stub) is True

    stub._earth_box._fullscreen = True
    assert ui.MainWindow._earth_is_covering(stub) is True

    stub._earth_box.isVisible = lambda: False
    assert ui.MainWindow._earth_is_covering(stub) is False


def test_floating_earth_cover_keeps_news_and_fx_panels_visible_in_background():
    from PyQt6.QtCore import QRect
    import ui

    raised = []
    hidden = []

    class _Panel:
        def __init__(self, name):
            self.name = name
            self._closed = False
            self._visible = True
            self.user_moved = False

        def isVisible(self):
            return self._visible

        def isMinimized(self):
            return False

        def show(self):
            self._visible = True

        def hide(self):
            self._visible = False
            hidden.append(self.name)

        def reposition(self):
            pass

        def size(self):
            return QRect(0, 0, 560, 300).size()

        def setGeometry(self, _rect):
            pass

        def raise_(self):
            raised.append(self.name)

    earth = SimpleNamespace(
        isVisible=lambda: True,
        isWindow=lambda: True,
        _maximized=True,
        _fullscreen=False,
        raise_=lambda: raised.append("earth"),
    )
    news_video = _Panel("news_video")
    fx_graph = _Panel("fx_graph")
    agenda = _Panel("agenda")

    stub = SimpleNamespace(
        _news_shutting_down=False,
        _background_mode=False,
        _face_mode="off",
        _cinematic_opening=SimpleNamespace(isVisible=lambda: False),
        _earth_box=earth,
        _earth_cover_on=False,
        _earth_hidden_wins=[],
        _earth_content_above=False,
        _news_video_panel=news_video,
        _news_video_user_closed=False,
        _fx_graph_panel=fx_graph,
        _fx_graph_user_closed=False,
        _agenda_panel=agenda,
        _fx_graph_placement=lambda _sz: QRect(16, 554, 560, 260),
        _sync_reactor_buttons=lambda: None,
        isVisible=lambda: True,
        isMinimized=lambda: False,
    )
    stub._earth_is_window = lambda: ui.MainWindow._earth_is_window(stub)
    stub._earth_is_covering = lambda: ui.MainWindow._earth_is_covering(stub)
    stub._earth_float_panels = lambda: ui.MainWindow._earth_float_panels(stub)
    stub._earth_push_content_under = lambda: ui.MainWindow._earth_push_content_under(stub)
    stub._earth_hold_cover = lambda: ui.MainWindow._earth_hold_cover(stub)
    stub._earth_enter_cover = lambda: ui.MainWindow._earth_enter_cover(stub)
    stub._earth_leave_cover = lambda: ui.MainWindow._earth_leave_cover(stub)

    # Entering expanded OSIRIS keeps News Player, USD/INR graph, and Agenda open
    # and raises OSIRIS above them instead of hiding them.
    ui.MainWindow._earth_cover_sync(stub)
    assert stub._earth_cover_on is True
    assert hidden == []
    assert stub._earth_hidden_wins == []
    assert news_video.isVisible() is True
    assert fx_graph.isVisible() is True
    assert agenda.isVisible() is True
    assert raised == ["earth"]

    # Repeated 250ms sync ticks must NOT aggressively re-raise OSIRIS.
    ui.MainWindow._earth_cover_sync(stub)
    assert raised == ["earth"]

    # Restoring workspace panels while OSIRIS is covering un-hides FX graph (e.g.
    # after MainWindow minimize/restore) and raises OSIRIS back on top.
    fx_graph._visible = False
    ui.MainWindow._restore_workspace_panels(stub)
    assert news_video.isVisible() is True
    assert fx_graph.isVisible() is True
    assert hidden == []
    assert raised == ["earth", "earth"]

    # Closing/restoring OSIRIS clears cover flag with nothing parked to restore.
    earth._maximized = False
    ui.MainWindow._earth_cover_sync(stub)
    assert stub._earth_cover_on is False
    assert news_video.isVisible() is True
    assert fx_graph.isVisible() is True


def test_fx_graph_keeps_morning_briefing_slot_behind_covering_osiris(monkeypatch):
    from PyQt6.QtCore import QPoint, QRect, QSize
    import ui

    class _Box:
        def __init__(self, rect, *, is_window=False, maximized=False, fullscreen=False):
            self._rect = rect
            self._is_window = is_window
            self._maximized = maximized
            self._fullscreen = fullscreen

        def isVisible(self):
            return True

        def isWindow(self):
            return self._is_window

        def mapToGlobal(self, pt):
            return self._rect.topLeft() + pt

        def size(self):
            return self._rect.size()

        def width(self):
            return self._rect.width()

    class _Hud:
        def isVisible(self):
            return True

        def mapToGlobal(self, pt):
            return pt

        def width(self):
            return 1920

        def height(self):
            return 1032

        def reactor_geometry(self):
            return (960, 516, 175)

    monkeypatch.setattr(
        ui.QApplication,
        "screenAt",
        staticmethod(lambda _pt: SimpleNamespace(
            availableGeometry=lambda: QRect(0, 0, 1920, 1032),
            logicalDotsPerInch=lambda: 96.0,
        )),
    )

    stats_rect = QRect(10, 864, 196, 156)
    video_rect = QRect(16, 244, 560, 300)
    earth_expanded = _Box(QRect(154, 177, 1612, 770), is_window=True, maximized=True)

    win = SimpleNamespace(
        _content_panel=_Box(QRect(720, 102, 480, 180)),
        _news_video_panel=_Box(video_rect),
        _weather_widget=_Box(QRect(16, 104, 244, 130)),
        _right_panel=_Box(QRect(1570, 840, 340, 190)),
        _quick_drawer=None,
        _quiz_panel=None,
        _browser_win=None,
        _edge_win=None,
        _stream_win=None,
        _room_box=_Box(QRect(1660, 102, 244, 180)),
        _earth_box=earth_expanded,
        _stats_box=_Box(stats_rect),
        hud=_Hud(),
        mapToGlobal=lambda pt: pt,
        rect=lambda: QRect(0, 0, 1920, 1032),
        centralWidget=lambda: SimpleNamespace(
            height=lambda: 940,
            mapToGlobal=lambda pt: QPoint(0, 92) + pt,
        ),
    )
    win._earth_is_window = lambda: ui.MainWindow._earth_is_window(win)
    win._earth_is_covering = lambda: ui.MainWindow._earth_is_covering(win)

    # Expanded floating OSIRIS covers 84%x82%, yet FX graph must keep its
    # morning-briefing slot below Live TV and clear of System Stats.
    rect = ui.MainWindow._fx_graph_placement(win, QSize(560, 340))
    assert rect is not None
    assert rect.left() == video_rect.left()
    assert rect.top() == video_rect.bottom() + 1 + 10
    assert not rect.intersects(stats_rect)

    # Fullscreen floating OSIRIS behaves the same way.
    earth_expanded._fullscreen = True
    rect_fs = ui.MainWindow._fx_graph_placement(win, QSize(560, 340))
    assert rect_fs == rect

    # Even when Live TV is hidden and the search fallback runs, System Stats
    # must still be avoided.
    win._news_video_panel = None
    rect_no_video = ui.MainWindow._fx_graph_placement(win, QSize(560, 340))
    assert rect_no_video is not None
    assert not rect_no_video.intersects(stats_rect)

    # When OSIRIS is compact (not covering), it remains an obstacle for FX search.
    earth_compact = _Box(QRect(1200, 300, 700, 500), is_window=True, maximized=False)
    win._earth_box = earth_compact
    rect_compact = ui.MainWindow._fx_graph_placement(win, QSize(560, 340))
    assert rect_compact is not None
    assert not rect_compact.intersects(stats_rect)
    assert not rect_compact.intersects(earth_compact._rect)


def test_floating_earth_waits_for_main_window_show_and_respects_face_gate():
    import ui

    events = []

    class _Earth:
        def __init__(self, *, is_window=True, visible=False):
            self._is_window = is_window
            self._visible = visible

        def isWindow(self):
            return self._is_window

        def isVisible(self):
            return self._visible

        def show(self):
            self._visible = True
            events.append("show")

        def raise_(self):
            events.append("raise")

    earth = _Earth(is_window=True, visible=False)
    stub = SimpleNamespace(
        _earth_box=earth,
        _background_mode=False,
        _earth_user_closed=False,
        _face_mode="pending",
        _position_earth_box=lambda: events.append("position"),
    )
    stub._earth_is_window = lambda: ui.MainWindow._earth_is_window(stub)

    # Blocked while face unlock is pending/active
    ui.MainWindow._show_floating_earth_if_ready(stub)
    assert earth.isVisible() is False
    assert events == []

    # Blocked while user closed OSIRIS
    stub._face_mode = "off"
    stub._earth_user_closed = True
    ui.MainWindow._show_floating_earth_if_ready(stub)
    assert earth.isVisible() is False
    assert events == []

    # Blocked in background mode
    stub._earth_user_closed = False
    stub._background_mode = True
    ui.MainWindow._show_floating_earth_if_ready(stub)
    assert earth.isVisible() is False
    assert events == []

    # Shown (positioned first) once MainWindow shows with face unlock off
    stub._background_mode = False
    ui.MainWindow._show_floating_earth_if_ready(stub)
    assert earth.isVisible() is True
    assert events == ["position", "show", "raise"]

    # _leave_background_mode does not prematurely show OSIRIS while face unlock is pending
    events.clear()
    earth._visible = False
    stub._background_mode = True
    stub._face_mode = "deferred"
    stub._face_gate = SimpleNamespace(clear=lambda: None)
    stub._schedule_face_timeout = lambda: None
    stub._room_enabled = False
    stub._weather_user_closed = True
    ui.MainWindow._leave_background_mode(stub)
    assert stub._face_mode == "pending"
    assert earth.isVisible() is False
    assert events == []

    # _ensure_default_workspace shows OSIRIS once face unlock finishes
    stub._face_mode = "unlocked"
    stub._default_workspace_launched = False
    stub._news_shutting_down = False
    stub._ready = True
    stub._cinematic_opening = SimpleNamespace(isVisible=lambda: False)
    stub._overlay = None
    stub._content_panel = None
    stub._news_video_user_closed = True
    stub._fx_graph_user_closed = True
    stub._position_corner_panels = lambda: None
    stub._sync_reactor_buttons = lambda: None
    stub.isVisible = lambda: True
    stub.isMinimized = lambda: False
    ui.MainWindow._ensure_default_workspace(stub)
    assert earth.isVisible() is True
    assert events == ["position", "show", "raise"]


def test_main_window_init_does_not_show_floating_earth_before_main_window():
    import ast
    from pathlib import Path

    source = Path("ui.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    main_cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MainWindow"
    )
    init_fn = next(
        n for n in main_cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"
    )
    show_guards = []
    for node in ast.walk(init_fn):
        if isinstance(node, ast.If):
            has_earth_show = any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "show"
                and isinstance(call.func.value, ast.Attribute)
                and call.func.value.attr == "_earth_box"
                for call in ast.walk(node)
            )
            if has_earth_show:
                show_guards.append(ast.unparse(node.test))
    assert show_guards, "Expected guarded _earth_box.show() in MainWindow.__init__"
    assert any("isWindow" in g for g in show_guards)


def test_floating_room_watch_settings_opens_above_earth_and_routes_alerts(app):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtWidgets import QMainWindow
    from core import audio_devices
    import ui

    alerts_called = []

    class _FakeMain(QMainWindow):
        def _open_room_watch_alerts(self):
            alerts_called.append(True)

    main = _FakeMain()
    main.setGeometry(100, 80, 1280, 720)
    central = QWidget(main)
    main.setCentralWidget(central)
    main.show()

    # Simulate the floating God's Eye View window (compact / minimised size).
    earth = QWidget(main, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
    earth.setGeometry(900, 260, 420, 320)
    earth.show()
    earth.raise_()

    fake_cams = [{"index": 0, "name": "Built-in Cam", "id": "c0"}]
    fake_cache = {"input": ["Mic A"], "output": []}
    with (
        patch("core.camera.list_cameras", return_value=fake_cams),
        patch.object(audio_devices, "_cache", fake_cache),
        patch("memory.config_manager.get_camera_device", return_value=(0, "Built-in Cam")),
        patch("memory.config_manager.get_input_device", return_value="Mic A"),
    ):
        ov = ui.RoomWatchSettingsOverlay(parent=main, floating=True)
        assert ov.isWindow()
        assert bool(ov.windowFlags() & Qt.WindowType.Tool)
        assert bool(ov.windowFlags() & Qt.WindowType.FramelessWindowHint)

        # Alerts button still resolves MainWindow when floating.
        ov._open_alerts_dialog()
        assert alerts_called == [True]

        room_box = QWidget(central)
        room_box.setGeometry(980, 90, 260, 170)
        room_box.show()

        stub = SimpleNamespace(
            centralWidget=lambda: central,
            _room_settings_ov=ov,
            _room_box=room_box,
            _on_room_settings_applied=lambda _c, _m: None,
        )
        stub._position_room_settings = lambda: ui.MainWindow._position_room_settings(stub)
        ui.MainWindow._toggle_room_settings(stub)

        assert ov.isVisible()
        expected_x = max(8, min(room_box.x() + room_box.width() - ov.width(), central.width() - ov.width() - 8))
        expected_y = room_box.y() + room_box.height() + 6
        expected = central.mapToGlobal(QPoint(expected_x, expected_y))
        assert ov.pos() == expected

        # Re-raising keeps Room Watch settings above God's Eye View.
        earth.raise_()
        ui.MainWindow._raise_room_settings_if_visible(stub)
        assert ov.isVisible()

        ov.close()

    earth.close()
    main.close()
