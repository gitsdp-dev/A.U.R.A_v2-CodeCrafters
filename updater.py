"""
updater.py — A.U.R.A in-app update system.

Architecture
------------
* Version parsing / comparison  — SemVer class
* Protected-path catalogue      — PROTECTED_PATHS, is_protected()
* Release fetching              — fetch_releases(), get_latest_release()
* Local-version/content checks  — read_version_json(), release_matches_local()
* Download / stage              — ReleaseDownloader (QThread worker)
* Apply helper launcher         — launch_helper()
* Qt UI helpers (imported by ui.py):
    CheckUpdatesButton, UpdateDialog, UpdaterController

Only stdlib + PyQt6 are used.  ``requests`` is already in requirements.txt
but deliberately NOT used here — urllib keeps this module zero-dependency at
the updater level, consistent with the spec.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from compat import get_python_executable
from typing import Any, Callable, NamedTuple, Optional

# ── PyQt6 imports (only the essentials; UI classes live below) ───────────────
from PyQt6.QtCore import QObject, QThread, pyqtSignal

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

REPO_OWNER = "gitsdp-dev"
REPO_NAME  = "A.U.R.A_v2-CodeCrafters"

RELEASES_API_URL = (
    f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/releases"
)
RELEASES_LATEST_API_URL = f"{RELEASES_API_URL}/latest"
RELEASES_LIST_FALLBACK_URL = f"{RELEASES_API_URL}?per_page=15"

#: Timeout in seconds for lightweight API metadata calls.
API_TIMEOUT = 8

#: Per-request timeout in seconds for downloads and fallback network calls.
NETWORK_TIMEOUT = 12

#: Minimum tag we accept as a valid release (inclusive).
MIN_VERSION = (2, 0, 0)

#: Path of the file that records the installed version.
VERSION_JSON_NAME = "version.json"

#: State file that persists the "Later" badge state across restarts.
UPDATER_STATE_FILE = ".updater_state.json"

#: Staging + backup folder names (relative to BASE_DIR).
STAGING_DIR_NAME  = ".update_staging"
BACKUP_DIR_NAME   = ".update_backup"
HELPER_SCRIPT_NAME = "updater_helper.py"

#: User-Agent sent to GitHub.
USER_AGENT = f"AURA-Updater/1.0 ({platform.system()}; Python/{sys.version.split()[0]})"

log = logging.getLogger("aura.updater")


# ─────────────────────────────────────────────────────────────────────────────
# Base-dir helper (same pattern as the rest of the project)
# ─────────────────────────────────────────────────────────────────────────────

def _base_dir() -> Path:
    """Return the installation root directory."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR = _base_dir()


# ─────────────────────────────────────────────────────────────────────────────
# Protected paths
# ─────────────────────────────────────────────────────────────────────────────

#: Names / patterns of files and directories that must NEVER be overwritten
#: or deleted by an update.  Relative to BASE_DIR.
#: Patterns use fnmatch syntax (case-insensitive on Windows).
PROTECTED_PATHS: list[str] = [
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
    UPDATER_STATE_FILE,
    VERSION_JSON_NAME,
    STAGING_DIR_NAME,
    STAGING_DIR_NAME + "/*",
    BACKUP_DIR_NAME,
    BACKUP_DIR_NAME + "/*",
    HELPER_SCRIPT_NAME,
]

#: Directory names that _hash_local_files() can prune immediately without descending.
_PRUNABLE_DIRS: frozenset[str] = frozenset({
    "config",
    "logs",
    "venv",
    ".venv",
    ".git",
    "__pycache__",
    "node_modules",
    "state",
    "workspace",
    "models",
    STAGING_DIR_NAME.lower(),
    BACKUP_DIR_NAME.lower(),
})

#: Relative directory paths (lowercase POSIX) pruned during local scans.
_PRUNABLE_REL_DIRS: frozenset[str] = frozenset({
    "memory/backups",
    "memory/tasks",
})

#: Exception patterns that should still be updatable even if matched broadly.
_UNPROTECTED_EXCEPTIONS: tuple[str, ...] = (
    ".env.example",
    "*.env.example",
)


def is_protected(rel_path: str | Path) -> bool:
    """Return True if *rel_path* (relative to BASE_DIR) matches any protected pattern."""
    p = Path(rel_path).as_posix()  # normalise to forward slashes
    p_lower = p.lower()
    for exc_pat in _UNPROTECTED_EXCEPTIONS:
        if p_lower == exc_pat or fnmatch.fnmatch(p_lower, exc_pat):
            return False
    for pat in PROTECTED_PATHS:
        pat_lower = pat.lower()
        # Exact prefix match for directories (e.g. "config" matches "config/foo")
        if p_lower == pat_lower:
            return True
        if pat_lower.endswith("/*"):
            prefix = pat_lower[:-2]
            if p_lower.startswith(prefix + "/") or p_lower == prefix:
                return True
        # fnmatch glob
        if fnmatch.fnmatch(p_lower, pat_lower):
            return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Semantic version
