"""Automated tests for opt-in Room Watch Telegram alerts & remote lock."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication

from core.notifications.bus import notification_bus
from core.room_watch_alerts.client import (
    RelayClient,
    RelayError,
    build_pairing_link,
    normalize_relay_url,
)
from core.room_watch_alerts.detector import AlertDecisionEngine
from core.room_watch_alerts.locker import lock_workstation
from core.room_watch_alerts.logging_util import get_alert_logger
from core.room_watch_alerts.secrets import (
    KeyringUnavailableError,
    RoomWatchSecretStore,
)
from core.room_watch_alerts.service import RoomWatchAlertService
from core.room_watch_alerts.ui_dialog import RoomWatchAlertsDialog
from memory import config_manager


def _unit_vec(index: int, dim: int = 128) -> np.ndarray:
    v = np.zeros(dim, dtype=np.float32)
    v[index] = 1.0
    return v


def _make_app() -> QApplication:
    return QApplication.instance() or QApplication(sys.argv)


# ── Config defaults & secret rejection ────────────────────────────────────────


def test_config_defaults_off_and_rejects_secrets(tmp_path, monkeypatch):
    cfg_file = tmp_path / "api_keys.json"
    cfg_file.write_text(json.dumps({"os_system": "windows"}), encoding="utf-8")
    monkeypatch.setattr(config_manager, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_manager, "CONFIG_FILE", cfg_file)
    config_manager.invalidate_config_cache()

    cfg = config_manager.get_room_watch_alerts_config()
    assert cfg["enabled"] is False
    assert cfg["relay_url"] == ""
    assert cfg["bot_username"] == ""
    assert cfg["paired"] is False
    assert cfg["cooldown_seconds"] == 120

    saved = config_manager.save_room_watch_alerts_config(
        {
            "enabled": True,
            "relay_url": "https://relay.example.workers.dev/",
            "bot_username": "@my_aura_bot",
            "cooldown_seconds": 180,
        }
    )
    assert saved["enabled"] is True
    assert saved["relay_url"] == "https://relay.example.workers.dev"
    assert saved["bot_username"] == "my_aura_bot"
    assert saved["cooldown_seconds"] == 180

    with pytest.raises(ValueError, match="Secrets must not be stored"):
        config_manager.save_room_watch_alerts_config({"device_secret": "nope"})
    with pytest.raises(ValueError, match="Secrets must not be stored"):
        config_manager.save_room_watch_alerts_config({"bot_token": "nope"})
    with pytest.raises(ValueError, match="Secrets must not be stored"):
        config_manager.save_room_watch_alerts_config({"webhook_secret": "nope"})


# ── Keyring-only secret storage ───────────────────────────────────────────────


def test_secret_store_uses_keyring_only_and_refuses_fail_backend():
    store_data: dict[tuple[str, str], str] = {}

    class _GoodBackend:
        pass

    fake_keyring = SimpleNamespace(
        get_keyring=lambda: _GoodBackend(),
        get_password=lambda svc, acct: store_data.get((svc, acct)),
        set_password=lambda svc, acct, val: store_data.__setitem__((svc, acct), val),
        delete_password=lambda svc, acct: store_data.pop((svc, acct), None),
    )
    fake_errors = SimpleNamespace(NoKeyringError=type("NoKeyringError", (Exception,), {}))

    with patch.dict(sys.modules, {"keyring": fake_keyring, "keyring.errors": fake_errors}):
        ss = RoomWatchSecretStore()
        assert ss.is_available() is True
        ss.set_device_secret("super_secret_value", "dev-1")
        assert ss.get_device_secret("dev-1") == "super_secret_value"
        ss.delete_device_secret("dev-1")
        assert ss.get_device_secret("dev-1") is None

    class _FailKeyring:
        pass

    fail_mod = SimpleNamespace(
        get_keyring=lambda: _FailKeyring(),
        get_password=lambda _s, _a: None,
        set_password=lambda _s, _a, _v: None,
        delete_password=lambda _s, _a: None,
    )
    with patch.dict(sys.modules, {"keyring": fail_mod, "keyring.errors": fake_errors}):
        ss = RoomWatchSecretStore()
        assert ss.is_available() is False
        with pytest.raises(KeyringUnavailableError):
            ss.set_device_secret("secret", "dev-1")
        assert ss.get_device_secret("dev-1") is None


# ── Detection decision engine ─────────────────────────────────────────────────


def test_decision_engine_owner_alone_and_owner_plus_stranger_suppress_alerts():
    owner = _unit_vec(0).reshape(1, -1)
    stranger = _unit_vec(1)
    eng = AlertDecisionEngine(
        match_threshold=0.38,
        confirm_frames=3,
        unidentified_after_seconds=4.0,
        cooldown_seconds=120.0,
    )

    # Owner alone across many frames never alerts.
    for i in range(10):
        assert (
            eng.update(
                now=float(i),
                person_detected=True,
                face_embeddings=[owner[0]],
                enrolled=owner,
            )
            is None
        )

    # Owner + stranger in same frame also suppresses alerts.
    for i in range(10, 20):
        assert (
            eng.update(
                now=float(i),
                person_detected=True,
                face_embeddings=[stranger, owner[0]],
                enrolled=owner,
            )
            is None
        )


def test_decision_engine_unknown_face_confirms_and_obeys_cooldown():
    owner = _unit_vec(0).reshape(1, -1)
    stranger = _unit_vec(1)
    eng = AlertDecisionEngine(confirm_frames=3, cooldown_seconds=120.0)

    # Single/double frames do not fire.
    assert eng.update(now=1.0, person_detected=True, face_embeddings=[stranger], enrolled=owner) is None
    assert eng.update(now=1.5, person_detected=True, face_embeddings=[stranger], enrolled=owner) is None

    # 3rd consecutive unknown-face frame fires "Unknown person".
    decision = eng.update(now=2.0, person_detected=True, face_embeddings=[stranger], enrolled=owner)
    assert decision is not None
    assert decision.label == "Unknown person"

    # During 120 s cooldown, further detections are suppressed.
    for t in (10.0, 20.0, 60.0, 121.0):
        assert eng.update(now=t, person_detected=True, face_embeddings=[stranger], enrolled=owner) is None

    # After cooldown expires (t=122.0 + 3 frames), alerts can fire again.
    assert eng.update(now=122.0, person_detected=True, face_embeddings=[stranger], enrolled=owner) is None
    assert eng.update(now=123.0, person_detected=True, face_embeddings=[stranger], enrolled=owner) is None
    d2 = eng.update(now=124.0, person_detected=True, face_embeddings=[stranger], enrolled=owner)
    assert d2 is not None
    assert d2.label == "Unknown person"


def test_decision_engine_hidden_face_labels_unidentified_person():
    owner = _unit_vec(0).reshape(1, -1)
    eng = AlertDecisionEngine(
        confirm_frames=3,
        unidentified_after_seconds=4.0,
        cooldown_seconds=120.0,
        person_lost_grace_seconds=1.5,
    )

    assert eng.update(now=0.0, person_detected=True, face_embeddings=[], enrolled=owner) is None
    assert eng.update(now=1.0, person_detected=True, face_embeddings=[], enrolled=owner) is None
    # Brief HOG miss within grace window does not reset timer.
    assert eng.update(now=1.5, person_detected=False, face_embeddings=[], enrolled=owner) is None
    assert eng.update(now=2.5, person_detected=True, face_embeddings=[], enrolled=owner) is None
    assert eng.update(now=3.5, person_detected=True, face_embeddings=[], enrolled=owner) is None

    d = eng.update(now=4.1, person_detected=True, face_embeddings=[], enrolled=owner)
    assert d is not None
    assert d.label == "Unidentified person"


def test_decision_engine_close_face_without_hog_and_no_enrolled_data():
    owner = _unit_vec(0).reshape(1, -1)
    stranger = _unit_vec(1)
    eng = AlertDecisionEngine(confirm_frames=2, unidentified_after_seconds=3.0)

    # Close face without HOG box still triggers "Unknown person".
    assert eng.update(now=0.0, person_detected=False, face_embeddings=[stranger], enrolled=owner) is None
    d = eng.update(now=0.5, person_detected=False, face_embeddings=[stranger], enrolled=owner)
    assert d is not None and d.label == "Unknown person"

    # Without enrolled owner embeddings, confirmed person is "Unidentified person".
    eng2 = AlertDecisionEngine(confirm_frames=2, unidentified_after_seconds=2.0)
    assert eng2.update(now=0.0, person_detected=True, face_embeddings=[stranger], enrolled=None) is None
    assert eng2.update(now=1.0, person_detected=True, face_embeddings=[stranger], enrolled=None) is None
    d2 = eng2.update(now=2.1, person_detected=True, face_embeddings=[stranger], enrolled=None)
    assert d2 is not None and d2.label == "Unidentified person"


# ── Relay HTTP client ─────────────────────────────────────────────────────────


def test_relay_url_validation_and_pairing_link():
    assert normalize_relay_url("https://relay.example.workers.dev/") == "https://relay.example.workers.dev"
    assert normalize_relay_url("http://127.0.0.1:8787/") == "http://127.0.0.1:8787"
    assert normalize_relay_url("http://localhost:8787") == "http://localhost:8787"
    with pytest.raises(RelayError):
        normalize_relay_url("http://evil.example.com")
    assert build_pairing_link("@aura_bot", "ABC_123") == "https://t.me/aura_bot?start=ABC_123"


def test_relay_client_sends_auth_and_parses_quota_error():
    calls = []

    class _FakeResp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    class _FakeSession:
        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            if url.endswith("/alert"):
                return _FakeResp(201, {"ok": True, "alert_id": "a1", "expires_at": 999})
            if url.endswith("/commands"):
                return _FakeResp(429, {"error": "Alert rate limit reached.", "retry_after": 30})
            return _FakeResp(200, {"ok": True})

    client = RelayClient("https://relay.example.workers.dev", "dev1", "sec1", session=_FakeSession())
    res = client.send_alert(b"\xff\xd8\xff\xe0jpeg", label="Unknown person", local_time="2026-12-23 12:00:00")
    assert res["alert_id"] == "a1"
    assert calls[0][2]["headers"] == {"X-Device-Id": "dev1", "X-Device-Secret": "sec1"}

    with pytest.raises(RelayError) as exc_info:
        client.poll_commands()
    assert exc_info.value.status == 429
    assert exc_info.value.retry_after == 30


# ── Cross-platform locker ─────────────────────────────────────────────────────


def test_locker_windows_linux_macos(monkeypatch):
    # Windows success & failure
    monkeypatch.setattr(sys, "platform", "win32")
    fake_user32 = SimpleNamespace(LockWorkStation=lambda: 1)
    fake_ctypes = SimpleNamespace(windll=SimpleNamespace(user32=fake_user32), get_last_error=lambda: 0)
    with patch("core.room_watch_alerts.locker.ctypes", fake_ctypes):
        assert lock_workstation() == (True, "")

    fake_user32_fail = SimpleNamespace(LockWorkStation=lambda: 0)
    fake_ctypes_fail = SimpleNamespace(windll=SimpleNamespace(user32=fake_user32_fail), get_last_error=lambda: 5)
    with patch("core.room_watch_alerts.locker.ctypes", fake_ctypes_fail):
        ok, err = lock_workstation()
        assert ok is False and "returned 0" in err

    # Linux fallback
    monkeypatch.setattr(sys, "platform", "linux")
    with (
        patch("core.room_watch_alerts.locker.shutil.which", side_effect=lambda name: "/usr/bin/xdg-screensaver" if name == "xdg-screensaver" else None),
        patch("core.room_watch_alerts.locker.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")),
    ):
        assert lock_workstation() == (True, "")

    with patch("core.room_watch_alerts.locker.shutil.which", return_value=None):
        ok, err = lock_workstation()
        assert ok is False and "loginctl not found" in err

    # macOS
    monkeypatch.setattr(sys, "platform", "darwin")
    with (
        patch("core.room_watch_alerts.locker.shutil.which", return_value="/usr/bin/pmset"),
        patch("core.room_watch_alerts.locker.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")),
    ):
        assert lock_workstation() == (True, "")


# ── Service: disabled no-op, silence, bounded 2-min poll, ack ─────────────────


def test_service_disabled_is_complete_noop():
    detector = MagicMock()
    svc = RoomWatchAlertService(
        config_loader=lambda: {"enabled": False},
        detector=detector,
    )
    frame = np.zeros((48, 64, 3), dtype=np.uint8)
    svc.submit_frame(frame)
    time.sleep(0.05)
    detector.process_frame.assert_not_called()
    assert svc._worker_thread is None


def test_service_silent_alert_polls_locks_and_acks(tmp_path):
    notified = []
    unsub = notification_bus.subscribe(notified.append)
    log_path = tmp_path / "room_watch_alerts.log"
    logger = get_alert_logger(log_path)

    fake_now = [100.0]
    acked = []
    poll_count = [0]
    done = threading.Event()

    class _FakeClient:
        def send_alert(self, jpeg_bytes, *, label, local_time):
            assert jpeg_bytes == b"\xff\xd8\xffdemo"
            assert label == "Unidentified person"
            return {"ok": True, "alert_id": "alert-99", "expires_at": 220}

        def poll_commands(self):
            poll_count[0] += 1
            if poll_count[0] == 2:
                return [{"alert_id": "alert-99", "action": "lock", "expires_at": 220}]
            return []

        def ack_command(self, alert_id, *, locked, error=""):
            acked.append((alert_id, locked, error))
            done.set()
            return {"ok": True}

    fake_secrets = MagicMock()
    fake_secrets.get_device_secret.return_value = "secret-DO-NOT-LOG"

    locker = MagicMock(return_value=(True, ""))
    fake_detector = MagicMock()
    fake_detector.process_frame.return_value = SimpleNamespace(
        label="Unidentified person", reason="no_usable_face_timeout"
    )

    svc = RoomWatchAlertService(
        config_loader=lambda: {
            "enabled": True,
            "paired": True,
            "relay_url": "https://relay.example.workers.dev",
            "device_id": "dev-1",
            "cooldown_seconds": 120,
        },
        secret_store=fake_secrets,
        client_factory=lambda _u, _d, _s: _FakeClient(),
        detector=fake_detector,
        locker_fn=locker,
        encoder_fn=lambda _f: b"\xff\xd8\xffdemo",
        clock_fn=lambda: fake_now[0],
        sleep_fn=lambda _ev, _s: False,
        logger=logger,
        poll_interval_seconds=0.05,
        poll_window_seconds=120.0,
        sample_interval_seconds=0.1,
    )
    try:
        svc.submit_frame(np.zeros((48, 64, 3), dtype=np.uint8))
        assert done.wait(3.0)
        svc.stop(1.0)
    finally:
        unsub()

    locker.assert_called_once()
    assert acked == [("alert-99", True, "")]
    assert poll_count[0] == 2
    assert notified == []
    log_text = log_path.read_text(encoding="utf-8")
    assert "secret-DO-NOT-LOG" not in log_text
    assert "Remote lock succeeded" in log_text


def test_service_stops_polling_after_two_minute_window():
    fake_now = [10.0]
    polls = [0]

    class _EmptyClient:
        def poll_commands(self):
            polls[0] += 1
            return []

    def _advance_clock(_ev, secs):
        fake_now[0] += secs
        return False

    svc = RoomWatchAlertService(
        config_loader=lambda: {"enabled": True},
        clock_fn=lambda: fake_now[0],
        sleep_fn=_advance_clock,
        poll_interval_seconds=2.0,
        poll_window_seconds=120.0,
    )
    svc.start_polling("alert-timeout", deadline=130.0, client=_EmptyClient())
    deadline = time.monotonic() + 2.0
    while svc._poll_thread is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert svc._poll_thread is None
    assert polls[0] == 60  # 120 s / 2 s = 60 polls, then stops cleanly.


# ── _FaceEngine.detect_all_faces ──────────────────────────────────────────────


def test_face_engine_detect_all_faces_returns_multiple_and_off_center():
    import ui

    def _row(x, y, w, h, score=0.95):
        r = [0.0] * 15
        r[0], r[1], r[2], r[3], r[14] = x, y, w, h, score
        return r

    class _FakeDet:
        def setInputSize(self, _s):
            pass

        def detect(self, _f):
            # Off-center face + second face + tiny far face
            return 1, np.asarray(
                [_row(10, 120, 80, 100), _row(480, 100, 90, 110), _row(300, 150, 28, 34)],
                dtype=np.float32,
            )

    class _FakeRec:
        def alignCrop(self, _f, _face):
            return np.zeros((112, 112, 3), dtype=np.uint8)

        def feature(self, _a):
            return np.ones((1, 128), dtype=np.float32)

    eng = ui._FaceEngine()
    eng._det = _FakeDet()
    eng._rec = _FakeRec()
    eng.ready = True

    faces = eng.detect_all_faces(np.zeros((480, 640, 3), dtype=np.uint8))
    assert len(faces) == 3
    assert faces[0][1] is not None
    assert faces[1][1] is not None
    assert faces[2][1] is None  # tiny face kept for presence without noisy embedding


# ── Pairing UI dialog ─────────────────────────────────────────────────────────


def test_alerts_dialog_unconfigured_and_pair_flow():
    _make_app()
    cfg = {
        "enabled": False,
        "relay_url": "",
        "bot_username": "",
        "device_id": "",
        "paired": False,
        "paired_username": "",
        "cooldown_seconds": 120,
    }

    def _load():
        return dict(cfg)

    def _save(vals):
        cfg.update(vals)
        return dict(cfg)

    fake_secrets = MagicMock()
    fake_secrets.is_available.return_value = True
    fake_secrets.get_device_secret.return_value = "dev-sec-123"

    # Unconfigured relay disables Pair button and explains clearly.
    dlg0 = RoomWatchAlertsDialog(
        config_loader=_load,
        config_saver=_save,
        secret_store=fake_secrets,
    )
    assert "not configured" in dlg0._status_lbl.text().lower()
    assert dlg0._pair_btn.isEnabled() is False
    dlg0.close()

    # Configured relay: pair -> shows t.me link + QR -> status poll links username -> test -> unlink.
    cfg["relay_url"] = "https://relay.example.workers.dev"
    cfg["bot_username"] = "aura_watch_bot"
    dlg = RoomWatchAlertsDialog(
        config_loader=_load,
        config_saver=_save,
        secret_store=fake_secrets,
        face_enrolled_check=lambda: True,
    )
    assert dlg._pair_btn.isEnabled() is True
    assert "suppresses intruder alerts" in dlg._face_lbl.text().lower()

    dlg._handle_op_done(
        "pair_code",
        True,
        {
            "device_id": "dev-1",
            "bot_username": "aura_watch_bot",
            "pair_code": "CODE_ABC_123",
        },
    )
    assert dlg._pair_link == "https://t.me/aura_watch_bot?start=CODE_ABC_123"
    assert not dlg._qr_lbl.isHidden()
    assert dlg._poll_timer.isActive() is True

    dlg._handle_op_done(
        "pair_status",
        True,
        {"paired": True, "telegram_username": "@my_phone"},
    )
    assert cfg["paired"] is True
    assert cfg["paired_username"] == "@my_phone"
    assert "@my_phone" in dlg._linked_lbl.text()
    assert dlg._poll_timer.isActive() is False
    assert dlg._test_btn.isEnabled() is True
    assert dlg._unlink_btn.isEnabled() is True

    dlg._handle_op_done("test_alert", True, None)
    assert "Test alert sent" in dlg._status_lbl.text()

    dlg._handle_op_done("unlink", True, "")
    assert cfg["paired"] is False
    assert cfg["device_id"] == ""
    assert dlg._unlink_btn.isEnabled() is False
    dlg.close()


# ── RoomWatch loop integration hook ───────────────────────────────────────────


def test_room_loop_skips_alerts_when_disabled_and_forwards_when_enabled():
    import ui

    submitted = []
    quit_ev = threading.Event()
    called = threading.Event()

    class _FakeFrame:
        shape = (48, 64, 3)

    class _FakeCap:
        def read(self):
            return True, _FakeFrame()

        def release(self):
            pass

    class _FakeAlerts:
        def __init__(self, enabled):
            self.enabled = enabled

        def submit_frame(self, frame):
            submitted.append(frame)
            called.set()

    fake_cv2 = SimpleNamespace(
        IMWRITE_JPEG_QUALITY=1,
        resize=lambda f, _sz: f,
        imencode=lambda _ext, _f, _p: (True, SimpleNamespace(tobytes=lambda: b"jpg")),
    )

    for enabled in (False, True):
        submitted.clear()
        quit_ev.clear()
        called.clear()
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
            _room_open=lambda _cv2, allow_fallback=True: _FakeCap(),
            _room_alerts=_FakeAlerts(enabled),
        )
        with patch.dict(sys.modules, {"cv2": fake_cv2}):
            t = threading.Thread(target=ui.MainWindow._room_loop, args=(stub, quit_ev), daemon=True)
            t.start()
            if enabled:
                assert called.wait(1.0)
            else:
                time.sleep(0.08)
            quit_ev.set()
            stub._room_wake.set()
            t.join(1.0)
        assert bool(submitted) is enabled
