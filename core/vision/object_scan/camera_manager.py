"""Threaded OpenCV camera manager for A.U.R.A. Vision Scan.

Reuses core.camera for device discovery, index resolution, and the global
Pause Listening gate. Coordinates cleanly with room watch when UI hooks are
provided, and guarantees camera resource release on stop, error, or disconnect.
"""

from __future__ import annotations

import logging
import platform
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from core.camera import (
    camera_indices,
    is_camera_paused,
    list_cameras,
    open_camera,
    resolve_camera_index,
)

LOGGER = logging.getLogger(__name__)

SUPPORTED_RESOLUTIONS: tuple[tuple[int, int], ...] = (
    (640, 480),
    (1280, 720),
    (1920, 1080),
)


@dataclass(frozen=True)
class CameraFrame:
    """Thread-safe container for one live camera frame in RAM (BGR ndarray)."""

    frame_id: int
    image: Any  # numpy.ndarray (H, W, 3) BGR
    width: int
    height: int
    timestamp: float
    camera_index: int


class CameraError(RuntimeError):
    """Actionable camera error suitable for user-facing display/speech."""

    def __init__(self, message: str, *, kind: str = "unavailable") -> None:
        super().__init__(message)
        self.kind = kind  # "unavailable" | "paused" | "permission_denied" | "disconnected"


def _preferred_backends(cv2: Any, *, prefer_msmf: bool = False) -> tuple[int, ...]:
    if platform.system() == "Windows":
        if prefer_msmf:
            order = (
                getattr(cv2, "CAP_MSMF", None),
                getattr(cv2, "CAP_DSHOW", None),
                getattr(cv2, "CAP_ANY", None),
            )
        else:
            order = (
                getattr(cv2, "CAP_DSHOW", None),
                getattr(cv2, "CAP_MSMF", None),
                getattr(cv2, "CAP_ANY", None),
            )
        return tuple(b for b in order if b is not None)
    if platform.system() == "Darwin":
        return (getattr(cv2, "CAP_AVFOUNDATION", cv2.CAP_ANY), cv2.CAP_ANY)
    return (getattr(cv2, "CAP_V4L2", cv2.CAP_ANY), cv2.CAP_ANY)


def detect_available_cameras(*, max_probe: int = 4) -> list[dict[str, Any]]:
    """Detect connected cameras via QtMultimedia first, falling back to safe probe."""
    cams = list_cameras()
    if cams:
        return cams
    try:
        import cv2
    except ImportError:
        return []

    found: list[dict[str, Any]] = []
    backends = _preferred_backends(cv2)
    for idx in range(max(1, int(max_probe))):
        cap = None
        try:
            for backend in backends:
                cap = cv2.VideoCapture(idx, backend)
                if cap is not None and cap.isOpened():
                    found.append({"index": idx, "name": f"Camera {idx}", "id": f"idx-{idx}"})
                    break
                if cap is not None:
                    cap.release()
                    cap = None
        except Exception:
            pass
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
    return found


