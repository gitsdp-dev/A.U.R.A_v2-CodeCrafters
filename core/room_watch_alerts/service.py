"""Silent background service for Room Watch intruder alerts & remote lock.

Threading & silence guarantees:
- ``submit_frame()`` is a single boolean check when disabled (default OFF).
- Frame analysis runs on a dedicated daemon worker (drops stale frames so
  Room Watch preview, UI, and voice threads never block).
- Alert JPEG encoding happens strictly in memory (never written to disk).
- ``GET /commands`` polling runs ONLY for 2 minutes after an alert is sent,
  every 2 seconds, then stops immediately.
- Zero UI log writes, chat messages, popups, notification bus events, or TTS.
  All diagnostics go solely to ``logs/room_watch_alerts.log``.
"""

from __future__ import annotations

from datetime import datetime
import threading
import time
from typing import Any, Callable

import numpy as np

from core.room_watch_alerts.client import RelayClient, RelayError
from core.room_watch_alerts.detector import AlertDecision, AlertDecisionEngine, RoomWatchDetector
from core.room_watch_alerts.locker import lock_workstation
from core.room_watch_alerts.logging_util import get_alert_logger
from core.room_watch_alerts.secrets import RoomWatchSecretStore


def encode_jpeg_in_memory(
    frame: np.ndarray,
    *,
    max_width: int = 960,
    quality: int = 75,
) -> bytes | None:
    """Encode a BGR OpenCV frame to JPEG bytes purely in memory."""
    if frame is None:
        return None
    try:
        import cv2

        h, w = frame.shape[:2]
        if h <= 0 or w <= 0:
            return None
        target = frame
        if w > max_width:
            target = cv2.resize(
                frame,
                (max_width, max(1, int(h * max_width / w))),
            )
        ok, buf = cv2.imencode(
            ".jpg",
            target,
            [cv2.IMWRITE_JPEG_QUALITY, max(40, min(90, int(quality)))],
        )
        if not ok:
            return None
        return bytes(buf.tobytes())
    except Exception:
        return None


