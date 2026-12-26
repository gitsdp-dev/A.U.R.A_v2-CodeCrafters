from __future__ import annotations

import math
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import requests
from requests.adapters import HTTPAdapter

_COORDINATES = re.compile(
    r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$"
)

_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_GEOCODE_TIMEOUT = (3.0, 5.0)
_CACHE_MAX_ENTRIES = 128
_CACHE_HIT_TTL_S = 1800.0
_CACHE_MISS_TTL_S = 60.0

_COUNTRY_ALIASES = {
    "uk": "united kingdom",
    "u.k.": "united kingdom",
    "gb": "united kingdom",
    "england": "united kingdom",
    "usa": "united states",
    "u.s.a.": "united states",
    "us": "united states",
    "u.s.": "united states",
    "america": "united states",
    "uae": "united arab emirates",
    "u.a.e.": "united arab emirates",
}

_SESSION_LOCK = threading.Lock()
_SESSION: requests.Session | None = None
_CACHE_LOCK = threading.Lock()
_GEOCODE_CACHE: OrderedDict[str, tuple[float, int, list[dict]]] = OrderedDict()


def _get_session() -> requests.Session:
    """Return a shared keep-alive HTTP session for geocoding requests."""
    global _SESSION
    if _SESSION is not None:
        return _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=1)
            session.mount("https://", adapter)
            session.headers.update({"Accept": "application/json", "User-Agent": "AURA-OSIRIS/2.0"})
            _SESSION = session
    return _SESSION


def clear_geocode_cache() -> None:
    """Clear the in-memory geocoding TTL cache."""
    with _CACHE_LOCK:
        _GEOCODE_CACHE.clear()


def _normalize_query(place: str) -> str:
    return " ".join(str(place or "").strip().split())


def _cache_get(norm_key: str, count: int) -> list[dict] | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _GEOCODE_CACHE.get(norm_key)
        if entry is None:
            return None
        expires_at, fetched_count, items = entry
        if now >= expires_at:
            _GEOCODE_CACHE.pop(norm_key, None)
            return None
        if items and fetched_count < count:
            return None
        _GEOCODE_CACHE.move_to_end(norm_key)
        return [dict(c) for c in items[:count]]


def _cache_put(norm_key: str, fetched_count: int, items: list[dict]) -> None:
    ttl = _CACHE_HIT_TTL_S if items else _CACHE_MISS_TTL_S
    expires_at = time.monotonic() + ttl
    stored = [dict(c) for c in items]
    with _CACHE_LOCK:
        _GEOCODE_CACHE[norm_key] = (expires_at, fetched_count, stored)
        _GEOCODE_CACHE.move_to_end(norm_key)
        while len(_GEOCODE_CACHE) > _CACHE_MAX_ENTRIES:
            _GEOCODE_CACHE.popitem(last=False)


def _expand_aliases(text: str) -> str:
    tokens = [tok.strip(".,;") for tok in text.lower().split()]
    expanded = [_COUNTRY_ALIASES.get(tok, tok) for tok in tokens if tok]
    return " ".join(expanded)


def _query_matches_qualifier(norm_query: str, cand: dict) -> bool:
    """Return True when a comma-less query explicitly specifies a candidate's region/country."""
    name = " ".join(str(cand.get("name") or "").lower().split())
    if not name or not norm_query.startswith(name + " "):
        return False
    remainder = _expand_aliases(norm_query[len(name):].strip())
    if not remainder:
        return False
    admin1 = " ".join(str(cand.get("admin1") or "").lower().split())
    country = " ".join(str(cand.get("country") or "").lower().split())
    return bool(
        (admin1 and (remainder == admin1 or remainder in admin1 or admin1 in remainder))
        or (country and (remainder == country or remainder in country or country in remainder))
    )


def search_places(place: str, count: int = 5) -> list[dict]:
    """Return normalized WGS84 geocoding candidates with keep-alive pooling and TTL cache."""
    query = _normalize_query(place)
    if not query:
        return []
    match = _COORDINATES.match(query)
    if match:
        latitude, longitude = map(float, match.groups())
        if -90 <= latitude <= 90 and -180 <= longitude <= 180:
            return [{
                "name": query,
                "display_name": query,
                "admin1": "",
                "country": "",
                "latitude": latitude,
                "longitude": longitude,
                "population": 0,
                "feature_code": "COORD",
            }]

    bounded_count = max(1, min(10, int(count)))
    cache_key = query.lower()
    cached = _cache_get(cache_key, bounded_count)
    if cached is not None:
        return cached

    # Open-Meteo geocoder works best when we drop commas or normalize aliases cleanly
    response = _get_session().get(
        _GEOCODE_URL,
        params={"name": query, "count": bounded_count, "language": "en", "format": "json"},
        timeout=_GEOCODE_TIMEOUT,
    )
    response.raise_for_status()
    results = response.json().get("results") or []
    candidates: list[dict] = []
    for result in results:
        if not isinstance(result, dict):
            continue
        admin1 = str(result.get("admin1") or "").strip()
        country = str(result.get("country") or "").strip()
        name = str(result.get("name") or "").strip()
        display_name = ", ".join(part for part in (name, admin1, country) if part)
        candidates.append({
            "name": name,
            "display_name": display_name or name,
            "admin1": admin1,
            "country": country,
            "latitude": float(result["latitude"]),
            "longitude": float(result["longitude"]),
            "population": int(result.get("population") or 0),
            "feature_code": str(result.get("feature_code") or "").strip(),
        })
    _cache_put(cache_key, bounded_count, candidates)
    return candidates