class CameraManager:
    """Manages one dedicated live webcam stream on a background thread."""

    def __init__(
        self,
        *,
        ui: Any = None,
        capture_factory: Callable[[int, tuple[int, int]], Any] | None = None,
        max_consecutive_failures: int = 12,
    ) -> None:
        self._ui = ui
        self._capture_factory = capture_factory
        self._max_consecutive_failures = max(3, int(max_consecutive_failures))

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._cap: Any = None
        self._room_watch_paused = False

        self._selected_index: int = 0
        self._selected_name: str = ""
        self._resolution: tuple[int, int] = (1280, 720)
        self._target_fps: float = 30.0

        self._latest_frame: CameraFrame | None = None
        self._frame_seq: int = 0
        self._connected: bool = False
        self._measured_fps: float = 0.0
        self._last_error: str = ""
        self._error_kind: str = ""

        self._on_frame: Callable[[CameraFrame], None] | None = None
        self._on_status: Callable[[bool, str], None] | None = None

    @property
    def is_running(self) -> bool:
        t = self._thread
        return bool(t is not None and t.is_alive() and not self._stop_event.is_set())

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def is_paused(self) -> bool:
        return self._paused_event.is_set()

    @property
    def selected_index(self) -> int:
        with self._lock:
            return self._selected_index

    @property
    def resolution(self) -> tuple[int, int]:
        with self._lock:
            return self._resolution

    @property
    def measured_fps(self) -> float:
        with self._lock:
            return self._measured_fps

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    @property
    def error_kind(self) -> str:
        with self._lock:
            return self._error_kind

    def set_callbacks(
        self,
        *,
        on_frame: Callable[[CameraFrame], None] | None = None,
        on_status: Callable[[bool, str], None] | None = None,
    ) -> None:
        with self._lock:
            self._on_frame = on_frame
            self._on_status = on_status

    def attach_ui(self, ui: Any) -> None:
        with self._lock:
            self._ui = ui

    def select_camera(self, index: int, name: str = "") -> int:
        resolved = resolve_camera_index(index, name)
        with self._lock:
            self._selected_index = resolved
            self._selected_name = str(name or "").strip()
        return resolved

    def set_resolution(self, width: int, height: int) -> tuple[int, int]:
        w = max(320, min(3840, int(width)))
        h = max(240, min(2160, int(height)))
        with self._lock:
            self._resolution = (w, h)
        return (w, h)

    def set_target_fps(self, fps: float) -> float:
        val = max(5.0, min(60.0, float(fps)))
        with self._lock:
            self._target_fps = val
        return val

    def get_latest_frame(self) -> CameraFrame | None:
        with self._lock:
            return self._latest_frame

    def pause(self) -> None:
        self._paused_event.set()

    def resume(self) -> None:
        self._paused_event.clear()

    def _emit_status(self, connected: bool, message: str) -> None:
        cb = None
        with self._lock:
            self._connected = connected
            if not connected and message:
                self._last_error = message
            elif connected:
                self._last_error = ""
                self._error_kind = ""
            cb = self._on_status
        if cb is not None:
            try:
                cb(connected, message)
            except Exception as exc:
                LOGGER.debug("Camera status callback failed: %s", type(exc).__name__)

    def _open_device(self) -> Any:
        if is_camera_paused():
            with self._lock:
                self._error_kind = "paused"
            raise CameraError(
                "Camera access is currently paused via Pause Listening.",
                kind="paused",
            )

        with self._lock:
            idx = self._selected_index
            name = self._selected_name
            res = self._resolution

        if self._capture_factory is not None:
            cap = self._capture_factory(idx, res)
            if cap is None:
                with self._lock:
                    self._error_kind = "unavailable"
                raise CameraError(
                    "Camera unavailable. Please check the camera connection.",
                    kind="unavailable",
                )
            return cap

        try:
            import cv2
        except ImportError as exc:
            with self._lock:
                self._error_kind = "unavailable"
            raise CameraError(
                "OpenCV is unavailable, so camera capture cannot start.",
                kind="unavailable",
            ) from exc

        try:
            from memory.config_manager import get_vision_config
            if not get_vision_config().get("camera_enabled", True):
                with self._lock:
                    self._error_kind = "permission_denied"
                raise CameraError(
                    "Camera access is disabled in Vision Settings. Enable camera access to scan.",
                    kind="permission_denied",
                )
        except CameraError:
            raise
        except Exception:
            pass

        # Pause room watch so both streams do not contend for the same Windows webcam
        ui = self._ui
        if ui is not None and callable(getattr(ui, "pause_room_watch", None)):
            try:
                ui.pause_room_watch()
                self._room_watch_paused = True
            except Exception:
                self._room_watch_paused = False

        cameras = list_cameras() if name else None
        resolved_idx = resolve_camera_index(idx, name, cameras=cameras)
        indices = camera_indices(resolved_idx, fallback=True)
        prefer_msmf = bool(name and cameras and len(cameras) > 1)
        backends = _preferred_backends(cv2, prefer_msmf=prefer_msmf)

        cap = open_camera(cv2, indices, warmup=2, backends=backends)
        if cap is None:
            self._resume_room_watch_if_needed()
            with self._lock:
                self._error_kind = "unavailable"
            raise CameraError(
                "Camera unavailable. Please check the camera connection.",
                kind="unavailable",
            )

        try:
            # MJPG avoids slow uncompressed YUY2 fallback (often capped at ~10 FPS on Windows)
            fourcc = cv2.VideoWriter_fourcc(*"MJPG")
            cap.set(cv2.CAP_PROP_FOURCC, float(fourcc))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(res[0]))
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(res[1]))
            cap.set(cv2.CAP_PROP_FPS, 30.0)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass

        with self._lock:
            self._selected_index = resolved_idx
        return cap

    def _release_cap(self, cap: Any) -> None:
        if cap is not None:
            try:
                cap.release()
            except Exception as exc:
                LOGGER.debug("Camera release warning: %s", type(exc).__name__)

    def _resume_room_watch_if_needed(self) -> None:
        if not self._room_watch_paused:
            return
        self._room_watch_paused = False
        ui = self._ui
        if ui is not None and callable(getattr(ui, "resume_room_watch", None)):
            try:
                ui.resume_room_watch()
            except Exception:
                pass

    def start(self, *, wait_s: float = 4.0) -> tuple[bool, str]:
        """Start camera capture thread. Returns (ok, message)."""
        if self.is_running:
            self.resume()
            return True, "Camera feed active."

        self._stop_event.clear()
        self._paused_event.clear()
        ready = threading.Event()
        result_box: dict[str, Any] = {"ok": False, "msg": "Camera initialization timed out."}

        def _worker() -> None:
            cap = None
            try:
                cap = self._open_device()
                with self._lock:
                    self._cap = cap
                result_box["ok"] = True
                result_box["msg"] = "Camera feed established."
                ready.set()
                self._emit_status(True, "CONNECTED")

                consecutive_failures = 0
                fps_window_start = time.monotonic()
                fps_count = 0

                while not self._stop_event.is_set() and not is_camera_paused():
                    if self._paused_event.is_set():
                        self._stop_event.wait(0.08)
                        continue

                    t0 = time.monotonic()
                    ok, frame = cap.read()
                    if self._stop_event.is_set():
                        break
                    if not ok or frame is None:
                        consecutive_failures += 1
                        if consecutive_failures >= self._max_consecutive_failures:
                            with self._lock:
                                self._error_kind = "disconnected"
                            self._emit_status(
                                False,
                                "Camera disconnected or stopped delivering frames. Please check the connection.",
                            )
                            break
                        self._stop_event.wait(0.05)
                        continue

                    consecutive_failures = 0
                    h, w = int(frame.shape[0]), int(frame.shape[1])
                    with self._lock:
                        self._frame_seq += 1
                        seq = self._frame_seq
                        cam_idx = self._selected_index
                        target_fps = self._target_fps
                        cb = self._on_frame

                    # Keep a copy only for the latest slot to avoid reference aliasing
                    cf = CameraFrame(
                        frame_id=seq,
                        image=frame.copy(),
                        width=w,
                        height=h,
                        timestamp=time.monotonic(),
                        camera_index=cam_idx,
                    )
                    with self._lock:
                        self._latest_frame = cf

                    fps_count += 1
                    now = time.monotonic()
                    elapsed_win = now - fps_window_start
                    if elapsed_win >= 0.75:
                        with self._lock:
                            self._measured_fps = round(fps_count / elapsed_win, 1)
                        fps_window_start = now
                        fps_count = 0

                    if cb is not None:
                        try:
                            cb(cf)
                        except Exception as exc:
                            LOGGER.debug("Camera frame callback error: %s", type(exc).__name__)

                    frame_budget = 1.0 / max(5.0, target_fps)
                    remaining = frame_budget - (time.monotonic() - t0)
                    if remaining > 0.002:
                        self._stop_event.wait(remaining)

                if is_camera_paused() and not self._stop_event.is_set():
                    with self._lock:
                        self._error_kind = "paused"
                    self._emit_status(False, "Camera paused via Pause Listening.")

            except CameraError as exc:
                result_box["ok"] = False
                result_box["msg"] = str(exc)
                ready.set()
                self._emit_status(False, str(exc))
            except Exception as exc:
                msg = f"Camera error ({type(exc).__name__}). Please check the camera connection."
                result_box["ok"] = False
                result_box["msg"] = msg
                with self._lock:
                    self._error_kind = "unavailable"
                ready.set()
                self._emit_status(False, msg)
            finally:
                with self._lock:
                    self._cap = None
                    self._connected = False
                    self._measured_fps = 0.0
                    # Drop last frame reference immediately on teardown (RAM hygiene)
                    self._latest_frame = None
                self._release_cap(cap)
                self._resume_room_watch_if_needed()

        th = threading.Thread(target=_worker, daemon=True, name="aura-vision-scan-camera")
        self._thread = th
        th.start()
        ready.wait(timeout=max(0.5, float(wait_s)))
        return bool(result_box["ok"]), str(result_box["msg"])

    def stop(self, *, join_timeout_s: float = 3.0) -> None:
        """Stop capture thread, drop buffered frame reference, and release hardware."""
        self._stop_event.set()
        self._paused_event.clear()
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(0.2, float(join_timeout_s)))
        with self._lock:
            cap = self._cap
            self._cap = None
            self._latest_frame = None
            self._connected = False
            self._measured_fps = 0.0
        self._release_cap(cap)
        self._resume_room_watch_if_needed()
        self._thread = None
