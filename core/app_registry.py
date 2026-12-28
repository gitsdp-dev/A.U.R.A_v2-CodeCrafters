"""Cross-platform installed application discovery, resolution, and safe launching.

Zero API cost ($0): indexes OS-native application registries once and caches
results in memory so A.U.R.A. can detect, verify, and launch installed software
on any drive (including Windows Start Menu, App Paths, Uninstall keys, and
Microsoft Store / UWP apps) without blind Start-Menu typing.
"""

from __future__ import annotations

import difflib
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SYSTEM = platform.system()
_CACHE_TTL_S = 180.0
_UNSAFE_CHARS_RE = re.compile(r"[;&|`$\r\n]")
_NOISE_NAME_RE = re.compile(
    r"\b(?:uninstall|uninstaller|setup|installer|readme|read\s+me|"
    r"release\s+notes|changelog|manual|documentation|docs|help|"
    r"license|website|web\s+site|online\s+help|troubleshoot|about\s+java|"
    r"redistributable|runtime\s+package|sdk\s+documentation|update\s+for)\b",
    re.IGNORECASE,
)
_VERSION_SUFFIX_RE = re.compile(
    r"(?:\s+(?:v?\d+(?:\.\d+)*|x64|x86|64-bit|32-bit|\(.*?\)))+$",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)

# Common spoken aliases -> canonical substrings / names (matched as whole words).
_SPOKEN_ALIASES: dict[str, tuple[str, ...]] = {
    "vscode": ("visual studio code", "code"),
    "vs code": ("visual studio code", "code"),
    "chrome": ("google chrome", "chrome"),
    "edge": ("microsoft edge", "msedge"),
    "word": ("microsoft word", "word"),
    "excel": ("microsoft excel", "excel"),
    "powerpoint": ("microsoft powerpoint", "powerpoint"),
    "ppt": ("microsoft powerpoint", "powerpoint"),
    "calc": ("calculator",),
    "notepad": ("notepad",),
    "terminal": ("windows terminal", "terminal", "powershell"),
    "file explorer": ("file explorer", "explorer"),
    "explorer": ("file explorer", "explorer"),
    "task manager": ("task manager",),
    "settings": ("settings",),
    "photoshop": ("adobe photoshop", "photoshop"),
    "premiere": ("adobe premiere", "premiere"),
    "illustrator": ("adobe illustrator", "illustrator"),
    "teams": ("microsoft teams", "teams"),
    "paint": ("paint", "mspaint"),
    "photos": ("photos",),
    "obs": ("obs studio", "obs"),
}


@dataclass(frozen=True)
class InstalledApp:
    """One discovered installed application."""

    name: str
    launch_target: str
    kind: str  # "exe" | "lnk" | "aumid" | "uri" | "app_bundle" | "desktop"
    source: str  # "startapps" | "app_paths" | "start_menu" | "uninstall" | "path" | "applications"
    install_dir: str = ""
    process_hint: str = ""


_LOCK = threading.RLock()
_CACHE: list[InstalledApp] = []
_CACHE_AT: float = 0.0


def _win_hide_kwargs() -> dict[str, Any]:
    if _SYSTEM == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _is_noise_name(name: str) -> bool:
    return bool(_NOISE_NAME_RE.search(name or ""))


def _norm_key(text: str) -> str:
    return " ".join(_WORD_RE.findall((text or "").casefold()))


def _clean_exe_from_registry(raw: str) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if val.startswith('"'):
        end = val.find('"', 1)
        if end > 1:
            return val[1:end].strip()
    # Strip trailing icon index like ",0"
    if "," in val:
        left, right = val.rsplit(",", 1)
        if right.strip().lstrip("-").isdigit():
            val = left.strip()
    # Strip command-line arguments after .exe
    m = re.search(r"^(.*?\.exe)\b", val, re.IGNORECASE)
    if m:
        return m.group(1).strip().strip('"')
    return val.strip('"')


def _guess_process_hint(target: str, name: str) -> str:
    if target.casefold().endswith(".exe"):
        return Path(target).stem.casefold()
    # AUMIDs often end with .exe or app identifier
    tail = target.split("\\")[-1].split("!")[0].split(".")[-1]
    if tail and len(tail) >= 3 and tail.casefold() not in {"app", "exe"}:
        return tail.casefold()
    return _norm_key(name).split(" ", 1)[0] if name else ""


