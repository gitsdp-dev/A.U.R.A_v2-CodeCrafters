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


def test_face_position_issue_enforces_0_to_1m_seated_zone():
    assert ui._FACE_MIN_WIDTH == 83
    assert ui._FACE_MAX_WIDTH == 640

    # Centered within 0-1 m (>= 83 px wide at 640 px) is accepted.
    assert ui._face_position_issue(83, (0.43, 0.35, 83 / 640, 0.22)) is None
    assert ui._face_position_issue(150, (0.38, 0.30, 150 / 640, 0.35)) is None
    assert ui._face_position_issue(320, (0.25, 0.20, 320 / 640, 0.60)) is None

    # Distance violations (> 1 m).
    assert "1 METRE" in ui._face_position_issue(60, (0.45, 0.35, 60 / 640, 0.18))
    assert "1 METRE" in ui._face_position_issue(82, (0.43, 0.35, 82 / 640, 0.22))

    # Seated chair-zone violations (off-center left/right or too high/low).
    assert "CHAIR" in ui._face_position_issue(120, (0.02, 0.30, 120 / 640, 0.28))
    assert "CHAIR" in ui._face_position_issue(120, (0.78, 0.30, 120 / 640, 0.28))
    assert "CHAIR" in ui._face_position_issue(120, (0.41, 0.00, 120 / 640, 0.22))
    assert "CHAIR" in ui._face_position_issue(120, (0.41, 0.72, 120 / 640, 0.28))


def test_face_engine_skips_sface_outside_seated_0_to_1m_zone():
    import numpy as np

    def _make_engine(faces):
        calls = {"align": 0, "feature": 0}

        class _FakeDet:
            def setInputSize(self, _size):
                pass

            def detect(self, _frame):
                return 1, np.asarray(faces, dtype=np.float32)

        class _FakeRec:
            def alignCrop(self, _frame, _face):
                calls["align"] += 1
                return np.zeros((112, 112, 3), dtype=np.uint8)

            def feature(self, _aligned):
                calls["feature"] += 1
                v = np.zeros((1, 128), dtype=np.float32)
                v[0, 0] = 1.0
                return v

        eng = ui._FaceEngine()
        eng._det = _FakeDet()
        eng._rec = _FakeRec()
        eng.ready = True
        return eng, calls

    def _face_row(x, y, w, h, score=0.95):
        row = [0.0] * 15
        row[0], row[1], row[2], row[3] = x, y, w, h
        row[14] = score
        return row

    frame = np.zeros((480, 640, 3), dtype=np.uint8)

    # Too far (> 1 m): detected and tracked, but SFace is NOT called.
    eng, calls = _make_engine([_face_row(288, 180, 64, 80)])
    n, feat, fw = eng.analyse(frame)
    assert (n, feat, fw) == (1, None, 64)
    assert eng.last_box is not None
    assert calls == {"align": 0, "feature": 0}

    # Right distance, but outside chair zone (far left): SFace is NOT called.
    eng, calls = _make_engine([_face_row(10, 160, 120, 150)])
    n, feat, fw = eng.analyse(frame)
    assert (n, feat, fw) == (1, None, 120)
    assert calls == {"align": 0, "feature": 0}

    # Multiple faces: SFace is NOT called.
    eng, calls = _make_engine([_face_row(260, 160, 120, 150), _face_row(440, 160, 90, 110)])
    n, feat, fw = eng.analyse(frame)
    assert n == 2
    assert feat is None
    assert calls == {"align": 0, "feature": 0}

    # Single centered face at 0-1 m: SFace runs and returns unit descriptor.
    eng, calls = _make_engine([_face_row(260, 160, 120, 150)])
    n, feat, fw = eng.analyse(frame)
    assert n == 1
    assert fw == 120
    assert feat is not None
    assert abs(float(np.linalg.norm(feat)) - 1.0) < 1e-5
    assert calls == {"align": 1, "feature": 1}

    # Very close (still 0-1 m): SFace runs and returns unit descriptor.
    eng, calls = _make_engine([_face_row(160, 90, 320, 300)])
    n, feat, fw = eng.analyse(frame)
    assert n == 1
    assert fw == 320
    assert feat is not None
    assert calls == {"align": 1, "feature": 1}

    # Low-res 320x240 frame: 60 px face equals 120 px at 640 px working width.
    small_frame = np.zeros((240, 320, 3), dtype=np.uint8)
    eng, calls = _make_engine([_face_row(130, 80, 60, 75)])
    n, feat, fw = eng.analyse(small_frame)
    assert n == 1
    assert fw == 120
    assert feat is not None
    assert calls == {"align": 1, "feature": 1}


def test_face_on_frame_blocks_unlock_and_enroll_outside_seated_0_to_1m_zone():
    import numpy as np

    unit = np.zeros((1, 128), dtype=np.float32)
    unit[0, 0] = 1.0
    events = []
    boxes = []

    class _FakeEngine:
        ready = True
        last_box = None
        next_result = (0, None, 0)

        def analyse(self, _frame):
            return self.next_result

    eng = _FakeEngine()
    fake = SimpleNamespace(
        _face_mode="lock",
        _face_engine=eng,
        _face_stored=unit,
        _face_streak=2,
        _face_last=0.0,
        _face_last_sample=0.0,
        _face_samples=[],
        _face_new=[],
        _face_box_sig=SimpleNamespace(emit=boxes.append),
        _face_evt_sig=SimpleNamespace(emit=lambda k, n, m: events.append((k, n, m))),
    )
    frame = np.zeros((480, 640, 3), dtype=np.uint8)

    # Too far (> 1 m) resets streak and warns without unlocking.
    eng.last_box = (0.45, 0.35, 64 / 640, 0.18)
    eng.next_result = (1, None, 64)
    MainWindow._face_on_frame(fake, frame)
    assert fake._face_streak == 0
    assert fake._face_mode == "lock"
    assert events[-1][0] == "warn"
    assert "1 METRE" in events[-1][2]

    # Off-center within 0-1 m resets streak and asks user to sit in front of camera.
    fake._face_last = 0.0
    fake._face_streak = 2
    eng.last_box = (0.02, 0.30, 120 / 640, 0.30)
    eng.next_result = (1, None, 120)
    MainWindow._face_on_frame(fake, frame)
    assert fake._face_streak == 0
    assert events[-1][0] == "warn"
    assert "CHAIR" in events[-1][2]

    # Enrollment refuses samples when outside the chair zone.
    fake._face_mode = "enroll"
    fake._face_last = 0.0
    eng.last_box = (0.78, 0.30, 120 / 640, 0.30)
    eng.next_result = (1, unit[0], 120)
    MainWindow._face_on_frame(fake, frame)
    assert fake._face_samples == []
    assert events[-1][0] == "warn"
    assert "CHAIR" in events[-1][2]

    # Lock mode unlocks after _FACE_NEED matching checks in the 0-1 m seated zone.
    fake._face_mode = "lock"
    fake._face_streak = 0
    eng.last_box = (0.40, 0.30, 120 / 640, 0.30)
    eng.next_result = (1, unit[0], 120)
    for _ in range(ui._FACE_NEED):
        fake._face_last = 0.0
        MainWindow._face_on_frame(fake, frame)
    assert fake._face_mode == "unlocking"
    assert events[-1][0] == "unlock"
