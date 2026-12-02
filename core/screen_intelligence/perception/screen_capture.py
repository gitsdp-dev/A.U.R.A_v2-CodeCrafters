"""Per-window and region screen capture with occluded-window support and change detection.

Screenshots are strictly a fallback and verification aid, never the primary source of truth.
"""

from __future__ import annotations

import ctypes
import hashlib
import io
import os
import time
from dataclasses import dataclass
from typing import Any

from core.screen_intelligence.models import Bounds

_IS_WINDOWS = os.name == "nt"


@dataclass(frozen=True)
class CapturedFrame:
    """In-memory captured image frame with dimensions and content hash."""

    png_bytes: bytes
    width: int
    height: int
    frame_hash: str
    channel: str
    window_handle: int = 0
    is_minimized: bool = False
    captured_at: float = 0.0
    changed: bool = True


def _downscale_png(png_bytes: bytes, max_width: int = 1280, max_height: int = 720) -> tuple[bytes, int, int]:
    """Sensibly downscale PNG bytes in memory if larger than max dimensions."""
    try:
        from PIL import Image
    except ImportError:
        return png_bytes, 0, 0

    with Image.open(io.BytesIO(png_bytes)) as img:
        img = img.convert("RGB")
        if img.width > max_width or img.height > max_height:
            img.thumbnail((max_width, max_height), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=False)
        return buf.getvalue(), img.width, img.height


class ScreenCaptureService:
    """On-demand, change-aware capture supporting occluded windows on Windows."""

    def __init__(self, max_width: int = 1280, max_height: int = 720) -> None:
        self.max_width = max(320, int(max_width))
        self.max_height = max(240, int(max_height))
        self._last_hashes: dict[int, str] = {}

    def capture_window(
        self,
        hwnd: int,
        *,
        restore_minimized_no_focus: bool = False,
        only_if_changed: bool = False,
    ) -> CapturedFrame | None:
        """Capture a specific window even if covered by other windows (Windows PrintWindow).

        Returns None if capture fails or `only_if_changed=True` and frame hash is unchanged.
        """
        if not _IS_WINDOWS or not hwnd:
            return self.capture_region(None, only_if_changed=only_if_changed)

        try:
            import win32con
            import win32gui
            import win32ui
            from PIL import Image
        except ImportError:
            return self.capture_region(None, only_if_changed=only_if_changed)

        if not win32gui.IsWindow(hwnd):
            return None

        is_min = bool(win32gui.IsIconic(hwnd))
        if is_min:
            if not restore_minimized_no_focus:
                return CapturedFrame(
                    png_bytes=b"",
                    width=0,
                    height=0,
                    frame_hash="",
                    channel="window_minimized",
                    window_handle=hwnd,
                    is_minimized=True,
                    captured_at=time.time(),
                    changed=False,
                )
            # Restore without stealing focus: SW_SHOWNOACTIVATE (4)
            try:
                win32gui.ShowWindow(hwnd, 4)
            except Exception:
                pass

        try:
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            width = max(1, right - left)
            height = max(1, bottom - top)
            if width <= 1 or height <= 1:
                return None

            hwnd_dc = win32gui.GetWindowDC(hwnd)
            mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
            save_dc = mfc_dc.CreateCompatibleDC()
            bitmap = win32ui.CreateBitmap()
            bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
            save_dc.SelectObject(bitmap)

            # PW_RENDERFULLCONTENT = 2 captures DWM-composited/occluded windows on Win 8.1+
            pw_flag = 2
            ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), pw_flag)
            if not ok:
                ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 0)

            bmp_info = bitmap.GetInfo()
            bmp_bits = bitmap.GetBitmapBits(True)
            img = Image.frombuffer(
                "RGB",
                (bmp_info["bmWidth"], bmp_info["bmHeight"]),
                bmp_bits,
                "raw",
                "BGRX",
                0,
                1,
            )

            win32gui.DeleteObject(bitmap.GetHandle())
            save_dc.DeleteDC()
            mfc_dc.DeleteDC()
            win32gui.ReleaseDC(hwnd, hwnd_dc)

            if not ok:
                return self.capture_region(
                    Bounds(left, top, width, height),
                    only_if_changed=only_if_changed,
                )

            if img.width > self.max_width or img.height > self.max_height:
                img.thumbnail((self.max_width, self.max_height), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=False)
            png_bytes = buf.getvalue()
            frame_hash = hashlib.sha256(png_bytes).hexdigest()
            changed = self._last_hashes.get(hwnd) != frame_hash
            self._last_hashes[hwnd] = frame_hash
            if only_if_changed and not changed:
                return None
            return CapturedFrame(
                png_bytes=png_bytes,
                width=img.width,
                height=img.height,
                frame_hash=frame_hash,
                channel="win32_printwindow",
                window_handle=hwnd,
                is_minimized=False,
                captured_at=time.time(),
                changed=changed,
            )
        except Exception:
            return self.capture_region(None, only_if_changed=only_if_changed)

    def capture_region(
        self,
        bounds: Bounds | None = None,
        *,
        monitor_index: int = 1,
        only_if_changed: bool = False,
    ) -> CapturedFrame | None:
        """Capture a specific region or monitor using mss."""
        try:
            import mss
            import mss.tools
        except ImportError:
            return None

        with mss.mss() as sct:
            if bounds is not None and bounds.width > 0 and bounds.height > 0:
                target: Any = {
                    "left": int(bounds.x),
                    "top": int(bounds.y),
                    "width": int(bounds.width),
                    "height": int(bounds.height),
                }
            else:
                monitors = sct.monitors
                idx = monitor_index if 0 <= monitor_index < len(monitors) else (1 if len(monitors) > 1 else 0)
                target = monitors[idx]
            shot = sct.grab(target)
            raw_png = mss.tools.to_png(shot.rgb, shot.size)

        png_bytes, width, height = _downscale_png(raw_png, self.max_width, self.max_height)
        frame_hash = hashlib.sha256(png_bytes).hexdigest()
        key = 0
        changed = self._last_hashes.get(key) != frame_hash
        self._last_hashes[key] = frame_hash
        if only_if_changed and not changed:
            return None
        return CapturedFrame(
            png_bytes=png_bytes,
            width=width or shot.size[0],
            height=height or shot.size[1],
            frame_hash=frame_hash,
            channel="mss_region" if bounds is not None else "mss_monitor",
            window_handle=0,
            is_minimized=False,
            captured_at=time.time(),
            changed=changed,
        )
