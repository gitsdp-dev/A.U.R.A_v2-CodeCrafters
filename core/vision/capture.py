"""On-demand screen, window, camera, and file capture for A.U.R.A. Vision.

Privacy guarantees:
- Strictly on-demand. Zero background loops or periodic capture.
- Camera devices are opened only when explicitly requested and ALWAYS released
  in a ``try/finally`` block (including on timeout, cancellation, or error).
- Captures remain in memory; no raw image is written to disk unless the user
  explicitly requests saving.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from core.vision.imaging import (
    extract_pdf_text,
    prepare_image_bytes,
    render_pdf_first_page,
)
from core.vision.models import VisionImage, VisionSource

LOGGER = logging.getLogger(__name__)

try:
    import cv2
    _HAS_CV2 = True
except ImportError:
    cv2 = None  # type: ignore[assignment]
    _HAS_CV2 = False

try:
    import mss
    import mss.tools
    _HAS_MSS = True
except ImportError:
    mss = None  # type: ignore[assignment]
    _HAS_MSS = False

try:
    import pygetwindow as gw
    _HAS_GW = True
except ImportError:
    gw = None  # type: ignore[assignment]
    _HAS_GW = False


class CaptureCancelledError(RuntimeError):
    """Raised when the user cancels an active capture."""


class CaptureUnavailableError(RuntimeError):
    """Raised when a required capture device or dependency is unavailable."""


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CaptureCancelledError("Capture cancelled by user.")


def _vision_encode_params() -> dict[str, int]:
    try:
        from memory.config_manager import get_network_efficiency_config
        cfg = get_network_efficiency_config()
        return {
            "max_long_side": int(cfg.get("vision_max_long_side", 1024)),
            "jpeg_quality": int(cfg.get("vision_jpeg_quality", 74)),
            "max_bytes": int(cfg.get("vision_max_bytes", 140_000)),
        }
    except Exception:
        return {"max_long_side": 1024, "jpeg_quality": 74, "max_bytes": 140_000}


def capture_screen(
    *,
    monitor_index: int = 1,
    window_title: str = "",
    cancel_event: threading.Event | None = None,
) -> VisionImage:
    """Capture the primary screen, a specific monitor, or a named window on demand."""
    _check_cancelled(cancel_event)
    if not _HAS_MSS:
        raise CaptureUnavailableError(
            "Screen capture requires 'mss'. Install it with: pip install mss"
        )

    region = None
    label = f"Screen {monitor_index}"
    source = VisionSource.SCREEN

    if window_title and _HAS_GW:
        try:
            matches = [
                w for w in gw.getWindowsWithTitle(window_title)
                if getattr(w, "width", 0) > 40 and getattr(w, "height", 0) > 40
            ]
            if matches:
                win = matches[0]
                region = {
                    "left": int(win.left),
                    "top": int(win.top),
                    "width": int(win.width),
                    "height": int(win.height),
                }
                label = f"Window: {getattr(win, 'title', window_title)[:48]}"
                source = VisionSource.WINDOW
        except Exception as exc:
            LOGGER.debug("Window lookup failed, falling back to monitor: %s", type(exc).__name__)

    _check_cancelled(cancel_event)
    with mss.mss() as sct:
        monitors = sct.monitors
        if region is None:
            idx = monitor_index if 0 <= monitor_index < len(monitors) else (1 if len(monitors) > 1 else 0)
            target = monitors[idx]
        else:
            target = region
        shot = sct.grab(target)
        png_bytes = mss.tools.to_png(shot.rgb, shot.size)

    _check_cancelled(cancel_event)
    return prepare_image_bytes(
        png_bytes,
        source=source,
        source_label=label,
        **_vision_encode_params(),
    )


def capture_camera(
    *,
    ui: Any = None,
    cancel_event: threading.Event | None = None,
    timeout_s: float = 8.0,
    warmup_frames: int = 8,
) -> VisionImage:
    """Capture a single frame from the user's webcam and release immediately."""
    _check_cancelled(cancel_event)
    if not _HAS_CV2:
        raise CaptureUnavailableError(
            "Camera capture requires OpenCV ('opencv-python')."
        )

    from core.camera import (
        _backends,
        camera_indices,
        is_camera_paused,
        list_cameras,
        open_camera,
        resolve_camera_index,
    )
    from memory.config_manager import get_camera_device

    if is_camera_paused():
        raise CaptureUnavailableError(
            "Camera access is paused while Pause Listening is enabled."
        )

    preferred_idx, preferred_name = get_camera_device()
    cameras = list_cameras() if preferred_name else None
    resolved_idx = resolve_camera_index(
        preferred_idx, preferred_name, cameras=cameras
    )
    indices = camera_indices(resolved_idx, fallback=True)
    prefer_msmf = bool(preferred_name and cameras and len(cameras) > 1)
    backends = _backends(cv2, prefer_msmf=prefer_msmf)

    pause_fn = getattr(ui, "pause_room_watch", None) if ui is not None else None
    resume_fn = getattr(ui, "resume_room_watch", None) if ui is not None else None
    if callable(pause_fn):
        try:
            pause_fn()
        except Exception as exc:
            LOGGER.debug("pause_room_watch failed: %s", type(exc).__name__)

    cap = None
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    try:
        _check_cancelled(cancel_event)
        if is_camera_paused():
            raise CaptureCancelledError(
                "Camera access paused while Pause Listening is enabled."
            )
        cap = open_camera(cv2, indices, warmup=0, backends=backends)
        if cap is None:
            if is_camera_paused():
                raise CaptureCancelledError(
                    "Camera access paused while Pause Listening is enabled."
                )
            raise CaptureUnavailableError(
                "No camera is available. It may be disconnected, busy in another app, "
                "or blocked by OS privacy permissions."
            )

        for _ in range(max(0, warmup_frames)):
            _check_cancelled(cancel_event)
            if is_camera_paused():
                raise CaptureCancelledError(
                    "Camera access paused while Pause Listening is enabled."
                )
            if time.monotonic() > deadline:
                raise TimeoutError("Camera warmup timed out.")
            cap.read()

        _check_cancelled(cancel_event)
        if is_camera_paused():
            raise CaptureCancelledError(
                "Camera access paused while Pause Listening is enabled."
            )
        if time.monotonic() > deadline:
            raise TimeoutError("Camera capture timed out.")

        ok, frame = cap.read()
        if is_camera_paused():
            raise CaptureCancelledError(
                "Camera access paused while Pause Listening is enabled."
            )
        if not ok or frame is None:
            raise CaptureUnavailableError(
                "Camera opened but returned no frame. Check camera privacy cover or permissions."
            )

        ok_enc, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok_enc:
            raise RuntimeError("Failed to encode camera frame.")

        return prepare_image_bytes(
            buf.tobytes(),
            source=VisionSource.CAMERA,
            source_label="Webcam",
            **_vision_encode_params(),
        )
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception as exc:
                LOGGER.warning("Camera release error: %s", type(exc).__name__)
        if callable(resume_fn):
            try:
                resume_fn()
            except Exception as exc:
                LOGGER.debug("resume_room_watch failed: %s", type(exc).__name__)


