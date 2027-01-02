import time
import subprocess
import platform
import shutil
import webbrowser
from urllib.parse import urlsplit

from core.web_browser import open_url_prefer_in_app

try:
    import psutil
    _PSUTIL = True
except ImportError:
    _PSUTIL = False

_SYSTEM = platform.system()

_APP_ALIASES: dict[str, dict[str, str]] = {

    "chrome":             {"Windows": "chrome",                  "Darwin": "Google Chrome",        "Linux": "google-chrome"},
    "google chrome":      {"Windows": "chrome",                  "Darwin": "Google Chrome",        "Linux": "google-chrome"},
    "firefox":            {"Windows": "firefox",                 "Darwin": "Firefox",              "Linux": "firefox"},
    "edge":               {"Windows": "msedge",                  "Darwin": "Microsoft Edge",       "Linux": "microsoft-edge"},
    "brave":              {"Windows": "brave",                   "Darwin": "Brave Browser",        "Linux": "brave-browser"},
    "safari":             {"Windows": "msedge",                  "Darwin": "Safari",               "Linux": "firefox"},
    "opera":              {"Windows": "opera",                   "Darwin": "Opera",                "Linux": "opera"},
    "whatsapp":           {"Windows": "WhatsApp",                "Darwin": "WhatsApp",             "Linux": "whatsapp"},
    "telegram":           {"Windows": "Telegram",                "Darwin": "Telegram",             "Linux": "telegram"},
    "discord":            {"Windows": "Discord",                 "Darwin": "Discord",              "Linux": "discord"},
    "slack":              {"Windows": "Slack",                   "Darwin": "Slack",                "Linux": "slack"},
    "zoom":               {"Windows": "Zoom",                    "Darwin": "zoom.us",              "Linux": "zoom"},
    "teams":              {"Windows": "msteams",                 "Darwin": "Microsoft Teams",      "Linux": "teams"},
    "skype":              {"Windows": "skype",                   "Darwin": "Skype",                "Linux": "skype"},
    "signal":             {"Windows": "signal",                  "Darwin": "Signal",               "Linux": "signal"},
    "spotify":            {"Windows": "Spotify",                 "Darwin": "Spotify",              "Linux": "spotify"},
    "vlc":                {"Windows": "vlc",                     "Darwin": "VLC",                  "Linux": "vlc"},
    "netflix":            {"Windows": "Netflix",                 "Darwin": "Netflix",              "Linux": "firefox"},
    "vscode":             {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "visual studio code": {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "code":               {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "terminal":           {"Windows": "wt",                      "Darwin": "Terminal",             "Linux": "x-terminal-emulator"},
    "cmd":                {"Windows": "cmd.exe",                 "Darwin": "Terminal",             "Linux": "bash"},
    "powershell":         {"Windows": "powershell.exe",          "Darwin": "Terminal",             "Linux": "bash"},
    "postman":            {"Windows": "Postman",                 "Darwin": "Postman",              "Linux": "postman"},
    "git":                {"Windows": "git-bash",                "Darwin": "Terminal",             "Linux": "bash"},
    "figma":              {"Windows": "Figma",                   "Darwin": "Figma",                "Linux": "figma"},
    "blender":            {"Windows": "blender",                 "Darwin": "Blender",              "Linux": "blender"},
    "word":               {"Windows": "winword",                 "Darwin": "Microsoft Word",       "Linux": "libreoffice --writer"},
    "excel":              {"Windows": "excel",                   "Darwin": "Microsoft Excel",      "Linux": "libreoffice --calc"},
    "powerpoint":         {"Windows": "powerpnt",                "Darwin": "Microsoft PowerPoint", "Linux": "libreoffice --impress"},
    "libreoffice":        {"Windows": "soffice",                 "Darwin": "LibreOffice",          "Linux": "libreoffice"},
    "notepad":            {"Windows": "notepad.exe",             "Darwin": "TextEdit",             "Linux": "gedit"},
    "textedit":           {"Windows": "notepad.exe",             "Darwin": "TextEdit",             "Linux": "gedit"},
    "explorer":           {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "file explorer":      {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "finder":             {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "task manager":       {"Windows": "taskmgr.exe",             "Darwin": "Activity Monitor",     "Linux": "gnome-system-monitor"},
    "settings":           {"Windows": "ms-settings:",            "Darwin": "System Preferences",   "Linux": "gnome-control-center"},
    "calculator":         {"Windows": "calc.exe",                "Darwin": "Calculator",           "Linux": "gnome-calculator"},
    "paint":              {"Windows": "mspaint.exe",             "Darwin": "Preview",              "Linux": "gimp"},
    "instagram":          {"Windows": "Instagram",               "Darwin": "Instagram",            "Linux": "firefox"},
    "tiktok":             {"Windows": "TikTok",                  "Darwin": "TikTok",               "Linux": "firefox"},
    "notion":             {"Windows": "Notion",                  "Darwin": "Notion",               "Linux": "notion"},
    "obsidian":           {"Windows": "Obsidian",                "Darwin": "Obsidian",             "Linux": "obsidian"},
    "capcut":             {"Windows": "CapCut",                  "Darwin": "CapCut",               "Linux": "capcut"},
    "steam":              {"Windows": "steam",                   "Darwin": "Steam",                "Linux": "steam"},
    "epic":               {"Windows": "EpicGamesLauncher",       "Darwin": "Epic Games Launcher",  "Linux": "legendary"},
    "epic games":         {"Windows": "EpicGamesLauncher",       "Darwin": "Epic Games Launcher",  "Linux": "legendary"},
}


def _normalize(raw: str) -> str:
    key = raw.lower().strip()

    if key in _APP_ALIASES:
        return _APP_ALIASES[key].get(_SYSTEM, raw)

    # Whole-word alias match only (avoids short aliases like "x" or "git"
    # colliding with unrelated installed app names).
    padded = f" {key} "
    for alias_key, os_map in _APP_ALIASES.items():
        if len(alias_key) >= 4 and f" {alias_key} " in padded:
            return os_map.get(_SYSTEM, raw)

    return raw  


_WEB_SITE_URLS: dict[str, str] = {
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "google mail": "https://mail.google.com",
    "google drive": "https://drive.google.com",
    "drive": "https://drive.google.com",
    "google maps": "https://www.google.com/maps",
    "maps": "https://www.google.com/maps",
    "google docs": "https://docs.google.com",
    "google sheets": "https://sheets.google.com",
    "google slides": "https://slides.google.com",
    "google translate": "https://translate.google.com",
    "translate": "https://translate.google.com",
    "google news": "https://news.google.com",
    "google photos": "https://photos.google.com",
    "google calendar": "https://calendar.google.com",
    "calendar": "https://calendar.google.com",
    "google meet": "https://meet.google.com",
    "google colab": "https://colab.research.google.com",
    "colab": "https://colab.research.google.com",
    "gemini": "https://gemini.google.com",
    "ai studio": "https://aistudio.google.com",
    "youtube": "https://www.youtube.com",
    "you tube": "https://www.youtube.com",
    "youtube music": "https://music.youtube.com",
    "soundcloud": "https://soundcloud.com",
    "prime video": "https://www.primevideo.com",
    "hotstar": "https://www.hotstar.com",
    "twitch": "https://www.twitch.tv",
    "chatgpt": "https://chatgpt.com",
    "chat gpt": "https://chatgpt.com",
    "claude": "https://claude.ai",
    "perplexity": "https://www.perplexity.ai",
    "hugging face": "https://huggingface.co",
    "huggingface": "https://huggingface.co",
    "github": "https://github.com",
    "gitlab": "https://gitlab.com",
    "stack overflow": "https://stackoverflow.com",
    "stackoverflow": "https://stackoverflow.com",
    "hacker news": "https://news.ycombinator.com",
    "w3schools": "https://www.w3schools.com",
    "w3 schools": "https://www.w3schools.com",
    "mdn": "https://developer.mozilla.org",
    "codepen": "https://codepen.io",
    "kaggle": "https://www.kaggle.com",
    "npm": "https://www.npmjs.com",
    "pypi": "https://pypi.org",
    "geeksforgeeks": "https://www.geeksforgeeks.org",
    "geeks for geeks": "https://www.geeksforgeeks.org",
    "canva": "https://www.canva.com",
    "medium": "https://medium.com",
    "quora": "https://www.quora.com",
    "facebook": "https://www.facebook.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "linkedin": "https://www.linkedin.com",
    "reddit": "https://www.reddit.com",
    "pinterest": "https://www.pinterest.com",
    "threads": "https://www.threads.net",
    "whatsapp web": "https://web.whatsapp.com",
    "wikipedia": "https://www.wikipedia.org",
    "bing": "https://www.bing.com",
    "duckduckgo": "https://duckduckgo.com",
    "duck duck go": "https://duckduckgo.com",
    "amazon": "https://www.amazon.com",
    "flipkart": "https://www.flipkart.com",
    "ebay": "https://www.ebay.com",
}


def _known_website_url(value: str) -> str | None:
    key = " ".join((value or "").lower().split()).strip(".,!?")
    if key.startswith("the "):
        key = key[4:].strip()
    for suffix in (" website", " web site", " web app", " webpage", " web page", " site", " page"):
        if key.endswith(suffix):
            key = key[:-len(suffix)].strip()
            break
    if key in _APP_ALIASES:
        return None
    return _WEB_SITE_URLS.get(key)


def _website_url(value: str) -> str | None:
    candidate = value.strip().rstrip(".,!?")
    if not candidate or any(char.isspace() for char in candidate):
        return None
    if "://" not in candidate:
        host = candidate.split("/", 1)[0].split(":", 1)[0].casefold()
        if "." not in host and host != "localhost":
            return None
        candidate = f"https://{candidate}"
    try:
        parsed = urlsplit(candidate)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return None
        parsed.port
    except ValueError:
        return None
    return candidate


def _focus_hwnd_windows(hwnd: int, *, maximize: bool | None = None) -> bool:
    """Focus an existing window; maximize ONLY if minimized or explicitly requested."""
    try:
        from core.window_control import is_window_minimized, restore_and_focus_hwnd
        should_max = is_window_minimized(hwnd) if maximize is None else bool(maximize)
        return restore_and_focus_hwnd(hwnd, maximize=should_max)
    except Exception:
        return False


def _launch_windows(app_name: str) -> bool:
    # 1. Resolve against Windows' real installed-app index (StartApps/UWP,
    #    App Paths, Uninstall keys, Start Menu shortcuts) across ALL drives.
    try:
        from core.app_registry import (
            find_running_window_for_app,
            launch_installed_app,
            resolve_installed_app,
        )

        match = resolve_installed_app(app_name)
        if match is not None:
            hwnd = find_running_window_for_app(match.name, match.process_hint)
            if hwnd and _focus_hwnd_windows(hwnd):
                return True
            ok, _msg = launch_installed_app(match)
            if ok:
                time.sleep(0.8)
                return True
    except Exception as e:
        print(f"[open_app] registry lookup failed: {e}")

    # 2. Check executables already on %PATH%.
    if shutil.which(app_name) or shutil.which(app_name.split(".")[0]):
        try:
            subprocess.Popen(
                [app_name],
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            time.sleep(1.0)
            return True
        except Exception as e:
            print(f"[open_app] subprocess failed: {e}")

    # 3. Known safe Windows settings URI schemes only (never arbitrary schemes).
    if app_name.lower().startswith("ms-settings:"):
        try:
            import os

            os.startfile(app_name)
            time.sleep(0.8)
            return True
        except Exception:
            pass

    # 4. Fallback: search Windows Start Menu, verify a real software result
    #    appears (never blind Enter / web search), and open it if found.
    try:
        from core.app_registry import start_menu_search_fallback

        ok, msg = start_menu_search_fallback(app_name)
        print(f"[open_app] Start Menu fallback: {msg}")
        if ok:
            return True
    except Exception as e:
        print(f"[open_app] Start Menu fallback failed: {e}")

    return False


def _launch_macos(app_name: str) -> bool:

    try:
        result = subprocess.run(
            ["open", "-a", app_name],
            capture_output=True, timeout=8
        )
        if result.returncode == 0:
            time.sleep(1.0)
            return True
    except Exception:
        pass

    try:
        result = subprocess.run(
            ["open", "-a", f"{app_name}.app"],
            capture_output=True, timeout=8
        )
        if result.returncode == 0:
            time.sleep(1.0)
            return True
    except Exception:
        pass

    binary = shutil.which(app_name) or shutil.which(app_name.lower())
    if binary:
        try:
            subprocess.Popen(
                [binary],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            time.sleep(1.0)
            return True
        except Exception:
            pass

    try:
        import pyautogui
        pyautogui.hotkey("command", "space")
        time.sleep(0.6)
        pyautogui.write(app_name, interval=0.05)
        time.sleep(0.8)
        pyautogui.press("enter")
        time.sleep(1.5)
        return True
    except Exception as e:
        print(f"[open_app] Spotlight failed: {e}")

    return False


_LINUX_TERMINAL_FALLBACKS = [
    "x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal",
    "xterm", "lxterminal", "mate-terminal", "tilix", "alacritty", "kitty",
]

def _launch_linux(app_name: str) -> bool:

    # terminal emulators: try common ones in order
    if app_name in ("x-terminal-emulator", "gnome-terminal", "terminal"):
        for term in _LINUX_TERMINAL_FALLBACKS:
            if shutil.which(term):
                try:
                    subprocess.Popen([term], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    time.sleep(1.0)
                    return True
                except Exception:
                    continue

    binary = (
        shutil.which(app_name) or
        shutil.which(app_name.lower()) or
        shutil.which(app_name.lower().replace(" ", "-")) or
        shutil.which(app_name.lower().replace(" ", "_"))
    )
    if binary:
        try:
            subprocess.Popen(
                [binary],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            time.sleep(1.0)
            return True
        except Exception:
            pass

    try:
        subprocess.run(
            ["xdg-open", app_name],
            capture_output=True, timeout=5
        )
        return True
    except Exception:
        pass

    for desktop_name in [
        app_name.lower(),
        app_name.lower().replace(" ", "-"),
        app_name.lower().replace(" ", ""),
    ]:
        try:
            result = subprocess.run(
                ["gtk-launch", desktop_name],
                capture_output=True, timeout=5
            )
            if result.returncode == 0:
                return True
        except Exception:
            pass

    return False


_OS_LAUNCHERS = {
    "Windows": _launch_windows,
    "Darwin":  _launch_macos,
    "Linux":   _launch_linux,
}

def open_app(
    parameters=None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    app_name = (parameters or {}).get("app_name", "").strip()

    if not app_name:
        return "No application name provided."

    website_url = _website_url(app_name) or _known_website_url(app_name)
    if website_url:
        if player:
            try:
                player.write_log(f"[open_app] {website_url}")
            except Exception:
                pass
        try:
            mode = open_url_prefer_in_app(
                website_url,
                fallback_url=website_url,
                player=player,
                system_fallback=lambda u: bool(webbrowser.open(u, new=2)),
            )
            if mode == "in_app":
                return f"Opened website {website_url} in AURA browser."
            if mode == "system":
                return f"Opened website {website_url}."
            return f"Could not open website {website_url} in the default browser."
        except Exception as e:
            return f"Failed to open website {website_url}: {e}"

    launcher = _OS_LAUNCHERS.get(_SYSTEM)
    if launcher is None:
        return f"Unsupported operating system: {_SYSTEM}"

    normalized = _normalize(app_name)
    print(f"[open_app] Launching: '{app_name}' → '{normalized}' ({_SYSTEM})")

    if player:
        player.write_log(f"[open_app] {app_name}")

    try:
        # Prefer the user's raw name against the OS installed-app registry first
        # (so e.g. "Adobe Photoshop" or "Audacity" hits the real installed binary),
        # then fall back to the normalized alias.
        if launcher is _launch_windows:
            from core.app_registry import resolve_installed_app

            if resolve_installed_app(app_name) is not None and launcher(app_name):
                return f"Opened {app_name}."
            if launcher(normalized):
                return f"Opened {app_name}."
            if normalized.lower() != app_name.lower() and launcher(app_name):
                return f"Opened {app_name}."
        else:
            if launcher(normalized):
                return f"Opened {app_name}."
            if normalized.lower() != app_name.lower() and launcher(app_name):
                return f"Opened {app_name}."
        return (
            f"Could not confirm that {app_name} launched. "
            f"It may still be loading, or it might not be installed."
        )
    except Exception as e:
        print(f"[open_app] Error: {e}")
        return f"Failed to open {app_name}: {e}"


def list_installed_apps(
    parameters=None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """List or search software actually installed on this computer ($0 local scan)."""
    params = parameters or {}
    query = str(params.get("query") or "").strip()
    refresh = bool(params.get("refresh", False))
    try:
        limit = max(1, min(60, int(params.get("limit", 30))))
    except (TypeError, ValueError):
        limit = 30

    from core.app_registry import search_installed_apps

    matches = search_installed_apps(query, limit=limit, force_refresh=refresh)
    if not matches:
        return (
            f"No installed app matching '{query}' was found on this computer."
            if query
            else "No installed applications were discovered on this computer."
        )
    lines = [f"{m.name} ({m.kind})" for m in matches]
    header = (
        f"Found {len(matches)} installed app(s) matching '{query}': "
        if query
        else f"Installed applications ({len(matches)} shown): "
    )
    return header + ", ".join(lines)


# ── Tool declarations (auto-discovered by core/action_loader.py) ─────────────
TOOL = {
    "name": "open_app",
    "description": "Auto-detects and opens ANY installed application on this PC (across all drives, Start Menu, and Microsoft Store apps) or website. Focuses the app if already open. Call directly without asking the user whether the app is installed.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "app_name": {
                "type": "STRING",
                "description": "Name of the application (e.g. 'Photoshop', 'Audacity', 'WhatsApp', 'Chrome', 'Spotify') or website URL/name"
            }
        },
        "required": [
            "app_name"
        ]
    },
    "handler": open_app,
}

TOOLS = [
    TOOL,
    {
        "name": "list_installed_apps",
        "description": "Check what software is installed on this PC or search for an installed app by name (fast local scan, zero API cost). Use when checking availability or finding the exact installed app name.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "Optional app name or keyword to search (leave empty to list installed apps)"
                },
                "limit": {
                    "type": "INTEGER",
                    "description": "Max apps to return (default 30, max 60)"
                },
                "refresh": {
                    "type": "BOOLEAN",
                    "description": "Force rescan of installed apps (default false)"
                }
            }
        },
        "handler": list_installed_apps,
    },
]