# ── Windows scanners ─────────────────────────────────────────────────────────


def _scan_windows_startapps() -> list[InstalledApp]:
    apps: list[InstalledApp] = []
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **_win_hide_kwargs(),
        )
        raw = (proc.stdout or "").strip()
        if not raw:
            return apps
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            return apps
        for entry in data:
            if not isinstance(entry, dict):
                continue
            name = " ".join(str(entry.get("Name") or "").split())
            app_id = str(entry.get("AppID") or "").strip()
            if not name or not app_id:
                continue
            if app_id.casefold().endswith((".chm", ".url", ".txt", ".pdf", ".html", ".htm")):
                continue
            # If AppID points directly to an existing exe path, prefer direct exe launch.
            kind = "aumid"
            target = app_id
            if app_id.casefold().endswith(".exe") and Path(app_id).is_file():
                kind = "exe"
            elif app_id.casefold().startswith(("http://", "https://")):
                continue
            apps.append(
                InstalledApp(
                    name=name,
                    launch_target=target,
                    kind=kind,
                    source="startapps",
                    process_hint=_guess_process_hint(target, name),
                )
            )
    except Exception:
        pass
    return apps


def _scan_windows_app_paths() -> list[InstalledApp]:
    apps: list[InstalledApp] = []
    try:
        import winreg
    except ImportError:
        return apps

    subkey = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, subkey) as root:
                count = winreg.QueryInfoKey(root)[0]
                for i in range(count):
                    try:
                        entry_name = winreg.EnumKey(root, i)
                        with winreg.OpenKey(root, entry_name) as k:
                            raw_val = winreg.QueryValue(k, None)
                            exe = _clean_exe_from_registry(raw_val)
                            if not exe or not Path(exe).is_file():
                                continue
                            display = Path(entry_name).stem
                            apps.append(
                                InstalledApp(
                                    name=display,
                                    launch_target=exe,
                                    kind="exe",
                                    source="app_paths",
                                    install_dir=str(Path(exe).parent),
                                    process_hint=Path(exe).stem.casefold(),
                                )
                            )
                    except OSError:
                        continue
        except OSError:
            continue
    return apps


def _scan_windows_uninstall() -> list[InstalledApp]:
    apps: list[InstalledApp] = []
    try:
        import winreg
    except ImportError:
        return apps

    keys = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, subkey in keys:
        try:
            with winreg.OpenKey(hive, subkey) as root:
                count = winreg.QueryInfoKey(root)[0]
                for i in range(count):
                    try:
                        child = winreg.EnumKey(root, i)
                        with winreg.OpenKey(root, child) as k:
                            def _val(field: str) -> str:
                                try:
                                    v, _ = winreg.QueryValueEx(k, field)
                                    return str(v or "").strip()
                                except OSError:
                                    return ""

                            name = " ".join(_val("DisplayName").split())
                            if not name or _is_noise_name(name):
                                continue
                            if _val("SystemComponent") == "1":
                                continue
                            icon = _clean_exe_from_registry(_val("DisplayIcon"))
                            install_loc = _val("InstallLocation").strip('"')
                            if not icon or not icon.casefold().endswith(".exe") or not Path(icon).is_file():
                                continue
                            if _is_noise_name(Path(icon).stem):
                                continue
                            apps.append(
                                InstalledApp(
                                    name=name,
                                    launch_target=icon,
                                    kind="exe",
                                    source="uninstall",
                                    install_dir=install_loc or str(Path(icon).parent),
                                    process_hint=Path(icon).stem.casefold(),
                                )
                            )
                    except OSError:
                        continue
        except OSError:
            continue
    return apps


