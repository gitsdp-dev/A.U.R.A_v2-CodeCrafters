"""
updater_helper.py — Standalone staged-apply helper for A.U.R.A updates.

This script is launched as a *detached* process by the main app.  It:
  1. Logs all activity to ``<base>/logs/updater.log`` (since detached processes
     have no console).
  2. Waits for the parent AURA process to exit (plus a brief handle-release grace).
  3. Snapshots critical user data (memories, learnings, API keys, settings) into
     a verification guard inside ``.update_backup/_user_data_guard``.
  4. Creates a backup of every application file that will be overwritten.
  5. Atomically applies staged files into BASE_DIR (never overwriting protected
     paths).
  6. If requirements.txt changed (ignoring line endings), installs dependencies.
  7. Verifies every snapshotted user-data file is untouched and intact; if any
     was altered or removed, restores it and rolls back.
  8. Writes the new version to ``version.json`` and clears the pending badge.
  9. Safely self-updates ``updater_helper.py`` if the staged copy compiles cleanly.
 10. Deletes staging and backup on success; on any failure, rolls back, records
     failure status in ``.updater_state.json``, and relaunches AURA.

Uses ONLY the Python standard library — no project or third-party imports.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import logging
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

# ─────────────────────────────────────────────────────────────────────────────
# Logging (stream + file handler attached once --base is known)
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [AURA-Helper] %(levelname)s %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger("aura.updater_helper")


def _attach_file_logger(base: Path) -> Optional[Path]:
    """Attach a rotating-safe file handler at ``<base>/logs/updater.log``."""
    try:
        log_dir = base / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "updater.log"
        # Trim oversized log (> 2 MB) to keep disk usage tidy.
        if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
            backup_log = log_dir / "updater.log.old"
            try:
                os.replace(log_path, backup_log)
            except OSError:
                pass
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s [AURA-Helper] %(levelname)s %(message)s"))
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.DEBUG)
        root_logger.addHandler(fh)
        return log_path
    except OSError:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Protected-path logic (MUST stay in sync with updater.PROTECTED_PATHS)
# ─────────────────────────────────────────────────────────────────────────────

#: Must stay in sync with updater.PROTECTED_PATHS.
_PROTECTED_PATTERNS: list[str] = [
    # Core user data, API keys & settings
    "config",
    "config/*",
    "config.yaml",
    "config/api_keys.json",
    "config/face_unlock.json",
    "config/face_unlock",
    "config/face_unlock/*",
    "config/tg_chats.json",
    "config/tg_chat_log.json",
    "config/*.json",
    "config/*.jsonl",
    "config/*.tmp",
    # User memories, task state & backups (memory/*.py source files remain updatable)
    "memory/long_term.json",
    "memory/notifications.json",
    "memory/away_queue.json",
    "memory/agent_plans.json",
    "memory/agent_schedule.json",
    "memory/agent_task.json",
    "memory/water_state.json",
    "memory/aircraft_report_cache.json",
    "memory/*.json",
    "memory/*.jsonl",
    "memory/*.corrupt-*",
    "memory/*.bak",
    "memory/backups",
    "memory/backups/*",
    "memory/tasks",
    "memory/tasks/*",
    "memory_*",
    # Adaptive learning & vector stores / SQLite databases + WAL/SHM/journal sidecars
    "*.db",
    "*.db-*",
    "*.sqlite",
    "*.sqlite-*",
    "*.sqlite3",
    "*.sqlite3-*",
    "*.pkl",
    "*.pickle",
    "learning_export*.json",
    "learning_audit*.log",
    # Assistant / plugin runtime state & user workspace
    "state",
    "state/*",
    "workspace",
    "workspace/*",
    ".aura-task.json",
    # Environment / credentials / keys
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    # Logs & local backups
    "logs",
    "logs/*",
    "*.bak",
    "*.backup",
    "*.old",
    # Models and user media downloaded/created at runtime
    "models/*",
    "vosk-model*",
    "voice_models/*",
    "tts_models/*",
    "stt_models/*",
    "voice_samples/*",
    "voiceprints/*",
    "recordings/*",
    "downloads/*",
    "screenshots/*",
    # Virtual environments & JS dependencies
    "venv",
    "venv/*",
    ".venv",
    ".venv/*",
    "node_modules",
    "node_modules/*",
    # Git
    ".git",
    ".git/*",
    # Python byte-code cache
    "__pycache__",
    "__pycache__/*",
    # Updater own files — must not be trampled mid-run
    ".updater_state.json",
    "version.json",
    ".update_staging",
    ".update_staging/*",
    ".update_backup",
    ".update_backup/*",
    "updater_helper.py",
]

_UNPROTECTED_EXCEPTIONS: tuple[str, ...] = (
    ".env.example",
    "*.env.example",
)

#: Critical small user-data globs snapshotted & SHA-256 verified across every update.
_USER_DATA_GUARD_PATTERNS: tuple[str, ...] = (
    "config.yaml",
    ".env",
    ".aura-task.json",
    "config/api_keys.json",
    "config/face_unlock.json",
    "config/tg_chats.json",
    "config/tg_chat_log.json",
    "config/mail_watch.json",
    "config/discord_channel_aliases.json",
    "config/orchestration_settings.json",
    "config/learning_settings.json",
    "config/model_router_budget.json",
    "config/*.json",
    "config/*.jsonl",
    "memory/*.json",
    "memory/*.jsonl",
    "memory/*.db",
    "memory/*.db-*",
    "memory/*.sqlite",
    "memory/*.sqlite-*",
    "memory/*.sqlite3",
    "memory/*.sqlite3-*",
    "state/*.json",
)

_USER_DATA_GUARD_DIR_NAME = "_user_data_guard"


def _is_protected(rel: str) -> bool:
    p = Path(rel).as_posix().lower()
    for exc_pat in _UNPROTECTED_EXCEPTIONS:
        if p == exc_pat or fnmatch.fnmatch(p, exc_pat):
            return False
    for pat in _PROTECTED_PATTERNS:
        pl = pat.lower()
        if p == pl:
            return True
        if pl.endswith("/*"):
            prefix = pl[:-2]
            if p.startswith(prefix + "/") or p == prefix:
                return True
        if fnmatch.fnmatch(p, pl):
            return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Standalone Python interpreter resolution (mirrors compat.get_python_executable)
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_python_executable(project_root: Path | str) -> Optional[str]:
    """Return the Python interpreter carrying A.U.R.A's dependencies."""
    project_root = Path(project_root)
    if sys.platform == "win32":
        venv_python = project_root / ".venv" / "Scripts" / "python.exe"
    else:
        venv_python = project_root / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)

    frozen = bool(getattr(sys, "frozen", False) or "__compiled__" in globals())
    if not frozen:
        current = Path(sys.executable)
        if os.name == "nt" and current.name.casefold() == "pythonw.exe":
            console_python = current.with_name("python.exe")
            if console_python.is_file():
                return str(console_python)
        return sys.executable

    configured = os.environ.get("AURA_PYTHON_EXECUTABLE")
    candidates = [Path(configured)] if configured else []
    bundled = (
        (project_root / "python.exe", project_root / "python" / "python.exe")
        if os.name == "nt"
        else (project_root / "bin" / "python", project_root / "python" / "bin" / "python")
    )
    candidates.extend(bundled)
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            return found
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Process-wait helper
# ─────────────────────────────────────────────────────────────────────────────

