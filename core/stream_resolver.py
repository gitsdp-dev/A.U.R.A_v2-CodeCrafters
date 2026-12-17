"""Stream URL detection and yt-dlp HLS extraction for native Qt Multimedia playback."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import ParseResult, parse_qs, urlparse
import re


_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
})

_DIRECT_STREAM_EXTS = (".m3u8", ".mpd", ".mp4", ".webm", ".ts", ".m4v", ".mov")

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

_TWITCH_RESERVED = frozenset({
    "", "directory", "downloads", "jobs", "p", "payments", "search",
    "settings", "store", "subscriptions", "turbo", "wallet",
})
_KICK_RESERVED = frozenset({"", "browse", "categories", "following", "search"})


@dataclass(frozen=True)
class StreamInfo:
    """Resolved native playback streams returned by yt-dlp or direct URLs."""

    source_url: str
    video_url: str
    audio_url: str = ""
    title: str = ""
    channel: str = ""
    is_live: bool = False
    protocol: str = ""

    @property
    def is_split(self) -> bool:
        return bool(self.audio_url)


def _normalized_host(url: str) -> tuple[str, ParseResult]:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    return host, parsed


def is_direct_media_url(url: str) -> bool:
    """Return True for direct HLS/DASH/video stream URLs."""
    host, parsed = _normalized_host(url)
    if parsed.scheme.lower() not in ("http", "https") or not host:
        return False
    path = (parsed.path or "").lower()
    return path.endswith(_DIRECT_STREAM_EXTS)


def is_stream_url(url: str) -> bool:
    """Return True when `url` targets a playable video or live stream page."""
    text = (url or "").strip()
    if not text:
        return False
    if is_direct_media_url(text):
        return True

    host, parsed = _normalized_host(text)
    if parsed.scheme.lower() not in ("http", "https") or not host:
        return False

    path = parsed.path or ""
    parts = [p for p in path.split("/") if p]

    if host in ("youtu.be", "www.youtu.be"):
        return bool(parts and _YOUTUBE_ID_RE.match(parts[0]))

    if host in _YOUTUBE_HOSTS:
        if not parts:
            return False
        head = parts[0].lower()
        if head == "watch":
            qs = parse_qs(parsed.query)
            v_vals = qs.get("v") or []
            return bool(v_vals and v_vals[0].strip())
        if head in ("live", "embed", "shorts") and len(parts) >= 2:
            return bool(_YOUTUBE_ID_RE.match(parts[1]))
        if path.lower().rstrip("/").endswith("/live"):
            if head.startswith("@") or (head in ("channel", "c", "user") and len(parts) >= 3):
                return True
        return False

    if host in ("twitch.tv", "www.twitch.tv", "m.twitch.tv"):
        if not parts:
            return False
        if parts[0].lower() == "videos" and len(parts) >= 2:
            return parts[1].isdigit()
        return parts[0].lower() not in _TWITCH_RESERVED

    if host in ("kick.com", "www.kick.com"):
        return bool(parts and parts[0].lower() not in _KICK_RESERVED)

    if host in ("vimeo.com", "www.vimeo.com", "player.vimeo.com"):
        return any(p.isdigit() for p in parts)

    return False


def build_format_selector(max_height: int = 720) -> str:
    """Prefer lightweight HLS streams capped at `max_height` for CPU decoding."""
    cap = max(240, int(max_height))
    return (
        f"best[protocol*=m3u8][height<={cap}]"
        f"/bestvideo[protocol*=m3u8][height<={cap}]+bestaudio[protocol*=m3u8]"
        "/best[protocol*=m3u8]"
        "/bestvideo[protocol*=m3u8]+bestaudio[protocol*=m3u8]"
        f"/best[height<={cap}][vcodec!=none][acodec!=none]"
        f"/bestvideo[height<={cap}]+bestaudio"
        "/best"
    )


def _select_from_requested_formats(formats: list[dict]) -> tuple[str, str, str]:
    video_url = ""
    audio_url = ""
    protocols: list[str] = []

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        fmt_url = (fmt.get("url") or "").strip()
        if not fmt_url:
            continue
        vcodec = str(fmt.get("vcodec") or "").lower()
        acodec = str(fmt.get("acodec") or "").lower()
        proto = str(fmt.get("protocol") or "")

        if vcodec != "none" and not video_url:
            video_url = fmt_url
            if proto:
                protocols.append(proto)
        elif (vcodec == "none" or acodec != "none") and not audio_url:
            audio_url = fmt_url
            if proto:
                protocols.append(proto)

    if not video_url and audio_url:
        # Audio-only fallback if no video track was returned.
        return audio_url, "", "+".join(protocols)
    return video_url, audio_url, "+".join(protocols)


def _unwrap_entry(info: dict) -> dict:
    current = info
    seen = 0
    while isinstance(current, dict) and "entries" in current and seen < 3:
        seen += 1
        entries = [e for e in (current.get("entries") or []) if isinstance(e, dict)]
        if not entries:
            break
        current = entries[0]
    return current


def extract_stream_urls(url: str, *, max_height: int = 720, timeout: int = 15) -> StreamInfo:
    """Resolve `url` to direct HLS/media stream URLs using yt-dlp."""
    target = (url or "").strip()
    if not target:
        raise ValueError("A stream URL is required.")

    if is_direct_media_url(target):
        parsed = urlparse(target)
        leaf = (parsed.path.rsplit("/", 1)[-1] or parsed.netloc or "LIVE STREAM")
        return StreamInfo(
            source_url=target,
            video_url=target,
            title=leaf,
            is_live=parsed.path.lower().endswith((".m3u8", ".mpd")),
            protocol="direct",
        )

    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError(
            "yt-dlp is required for native stream playback (pip install yt-dlp)."
        ) from exc

    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "format": build_format_selector(max_height=max_height),
        "socket_timeout": max(5, int(timeout)),
    }

    with yt_dlp.YoutubeDL(options) as downloader:
        raw_info = downloader.extract_info(target, download=False)

    if not isinstance(raw_info, dict):
        raise RuntimeError("yt-dlp returned no stream information.")

    info = _unwrap_entry(raw_info)
    title = str(info.get("title") or "").strip()
    channel = str(info.get("channel") or info.get("uploader") or "").strip()
    is_live = bool(info.get("is_live"))

    requested = info.get("requested_formats")
    if isinstance(requested, list) and requested:
        video_url, audio_url, proto = _select_from_requested_formats(requested)
        if video_url:
            return StreamInfo(
                source_url=target,
                video_url=video_url,
                audio_url=audio_url,
                title=title,
                channel=channel,
                is_live=is_live,
                protocol=proto or str(info.get("protocol") or ""),
            )

    direct_url = str(info.get("url") or "").strip()
    if direct_url:
        return StreamInfo(
            source_url=target,
            video_url=direct_url,
            audio_url="",
            title=title,
            channel=channel,
            is_live=is_live,
            protocol=str(info.get("protocol") or ""),
        )

    # Last-resort scan of available formats preferring m3u8/mp4.
    formats = info.get("formats") or []
    hls_video = [
        f for f in formats
        if isinstance(f, dict)
        and f.get("url")
        and "m3u8" in str(f.get("protocol") or "").lower()
        and str(f.get("vcodec") or "").lower() != "none"
    ]
    if hls_video:
        chosen = hls_video[-1]
        hls_audio = [
            f for f in formats
            if isinstance(f, dict)
            and f.get("url")
            and "m3u8" in str(f.get("protocol") or "").lower()
            and str(f.get("vcodec") or "").lower() == "none"
        ]
        a_url = str(hls_audio[-1]["url"]) if (chosen.get("acodec") in (None, "none") and hls_audio) else ""
        return StreamInfo(
            source_url=target,
            video_url=str(chosen["url"]),
            audio_url=a_url,
            title=title,
            channel=channel,
            is_live=is_live,
            protocol=str(chosen.get("protocol") or "m3u8"),
        )

    raise RuntimeError("No playable HLS or video stream URL was found.")