def _scan_windows_start_menu() -> list[InstalledApp]:
    apps: list[InstalledApp] = []
    roots = [
        os.environ.get("PROGRAMDATA", ""),
        os.environ.get("APPDATA", ""),
    ]
    for base in roots:
        if not base:
            continue
        menu_dir = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if not menu_dir.is_dir():
            continue
        try:
            for item in menu_dir.rglob("*.lnk"):
                stem = " ".join(item.stem.split())
                if not stem or _is_noise_name(stem):
                    continue
                apps.append(
                    InstalledApp(
                        name=stem,
                        launch_target=str(item),
                        kind="lnk",
                        source="start_menu",
                        install_dir=str(item.parent),
                        process_hint=_guess_process_hint("", stem),
                    )
                )
        except OSError:
            continue
    return apps


# ── macOS / Linux scanners ───────────────────────────────────────────────────


def _scan_macos_apps() -> list[InstalledApp]:
    apps: list[InstalledApp] = []
    for base in (Path("/Applications"), Path("/System/Applications"), Path.home() / "Applications"):
        if not base.is_dir():
            continue
        try:
            for item in base.iterdir():
                if item.suffix == ".app":
                    apps.append(
                        InstalledApp(
                            name=item.stem,
                            launch_target=str(item),
                            kind="app_bundle",
                            source="applications",
                            install_dir=str(base),
                            process_hint=item.stem.casefold(),
                        )
                    )
        except OSError:
            continue
    return apps


def _scan_linux_apps() -> list[InstalledApp]:
    apps: list[InstalledApp] = []
    dirs = (
        Path("/usr/share/applications"),
        Path("/usr/local/share/applications"),
        Path.home() / ".local" / "share" / "applications",
    )
    for base in dirs:
        if not base.is_dir():
            continue
        try:
            for item in base.glob("*.desktop"):
                text = item.read_text(encoding="utf-8", errors="ignore")
                if "NoDisplay=true" in text:
                    continue
                name_m = re.search(r"^Name=(.+)$", text, re.MULTILINE)
                if not name_m:
                    continue
                name = name_m.group(1).strip()
                if not name or _is_noise_name(name):
                    continue
                apps.append(
                    InstalledApp(
                        name=name,
                        launch_target=item.stem,
                        kind="desktop",
                        source="applications",
                        process_hint=item.stem.casefold(),
                    )
                )
        except OSError:
            continue
    return apps


# ── Indexing & Caching ───────────────────────────────────────────────────────


_SOURCE_PRIORITY = {
    "app_paths": 0,
    "startapps": 1,
    "uninstall": 2,
    "start_menu": 3,
    "applications": 0,
    "path": 4,
}


def _deduplicate(items: list[InstalledApp]) -> list[InstalledApp]:
    # Prefer direct exe > aumid > lnk, and higher source priority.
    kind_rank = {"exe": 0, "app_bundle": 0, "desktop": 0, "aumid": 1, "lnk": 2, "uri": 3}
    items.sort(
        key=lambda a: (
            kind_rank.get(a.kind, 9),
            _SOURCE_PRIORITY.get(a.source, 9),
            len(a.name),
        )
    )
    seen: set[str] = set()
    out: list[InstalledApp] = []
    for item in items:
        key = _norm_key(item.name)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    out.sort(key=lambda a: a.name.casefold())
    return out


def get_installed_apps(*, force_refresh: bool = False) -> list[InstalledApp]:
    """Return cached list of installed applications on this computer."""
    global _CACHE, _CACHE_AT
    now = time.monotonic()
    with _LOCK:
        if _CACHE and not force_refresh and (now - _CACHE_AT) < _CACHE_TTL_S:
            return list(_CACHE)

    discovered: list[InstalledApp] = []
    if _SYSTEM == "Windows":
        discovered.extend(_scan_windows_app_paths())
        discovered.extend(_scan_windows_startapps())
        discovered.extend(_scan_windows_uninstall())
        discovered.extend(_scan_windows_start_menu())
    elif _SYSTEM == "Darwin":
        discovered.extend(_scan_macos_apps())
    else:
        discovered.extend(_scan_linux_apps())

    deduped = _deduplicate(discovered)
    with _LOCK:
        _CACHE = deduped
        _CACHE_AT = time.monotonic()
    return list(deduped)