def is_ambiguous_candidates(query: str, candidates: list[dict]) -> tuple[bool, list[dict]]:
    """Determine whether a place query needs user clarification rather than guessing.

    Returns (is_ambiguous, top_distinct_candidates). Queries with explicit
    region/country qualifiers (e.g. 'Springfield, Illinois', 'Springfield Illinois',
    'London UK') or a clearly dominant global location (e.g. 'London' or 'Paris')
    are not flagged.
    """
    if len(candidates) < 2:
        return False, candidates
    if "," in (query or ""):
        return False, candidates

    norm_query = " ".join(str(query or "").lower().split())
    # If the user already included a region/country qualifier without a comma, honor it.
    qualified = [c for c in candidates if _query_matches_qualifier(norm_query, c)]
    if len(qualified) == 1:
        ordered = qualified + [c for c in candidates if c is not qualified[0]]
        return False, ordered

    exact = [
        c for c in candidates
        if " ".join(str(c.get("name") or "").lower().split()) == norm_query
    ]
    pool = exact if len(exact) >= 2 else candidates
    if len(pool) < 2:
        return False, candidates

    # Deduplicate by (admin1, country) so multiple features in one city don't trigger ambiguity.
    distinct: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for cand in pool:
        key = (
            str(cand.get("admin1") or "").lower(),
            str(cand.get("country") or "").lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        distinct.append(cand)
    if len(distinct) < 2:
        return False, candidates

    # Sort by population descending when available.
    ranked = sorted(distinct, key=lambda c: int(c.get("population") or 0), reverse=True)
    top_pop = int(ranked[0].get("population") or 0)
    second_pop = int(ranked[1].get("population") or 0)
    top_code = str(ranked[0].get("feature_code") or "").upper()

    # Clear global capital / dominant metropolis check (e.g. London ~9M vs Ontario ~420k).
    if top_code == "PPLC" and (second_pop == 0 or top_pop >= second_pop * 4):
        return False, ranked
    if top_pop > 0 and second_pop > 0 and top_pop >= second_pop * 8:
        return False, ranked
    if top_pop >= 1_000_000 and second_pop < top_pop * 0.25:
        return False, ranked
    # Two+ comparable places sharing the exact name (e.g. Springfield IL / MO / MA).
    return True, ranked[:5]


def geocode_place(place: str) -> tuple[str, float, float]:
    """Return a display name and WGS84 latitude/longitude for a place (cached)."""
    candidates = search_places(place, count=1)
    if not candidates:
        raise ValueError(f"Could not find “{place}”.")
    top = candidates[0]
    name = str(top.get("display_name") or top.get("name") or place.strip())
    return name, float(top["latitude"]), float(top["longitude"])


def great_circle_km(origin: tuple[float, float],
                    destination: tuple[float, float]) -> float:
    """Calculate the great-circle distance between (lat, lon) coordinates."""
    lat1, lon1 = map(math.radians, origin)
    lat2, lon2 = map(math.radians, destination)
    delta_lat = lat2 - lat1
    delta_lon = lon2 - lon1
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    haversine = min(1.0, max(0.0, haversine))
    return 6371.0088 * 2 * math.atan2(
        math.sqrt(haversine), math.sqrt(1 - haversine)
    )


def route_summary(origin: str, destination: str) -> str:
    """Produce a spoken-summary distance and broad mode estimates (parallel geocode)."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_from = pool.submit(geocode_place, origin)
        f_to = pool.submit(geocode_place, destination)
        from_name, from_lat, from_lon = f_from.result()
        to_name, to_lat, to_lon = f_to.result()
    distance = great_circle_km((from_lat, from_lon), (to_lat, to_lon))
    lines = [
        f"{from_name} to {to_name}: about {distance:,.0f} km straight-line "
        f"({distance / 0.621371:,.0f} miles)."
    ]
    if distance >= 150:
        flight_hours = max(1.0, distance / 800 + 0.5)
        lines.append(f"Estimated flight time: about {flight_hours:.1f} hours.")
    else:
        lines.append("A flight is unlikely to be a practical option for this distance.")
    lines.append(
        "The map shows available road routing when the routing service can "
        "find a connected route; travel times are estimates, not schedules."
    )
    return " ".join(lines)
