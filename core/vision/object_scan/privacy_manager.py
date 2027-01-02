"""Privacy controls for Vision Scan — reuses core.vision.privacy_manager."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

from core.vision.privacy_manager import (
    FrameBuffer,
    VisionPrivacyManager,
    get_privacy_manager,
)

LOGGER = logging.getLogger(__name__)

OBJECT_SCAN_PRIVACY_DISCLOSURE = (
    "Camera frames are processed in temporary RAM buffers and are NOT recorded or "
    "saved to disk during normal scanning. Frame references are released after "
    "processing. Best-effort buffer zeroing does not guarantee forensic physical "
    "RAM erasure. When Cloud Vision is enabled, selected compressed frames are "
    "transmitted to Google's Gemini API using your configured API key and are "
    "subject to Google's applicable API data, quota, and retention policies. "
    "RAM-only local handling does not mean transmitted frames remain offline."
)


class ScanPrivacyManager:
    """Thin facade over VisionPrivacyManager tailored for live object scanning."""

    def __init__(self, base: VisionPrivacyManager | None = None) -> None:
        self._base = base or get_privacy_manager()
        self._lock = threading.Lock()
        self._diagnostic_opt_in = False
        self._frames_processed_local = 0
        self._frames_sent_cloud = 0
        self._cloud_bytes_sent = 0
        self._recording_enabled = False  # Always False by default

    @property
    def recording_enabled(self) -> bool:
        return False

    @property
    def disclosure(self) -> str:
        return OBJECT_SCAN_PRIVACY_DISCLOSURE

    def is_cloud_vision_enabled(self) -> bool:
        return self._base.is_cloud_vision_enabled()

    def is_diagnostic_saving_allowed(self, *, explicit_opt_in: bool = False) -> bool:
        return self._base.is_diagnostic_save_allowed(
            explicit_opt_in=bool(explicit_opt_in and self._diagnostic_opt_in)
        )

    def set_diagnostic_opt_in(self, enabled: bool) -> None:
        with self._lock:
            self._diagnostic_opt_in = bool(enabled)

    def wrap_frame(self, data: bytes, mime_type: str = "image/jpeg") -> FrameBuffer:
        return self._base.wrap_frame(data, mime_type=mime_type)

    def release_frame(self, buf: FrameBuffer | None) -> None:
        self._base.release_frame(buf)

    def record_local_frame(self) -> None:
        with self._lock:
            self._frames_processed_local += 1

    def record_cloud_upload(self, byte_count: int) -> None:
        n = max(0, int(byte_count))
        with self._lock:
            self._frames_sent_cloud += 1
            self._cloud_bytes_sent += n
        self._base.record_cloud_upload(n)

    def save_diagnostic_snapshot(
        self,
        pil_image: Any,
        destination: str | Path,
        *,
        explicit_opt_in: bool = False,
    ) -> tuple[bool, str]:
        """Save a single diagnostic snapshot ONLY after explicit user permission."""
        if not explicit_opt_in:
            return (
                False,
                "Diagnostic frame saving requires explicit user permission.",
            )
        return self._base.save_diagnostic_screenshot(
            pil_image,
            destination,
            explicit_opt_in=explicit_opt_in,
        )

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "recording_enabled": False,
                "cloud_vision_enabled": self.is_cloud_vision_enabled(),
                "frames_processed_local": self._frames_processed_local,
                "frames_sent_cloud": self._frames_sent_cloud,
                "cloud_bytes_sent": self._cloud_bytes_sent,
                "diagnostic_opt_in": self._diagnostic_opt_in,
                "active_buffers": self._base.stats().active_buffers,
            }