def _score_match(query: str, app: InstalledApp) -> float:
    q = _norm_key(query)
    if not q:
        return 0.0
    if _is_noise_name(app.name) and not _is_noise_name(query):
        return 0.0

    name_norm = _norm_key(app.name)
    base_norm = _norm_key(_VERSION_SUFFIX_RE.sub("", app.name))
    proc_norm = _norm_key(app.process_hint)

    # Expand spoken alias candidates (exact whole-key match only).
    candidates = [q]
    for alias, targets in _SPOKEN_ALIASES.items():
        if q == alias:
            candidates.extend(targets)

    best = 0.0
    for cand in candidates:
        if cand == name_norm or cand == base_norm:
            best = max(best, 1.0)
        elif cand == proc_norm and len(cand) >= 3:
            best = max(best, 0.96)
        elif name_norm.startswith(cand + " ") or base_norm == cand:
            best = max(best, 0.93)
        elif f" {cand} " in f" {name_norm} ":
            best = max(best, 0.88)
        else:
            q_words = set(cand.split())
            n_words = set(name_norm.split())
            if q_words and q_words.issubset(n_words):
                coverage = len(q_words) / max(1, len(n_words))
                best = max(best, 0.78 + 0.14 * coverage)
            else:
                ratio = max(
                    difflib.SequenceMatcher(None, cand, name_norm).ratio(),
                    difflib.SequenceMatcher(None, cand, base_norm).ratio(),
                )
                if ratio >= 0.74:
                    best = max(best, ratio * 0.92)
    return best


def search_installed_apps(
    query: str = "",
    *,
    limit: int = 20,
    force_refresh: bool = False,
    apps: list[InstalledApp] | None = None,
) -> list[InstalledApp]:
    """Search installed apps by natural name/alias, or list alphabetically when empty."""
    catalog = apps if apps is not None else get_installed_apps(force_refresh=force_refresh)
    max_items = max(1, min(100, int(limit)))
    needle = (query or "").strip()
    if not needle:
        return [a for a in catalog if not _is_noise_name(a.name)][:max_items]
    scored: list[tuple[float, InstalledApp]] = []
    for app in catalog:
        score = _score_match(needle, app)
        if score >= 0.68:
            scored.append((score, app))
    scored.sort(key=lambda pair: (pair[0], -len(pair[1].name)), reverse=True)
    return [app for _, app in scored[:max_items]]


def resolve_installed_app(
    query: str,
    *,
    force_refresh: bool = False,
    apps: list[InstalledApp] | None = None,
) -> InstalledApp | None:
    """Return the single best installed app match for *query*, else ``None``."""
    needle = (query or "").strip()
    if not needle:
        return None
    matches = search_installed_apps(needle, limit=3, force_refresh=force_refresh, apps=apps)
    return matches[0] if matches else None


def find_running_window_for_app(query: str, process_hint: str = "") -> int | None:
    """Return hwnd if a matching visible window is already open (Windows only)."""
    if _SYSTEM != "Windows":
        return None
    try:
        import psutil
        import win32gui
        import win32process
    except ImportError:
        return None

    needles = {n for n in (_norm_key(query), _norm_key(process_hint)) if len(n) >= 3}
    if not needles:
        return None
    found: list[int] = []

    def _enum(hwnd: int, _extra: Any) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = ""
            try:
                proc_name = psutil.Process(pid).name().removesuffix(".exe").casefold()
            except Exception:
                pass
            title_norm = _norm_key(title)
            proc_norm = _norm_key(proc_name)
            for n in needles:
                if proc_norm == n or n == title_norm or f" {n} " in f" {title_norm} ":
                    found.append(hwnd)
                    return False
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        return None
    return found[0] if found else None


_NON_APP_START_RESULT_RE = re.compile(
    r"\b(?:search\s+the\s+web|see\s+web\s+results|search\s+web|web\s+result|"
    r"no\s+results|microsoft\s+store|get\s+from\s+store|open\s+in\s+browser|"
    r"document|folder|photo|video|music\s+file|control\s+panel\s+item)\b",
    re.IGNORECASE,
)
_APP_BADGE_RE = re.compile(
    r"\b(?:desktop\s+app|packaged\s+app|trusted\s+microsoft\s+store\s+app|"
    r"app|program|system|best\s+match)\b",
    re.IGNORECASE,
)
_DOC_EXT_RE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|txt|csv|png|jpe?g|gif|webp|mp[34]|mkv|wav|zip|rar|7z|html?|url)\b",
    re.IGNORECASE,
)