def _wait_for_pid(pid: int, timeout: float = 60.0) -> bool:
    """Wait up to *timeout* seconds for process *pid* to exit.

    Returns True when it has exited, False if still alive after the timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.25)
    return not _pid_alive(pid)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if platform.system() == "Windows":
        try:
            import ctypes
            SYNCHRONIZE = 0x00100000
            handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                return False
            result = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
            ctypes.windll.kernel32.CloseHandle(handle)
            return result != 0  # 0 = WAIT_OBJECT_0 (already exited)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # process exists but we can't signal it


# ─────────────────────────────────────────────────────────────────────────────
# Hashing, atomic copy, and user-data guard
# ─────────────────────────────────────────────────────────────────────────────

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_copy(src: Path, dest: Path, retries: int = 5) -> None:
    """Atomically copy *src* to *dest* via a temp file in ``dest.parent``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".aura_tmp_", dir=str(dest.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as dst_f, open(src, "rb") as src_f:
            shutil.copyfileobj(src_f, dst_f, length=262144)
        try:
            shutil.copystat(src, tmp)
        except OSError:
            pass
        for attempt in range(retries):
            try:
                if dest.exists():
                    try:
                        mode = dest.stat().st_mode
                        if not (mode & stat.S_IWRITE):
                            os.chmod(dest, mode | stat.S_IWRITE)
                    except OSError:
                        pass
                os.replace(tmp, dest)
                return
            except PermissionError:
                if attempt + 1 >= retries:
                    raise
                time.sleep(0.25 * (attempt + 1))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _iter_user_data_files(base: Path) -> list[str]:
    """Return sorted relative POSIX paths of existing critical user-data files."""
    seen: set[str] = set()
    for pat in _USER_DATA_GUARD_PATTERNS:
        for match in base.glob(pat):
            if not match.is_file():
                continue
            try:
                rel = match.relative_to(base).as_posix()
            except ValueError:
                continue
            seen.add(rel)
    return sorted(seen)


def _snapshot_user_data(base: Path, backup: Path) -> dict[str, str]:
    """Snapshot critical user-data files and return ``{rel_path: sha256}``."""
    guard_dir = backup / _USER_DATA_GUARD_DIR_NAME
    guard_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, str] = {}
    for rel in _iter_user_data_files(base):
        src = base / rel
        dst = guard_dir / rel
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            manifest[rel] = _sha256_file(src)
        except OSError as exc:
            log.warning("User-data guard could not snapshot %s: %s", rel, exc)
    return manifest