def load_file_for_vision(file_path: str | Path) -> VisionImage:
    """Load an image or PDF file into an in-memory VisionImage."""
    path = Path(file_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path.name}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        text, page_count = extract_pdf_text(path)
        rendered = render_pdf_first_page(path)
        if rendered is not None:
            return prepare_image_bytes(
                rendered,
                source=VisionSource.PDF,
                source_label=path.name,
                extracted_text=text,
                page_count=max(1, page_count),
                **_vision_encode_params(),
            )
        if not text:
            raise CaptureUnavailableError(
                f"Could not extract text or render '{path.name}'. "
                "Install 'pymupdf' for visual PDF rendering, or ensure the PDF is not encrypted."
            )
        # Text-only PDF fallback: carry extracted text with a tiny 1x1 placeholder PNG
        # so the router/backend can still summarize or answer questions over extracted_text.
        placeholder = _blank_png_bytes()
        return prepare_image_bytes(
            placeholder,
            source=VisionSource.PDF,
            source_label=path.name,
            extracted_text=text,
            page_count=max(1, page_count),
        )

    raw = path.read_bytes()
    return prepare_image_bytes(
        raw,
        source=VisionSource.FILE,
        source_label=path.name,
        **_vision_encode_params(),
    )


def get_virtual_screen_bounds() -> tuple[int, int, int, int]:
    """Return ``(left, top, right_inclusive, bottom_inclusive)`` for the desktop."""
    if _HAS_MSS:
        try:
            with mss.mss() as sct:
                mon = sct.monitors[0]
                left = int(mon.get("left", 0))
                top = int(mon.get("top", 0))
                width = max(1, int(mon.get("width", 1920)))
                height = max(1, int(mon.get("height", 1080)))
                return left, top, left + width - 1, top + height - 1
        except Exception as exc:
            LOGGER.debug("mss virtual bounds lookup failed: %s", type(exc).__name__)
    try:
        import pyautogui
        w, h = pyautogui.size()
        return 0, 0, max(1, int(w)) - 1, max(1, int(h)) - 1
    except Exception:
        return 0, 0, 1919, 1079