def _is_software_start_result(raw_name: str, query: str) -> float:
    """Score a Windows Start Menu search result; return 0.0 if it is not matching software."""
    text = " ".join(str(raw_name or "").split())
    if not text:
        return 0.0
    if _NON_APP_START_RESULT_RE.search(text):
        return 0.0
    if _DOC_EXT_RE.search(text):
        return 0.0

    # Take the primary line/segment as the candidate title when UIA joins label+badge.
    segments = [seg.strip() for seg in re.split(r"[\r\n,|•–-]+", text) if seg.strip()]
    title = segments[0] if segments else text
    if title.casefold() in {"best match", "apps"} and len(segments) > 1:
        title = segments[1]

    q = _norm_key(query)
    if not q:
        return 0.0
    candidates = [q]
    for alias, targets in _SPOKEN_ALIASES.items():
        if q == alias:
            candidates.extend(targets)

    t_norm = _norm_key(title)
    if not t_norm:
        return 0.0

    match_score = 0.0
    for cand in candidates:
        if cand == t_norm:
            match_score = max(match_score, 1.0)
        elif t_norm.startswith(cand + " ") or f" {cand} " in f" {t_norm} ":
            match_score = max(match_score, 0.90)
        else:
            q_words = set(cand.split())
            t_words = set(t_norm.split())
            if q_words and q_words.issubset(t_words):
                match_score = max(match_score, 0.82)
            else:
                ratio = difflib.SequenceMatcher(None, cand, t_norm).ratio()
                if ratio >= 0.72:
                    match_score = max(match_score, ratio * 0.9)

    if match_score <= 0.0:
        return 0.0
    if _is_noise_name(title) and not _is_noise_name(query):
        return 0.0
    # Boost items explicitly labelled as an App / Desktop app / Best match.
    if _APP_BADGE_RE.search(text):
        match_score += 0.15
    return match_score


def _find_start_menu_software_item(query: str) -> Any | None:
    """Inspect Windows Start Menu / Search UIA tree for a matching software result."""
    if _SYSTEM != "Windows":
        return None
    try:
        import pythoncom
        import win32gui
        import win32process
        from pywinauto import Desktop
    except ImportError:
        return None

    initialized = False
    try:
        pythoncom.CoInitialize()
        initialized = True
    except Exception:
        pass

    try:
        target_hwnds: list[int] = []
        fg = int(win32gui.GetForegroundWindow() or 0)
        if fg:
            target_hwnds.append(fg)

        def _enum(hwnd: int, _extra: Any) -> bool:
            try:
                if not win32gui.IsWindowVisible(hwnd) or hwnd in target_hwnds:
                    return True
                title = (win32gui.GetWindowText(hwnd) or "").casefold()
                cls = (win32gui.GetClassName(hwnd) or "").casefold()
                proc_name = ""
                try:
                    import psutil

                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    proc_name = psutil.Process(pid).name().casefold()
                except Exception:
                    pass
                if (
                    proc_name in {"startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe", "searchui.exe"}
                    or title in {"start", "search"}
                    or "corewindow" in cls and title in {"start", "search"}
                ):
                    target_hwnds.append(hwnd)
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(_enum, None)
        except Exception:
            pass

        best_score = 0.0
        best_ctrl: Any = None
        for hwnd in target_hwnds[:4]:
            try:
                win = Desktop(backend="uia").window(handle=hwnd)
                for ctype in ("ListItem", "Button", "MenuItem"):
                    try:
                        items = win.descendants(control_type=ctype)
                    except Exception:
                        continue
                    for ctrl in items[:80]:
                        try:
                            name = str(getattr(ctrl.element_info, "name", "") or "")
                            score = _is_software_start_result(name, query)
                            if score > best_score:
                                best_score = score
                                best_ctrl = ctrl
                        except Exception:
                            continue
            except Exception:
                continue
        return best_ctrl if best_score >= 0.72 else None
    finally:
        if initialized:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