def _verify_user_data(base: Path, manifest: dict[str, str]) -> list[str]:
    """Return relative paths of any snapshotted user-data files altered or missing."""
    bad: list[str] = []
    for rel, expected_sha in manifest.items():
        path = base / rel
        if not path.is_file():
            bad.append(rel)
            continue
        try:
            if _sha256_file(path) != expected_sha:
                bad.append(rel)
        except OSError:
            bad.append(rel)
    return bad


def _restore_user_data(base: Path, backup: Path, rel_paths: list[str]) -> None:
    """Restore specified user-data files from the safety guard snapshot."""
    guard_dir = backup / _USER_DATA_GUARD_DIR_NAME
    for rel in rel_paths:
        src = guard_dir / rel
        dest = base / rel
        if src.is_file():
            try:
                _atomic_copy(src, dest)
                log.info("Restored protected user data: %s", rel)
            except OSError as exc:
                log.error("CRITICAL: could not restore user data %s: %s", rel, exc)


# ─────────────────────────────────────────────────────────────────────────────
# Backup / apply / rollback / helper self-update
# ─────────────────────────────────────────────────────────────────────────────

def _backup_files(base: Path, staging: Path, backup: Path) -> list[str]:
    """Copy every file from *staging* that exists in *base* into *backup*.

    Skips protected paths.  Returns the list of relative paths backed up.
    """
    backed_up: list[str] = []
    for src in staging.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(staging).as_posix()
        if _is_protected(rel):
            continue
        dest_in_base = base / rel
        if dest_in_base.exists():
            bk = backup / rel
            bk.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest_in_base, bk)
            backed_up.append(rel)
    return backed_up


def _apply_files(base: Path, staging: Path) -> list[str]:
    """Atomically copy staging → base, never overwriting protected paths.

    Returns the list of relative paths that were applied.
    Raises on any I/O error.
    """
    applied: list[str] = []
    for src in staging.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(staging).as_posix()
        dest = base / rel
        if _is_protected(rel):
            if dest.exists():
                log.debug("Protected, preserving existing file: %s", rel)
                continue
            log.debug("Protected but absent locally — installing default: %s", rel)
        _atomic_copy(src, dest)
        applied.append(rel)
    return applied


def _rollback(base: Path, backup: Path, applied: list[str]) -> None:
    """Restore every file in *applied* from *backup*, or remove it if no backup."""
    created_dirs: set[Path] = set()
    for rel in applied:
        dest = base / rel
        bk = backup / rel
        if bk.exists():
            try:
                _atomic_copy(bk, dest)
                log.info("Rolled back: %s", rel)
            except OSError as exc:
                log.error("Rollback copy failed for %s: %s", rel, exc)
        else:
            try:
                if dest.exists():
                    dest.unlink(missing_ok=True)
                    created_dirs.add(dest.parent)
                log.info("Removed (new file, no backup): %s", rel)
            except OSError as exc:
                log.error("Rollback delete failed for %s: %s", rel, exc)

    # Best-effort cleanup of empty directories left behind by removed new files.
    base_resolved = base.resolve()
    for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
        cur = directory
        while True:
            try:
                if cur.resolve() == base_resolved:
                    break
                cur.rmdir()  # only succeeds if empty
                cur = cur.parent
            except OSError:
                break


def _requirements_changed(req_path: Path, old_req: Path) -> bool:
    """Return True if requirements.txt changed meaningfully (ignoring CRLF vs LF)."""
    if not req_path.exists():
        return False
    if not old_req.exists():
        return True
    try:
        new_norm = req_path.read_bytes().replace(b"\r\n", b"\n").strip()
        old_norm = old_req.read_bytes().replace(b"\r\n", b"\n").strip()
        return new_norm != old_norm
    except OSError:
        return True


