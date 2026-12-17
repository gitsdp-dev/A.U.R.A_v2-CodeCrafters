import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QUrl
from PyQt6.QtWidgets import QApplication, QMainWindow

from core import stream_resolver
from earth.earth_widget import EarthWidget
import ui

_APP = QApplication.instance() or QApplication([])


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=IimtbuqYIE8",
        "https://youtu.be/IimtbuqYIE8",
        "https://www.youtube.com/live/IimtbuqYIE8",
        "https://www.youtube.com/embed/IimtbuqYIE8",
        "https://www.youtube.com/@NHKWORLDJAPAN/live",
        "https://www.youtube.com/channel/UCQfwfsi5VrQ8yKZ-UWmAEFg/live",
        "https://cdn.example.com/live/feed/index.m3u8?token=abc",
        "https://www.twitch.tv/nasa",
    ],
)
def test_is_stream_url_matches_live_feeds(url):
    assert stream_resolver.is_stream_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://osirisai.live/",
        "https://www.youtube.com/",
        "https://www.youtube.com/results?search_query=news",
        "https://www.twitch.tv/directory",
        "https://en.wikipedia.org/wiki/Tokyo",
    ],
)
def test_is_stream_url_ignores_non_stream_pages(url):
    assert not stream_resolver.is_stream_url(url)


def test_extract_stream_urls_handles_direct_hls():
    url = "https://stream.example.com/nhk/playlist.m3u8"
    info = stream_resolver.extract_stream_urls(url)
    assert info.video_url == url
    assert info.audio_url == ""
    assert info.is_live is True
    assert info.protocol == "direct"


def test_extract_stream_urls_separates_split_youtube_hls(monkeypatch):
    captured_opts = {}

    class _FakeYDL:
        def __init__(self, opts):
            captured_opts.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def extract_info(self, target, download=False):
            assert download is False
            assert target == "https://www.youtube.com/watch?v=IimtbuqYIE8"
            return {
                "title": "LIVE: NHK WORLD-JAPAN News",
                "channel": "NHK WORLD-JAPAN",
                "is_live": True,
                # Put audio first to verify role assignment uses vcodec/acodec, not order.
                "requested_formats": [
                    {
                        "format_id": "234",
                        "vcodec": "none",
                        "acodec": None,
                        "protocol": "m3u8_native",
                        "url": "https://manifest.example.com/audio.m3u8",
                    },
                    {
                        "format_id": "232",
                        "vcodec": "avc1.4D401F",
                        "acodec": "none",
                        "protocol": "m3u8_native",
                        "url": "https://manifest.example.com/video.m3u8",
                    },
                ],
            }

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=_FakeYDL))

    info = stream_resolver.extract_stream_urls("https://www.youtube.com/watch?v=IimtbuqYIE8")
    assert info.title == "LIVE: NHK WORLD-JAPAN News"
    assert info.channel == "NHK WORLD-JAPAN"
    assert info.is_live is True
    assert info.is_split is True
    assert info.video_url == "https://manifest.example.com/video.m3u8"
    assert info.audio_url == "https://manifest.example.com/audio.m3u8"
    assert "m3u8" in captured_opts["format"]


def test_extract_stream_urls_unwraps_single_muxed_playlist_entry(monkeypatch):
    class _FakeYDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def extract_info(self, _target, download=False):
            return {
                "entries": [
                    {
                        "title": "Muxed Live",
                        "is_live": True,
                        "protocol": "m3u8",
                        "url": "https://cdn.example.com/master.m3u8",
                    }
                ]
            }

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=_FakeYDL))

    info = stream_resolver.extract_stream_urls("https://www.twitch.tv/nasa")
    assert info.title == "Muxed Live"
    assert info.video_url == "https://cdn.example.com/master.m3u8"
    assert info.audio_url == ""
    assert info.is_split is False


def test_earth_widget_routes_stream_urls_to_native_player_instead_of_browser():
    stream_calls = []
    browser_calls = []

    class _Sig:
        def __init__(self, bucket):
            self._bucket = bucket

        def emit(self, *args):
            self._bucket.append(args)

    fake_win = SimpleNamespace(
        _stream_cmd_sig=_Sig(stream_calls),
        _browser_cmd_sig=_Sig(browser_calls),
    )
    fake_earth = SimpleNamespace(window=lambda: fake_win)

    EarthWidget._open_external_in_aura(
        fake_earth, QUrl("https://www.youtube.com/watch?v=IimtbuqYIE8")
    )
    assert stream_calls == [
        ("open", "https://www.youtube.com/watch?v=IimtbuqYIE8", "www.youtube.com")
    ]
    assert browser_calls == []

    EarthWidget._open_external_in_aura(fake_earth, QUrl("https://example.com/report"))
    assert browser_calls == [("open", "https://example.com/report", "", "example.com")]


def test_native_stream_window_handles_split_resolution_mute_and_error(monkeypatch):
    main = QMainWindow()
    win = ui.NativeStreamWindow(main)

    class _FakePlayer:
        def __init__(self):
            self.source = None
            self.played = False
            self.stopped = False

        def setSource(self, url):
            self.source = url.toString()

        def play(self):
            self.played = True

        def stop(self):
            self.stopped = True

    fake_v = _FakePlayer()
    fake_a = _FakePlayer()
    win._player = fake_v
    win._audio_player = fake_a

    audible_events = []
    win.audible_changed.connect(audible_events.append)

    win._source_url = "https://www.youtube.com/watch?v=IimtbuqYIE8"
    win._request_id = 5
    win._on_resolved(
        5,
        stream_resolver.StreamInfo(
            source_url="https://www.youtube.com/watch?v=IimtbuqYIE8",
            video_url="https://manifest.example.com/v.m3u8",
            audio_url="https://manifest.example.com/a.m3u8",
            title="LIVE: NHK WORLD-JAPAN News",
            is_live=True,
            protocol="m3u8_native+m3u8_native",
        ),
    )

    assert fake_v.source == "https://manifest.example.com/v.m3u8"
    assert fake_a.source == "https://manifest.example.com/a.m3u8"
    assert fake_v.played is True
    assert fake_a.played is True
    assert win._live_badge.text() == "LIVE · HLS"

    win._playing = True
    win.toggle_mute()
    assert win._muted is True
    assert win._split_audio_out.isMuted() is True
    assert audible_events[-1] is False

    win.toggle_mute()
    assert win._muted is False
    assert win._split_audio_out.isMuted() is False
    assert audible_events[-1] is True

    win._on_resolve_failed(5, "Network timeout")
    assert not win._overlay.isHidden()
    assert not win._ov_retry.isHidden()
    assert not win._ov_browser.isHidden()

    win.shutdown()
    main.close()