def start_menu_search_fallback(app_name: str, *, poll_timeout: float = 2.5) -> tuple[bool, str]:
    """Fallback: search Windows Start Menu, verify a software result exists, and open it.

    Unlike blind Start-Menu typing, this inspects Start Menu UI Automation results
    and only launches if a real matching software entry is present. Dismisses the
    Start Menu with Escape and returns ``False`` when no software matches.
    """
    query = " ".join(str(app_name or "").split()).strip()
    if _SYSTEM != "Windows" or not query:
        return False, "Start Menu fallback is only available on Windows."
    if _UNSAFE_CHARS_RE.search(query):
        return False, "App name contains unsafe characters."

    try:
        import pyautogui
    except ImportError:
        return False, "pyautogui is not installed for Start Menu fallback."

    try:
        pyautogui.FAILSAFE = True
        pyautogui.press("win")
        time.sleep(0.55)
        try:
            import pyperclip

            prev = pyperclip.paste()
            try:
                pyperclip.copy(query)
                time.sleep(0.05)
                pyautogui.hotkey("ctrl", "v")
            finally:
                try:
                    pyperclip.copy(prev)
                except Exception:
                    pass
        except Exception:
            pyautogui.write(query, interval=0.03)

        deadline = time.monotonic() + max(0.8, min(5.0, float(poll_timeout)))
        matched = None
        while time.monotonic() < deadline:
            time.sleep(0.35)
            matched = _find_start_menu_software_item(query)
            if matched is not None:
                break

        if matched is None:
            pyautogui.press("escape")
            return False, f"No matching software found in Start Menu for '{query}'."

        # Prefer non-intrusive Invoke/SelectionItem/Legacy default action; else Enter.
        launched = False
        for attr, method in (
            ("iface_invoke", "Invoke"),
            ("iface_selection_item", "Select"),
            ("iface_legacy_iaccessible", "DoDefaultAction"),
        ):
            try:
                iface = getattr(matched, attr, None)
                if iface is not None:
                    getattr(iface, method)()
                    launched = True
                    break
            except Exception:
                continue
        if not launched:
            pyautogui.press("enter")
            launched = True
        time.sleep(0.6)
        return True, f"Opened '{query}' via Start Menu search."
    except Exception as exc:
        try:
            pyautogui.press("escape")
        except Exception:
            pass
        return False, f"Start Menu search failed ({type(exc).__name__})."


def launch_installed_app(app: InstalledApp) -> tuple[bool, str]:
    """Launch a resolved ``InstalledApp`` safely without shell injection."""
    target = str(app.launch_target or "").strip()
    if not target or _UNSAFE_CHARS_RE.search(target):
        return False, "Invalid or unsafe application launch target."

    try:
        if _SYSTEM == "Windows":
            if app.kind == "aumid":
                subprocess.Popen(
                    ["explorer.exe", f"shell:AppsFolder\\{target}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    shell=False,
                    **_win_hide_kwargs(),
                )
            elif app.kind == "lnk":
                os.startfile(target)
            elif app.kind == "exe":
                cwd = app.install_dir if app.install_dir and Path(app.install_dir).is_dir() else None
                subprocess.Popen(
                    [target],
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    shell=False,
                    **_win_hide_kwargs(),
                )
            elif app.kind == "uri":
                os.startfile(target)
            else:
                os.startfile(target)
            return True, f"Launched {app.name}."

        if _SYSTEM == "Darwin":
            res = subprocess.run(["open", "-a", target], capture_output=True, timeout=8)
            return (res.returncode == 0, f"Launched {app.name}." if res.returncode == 0 else "Launch failed.")

        # Linux
        if app.kind == "desktop":
            res = subprocess.run(["gtk-launch", target], capture_output=True, timeout=6)
            if res.returncode == 0:
                return True, f"Launched {app.name}."
        binary = shutil.which(target) or shutil.which(app.name)
        if binary:
            subprocess.Popen(
                [binary],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
            )
            return True, f"Launched {app.name}."
        return False, f"Could not launch {app.name}."
    except Exception as exc:
        return False, f"Could not launch {app.name} ({type(exc).__name__})."