def _self_update_helper(base: Path, staging: Path) -> bool:
    """Atomically update ``updater_helper.py`` if staging ships a valid copy."""
    staged_helper = staging / "updater_helper.py"
    if not staged_helper.is_file():
        return False
    try:
        source = staged_helper.read_text(encoding="utf-8")
        compile(source, str(staged_helper), "exec")
    except Exception as exc:
        log.warning("Skipping updater_helper.py self-update (invalid syntax): %s", exc)
        return False
    dest_helper = base / "updater_helper.py"
    try:
        _atomic_copy(staged_helper, dest_helper)
        log.info("updater_helper.py updated safely.")
        return True
    except OSError as exc:
        log.warning("Could not self-update updater_helper.py: %s", exc)
        return False


def _update_state_file(
    base: Path,
    *,
    status: str,
    version: str,
    error: str = "",
    clear_badge: bool = False,
) -> None:
    """Atomically record update outcome in ``.updater_state.json``."""
    state_file = base / ".updater_state.json"
    try:
        state: dict = {}
        if state_file.exists():
            try:
                loaded = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
            except Exception:
                state = {}
        if clear_badge:
            state["badge"] = False
            state.pop("pending_tag", None)
        state["last_status"] = status
        state["last_attempt_version"] = version
        state["last_attempt_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        state["last_status_reported"] = (status == "success")
        if error:
            state["last_error"] = error[:600]
        else:
            state.pop("last_error", None)
        if status == "success":
            # Invalidate release cache so next check fetches fresh metadata cleanly.
            state.pop("latest_etag", None)
            state.pop("cached_latest_release", None)
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, state_file)
    except Exception as exc:
        log.warning("Could not update .updater_state.json: %s", exc)


# ─────────────────────────────────────────────────────────────────────────────
# Main pipeline
# ─────────────────────────────────────────────────────────────────────────────