def capture_desktop_frame(
    *,
    monitor_index: int = 1,
    window_title: str = "",
    cancel_event: threading.Event | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Capture the active desktop or window directly into an in-memory PIL Image.

    Never writes screenshots to disk. Returns ``(pil_image, metadata)`` where
    ``metadata`` contains ``origin_x``, ``origin_y``, ``width``, ``height``,
    and ``label`` for exact coordinate mapping.
    """
    _check_cancelled(cancel_event)
    if not _HAS_MSS:
        raise CaptureUnavailableError(
            "Screen capture requires 'mss'. Install it with: pip install mss"
        )
    try:
        import PIL.Image
    except ImportError as exc:
        raise CaptureUnavailableError(
            "Desktop frame capture requires 'pillow'. Install it with: pip install pillow"
        ) from exc

    region = None
    label = f"Screen {monitor_index}"
    if window_title and _HAS_GW:
        try:
            matches = [
                w for w in gw.getWindowsWithTitle(window_title)
                if getattr(w, "width", 0) > 40 and getattr(w, "height", 0) > 40
            ]
            if matches:
                win = matches[0]
                region = {
                    "left": int(win.left),
                    "top": int(win.top),
                    "width": int(win.width),
                    "height": int(win.height),
                }
                label = f"Window: {getattr(win, 'title', window_title)[:48]}"
        except Exception as exc:
            LOGGER.debug("Window lookup failed, falling back to monitor: %s", type(exc).__name__)

    _check_cancelled(cancel_event)
    with mss.mss() as sct:
        monitors = sct.monitors
        if region is None:
            idx = monitor_index if 0 <= monitor_index < len(monitors) else (1 if len(monitors) > 1 else 0)
            target = dict(monitors[idx])
        else:
            target = region
        shot = sct.grab(target)
        img = PIL.Image.frombytes("RGB", shot.size, shot.rgb)

    _check_cancelled(cancel_event)
    meta = {
        "origin_x": int(target.get("left", 0)),
        "origin_y": int(target.get("top", 0)),
        "width": int(shot.width),
        "height": int(shot.height),
        "label": label,
    }
    return img, meta


def get_active_window_info() -> dict[str, str]:
    """Return ``{'title': ..., 'app': ...}`` for the current foreground window."""
    title = ""
    app_name = ""
    if _HAS_GW:
        try:
            win = gw.getActiveWindow()
            if win is not None:
                title = str(getattr(win, "title", "") or "").strip()
        except Exception:
            pass
    try:
        import platform as _platform
        if _platform.system() == "Windows":
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if hwnd:
                if not title:
                    length = user32.GetWindowTextLengthW(hwnd)
                    if length > 0:
                        buf = ctypes.create_unicode_buffer(length + 1)
                        user32.GetWindowTextW(hwnd, buf, length + 1)
                        title = buf.value.strip()
                pid = ctypes.c_ulong(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    try:
                        import psutil
                        app_name = str(psutil.Process(pid.value).name() or "").strip()
                    except Exception:
                        pass
    except Exception:
        pass
    return {"title": title[:180], "app": app_name[:80]}


class DesktopCapturer:
    """Reusable RAM-only desktop capturer holding one ``mss`` handle per session.

    Reusing the handle avoids repeated Windows GDI/DXGI setup/teardown overhead
    on every frame of an autonomous task loop. Always close via ``close()`` or
    the context manager protocol.
    """

    def __init__(self) -> None:
        self._sct: Any = None
        self._lock = threading.Lock()

    def _ensure_handle(self) -> Any:
        if not _HAS_MSS:
            raise CaptureUnavailableError(
                "Screen capture requires 'mss'. Install it with: pip install mss"
            )
        if self._sct is None:
            self._sct = mss.mss()
        return self._sct

    def grab(
        self,
        *,
        monitor_index: int = 1,
        window_title: str = "",
        cancel_event: threading.Event | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        _check_cancelled(cancel_event)
        try:
            import PIL.Image
        except ImportError as exc:
            raise CaptureUnavailableError(
                "Desktop frame capture requires 'pillow'. Install it with: pip install pillow"
            ) from exc

        region = None
        label = f"Screen {monitor_index}"
        if window_title and _HAS_GW:
            try:
                matches = [
                    w for w in gw.getWindowsWithTitle(window_title)
                    if getattr(w, "width", 0) > 40 and getattr(w, "height", 0) > 40
                ]
                if matches:
                    win = matches[0]
                    region = {
                        "left": int(win.left),
                        "top": int(win.top),
                        "width": int(win.width),
                        "height": int(win.height),
                    }
                    label = f"Window: {getattr(win, 'title', window_title)[:48]}"
            except Exception as exc:
                LOGGER.debug("Window lookup failed, falling back to monitor: %s", type(exc).__name__)

        _check_cancelled(cancel_event)
        with self._lock:
            sct = self._ensure_handle()
            monitors = sct.monitors
            if region is None:
                idx = monitor_index if 0 <= monitor_index < len(monitors) else (1 if len(monitors) > 1 else 0)
                target = dict(monitors[idx])
            else:
                target = region
            shot = sct.grab(target)
            img = PIL.Image.frombytes("RGB", shot.size, shot.rgb)

        _check_cancelled(cancel_event)
        active = get_active_window_info()
        meta = {
            "origin_x": int(target.get("left", 0)),
            "origin_y": int(target.get("top", 0)),
            "width": int(shot.width),
            "height": int(shot.height),
            "label": label,
            "active_title": active["title"],
            "active_app": active["app"],
        }
        return img, meta

    def close(self) -> None:
        with self._lock:
            sct, self._sct = self._sct, None
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass

    def __enter__(self) -> DesktopCapturer:
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()


def _blank_png_bytes() -> bytes:
    """Return a minimal 1x1 white JPEG/PNG in memory for text-only PDF fallback."""
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?"
        b"\x00\x05\xfe\x02\xfe\xdc\xccY\xe7\x00\x00\x00\x00IEND\xaeB`\x82"
    )
