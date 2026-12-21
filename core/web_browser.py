"""Helpers for opening web pages and searches in A.U.R.A.'s built-in browser
first, with silent fallback to the system default browser when embedded
browser dependencies are unavailable.
"""

from __future__ import annotations

import webbrowser
from typing import Callable
from urllib.parse import quote_plus, urlsplit

SEARCH_ENGINE_URLS: dict[str, str] = {
    "google": "https://www.google.com/search?q={q}",
    "bing": "https://www.bing.com/search?q={q}",
    "duckduckgo": "https://duckduckgo.com/?q={q}",
    "yandex": "https://yandex.com/search/?text={q}",
}


def is_http_url(url: str) -> bool:
    """Return True if *url* is a well-formed http(s) URL."""
    try:
        parsed = urlsplit((url or "").strip())
        return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def open_in_system_browser(url: str) -> bool:
    """Open *url* in the system default browser silently."""
    target = (url or "").strip()
    if not target:
        return False
    try:
        return bool(webbrowser.open(target, new=2))
    except Exception:
        return False


def _player_can_use_in_app(player) -> bool:
    if player is None:
        return False
    can_use = getattr(player, "can_use_in_app_browser", None)
    if callable(can_use):
        try:
            return bool(can_use())
        except Exception:
            return False
    return callable(getattr(player, "open_in_browser", None)) or callable(
        getattr(player, "search_in_browser", None)
    )


def open_url_prefer_in_app(
    target: str,
    *,
    fallback_url: str = "",
    player=None,
    system_fallback: Callable[[str], bool] | None = None,
) -> str:
    """Open *target* in A.U.R.A.'s built-in browser when available, else fall back
    silently to the system default browser.

    Returns ``"in_app"``, ``"system"``, or ``"failed"``.
    """
    opener = getattr(player, "open_in_browser", None)
    if player is not None and callable(opener) and _player_can_use_in_app(player):
        try:
            handled = opener(target)
            if handled is True or (
                handled is None
                and not callable(getattr(player, "can_use_in_app_browser", None))
            ):
                return "in_app"
        except Exception:
            pass

    sys_url = (fallback_url or target or "").strip()
    if not sys_url:
        return "failed"
    opener_fn = system_fallback or open_in_system_browser
    try:
        return "system" if opener_fn(sys_url) else "failed"
    except Exception:
        return "failed"


def search_prefer_in_app(
    query: str,
    *,
    engine: str = "google",
    player=None,
    system_fallback: Callable[[str], bool] | None = None,
) -> str:
    """Run a web search in A.U.R.A.'s built-in browser when available, else fall
    back silently to the system default browser.

    Returns ``"in_app"``, ``"system"``, or ``"failed"``.
    """
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        return "failed"

    eng = (engine or "google").strip().lower()
    template = SEARCH_ENGINE_URLS.get(eng, SEARCH_ENGINE_URLS["google"])
    search_url = template.format(q=quote_plus(cleaned_query))

    searcher = getattr(player, "search_in_browser", None)
    if player is not None and callable(searcher) and _player_can_use_in_app(player):
        try:
            handled = searcher(cleaned_query, eng)
            if handled is True or (
                handled is None
                and not callable(getattr(player, "can_use_in_app_browser", None))
            ):
                return "in_app"
        except Exception:
            pass

    return open_url_prefer_in_app(
        search_url,
        fallback_url=search_url,
        player=player,
        system_fallback=system_fallback,
    )
