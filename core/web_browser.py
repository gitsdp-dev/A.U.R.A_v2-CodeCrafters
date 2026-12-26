"""Helpers for opening web pages and searches in A.U.R.A.'s built-in browser
first, with silent fallback to the system default browser when embedded
browser dependencies are unavailable.
"""

from __future__ import annotations

import re
import webbrowser
from typing import Callable
from urllib.parse import quote_plus, urlsplit

SEARCH_ENGINE_URLS: dict[str, str] = {
    "google": "https://www.google.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "bing": "https://www.bing.com/search?q={q}",
    "duckduckgo": "https://duckduckgo.com/?q={q}",
    "yandex": "https://yandex.com/search/?text={q}",
}

_VIDEO_QUERY_RE = re.compile(
    r"\b(?:videos?|youtube|you\s+tube|live\s+now|livestream|live\s+stream|"
    r"watch\s+live|live\s+video|shorts?|clips?|trailers?)\b",
    re.IGNORECASE,
)

_EXPLICIT_EXTERNAL_BROWSER_RE = re.compile(
    r"\b(?:in|on|using|with)\s+(?:google\s+)?(?:chrome|edge|ms\s*edge|firefox|"
    r"brave|opera(?:\s*gx)?|vivaldi|safari)\b",
    re.IGNORECASE,
)

_DIRECT_SEARCH_RE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)\s+(?:aura|ora|aurora|a\.?u\.?r\.?a\.?)[, ]+)?"
    r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(?:search(?:\s+the\s+web)?(?:\s+for)?|look\s+up|google)\s+"
    r"(?P<q>.+?)\s*[.!?]*$",
    re.IGNORECASE,
)

_ON_SITE_SUFFIX_RE = re.compile(
    r"^(?P<q>.+?)\s+(?:on|in|at)\s+(?P<site>youtube|you\s+tube|google|bing|duckduckgo|yandex)\s*$",
    re.IGNORECASE,
)


def infer_search_engine(query: str, engine: str | None = None) -> str:
    """Pick the best search engine for *query*.

    Explicit non-default engines are respected. When *engine* is empty or None,
    queries clearly asking for videos or live streams route directly to YouTube
    so A.U.R.A.'s built-in browser opens playable results immediately.
    """
    explicit = (engine or "").strip().lower()
    if explicit and explicit != "auto":
        return explicit if explicit in SEARCH_ENGINE_URLS else "google"
    if _VIDEO_QUERY_RE.search(query or ""):
        return "youtube"
    return "google"


def parse_direct_search_command(text: str) -> tuple[str, str] | None:
    """Parse a plain search request (without requiring 'in you') for proactive
    in-app browser opening.

    Returns ``(query, engine)`` or ``None`` if the request is not a plain
    search or explicitly asks for an external browser.
    """
    raw = (text or "").strip()
    if not raw or len(raw) < 6:
        return None
    if _EXPLICIT_EXTERNAL_BROWSER_RE.search(raw):
        return None
    # Skip compound multi-step commands so orchestrator/LLM handle them cleanly.
    if re.search(
        r"\b(?:and\s+then|and\s+also|after\s+that|meanwhile|compare|"
        r"and\s+(?:check|open|play|send|create|tell|list|show|remind|schedule|run|find|read|summarize))\b",
        raw,
        re.I,
    ):
        return None
    match = _DIRECT_SEARCH_RE.match(raw)
    if not match:
        return None
    query = match.group("q").strip(" \t\r\n.,!?;:\"'")
    if not query or query.lower() in {"it", "this", "that", "something", "anything"}:
        return None
    # Strip trailing in-app location phrase if present.
    query = re.sub(
        r"\s+(?:in|inside|on|using)\s+(?:you(?:rself)?|a\.?u\.?r\.?a\.?|your\s+(?:own\s+)?browser|here)\s*$",
        "",
        query,
        flags=re.IGNORECASE,
    ).strip()
    if not query:
        return None
    site_match = _ON_SITE_SUFFIX_RE.match(query)
    if site_match:
        q_clean = site_match.group("q").strip()
        site = site_match.group("site").lower().replace("you tube", "youtube")
        if q_clean:
            return q_clean, site
    return query, infer_search_engine(query, None)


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

    eng = infer_search_engine(cleaned_query, engine)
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