def main() -> int:  # noqa: C901
    parser = argparse.ArgumentParser(description="A.U.R.A update helper")
    parser.add_argument("--staging",  required=True, help="Path to staging directory")
    parser.add_argument("--base",     required=True, help="A.U.R.A installation directory")
    parser.add_argument("--version",  required=True, help="New version string (e.g. v2.1.0)")
    parser.add_argument("--entry",    required=True, help="Entry-point .py to relaunch")
    parser.add_argument("--pid",      required=True, type=int, help="PID of AURA to wait for")
    args = parser.parse_args()

    base    = Path(args.base).resolve()
    staging = Path(args.staging).resolve()
    backup  = base / ".update_backup"
    entry   = Path(args.entry).resolve()

    _attach_file_logger(base)

    log.info("=== A.U.R.A Update Helper starting (target=%s, pid=%d) ===", args.version, args.pid)

    if not staging.is_dir():
        msg = f"Staging directory does not exist: {staging}"
        log.error(msg)
        _update_state_file(base, status="failed", version=args.version, error=msg)
        _relaunch(entry, base)
        return 1

    log.info("Waiting for AURA (PID %d) to exit…", args.pid)
    if not _wait_for_pid(args.pid, timeout=60.0):
        msg = "AURA did not exit within 60 s — aborting update."
        log.error(msg)
        _update_state_file(base, status="failed", version=args.version, error=msg)
        _relaunch(entry, base)
        return 1

    # Brief grace so Windows finishes releasing DLL/PYD/SQLite handles.
    time.sleep(0.5)
    log.info("AURA has exited. Proceeding with update.")

    # ── Prepare backup & user-data guard ─────────────────────────────────────
    if backup.exists():
        shutil.rmtree(backup, ignore_errors=True)
    backup.mkdir(parents=True, exist_ok=True)

    user_data_manifest = _snapshot_user_data(base, backup)
    log.info("User-data guard snapshotted %d protected files.", len(user_data_manifest))

    # ── Back up overwritten application files ────────────────────────────────
    log.info("Creating backup in %s", backup)
    try:
        backed = _backup_files(base, staging, backup)
        log.info("Backed up %d files.", len(backed))
    except Exception as exc:
        msg = f"Backup phase failed: {exc}"
        log.error(msg)
        _update_state_file(base, status="failed", version=args.version, error=msg)
        _relaunch(entry, base)
        return 1

    # ── Apply atomically ─────────────────────────────────────────────────────
    log.info("Applying staged files…")
    applied: list[str] = []
    try:
        applied = _apply_files(base, staging)
        log.info("Applied %d files.", len(applied))
    except Exception as exc:
        msg = f"Apply phase failed: {exc}"
        log.error("%s — rolling back.", msg)
        _rollback(base, backup, applied)
        altered = _verify_user_data(base, user_data_manifest)
        if altered:
            _restore_user_data(base, backup, altered)
        _update_state_file(base, status="failed", version=args.version, error=msg)
        _relaunch(entry, base)
        return 1

    # ── Install requirements if changed (ignoring CRLF vs LF) ────────────────
    req_path = base / "requirements.txt"
    old_req  = backup / "requirements.txt"
    if _requirements_changed(req_path, old_req):
        log.info("requirements.txt changed — installing/updating dependencies…")
        try:
            python_exe = _resolve_python_executable(base)
            if not python_exe:
                raise RuntimeError("No Python interpreter is available for dependency installation.")
            run_kw: dict = {
                "capture_output": True,
                "text": True,
                "timeout": 300,
                "cwd": str(base),
            }
            if platform.system() == "Windows":
                run_kw["creationflags"] = subprocess.CREATE_NO_WINDOW
            result = subprocess.run(
                [
                    python_exe, "-m", "pip", "install",
                    "--disable-pip-version-check", "--no-input",
                    "-r", str(req_path),
                ],
                **run_kw,
            )
            if result.returncode != 0:
                tail = (result.stderr or result.stdout or "").strip()[-400:]
                msg = f"pip install failed (exit {result.returncode}): {tail}"
                log.error("%s — rolling back.", msg)
                _rollback(base, backup, applied)
                altered = _verify_user_data(base, user_data_manifest)
                if altered:
                    _restore_user_data(base, backup, altered)
                _update_state_file(base, status="failed", version=args.version, error=msg)
                _relaunch(entry, base)
                return 1
            log.info("Requirements installed successfully.")
        except Exception as exc:
            msg = f"pip install raised an exception: {exc}"
            log.error("%s — rolling back.", msg)
            _rollback(base, backup, applied)
            altered = _verify_user_data(base, user_data_manifest)
            if altered:
                _restore_user_data(base, backup, altered)
            _update_state_file(base, status="failed", version=args.version, error=msg)
            _relaunch(entry, base)
            return 1
    else:
        log.info("requirements.txt unchanged — skipping dependency installation.")

    # ── Verify critical user data was NOT altered or deleted ─────────────────
    altered_user_data = _verify_user_data(base, user_data_manifest)
    if altered_user_data:
        msg = f"Protected user data changed during update and was restored: {', '.join(altered_user_data)}"
        log.error(msg)
        _restore_user_data(base, backup, altered_user_data)
        _rollback(base, backup, applied)
        _update_state_file(base, status="failed", version=args.version, error=msg)
        _relaunch(entry, base)
        return 1
    log.info("User-data guard verification passed (%d files intact).", len(user_data_manifest))

    # ── Write version.json ───────────────────────────────────────────────────
    version_file = base / "version.json"
    try:
        tmp = version_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": args.version}, indent=2), encoding="utf-8")
        os.replace(tmp, version_file)
        log.info("version.json written: %s", args.version)
    except Exception as exc:
        log.error("Could not write version.json: %s", exc)

    # ── Safely self-update updater_helper.py if staged ───────────────────────
    _self_update_helper(base, staging)

    # ── Record success & clear updater badge state ───────────────────────────
    _update_state_file(base, status="success", version=args.version, clear_badge=True)

    # ── Cleanup staging and backup ───────────────────────────────────────────
    try:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(backup,  ignore_errors=True)
        log.info("Staging and backup directories removed.")
    except Exception as exc:
        log.warning("Cleanup failed: %s", exc)

    log.info("=== Update applied successfully (%s). Relaunching A.U.R.A ===", args.version)
    _relaunch(entry, base)
    return 0


def _relaunch(entry: Path, cwd: Path) -> None:
    """Relaunch A.U.R.A with the project Python interpreter, no console window."""
    python_exe = _resolve_python_executable(cwd)
    if not python_exe:
        log.error("A.U.R.A relaunch skipped: no Python interpreter is available.")
        return
    cmd = [python_exe, str(entry)]
    log.info("Relaunching: %s", " ".join(cmd))

    kw: dict = {"cwd": str(cwd), "close_fds": True}
    if platform.system() == "Windows":
        kw["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        kw["start_new_session"] = True

    try:
        subprocess.Popen(cmd, **kw)  # noqa: S603
    except Exception as exc:
        log.error("Failed to relaunch AURA: %s", exc)


if __name__ == "__main__":
    sys.exit(main())
