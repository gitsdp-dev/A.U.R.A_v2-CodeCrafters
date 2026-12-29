"""Reliable cross-app window restore, maximize, focus, and topmost helpers.

On Windows, ``SetForegroundWindow`` silently fails when called from a
background thread or process, and minimized taskbar windows need explicit
``SW_RESTORE`` / ``SW_MAXIMIZE``. This module centralizes that Win32 logic so
``actions/open_app.py``, ``actions/computer_control.py``,
``core/vision/task_loop.py``, and ``core/confirmation.py`` all share one
tested implementation.
"""

from __future__ import annotations

import logging
import platform
import re
from typing import Any

LOGGER = logging.getLogger(__name__)
_IS_WINDOWS = platform.system() == "Windows"


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()


def restore_and_focus_hwnd(
    hwnd: int,
    *,
    maximize: bool = False,
    topmost_once: bool = False,
) -> bool:
    """Restore (if minimized), optionally maximize, and reliably focus a window."""
    if not _IS_WINDOWS or not hwnd:
        return False
    try:
        import ctypes
        import win32con
        import win32gui
        import win32process
    except ImportError:
        return False

    try:
        if not win32gui.IsWindow(hwnd):
            return False

        is_iconic = bool(win32gui.IsIconic(hwnd))
        if maximize:
            # Restoring first guarantees clean maximization on Electron/UWP apps.
            if is_iconic:
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        elif is_iconic:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)

        if topmost_once:
            flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
            win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)

        # Standard Win32 AttachThreadInput trick to reliably lift focus from a
        # background thread without silently failing Windows' foreground lock.
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        fg_hwnd = win32gui.GetForegroundWindow()
        attached = False
        fg_tid = 0
        cur_tid = kernel32.GetCurrentThreadId()
        try:
            if fg_hwnd and fg_hwnd != hwnd:
                fg_tid, _ = win32process.GetWindowThreadProcessId(fg_hwnd)
                if fg_tid and fg_tid != cur_tid:
                    attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
            win32gui.BringWindowToTop(hwnd)
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                # Fallback pulse: momentarily toggle topmost so the window surfaces.
                flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
                win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
                if not topmost_once:
                    win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        finally:
            if attached and fg_tid:
                try:
                    user32.AttachThreadInput(fg_tid, cur_tid, False)
                except Exception:
                    pass
        return True
    except Exception as exc:
        LOGGER.debug("restore_and_focus_hwnd failed: %s", type(exc).__name__)
        return False


def make_hwnd_topmost(hwnd: int, *, enabled: bool = True) -> bool:
    """Keep a window (such as A.U.R.A.'s permission dialog) above all other apps."""
    if not _IS_WINDOWS or not hwnd:
        return False
    try:
        import win32con
        import win32gui

        if not win32gui.IsWindow(hwnd):
            return False
        insert_after = win32con.HWND_TOPMOST if enabled else win32con.HWND_NOTOPMOST
        flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
        win32gui.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, flags)
        return True
    except Exception as exc:
        LOGGER.debug("make_hwnd_topmost failed: %s", type(exc).__name__)
        return False


def find_windows(query: str, process_hint: str = "") -> list[tuple[int, str, str]]:
    """Find running top-level windows (including minimized taskbar apps).

    Returns a ranked list of ``(hwnd, title, process_name)``.
    """
    if not _IS_WINDOWS:
        return []
    try:
        import psutil
        import win32gui
        import win32process
    except ImportError:
        return []

    raw_needles = [_norm(query), _norm(process_hint)]
    needles = [n for n in dict.fromkeys(raw_needles) if len(n) >= 2]
    if not needles:
        return []

    matches: list[tuple[int, int, str, str]] = []

    def _enum(hwnd: int, _extra: Any) -> bool:
        try:
            if not win32gui.IsWindow(hwnd):
                return True
            # Include both visible windows AND windows minimized to the taskbar.
            if not win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = ""
            try:
                proc_name = psutil.Process(pid).name().removesuffix(".exe")
            except Exception:
                pass
            title_norm = _norm(title)
            proc_norm = _norm(proc_name)

            score = 0
            for n in needles:
                if proc_norm == n or title_norm == n:
                    score = max(score, 100)
                elif f" {n} " in f" {title_norm} " or f" {n} " in f" {proc_norm} ":
                    score = max(score, 85)
                elif n in title_norm or (proc_norm and n in proc_norm):
                    score = max(score, 65)
            if score > 0:
                matches.append((score, hwnd, title, proc_name))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        return []

    matches.sort(key=lambda item: item[0], reverse=True)
    return [(hwnd, title, proc) for _score, hwnd, title, proc in matches]


def bring_app_to_front(query: str, *, maximize: bool = True) -> tuple[bool, str]:
    """Restore (from taskbar if minimized), focus, and optionally maximize an open app."""
    cleaned = (query or "").strip()
    if not cleaned:
        return False, "No application or window name provided."
    if not _IS_WINDOWS:
        return False, "Windows taskbar restore is only implemented on Windows."

    found = find_windows(cleaned)
    if not found:
        return False, f"No open window matching '{cleaned}' was found."

    hwnd, title, _proc = found[0]
    ok = restore_and_focus_hwnd(hwnd, maximize=maximize)
    if not ok:
        return False, f"Found '{title}' but could not bring it to the foreground."
    verb = "Restored and maximized" if maximize else "Focused"
    return True, f"{verb} window: {title}"
