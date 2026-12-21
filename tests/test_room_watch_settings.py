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


def test_earth_cover_ignores_expanded_floating_mode():
    import ui

    stub = SimpleNamespace(
        _earth_box=SimpleNamespace(isVisible=lambda: True, _maximized=True, _fullscreen=False)
    )
    assert ui.MainWindow._earth_is_covering(stub) is False

    stub._earth_box._fullscreen = True
    assert ui.MainWindow._earth_is_covering(stub) is True
