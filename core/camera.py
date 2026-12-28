"""Shared OpenCV camera opening and discovery helpers."""
from __future__ import annotations

import platform
import threading
from typing import Any

_camera_paused = threading.Event()


def set_camera_paused(paused: bool) -> None:
    """Enable or disable the global Pause Listening camera gate."""
    if paused:
        _camera_paused.set()
    else:
        _camera_paused.clear()


def is_camera_paused() -> bool:
    """Return True when camera access is paused via Pause Listening."""
    return _camera_paused.is_set()


def _backends(cv2: Any, *, prefer_msmf: bool = False) -> tuple[int, ...]:
    """Return backends in the order most reliable for the current platform."""
    if platform.system() == "Windows":
        if prefer_msmf:
            order = (
                getattr(cv2, "CAP_MSMF", None),
                getattr(cv2, "CAP_DSHOW", None),
                getattr(cv2, "CAP_ANY", None),
            )
        else:
            # CAP_ANY lets OpenCV select the installed Windows capture provider
            # without probing a provider that may reject this camera index.
            order = (
                getattr(cv2, "CAP_ANY", None),
                getattr(cv2, "CAP_DSHOW", None),
                getattr(cv2, "CAP_MSMF", None),
            )
        return tuple(backend for backend in order if backend is not None)
    if platform.system() == "Darwin":
        return (getattr(cv2, "CAP_AVFOUNDATION", cv2.CAP_ANY), cv2.CAP_ANY)
    return (getattr(cv2, "CAP_V4L2", cv2.CAP_ANY), cv2.CAP_ANY)


def list_cameras() -> list[dict[str, Any]]:
    """Return connected cameras without opening video streams or interrupting audio.

    Each entry is ``{"index": int, "name": str, "id": str}``. Returns an empty
    list when QtMultimedia is unavailable or reports no cameras.
    """
    try:
        from PyQt6.QtMultimedia import QMediaDevices

        devices = list(QMediaDevices.videoInputs())
    except Exception:
        return []

    cameras: list[dict[str, Any]] = []
    for idx, dev in enumerate(devices):
        try:
            name = (dev.description() or "").strip() or f"Camera {idx}"
        except Exception:
            name = f"Camera {idx}"
        try:
            raw_id = dev.id()
            dev_id = (
                bytes(raw_id).decode("utf-8", errors="ignore")
                if raw_id is not None
                else ""
            )
        except Exception:
            dev_id = ""
        cameras.append({"index": idx, "name": name, "id": dev_id})
    return cameras


def resolve_camera_index(
    preferred_index: int = 0,
    preferred_name: str = "",
    cameras: list[dict[str, Any]] | None = None,
) -> int:
    """Resolve a saved camera selection to a live index.

    Matches by name first so unplugged/reordered USB cameras still resolve to
    the intended physical device, falling back to ``preferred_index``.
    """
    try:
        fallback = max(0, int(preferred_index))
    except (TypeError, ValueError):
        fallback = 0
    wanted = (preferred_name or "").strip()
    if not wanted:
        return fallback
    if cameras is None:
        cameras = list_cameras()
    wanted_low = wanted.lower()
    for cam in cameras:
        cam_name = str(cam.get("name", "")).strip()
        if cam_name == wanted:
            return max(0, int(cam.get("index", fallback)))
    for cam in cameras:
        cam_name = str(cam.get("name", "")).strip().lower()
        if cam_name == wanted_low:
            return max(0, int(cam.get("index", fallback)))
    return fallback


def camera_indices(
    preferred: int,
    *,
    fallback: bool = True,
    max_devices: int = 6,
) -> tuple[int, ...]:
    """Build ordered camera indices with ``preferred`` first."""
    try:
        pref = max(0, int(preferred))
    except (TypeError, ValueError):
        pref = 0
    if not fallback:
        return (pref,)
    return tuple(dict.fromkeys((pref, *range(max(1, int(max_devices))))))


def open_camera(
    cv2: Any,
    indices: tuple[int, ...],
    warmup: int = 0,
    *,
    backends: tuple[int, ...] | None = None,
) -> Any:
    """Open the first configured camera that returns a usable frame."""
    if is_camera_paused():
        return None
    backend_list = backends if backends is not None else _backends(cv2)
    for index in indices:
        for backend in backend_list:
            if is_camera_paused():
                return None
            cap = cv2.VideoCapture(index, backend)
            if not cap.isOpened():
                cap.release()
                continue
            for _ in range(warmup):
                if is_camera_paused():
                    cap.release()
                    return None
                cap.read()
            if is_camera_paused():
                cap.release()
                return None
            ok, frame = cap.read()
            if is_camera_paused():
                cap.release()
                return None
            if ok and frame is not None:
                return cap
            cap.release()
    return None