class RoomWatchAlertService:
    """Coordinates detection, alert delivery, 2-min polling, and silent locking."""

    def __init__(
        self,
        *,
        config_loader: Callable[[], dict[str, Any]],
        enrolled_provider: Callable[[], np.ndarray | None] | None = None,
        face_engine: Any = None,
        secret_store: RoomWatchSecretStore | None = None,
        client_factory: Callable[[str, str, str], RelayClient] | None = None,
        detector: RoomWatchDetector | None = None,
        locker_fn: Callable[[], tuple[bool, str]] = lock_workstation,
        encoder_fn: Callable[[np.ndarray], bytes | None] = encode_jpeg_in_memory,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[threading.Event, float], bool] | None = None,
        logger: Any = None,
        poll_interval_seconds: float = 2.0,
        poll_window_seconds: float = 120.0,
        sample_interval_seconds: float = 0.5,
    ) -> None:
        self._config_loader = config_loader
        self._enrolled_provider = enrolled_provider or (lambda: None)
        self._face_engine = face_engine
        self._secret_store = secret_store or RoomWatchSecretStore()
        self._client_factory = client_factory or (
            lambda url, dev_id, secret: RelayClient(url, dev_id, secret)
        )
        self._decision_engine = AlertDecisionEngine()
        self._detector = detector or RoomWatchDetector(
            face_engine=face_engine,
            decision_engine=self._decision_engine,
        )
        self._locker_fn = locker_fn
        self._encoder_fn = encoder_fn
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn or (lambda ev, secs: ev.wait(secs))
        self._log = logger or get_alert_logger()

        self.poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self.poll_window_seconds = max(1.0, float(poll_window_seconds))
        self.sample_interval_seconds = max(0.1, float(sample_interval_seconds))

        self._lock = threading.Lock()
        self._enabled = False
        self._config_cache: dict[str, Any] = {}
        self._last_submit_ts = -1e9
        self._latest_frame: np.ndarray | None = None
        self._frame_event = threading.Event()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._face_load_attempted = False

        self._poll_lock = threading.Lock()
        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._active_alerts: dict[str, float] = {}
        self._poll_deadline = 0.0

        self.reload_config()

    @property
    def enabled(self) -> bool:
        return self._enabled

    def reload_config(self) -> dict[str, Any]:
        """Refresh cached configuration without restarting Room Watch."""
        try:
            cfg = dict(self._config_loader() or {})
        except Exception as exc:
            self._log.warning("Could not load room_watch_alerts config (%s).", type(exc).__name__)
            cfg = {}
        with self._lock:
            self._config_cache = cfg
            self._enabled = bool(cfg.get("enabled", False))
            cooldown = cfg.get("cooldown_seconds", 120)
            try:
                self._decision_engine.cooldown_seconds = max(10.0, float(cooldown))
            except (TypeError, ValueError):
                self._decision_engine.cooldown_seconds = 120.0
            confirm = cfg.get("confirm_frames", 3)
            try:
                self._decision_engine.confirm_frames = max(1, int(confirm))
            except (TypeError, ValueError):
                self._decision_engine.confirm_frames = 3
            unid_secs = cfg.get("unidentified_after_seconds", 4.0)
            try:
                self._decision_engine.unidentified_after_seconds = max(0.5, float(unid_secs))
            except (TypeError, ValueError):
                self._decision_engine.unidentified_after_seconds = 4.0
            if not self._enabled:
                self._latest_frame = None
                self._decision_engine.reset_presence()
                self.stop_polling()
        return cfg

    def submit_frame(self, frame: np.ndarray) -> None:
        """Accept a camera frame from Room Watch (non-blocking, drops stale frames)."""
        if not self._enabled or frame is None or self._stop_event.is_set():
            return
        now = self._clock_fn()
        with self._lock:
            if not self._enabled:
                return
            if (now - self._last_submit_ts) < self.sample_interval_seconds:
                return
            self._last_submit_ts = now
            self._latest_frame = frame.copy()
            self._ensure_worker_locked()
            self._frame_event.set()

    def _ensure_worker_locked(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        th = threading.Thread(
            target=self._detect_loop,
            name="room-watch-alert-detect",
            daemon=True,
        )
        self._worker_thread = th
        th.start()

    def _detect_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self._frame_event.wait(timeout=1.0):
                continue
            self._frame_event.clear()
            with self._lock:
                if not self._enabled:
                    self._latest_frame = None
                    continue
                frame = self._latest_frame
                self._latest_frame = None
            if frame is None:
                continue
            self._ensure_face_engine_loaded()
            try:
                enrolled = self._enrolled_provider()
                decision = self._detector.process_frame(
                    frame,
                    now=self._clock_fn(),
                    enrolled=enrolled,
                )
            except Exception as exc:
                self._log.warning("Detection error (%s).", type(exc).__name__)
                continue
            if decision is not None:
                self._dispatch_alert_async(frame, decision)

    def _ensure_face_engine_loaded(self) -> None:
        eng = self._face_engine
        if eng is None or getattr(eng, "ready", False) or self._face_load_attempted:
            return
        self._face_load_attempted = True
        load_fn = getattr(eng, "load", None)
        if not callable(load_fn):
            return
        try:
            ok = bool(load_fn(None))
            if not ok:
                self._log.warning("Face engine unavailable; falling back to person-only alerts.")
        except Exception as exc:
            self._log.warning("Face engine load failed (%s).", type(exc).__name__)

    def _get_authenticated_client(self) -> RelayClient | None:
        with self._lock:
            cfg = dict(self._config_cache)
        if not cfg.get("enabled", False) or not cfg.get("paired", False):
            return None
        relay_url = str(cfg.get("relay_url") or "").strip()
        device_id = str(cfg.get("device_id") or "").strip()
        if not relay_url or not device_id:
            return None
        secret = self._secret_store.get_device_secret(device_id)
        if not secret:
            self._log.warning("Alert skipped: device secret missing from OS keyring.")
            return None
        try:
            return self._client_factory(relay_url, device_id, secret)
        except RelayError as exc:
            self._log.warning("Alert skipped: invalid relay config (%s).", exc)
            return None

    def _dispatch_alert_async(self, frame: np.ndarray, decision: AlertDecision) -> None:
        jpeg = self._encoder_fn(frame)
        if not jpeg:
            self._log.warning("Alert skipped: could not encode frame in memory.")
            return
        local_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        threading.Thread(
            target=self._send_alert_and_poll,
            args=(jpeg, decision, local_time),
            name="room-watch-alert-send",
            daemon=True,
        ).start()

    def _send_alert_and_poll(
        self,
        jpeg_bytes: bytes,
        decision: AlertDecision,
        local_time: str,
    ) -> None:
        client = self._get_authenticated_client()
        if client is None:
            return
        try:
            resp = client.send_alert(
                jpeg_bytes,
                label=decision.label,
                local_time=local_time,
            )
        except RelayError as exc:
            self._log.warning(
                "Alert send failed (status=%s): %s",
                exc.status,
                exc,
            )
            return
        except Exception as exc:
            self._log.warning("Alert send failed (%s).", type(exc).__name__)
            return

        alert_id = str(resp.get("alert_id") or "").strip()
        if not alert_id:
            self._log.warning("Alert send returned no alert_id.")
            return

        self._log.info("Alert sent (label=%s, alert_id=%s).", decision.label, alert_id)
        now = self._clock_fn()
        window = self.poll_window_seconds
        self.start_polling(alert_id, deadline=now + window, client=client)

    def start_polling(
        self,
        alert_id: str,
        *,
        deadline: float,
        client: RelayClient | None = None,
    ) -> None:
        """Start (or extend) the bounded 2-minute command polling loop."""
        with self._poll_lock:
            self._active_alerts[alert_id] = deadline
            if deadline > self._poll_deadline:
                self._poll_deadline = deadline
            if self._poll_thread is not None and self._poll_thread.is_alive():
                return
            self._poll_stop.clear()
            active_client = client if client is not None else self._get_authenticated_client()
            if active_client is None:
                return
            th = threading.Thread(
                target=self._poll_loop,
                args=(active_client,),
                name="room-watch-alert-poll",
                daemon=True,
            )
            self._poll_thread = th
            th.start()

    def stop_polling(self) -> None:
        """Stop active command polling immediately."""
        with self._poll_lock:
            self._poll_stop.set()
            self._active_alerts.clear()
            self._poll_deadline = 0.0

    def _poll_loop(self, client: RelayClient) -> None:
        try:
            while not self._poll_stop.is_set() and not self._stop_event.is_set():
                now = self._clock_fn()
                with self._poll_lock:
                    self._active_alerts = {
                        aid: exp for aid, exp in self._active_alerts.items() if exp > now
                    }
                    if not self._active_alerts or now >= self._poll_deadline:
                        self._active_alerts.clear()
                        return
                try:
                    commands = client.poll_commands()
                except RelayError as exc:
                    self._log.warning(
                        "Command poll failed (status=%s): %s",
                        exc.status,
                        exc,
                    )
                    commands = []
                except Exception as exc:
                    self._log.warning("Command poll error (%s).", type(exc).__name__)
                    commands = []

                for cmd in commands:
                    aid = str(cmd.get("alert_id") or "").strip()
                    action = str(cmd.get("action") or "").strip().lower()
                    if not aid or action != "lock":
                        continue
                    with self._poll_lock:
                        if aid not in self._active_alerts:
                            continue
                        self._active_alerts.pop(aid, None)
                    self._execute_remote_lock(client, aid)

                with self._poll_lock:
                    if not self._active_alerts:
                        return
                if self._sleep_fn(self._poll_stop, self.poll_interval_seconds):
                    return
        finally:
            with self._poll_lock:
                self._poll_thread = None

    def _execute_remote_lock(self, client: RelayClient, alert_id: str) -> None:
        try:
            locked, error = self._locker_fn()
        except Exception as exc:
            locked, error = False, f"{type(exc).__name__}: {exc}"

        if locked:
            self._log.info("Remote lock succeeded (alert_id=%s).", alert_id)
        else:
            self._log.warning("Remote lock failed (alert_id=%s): %s", alert_id, error)

        try:
            client.ack_command(alert_id, locked=locked, error=error)
        except RelayError as exc:
            self._log.warning("Lock ack failed (status=%s): %s", exc.status, exc)
        except Exception as exc:
            self._log.warning("Lock ack error (%s).", type(exc).__name__)

    def stop(self, timeout: float = 1.5) -> None:
        """Cleanly stop worker and poller threads on app shutdown."""
        self._stop_event.set()
        self._frame_event.set()
        self.stop_polling()
        with self._lock:
            wt = self._worker_thread
        if wt is not None and wt.is_alive() and wt is not threading.current_thread():
            wt.join(timeout)
        with self._poll_lock:
            pt = self._poll_thread
        if pt is not None and pt.is_alive() and pt is not threading.current_thread():
            pt.join(timeout)
