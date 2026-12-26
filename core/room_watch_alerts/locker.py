"""Cross-platform silent workstation locking with explicit error reporting."""

from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys


def lock_workstation(timeout_seconds: float = 5.0) -> tuple[bool, str]:
    """Lock the OS session immediately without sound, popups, or chat output.

    Returns ``(True, "")`` on confirmed command success, otherwise
    ``(False, "<actionable error>")``.
    """
    plat = sys.platform

    if plat == "win32":
        try:
            ok = bool(ctypes.windll.user32.LockWorkStation())
        except Exception as exc:
            return False, f"LockWorkStation failed ({type(exc).__name__}: {exc})"
        if not ok:
            try:
                err_code = int(ctypes.get_last_error())
            except Exception:
                err_code = 0
            return False, f"LockWorkStation returned 0 (error {err_code})."
        return True, ""

    if plat == "darwin":
        pmset = shutil.which("pmset")
        if not pmset:
            return False, "macOS 'pmset' command not found."
        try:
            proc = subprocess.run(
                [pmset, "displaysleepnow"],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"macOS lock failed ({type(exc).__name__}: {exc})"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:140]
            return False, f"pmset exited {proc.returncode}" + (f": {detail}" if detail else ".")
        return True, ""

    if plat.startswith("linux"):
        candidates = (
            ("loginctl", ["loginctl", "lock-session"]),
            ("xdg-screensaver", ["xdg-screensaver", "lock"]),
            ("gnome-screensaver-command", ["gnome-screensaver-command", "-l"]),
        )
        errors: list[str] = []
        for exe, cmd in candidates:
            resolved = shutil.which(exe)
            if not resolved:
                errors.append(f"{exe} not found")
                continue
            try:
                proc = subprocess.run(
                    [resolved, *cmd[1:]],
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"{exe} failed ({type(exc).__name__})")
                continue
            if proc.returncode == 0:
                return True, ""
            detail = (proc.stderr or proc.stdout or "").strip()[:80]
            errors.append(f"{exe} exited {proc.returncode}" + (f" ({detail})" if detail else ""))
        return False, "No Linux lock command succeeded: " + "; ".join(errors)

    return False, f"Screen locking is unsupported on platform '{plat}'."
