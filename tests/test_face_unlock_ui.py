import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QBuffer, QIODevice, QRect
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QWidget

import ui
from ui import C, FaceLockOverlay, MainWindow


_APP = QApplication.instance() or QApplication([])


def _make_jpeg_bytes(width: int = 640, height: int = 480) -> bytes:
    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(0x224466)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "JPG")
    return bytes(buf.data())


def test_face_lock_overlay_has_larger_responsive_preview_and_paints():
    parent = QWidget()
    parent.resize(1920, 1080)
    parent.show()
    overlay = FaceLockOverlay(parent)
    overlay.setGeometry(parent.rect())
    overlay.set_mode("lock")
    overlay.show()
    _APP.processEvents()

    assert overlay._preview.width() == 640
    assert overlay._preview.height() == 480

    overlay.set_frame(_make_jpeg_bytes())
    overlay.set_face_box((0.30, 0.20, 0.25, 0.35))
    overlay._step_anim()
    overlay.repaint()

    overlay.set_status("ACCESS GRANTED", C.GREEN)
    assert overlay._accent == C.GREEN
    overlay.repaint()

    # Shrink to minimum window size and confirm preview scales down cleanly
    parent.resize(820, 580)
    overlay.setGeometry(parent.rect())
    _APP.processEvents()
    assert overlay._preview.width() >= 360
    assert overlay._preview.height() >= 270
    assert overlay._preview.width() < 640

    overlay.hide()
    parent.close()


def test_face_cover_hides_stats_and_command_boxes_and_restores_them():
    central = QWidget()
    central.resize(1280, 800)
    central.show()

    left_panel = QWidget(central)
    stats_box = QWidget(left_panel)
    stats_box.show()
    left_panel.show()

    right_panel = QWidget(central)
    right_panel.show()

    room_box = QWidget(central)
    room_box.show()

    overlay = FaceLockOverlay(central)

    positioned = []
    fake = SimpleNamespace(
        centralWidget=lambda: central,
        _face_overlay=overlay,
        _face_mode="lock",
        _face_prev_enabled={},
        _face_prev_visible={},
        _left_panel=left_panel,
        _stats_box=stats_box,
        _right_panel=right_panel,
        _room_box=room_box,
        _mute_btn=None,
        _interrupt_btn=None,
        _drawer_btn=None,
        _close_drawer=lambda: None,
        _sync_reactor_buttons=lambda: None,
        _position_corner_panels=None,
        _is_face_cover_active=None,
        _face_lock_widgets=None,
    )
    fake._is_face_cover_active = lambda: MainWindow._is_face_cover_active(fake)
    fake._face_lock_widgets = lambda: MainWindow._face_lock_widgets(fake)

    def _pos_corners():
        positioned.append(True)
        MainWindow._position_corner_panels(fake)

    fake._position_corner_panels = _pos_corners

    MainWindow._face_cover(fake, True)
    assert overlay.isVisible()
    assert not left_panel.isVisible()
    assert not right_panel.isVisible()
    assert not right_panel.isEnabled()

    # Subsequent corner positioning or stats toggle while locked must not show them
    MainWindow._position_corner_panels(fake)
    MainWindow._toggle_stats_box(fake)
    assert not left_panel.isVisible()
    assert not right_panel.isVisible()

    # Unlock restores both panels and enables right_panel
    fake._face_mode = "unlocked"
    MainWindow._face_cover(fake, False)
    assert not overlay.isVisible()
    assert left_panel.isVisible()
    assert right_panel.isVisible()
    assert right_panel.isEnabled()
    assert positioned

    # If user closed stats_box before locking, unlocking keeps left_panel hidden
    stats_box.hide()
    left_panel.hide()
    fake._face_mode = "reenroll"
    MainWindow._face_cover(fake, True)
    assert not left_panel.isVisible()
    assert not right_panel.isVisible()

    fake._face_mode = "unlocked"
    MainWindow._face_cover(fake, False)
    assert not left_panel.isVisible()
    assert right_panel.isVisible()

    central.close()