# ─────────────────────────────────────────────────────────────────────────────

class SemVer(NamedTuple):
    """Immutable semantic version triple."""
    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, tag: str) -> Optional["SemVer"]:
        """Parse a tag such as ``v2.1.0`` or ``2.1.0``.

        Returns ``None`` for anything that doesn't look like a semver tag.
        """
        cleaned = tag.strip().lstrip("vV")
        m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", cleaned)
        if not m:
            return None
        return cls(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    def __str__(self) -> str:
        return f"v{self.major}.{self.minor}.{self.patch}"

    def is_at_least_minimum(self) -> bool:
        return (self.major, self.minor, self.patch) >= MIN_VERSION


# ─────────────────────────────────────────────────────────────────────────────
# Version file I/O
# ─────────────────────────────────────────────────────────────────────────────

def read_version_json() -> Optional[SemVer]:
    """Read BASE_DIR/version.json and return its ``version`` field as a SemVer.

    Returns ``None`` if the file is missing, malformed, or has an unparseable
    version string.
    """
    path = BASE_DIR / VERSION_JSON_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        tag = data.get("version", "")
        return SemVer.parse(str(tag))
    except Exception as exc:
        log.debug("read_version_json: %s", exc)
        return None


def write_version_json(version: SemVer) -> None:
    """Atomically write the installed version to ``version.json``."""
    path = BASE_DIR / VERSION_JSON_NAME
    tmp  = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": str(version)}, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    log.info("version.json updated → %s", version)


# ─────────────────────────────────────────────────────────────────────────────
# Updater state file (badge persistence)
# ─────────────────────────────────────────────────────────────────────────────

def read_updater_state() -> dict:
    """Load the persistent updater state (pending-update tag, badge flag, etc.)."""
    path = BASE_DIR / UPDATER_STATE_FILE
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_updater_state(state: dict) -> None:
    """Persist the updater state atomically."""
    path = BASE_DIR / UPDATER_STATE_FILE
    tmp  = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def clear_updater_badge() -> None:
    """Remove the pending-update badge flag from the state file."""
    state = read_updater_state()
    state.pop("pending_tag", None)
    state["badge"] = False
    write_updater_state(state)


def set_updater_badge(latest_tag: str) -> None:
    """Set the pending-update badge flag (user clicked Later)."""
    state = read_updater_state()
    state["badge"]       = True
    state["pending_tag"] = latest_tag
    write_updater_state(state)


def has_updater_badge() -> bool:
    """Return True if a pending-update badge should be shown."""
    state = read_updater_state()
    if not state.get("badge"):
        return False
    pending_tag = state.get("pending_tag")
    if pending_tag:
        pending_ver = SemVer.parse(str(pending_tag))
        local_ver = read_version_json()
        if pending_ver and local_ver and local_ver >= pending_ver:
            clear_updater_badge()
            return False
    return True


def consume_last_update_status() -> Optional[dict]:
    """Return and clear any unreported update result left by updater_helper.py."""
    state = read_updater_state()
    status = state.get("last_status")
    if not status or state.get("last_status_reported"):
        return None
    report = {
        "status": str(status),
        "version": str(state.get("last_attempt_version") or ""),
        "error": str(state.get("last_error") or ""),
        "at": str(state.get("last_attempt_at") or ""),
    }
    state["last_status_reported"] = True
    try:
        write_updater_state(state)
    except OSError as exc:
        log.debug("Could not mark update status reported: %s", exc)
    return report


# ─────────────────────────────────────────────────────────────────────────────
# GitHub API helpers
# ─────────────────────────────────────────────────────────────────────────────

class NetworkError(RuntimeError):
    """Raised for all network/HTTP problems during the update check."""


class RateLimitError(NetworkError):
    """Raised when GitHub returns 403/429 with rate-limit headers."""


def _make_request(
    url: str,
    extra_headers: Optional[dict[str, str]] = None,
) -> urllib.request.Request:
    """Build a GET Request with the correct User-Agent and optional token."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    return urllib.request.Request(url, headers=headers)


def _open_url(
    url: str,
    timeout: int = NETWORK_TIMEOUT,
    extra_headers: Optional[dict[str, str]] = None,
    allow_not_modified: bool = False,
) -> Any:
    """Open *url* with SSL verification and a graceful fallback for broken CA stores.

    Returns the open response object, or ``None`` if *allow_not_modified* is True
    and the server responded with HTTP 304.  Raises :class:`NetworkError` or one
    of its subclasses on any other problem.
    """
    req = _make_request(url, extra_headers=extra_headers)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if allow_not_modified and exc.code == 304:
            return None
        if exc.code in (403, 429):
            reset = exc.headers.get("X-RateLimit-Reset", "")
            remaining = exc.headers.get("X-RateLimit-Remaining", "?")
            msg = (
                f"GitHub rate limit reached (HTTP {exc.code}). "
                f"Remaining: {remaining}. "
                + (f"Resets at: {time.strftime('%H:%M:%S', time.localtime(int(reset)))}" if reset else "")
            )
            raise RateLimitError(msg) from exc
        raise NetworkError(f"HTTP {exc.code}: {exc.reason} — {url}") from exc
    except urllib.error.URLError as exc:
        reason = str(exc.reason)
        if "ssl" in reason.lower() or "certificate" in reason.lower():
            # Try without verification (report it clearly)
            log.warning("SSL verification failed (%s) — retrying without verification", reason)
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode    = ssl.CERT_NONE
            try:
                return urllib.request.urlopen(req, timeout=timeout, context=ctx)
            except urllib.error.HTTPError as inner_http:
                if allow_not_modified and inner_http.code == 304:
                    return None
                raise NetworkError(f"HTTP {inner_http.code}: {inner_http.reason} — {url}") from inner_http
            except Exception as inner:
                raise NetworkError(f"SSL error and insecure retry failed: {inner}") from inner
        if "timed out" in reason.lower() or isinstance(exc.reason, TimeoutError):
            raise NetworkError("Request timed out — check your internet connection.") from exc
        raise NetworkError(f"Connection error: {reason}") from exc
    except TimeoutError as exc:
        raise NetworkError("Request timed out — check your internet connection.") from exc


def _compact_release(rel: dict) -> dict:
    """Keep only the release fields needed by the updater to stay small on disk."""
    assets = []
    for asset in rel.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        assets.append({
            "name": asset.get("name") or "",
            "browser_download_url": asset.get("browser_download_url") or "",
            "updated_at": asset.get("updated_at") or "",
            "created_at": asset.get("created_at") or "",
            "size": int(asset.get("size") or 0),
        })
    return {
        "tag_name": rel.get("tag_name") or "",
        "published_at": rel.get("published_at") or "",
        "body": rel.get("body") or "",
        "draft": bool(rel.get("draft")),
        "prerelease": bool(rel.get("prerelease")),
        "zipball_url": rel.get("zipball_url") or "",
        "assets": assets,
    }


def _cache_latest_release(rel: dict, etag: str) -> None:
    try:
        state = read_updater_state()
        if etag:
            state["latest_etag"] = etag
        else:
            state.pop("latest_etag", None)
        state["cached_latest_release"] = _compact_release(rel)
        state["last_checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_updater_state(state)
    except OSError as exc:
        log.debug("Could not persist updater release cache: %s", exc)


def fetch_latest_release(use_cache: bool = True) -> Optional[dict]:
    """Fetch the latest valid release quickly via GitHub's ``/releases/latest``.

    Uses HTTP ``If-None-Match`` ETag caching in ``.updater_state.json`` so repeat
    checks return in a single round-trip with zero payload and do not count
    against GitHub's rate limit.  Falls back to a small ``/releases?per_page=15``
    listing if ``/releases/latest`` returns 404 or a tag below ``MIN_VERSION``.
    """
    state = read_updater_state() if use_cache else {}
    cached_rel = state.get("cached_latest_release")
    cached_etag = str(state.get("latest_etag") or "").strip()
    extra_headers: dict[str, str] = {}
    if use_cache and isinstance(cached_rel, dict) and cached_etag:
        extra_headers["If-None-Match"] = cached_etag

    try:
        resp = _open_url(
            RELEASES_LATEST_API_URL,
            timeout=API_TIMEOUT,
            extra_headers=extra_headers or None,
            allow_not_modified=bool(extra_headers),
        )
        if resp is None:
            log.debug("GitHub /releases/latest returned 304 Not Modified (using cached release).")
            return cached_rel
        with resp:
            raw = resp.read()
            etag = (resp.headers.get("ETag") or "").strip()
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and not data.get("draft") and not data.get("prerelease"):
            ver = SemVer.parse(str(data.get("tag_name") or ""))
            if ver is not None and ver.is_at_least_minimum():
                _cache_latest_release(data, etag)
                return data
    except NetworkError as exc:
        # 404 means no non-prerelease "latest" release exists — fall back to list.
        if "HTTP 404" not in str(exc):
            raise
    except json.JSONDecodeError as exc:
        raise NetworkError(f"GitHub returned malformed JSON: {exc}") from exc

    releases = fetch_releases(url=RELEASES_LIST_FALLBACK_URL, timeout=API_TIMEOUT)
    latest = get_latest_release(releases)
    if latest is not None:
        _cache_latest_release(latest, "")
    return latest


def fetch_releases(
    url: str = RELEASES_API_URL,
    timeout: int = API_TIMEOUT,
) -> list[dict]:
    """Fetch the public releases list from the GitHub API.

    Returns the parsed JSON list.  Raises :class:`NetworkError` on failure.
    """
    log.debug("Fetching releases from %s", url)
    try:
        with _open_url(url, timeout=timeout) as resp:
            raw = resp.read()
    except NetworkError:
        raise
    except Exception as exc:
        raise NetworkError(f"Unexpected error fetching releases: {exc}") from exc

    try:
        releases = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise NetworkError(f"GitHub returned malformed JSON: {exc}") from exc

    if not isinstance(releases, list):
        raise NetworkError("GitHub API response is not a list of releases.")

    return releases


def get_latest_release(releases: list[dict]) -> Optional[dict]:
    """Find the highest valid semver release from *releases*.

    Rules:
    - Ignores drafts and pre-releases.
    - Only considers tags that parse as semver >= MIN_VERSION.
    - Returns the release with the highest semver regardless of list order.
    - Returns ``None`` if no valid release is found.
    """
    best_ver: Optional[SemVer] = None
    best_rel: Optional[dict]   = None

    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = rel.get("tag_name", "")
        ver = SemVer.parse(tag)
        if ver is None or not ver.is_at_least_minimum():
            continue
        if best_ver is None or ver > best_ver:
            best_ver = ver
            best_rel = rel

    return best_rel


# ─────────────────────────────────────────────────────────────────────────────
# Release asset URL resolution
# ─────────────────────────────────────────────────────────────────────────────

#: Pattern for manually uploaded release assets.
#: Matches: source_code.zip, source_coe2.zip, source_code2.zip, source_code3.zip, …
_ASSET_NAME_RE = re.compile(
    r"^source[-_]?co(?:d|e)?e?[-_]?(\d*)\.zip$", re.IGNORECASE
)


def get_release_asset_info(release: dict) -> tuple[Optional[str], int]:
    """Return ``(browser_download_url, size_bytes)`` for the best zip asset."""
    assets: list[dict] = release.get("assets") or []
    if not assets:
        return None, 0

    # (match_priority, numeric_suffix, updated_at, url, size)
    candidates: list[tuple[int, int, str, str, int]] = []

    for asset in assets:
        name = (asset.get("name") or "").strip()
        url  = (asset.get("browser_download_url") or "").strip()
        if not url:
            continue

        updated = str(asset.get("updated_at") or asset.get("created_at") or "")
        size = int(asset.get("size") or 0)
        m = _ASSET_NAME_RE.match(name)
        if m:
            num_str = m.group(1)
            num = int(num_str) if num_str else 1
            candidates.append((2, num, updated, url, size))
        elif name.lower().endswith(".zip"):
            num_m = re.search(r"(\d+)\.zip$", name, re.IGNORECASE)
            num = int(num_m.group(1)) if num_m else 0
            candidates.append((1, num, updated, url, size))

    if not candidates:
        return None, 0

    # Sort descending: highest match priority, highest number, latest update timestamp
    candidates.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
    chosen_url, chosen_size = candidates[0][3], candidates[0][4]
    log.debug("Selected release asset: %s (%d bytes)", chosen_url, chosen_size)
    return chosen_url, chosen_size


def get_release_asset_url(release: dict) -> Optional[str]:
    """Return the ``browser_download_url`` of the best matching release asset.

    Priority:
    1. Any asset matching ``source_code.zip``, ``source_coe2.zip``, ``source_code2.zip``,
       ``source_code3.zip``, etc.  When multiple matching assets exist, the highest
       numbered and most recently updated asset is preferred.
    2. Fallback to any other ``.zip`` asset in the release.
    3. Returns ``None`` if no zip asset is attached (caller falls back to GitHub's
       auto-generated zipball).
    """
    url, _size = get_release_asset_info(release)
    return url


def _detect_zip_prefix(names: list[str]) -> str:
    """Detect and return the single root-folder prefix inside a zip, or ``""``
    if the zip is flat (files at the root level).

    GitHub auto-generated zips always have one top-level folder
    (e.g. ``A.U.R.A_v2-CodeCrafters-abc123/``).  Manually uploaded project
    zips may be flat (files directly at the root).  This function handles both
    cases so callers do not need to special-case them.

    Rules
    -----
    * If **every** entry starts with the same ``<folder>/`` prefix → return
      that prefix so it is stripped.
    * Otherwise (flat zip or mixed layout) → return ``""`` (strip nothing).
    """
    if not names:
        return ""

    norm_names = [n.replace("\\", "/") for n in names if n]
    if not norm_names:
        return ""

    # Collect the top-level component of each entry
    roots = {n.split("/")[0] for n in norm_names}

    # A single-root zip: all paths start with the same folder name
    if len(roots) == 1:
        root = next(iter(roots))
        # Make sure this is actually a directory prefix (not a lone root file)
        prefix = root + "/"
        # At least one entry must be deeper than just the folder itself
        has_children = any(
            n.startswith(prefix) and len(n) > len(prefix)
            for n in norm_names
        )
        if has_children:
            return prefix

    # Flat or mixed layout — no prefix to strip
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# Historical version fingerprinting utility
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


def _hash_local_files(
    base: Path,
    exclude_fn: Callable[[str], bool],
) -> dict[str, str]:
    """SHA-256 every non-excluded file under *base*, pruning excluded dirs early.

    Returns ``{relative_posix_path: hex_digest}``.
    """
    result: dict[str, str] = {}
    base_str = str(base)
    for root, dirs, files in os.walk(base_str):
        root_path = Path(root)
        rel_root = root_path.relative_to(base).as_posix() if root_path != base else ""
        # Prune excluded / huge runtime directories in place so we never descend into them.
        kept_dirs: list[str] = []
        for d in dirs:
            d_lower = d.lower()
            if rel_root == "" and d_lower in _PRUNABLE_DIRS:
                continue
            if d_lower in ("__pycache__", ".git", "node_modules"):
                continue
            rel_d = f"{rel_root}/{d}" if rel_root else d
            if rel_d.lower() in _PRUNABLE_REL_DIRS or d_lower.startswith("vosk-model"):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in files:
            rel = f"{rel_root}/{fname}" if rel_root else fname
            if exclude_fn(rel):
                continue
            try:
                result[rel] = _sha256_file(root_path / fname)
            except OSError as exc:
                log.debug("Cannot hash %s: %s", root_path / fname, exc)
    return result


def _hash_zip_files(
    zip_path: Path,
    strip_prefix: str,
    exclude_fn: Callable[[str], bool],
) -> dict[str, str]:
    """SHA-256 every non-excluded file inside *zip_path*.

    GitHub zips wrap everything in a ``<repo>-<hash>/`` prefix; *strip_prefix*
    removes it so paths are relative to the project root.

    Returns ``{relative_posix_path: hex_digest}``.
    """
    result: dict[str, str] = {}
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                name = member.filename.replace("\\", "/")
                # strip the archive-root folder
                if strip_prefix and name.startswith(strip_prefix):
                    name = name[len(strip_prefix):]
                if not name:
                    continue
                if exclude_fn(name):
                    continue
                h = hashlib.sha256()
                with zf.open(member) as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                result[name] = h.hexdigest()
    except zipfile.BadZipFile as exc:
        log.warning("Bad zip during fingerprinting: %s", exc)
    return result


def _download_to_temp(url: str, dest: Path, timeout: int = 60) -> None:
    """Download *url* to *dest* (streaming, with progress logs)."""
    tmp = dest.with_suffix(".part")
    try:
        with _open_url(url, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            got   = 0
            with open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if total:
                        log.debug("Download %.1f%%", got * 100 / total)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, dest)


def fingerprint_local_version(
    releases: list[dict],
    tmp_dir: Path,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Optional[SemVer]:
    """Compare local source files against release archives to determine which
    release is installed.

    Downloads each release archive (starting from the lowest valid version),
    compares SHA-256 hashes, and returns the matching :class:`SemVer`.

    Returns ``None`` if no release matches (modified / custom build).
    Cleans up downloaded archives afterwards.
    """
    # Build sorted list of valid releases (ascending semver)
    valid: list[tuple[SemVer, dict]] = []
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        ver = SemVer.parse(rel.get("tag_name", ""))
        if ver and ver.is_at_least_minimum():
            valid.append((ver, rel))
    valid.sort(key=lambda t: t[0])

    if not valid:
        return None

    # Build local file hashes once (exclude protected + build artefacts)
    def _excl(p: str) -> bool:
        return is_protected(p) or any(
            fnmatch.fnmatch(p.lower(), pat)
            for pat in ["*.pyc", "*.pyo", "__pycache__/*", ".git/*"]
        )

    if progress_cb:
        progress_cb("Computing local file fingerprint…")

    local_hashes = _hash_local_files(BASE_DIR, _excl)

    for ver, rel in valid:
        tag  = rel.get("tag_name", str(ver))

        # Prefer the manually-uploaded source_code*.zip asset; fall back to
        # GitHub's auto-generated zipball, then to the archive tag URL.
        url = (
            get_release_asset_url(rel)
            or rel.get("zipball_url")
            or f"https://github.com/{REPO_OWNER}/{REPO_NAME}/archive/refs/tags/{tag}.zip"
        )
        log.debug("Fingerprint: downloading %s from %s", tag, url)

        dest = tmp_dir / f"release_{tag}.zip"
        if progress_cb:
            progress_cb(f"Checking release {tag}…")
        try:
            _download_to_temp(url, dest, timeout=60)
        except NetworkError as exc:
            log.warning("Fingerprint: cannot download %s: %s", tag, exc)
            continue

        # Detect archive root prefix — handles both flat zips (source_code.zip)
        # and GitHub-nested zips (A.U.R.A_v2-CodeCrafters-abc123/).
        prefix = ""
        try:
            with zipfile.ZipFile(dest) as zf:
                prefix = _detect_zip_prefix(zf.namelist())
        except zipfile.BadZipFile:
            dest.unlink(missing_ok=True)
            continue

        release_hashes = _hash_zip_files(dest, prefix, _excl)
        dest.unlink(missing_ok=True)

        # Compare: every file in the release must match local
        match = True
        for rel_path, rel_sha in release_hashes.items():
            local_sha = local_hashes.get(rel_path)
            if local_sha != rel_sha:
                match = False
                break

        if match:
            log.info("Fingerprint matched release %s", ver)
            return ver

    return None


def release_matches_local(
    release: dict,
    tmp_dir: Path,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    """Return whether the release's unprotected files match the local install.

    The installed version marker is intentionally not considered here: it can
    be stale or manually edited, while the files are the authoritative state.
    """
    tag = release.get("tag_name", "unknown")
    url = (
        get_release_asset_url(release)
        or release.get("zipball_url")
        or f"https://github.com/{REPO_OWNER}/{REPO_NAME}/archive/refs/tags/{tag}.zip"
    )
    archive_path = tmp_dir / "latest_release.zip"

    if progress_cb:
        progress_cb("Comparing local files with the latest release…")

    def _exclude(path: str) -> bool:
        return is_protected(path) or any(
            fnmatch.fnmatch(path.lower(), pattern)
            for pattern in ("*.pyc", "*.pyo", "__pycache__/*", ".git/*")
        )

    local_hashes = _hash_local_files(BASE_DIR, _exclude)
    try:
        _download_to_temp(url, archive_path, timeout=60)
        if not zipfile.is_zipfile(archive_path):
            raise NetworkError(f"The archive for release {tag} is not a valid ZIP file.")

        with zipfile.ZipFile(archive_path) as archive:
            prefix = _detect_zip_prefix(archive.namelist())
        release_hashes = _hash_zip_files(archive_path, prefix, _exclude)
        if not release_hashes:
            raise NetworkError(f"The archive for release {tag} contains no application files.")

        return all(local_hashes.get(path) == digest
                   for path, digest in release_hashes.items())
    finally:
        archive_path.unlink(missing_ok=True)



# ─────────────────────────────────────────────────────────────────────────────
# Download / staging worker (QThread)
# ─────────────────────────────────────────────────────────────────────────────

class ReleaseDownloader(QObject):
    """Worker that downloads a release zip and places it in a staging directory.

    Runs inside a QThread; all communication via signals.
    """

    progress     = pyqtSignal(int, str)   # (percent 0-100, status message)
    finished     = pyqtSignal(str)        # staging_dir path on success
    error        = pyqtSignal(str)        # human-readable error message
    cancelled    = pyqtSignal()

    def __init__(self, release: dict, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._release    = release
        self._cancelled  = False
        self._staging: Optional[Path] = None

    def cancel(self) -> None:
        """Request cancellation (safe to call from any thread)."""
        self._cancelled = True

    def run(self) -> None:  # noqa: C901 — linear pipeline, acceptable length
        """Execute the download + extraction pipeline."""
        try:
            self._do_run()
        except Exception as exc:
            log.exception("ReleaseDownloader.run crashed")
            self.error.emit(str(exc))
            self._cleanup_staging()

    def _do_run(self) -> None:  # noqa: C901
        rel = self._release
        tag = rel.get("tag_name", "unknown")
        asset_url, asset_size = get_release_asset_info(rel)
        zip_url = (
            asset_url
            or rel.get("zipball_url")
            or f"https://github.com/{REPO_OWNER}/{REPO_NAME}/archive/refs/tags/{tag}.zip"
        )
        log.info("Downloading release %s from %s", tag, zip_url)

        # ── 1. Create temp download dir & check free disk space ───────────────
        self.progress.emit(2, "Checking disk space…")
        tmp_dir = Path(tempfile.mkdtemp(prefix="aura_update_"))
        min_free = max(200 * 1024 * 1024, int(asset_size * 2.5))
        try:
            for check_dir in (BASE_DIR, tmp_dir):
                usage = shutil.disk_usage(check_dir)
                if usage.free < min_free:
                    need_mb = min_free // (1024 * 1024)
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    self.error.emit(
                        f"Not enough free disk space on {check_dir} "
                        f"(need at least {need_mb} MB). Please free up space and try again."
                    )
                    return
        except OSError as exc:
            log.warning("disk_usage failed: %s", exc)

        if self._cancelled:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self.cancelled.emit(); return

        # ── 2. Prepare destination ────────────────────────────────────────────
        self.progress.emit(5, f"Preparing download for {tag}…")
        zip_path = tmp_dir / f"release_{tag}.zip"

        # ── 3. Download (256 KB chunks, throttled UI progress) ────────────────
        self.progress.emit(8, "Connecting to GitHub…")
        try:
            with _open_url(zip_url, timeout=60) as resp:
                total = int(resp.headers.get("Content-Length") or 0) or asset_size
                got   = 0
                last_emit = 0.0
                with open(zip_path, "wb") as f:
                    while True:
                        if self._cancelled:
                            f.close()
                            shutil.rmtree(tmp_dir, ignore_errors=True)
                            self.cancelled.emit()
                            return
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        now = time.monotonic()
                        if total and (now - last_emit >= 0.08 or got >= total):
                            last_emit = now
                            pct = min(100, int(got * 100 / total))
                            pct = max(8, min(70, int(8 + pct * 0.62)))
                            self.progress.emit(
                                pct,
                                f"Downloading… {got / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB",
                            )
        except NetworkError as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self.error.emit(str(exc))
            return

        if self._cancelled:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self.cancelled.emit(); return

        # ── 4. Verify zip integrity ───────────────────────────────────────────
        self.progress.emit(72, "Verifying archive integrity…")
        if not zipfile.is_zipfile(zip_path):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self.error.emit("Downloaded archive is corrupt or not a valid zip file.")
            return

        # ── 5. Determine archive root prefix ─────────────────────────────────
        with zipfile.ZipFile(zip_path) as zf:
            root_prefix = _detect_zip_prefix(zf.namelist())

        # ── 6. Extract to staging (zip-slip + symlink guards) ─────────────────
        self.progress.emit(75, "Extracting files…")
        staging_dir = BASE_DIR / STAGING_DIR_NAME
        if staging_dir.exists():
            shutil.rmtree(staging_dir)
        staging_dir.mkdir(parents=True)
        self._staging = staging_dir

        skip_extract_pats = (
            ".git", ".git/*",
            "__pycache__", "__pycache__/*",
            "*.pyc", "*.pyo",
            ".venv", ".venv/*",
            "venv", "venv/*",
            STAGING_DIR_NAME, STAGING_DIR_NAME + "/*",
            BACKUP_DIR_NAME, BACKUP_DIR_NAME + "/*",
        )

        def _skip_extract(rel_name: str) -> bool:
            low = rel_name.lower()
            for pat in skip_extract_pats:
                if pat.endswith("/*"):
                    pfx = pat[:-2]
                    if low == pfx or low.startswith(pfx + "/"):
                        return True
                elif fnmatch.fnmatch(low, pat):
                    return True
            return False

        extracted_count = 0
        try:
            staging_resolved = staging_dir.resolve()
            with zipfile.ZipFile(zip_path) as zf:
                members = zf.infolist()
                total_members = max(len(members), 1)
                last_emit = 0.0
                for i, member in enumerate(members):
                    if self._cancelled:
                        shutil.rmtree(staging_dir, ignore_errors=True)
                        shutil.rmtree(tmp_dir, ignore_errors=True)
                        self.cancelled.emit()
                        return

                    # Skip symlinks for safety
                    if ((member.external_attr >> 16) & 0o170000) == 0o120000:
                        log.warning("Skipping symlink in release archive: %s", member.filename)
                        continue

                    name = member.filename.replace("\\", "/")
                    if root_prefix and name.startswith(root_prefix):
                        name = name[len(root_prefix):]
                    if not name or _skip_extract(name):
                        continue

                    # ── Zip-slip / path traversal guard ──────────────────────
                    target = (staging_dir / name).resolve()
                    try:
                        target.relative_to(staging_resolved)
                    except ValueError:
                        log.error("Zip-slip attempt blocked: %s", member.filename)
                        continue

                    if member.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue

                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, length=262144)
                    extracted_count += 1

                    now = time.monotonic()
                    if now - last_emit >= 0.08 or i == total_members - 1:
                        last_emit = now
                        pct = int(75 + (i / total_members) * 20)
                        self.progress.emit(pct, f"Extracting… {i + 1}/{total_members}")

        except zipfile.BadZipFile as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self.error.emit(f"Archive extraction failed: {exc}")
            return

        # ── 7. Clean up temp zip & validate non-empty payload ─────────────────
        shutil.rmtree(tmp_dir, ignore_errors=True)

        if extracted_count == 0:
            shutil.rmtree(staging_dir, ignore_errors=True)
            self.error.emit("The downloaded release archive contained no updatable files.")
            return

        self.progress.emit(97, "Staging complete — ready to apply.")
        self.finished.emit(str(staging_dir))

    def _cleanup_staging(self) -> None:
        if self._staging and self._staging.exists():
            try:
                shutil.rmtree(self._staging)
            except OSError:
                pass


# ─────────────────────────────────────────────────────────────────────────────
# Check-releases worker (QThread)
# ─────────────────────────────────────────────────────────────────────────────

class ReleaseChecker(QObject):
    """Fetches and checks the latest GitHub release off the UI thread.

    By default this is a fast metadata-only check (``/releases/latest`` with
    ETag caching).  It only downloads and hashes the release archive when
    ``version.json`` is missing/corrupt or *verify_files* is explicitly True.
    """

    finished = pyqtSignal(object, object, object, bool)
    # (local_ver, latest_ver, latest_rel, local_files_match_latest)
    error    = pyqtSignal(str)

    def __init__(
        self,
        parent: Optional[QObject] = None,
        verify_files: bool = False,
    ) -> None:
        super().__init__(parent)
        self._verify_files = verify_files

    def run(self) -> None:
        """Execute the check on the worker thread."""
        try:
            local_ver = read_version_json()
            latest_rel = fetch_latest_release()
            latest_ver = (
                SemVer.parse(latest_rel["tag_name"]) if latest_rel else None
            )
            code_matches = False
            if latest_rel is not None and (self._verify_files or local_ver is None):
                tmp = Path(tempfile.mkdtemp(prefix="aura_fp_"))
                try:
                    code_matches = release_matches_local(latest_rel, tmp)
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)

            self.finished.emit(local_ver, latest_ver, latest_rel, code_matches)

        except NetworkError as exc:
            self.error.emit(str(exc))
        except Exception as exc:
            log.exception("ReleaseChecker.run crashed")
            self.error.emit(f"Unexpected error during update check: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# Helper-script launcher
# ─────────────────────────────────────────────────────────────────────────────

def _write_helper_script() -> Path:
    """Return the path to ``updater_helper.py`` inside ``BASE_DIR``."""
    dest = BASE_DIR / HELPER_SCRIPT_NAME
    helper_src = Path(__file__).with_name("updater_helper.py")
    if helper_src.exists() and helper_src.resolve() != dest.resolve():
        shutil.copy2(helper_src, dest)
    if not dest.exists():
        raise FileNotFoundError(f"Update helper script not found: {dest}")
    return dest


def launch_helper(
    staging_dir: Path,
    new_version: str,
    entry_point: Path,
) -> None:
    """Launch the standalone apply-helper as a detached process, then quit.

    The helper:
    1. Waits for AURA to exit.
    2. Snapshots critical user data (memories, learnings, API keys, settings).
    3. Backs up overwritten files.
    4. Atomically applies staged files (skipping protected paths).
    5. Installs requirements only if ``requirements.txt`` actually changed.
    6. Verifies user data integrity, updates ``version.json``, self-updates helper.
    7. Relaunches AURA.
    8. On any failure: rolls back and restores user data, logs error, relaunches.

    Raises ``RuntimeError`` / ``FileNotFoundError`` if the helper cannot start.
    """
    from PyQt6.QtWidgets import QApplication

    helper = _write_helper_script()

    python_exe = get_python_executable(BASE_DIR)
    if not python_exe:
        raise RuntimeError(
            "Update helper cannot start: no Python interpreter is available."
        )
    args = [
        python_exe,
        str(helper),
        "--staging",  str(staging_dir),
        "--base",     str(BASE_DIR),
        "--version",  new_version,
        "--entry",    str(entry_point),
        "--pid",      str(os.getpid()),
    ]

    log.info("Launching update helper: %s", " ".join(args))

    kw: dict[str, Any] = {
        "close_fds": True,
        "cwd": str(BASE_DIR),
    }
    if platform.system() == "Windows":
        # Detach completely; no console flash. Helper logs to logs/updater.log.
        kw["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        kw["start_new_session"] = True

    proc = subprocess.Popen(args, **kw)  # noqa: S603

    # Briefly verify the helper didn't crash immediately before quitting AURA.
    time.sleep(0.25)
    rc = proc.poll()
    if rc is not None:
        log_path = BASE_DIR / "logs" / "updater.log"
        raise RuntimeError(
            f"Update helper exited immediately with code {rc}. Check {log_path} for details."
        )

    app = QApplication.instance()
    if app:
        app.quit()
