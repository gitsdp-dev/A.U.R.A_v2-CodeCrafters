from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import ui
from actions import browser_control, open_app, weather_report, web_search, youtube_video
from core import web_browser


class _DummyPlayer:
    def __init__(self, *, in_app_available: bool = True):
        self.available = in_app_available
        self.opened: list[str] = []
        self.searched: list[tuple[str, str]] = []
        self.logs: list[str] = []
        self.closed = False

    def can_use_in_app_browser(self) -> bool:
        return self.available

    def open_in_browser(self, target: str) -> bool:
        if not self.available:
            return False
        self.opened.append(target)
        return True

    def search_in_browser(self, query: str, site: str = "google") -> bool:
        if not self.available:
            return False
        self.searched.append((query, site))
        return True

    def close_browser(self) -> None:
        self.closed = True

    def write_log(self, msg: str) -> None:
        self.logs.append(msg)


def test_core_helper_prefers_in_app_browser_when_available():
    player = _DummyPlayer(in_app_available=True)
    with patch("core.web_browser.webbrowser.open") as sys_open:
        mode = web_browser.open_url_prefer_in_app("https://example.com", player=player)
        search_mode = web_browser.search_prefer_in_app("today's news", engine="google", player=player)

    assert mode == "in_app"
    assert search_mode == "in_app"
    assert player.opened == ["https://example.com"]
    assert player.searched == [("today's news", "google")]
    sys_open.assert_not_called()


def test_core_helper_falls_back_silently_to_system_browser_when_unavailable():
    player = _DummyPlayer(in_app_available=False)
    with patch("core.web_browser.webbrowser.open", return_value=True) as sys_open:
        mode = web_browser.open_url_prefer_in_app("https://example.com", player=player)
        search_mode = web_browser.search_prefer_in_app("today's news", engine="google", player=player)

    assert mode == "system"
    assert search_mode == "system"
    assert player.opened == []
    assert player.searched == []
    assert sys_open.call_count == 2
    sys_open.assert_any_call("https://example.com", new=2)
    sys_open.assert_any_call("https://www.google.com/search?q=today%27s+news", new=2)


def test_browser_control_uses_in_app_browser_first_and_falls_back_when_missing():
    in_app_player = _DummyPlayer(in_app_available=True)
    with patch("actions.browser_control._open_native") as native_open:
        r1 = browser_control.browser_control({"action": "go_to", "url": "youtube.com"}, player=in_app_player)
        r2 = browser_control.browser_control({"action": "search", "query": "python 3.13"}, player=in_app_player)

    assert "AURA browser" in r1
    assert "AURA browser" in r2
    assert in_app_player.opened == ["youtube.com"]
    assert in_app_player.searched == [("python 3.13", "google")]
    native_open.assert_not_called()

    no_lib_player = _DummyPlayer(in_app_available=False)
    with patch("actions.browser_control._open_native", return_value="Opened in your default browser: https://youtube.com") as native_open:
        r3 = browser_control.browser_control({"action": "go_to", "url": "youtube.com"}, player=no_lib_player)

    assert r3.startswith("Opened in your default browser:")
    native_open.assert_called_once_with("https://youtube.com", None)


def test_browser_control_explicit_external_browser_uses_native_and_close_closes_in_app():
    player = _DummyPlayer(in_app_available=True)
    with patch("actions.browser_control._open_native", return_value="Opened in firefox: https://example.com") as native_open:
        res = browser_control.browser_control(
            {"action": "go_to", "url": "https://example.com", "browser": "firefox"},
            player=player,
        )
    assert res == "Opened in firefox: https://example.com"
    native_open.assert_called_once_with("https://example.com", "firefox")

    close_res = browser_control.browser_control({"action": "close"}, player=player)
    assert close_res == "AURA browser closed."
    assert player.closed is True


def test_open_app_opens_websites_and_web_services_in_app_first():
    player = _DummyPlayer(in_app_available=True)
    with patch("actions.open_app.webbrowser.open") as sys_open:
        r1 = open_app.open_app({"app_name": "example.com/path"}, player=player)
        r2 = open_app.open_app({"app_name": "youtube"}, player=player)

    assert r1 == "Opened website https://example.com/path in AURA browser."
    assert r2 == "Opened website https://www.youtube.com in AURA browser."
    assert player.opened == ["https://example.com/path", "https://www.youtube.com"]
    sys_open.assert_not_called()


def test_open_app_falls_back_to_system_browser_when_libs_missing():
    player = _DummyPlayer(in_app_available=False)
    with patch("actions.open_app.webbrowser.open", return_value=True) as sys_open:
        res = open_app.open_app({"app_name": "github"}, player=player)

    assert res == "Opened website https://github.com."
    sys_open.assert_called_once_with("https://github.com", new=2)


def test_web_search_opens_in_app_browser_when_player_present():
    player = _DummyPlayer(in_app_available=True)
    with patch("actions.web_search._search", return_value="Mocked summary") as do_search:
        res = web_search.web_search({"query": "today's news"}, player=player)

    assert res == "Mocked summary"
    do_search.assert_called_once_with("today's news")
    assert player.searched == [("today's news", "google")]


def test_weather_and_youtube_prefer_in_app_and_fallback_silently():
    in_app_player = _DummyPlayer(in_app_available=True)
    with patch("actions.weather_report.webbrowser.open") as sys_open:
        w_res = weather_report.weather_action({"city": "Delhi"}, player=in_app_player)
    assert "Delhi" in w_res
    assert in_app_player.opened == ["https://www.google.com/search?q=weather+in+Delhi+today"]
    sys_open.assert_not_called()

    no_lib_player = _DummyPlayer(in_app_available=False)
    with patch("actions.youtube_video._scrape_first_video_url", return_value="https://www.youtube.com/watch?v=dQw4w9WgXcQ"), \
         patch("actions.youtube_video._open_url_system", return_value=True) as yt_sys:
        y_res = youtube_video.youtube_video({"action": "play", "query": "test song"}, player=no_lib_player)
    assert y_res == "Playing: test song"
    yt_sys.assert_called_once_with("https://www.youtube.com/watch?v=dQw4w9WgXcQ")


def test_ui_open_in_falls_back_silently_without_error_log_when_libs_missing(monkeypatch):
    logs: list[str] = []
    monkeypatch.setattr(ui, "HAVE_WEB", False)
    monkeypatch.setattr(ui, "_edge_available", lambda: False)

    fake_win = SimpleNamespace(
        _edge_broken=False,
        _browser_win=None,
        _edge_win=None,
        _log=SimpleNamespace(append_log=logs.append),
    )
    fake_win._has_in_app_browser = lambda: ui.MainWindow._has_in_app_browser(fake_win)
    fake_win._ensure_browser = lambda backend="qt": ui.MainWindow._ensure_browser(fake_win, backend)

    ui._install_browser_guard()
    ui._arm_browser_guard(10.0)
    try:
        with patch("ui.webbrowser.open", return_value=True) as sys_open:
            ui.MainWindow._open_in(fake_win, "qt", "https://www.google.com/search?q=news", "", "news")
    finally:
        ui._arm_browser_guard(0.0)

    assert logs == []
    sys_open.assert_called_once_with("https://www.google.com/search?q=news", new=2)


def test_aura_ui_browser_methods_report_availability(monkeypatch):
    emitted: list[tuple] = []
    fake_sig = SimpleNamespace(emit=lambda *a: emitted.append(a))
    fake_win = SimpleNamespace(
        _ready=True,
        _edge_broken=False,
        _browser_cmd_sig=fake_sig,
    )
    fake_win._has_in_app_browser = lambda: ui.MainWindow._has_in_app_browser(fake_win)

    aura_ui = ui.AuraUI.__new__(ui.AuraUI)
    aura_ui._win = fake_win

    monkeypatch.setattr(ui, "HAVE_WEB", True)
    assert aura_ui.can_use_in_app_browser() is True
    assert aura_ui.open_in_browser("youtube") is True
    assert aura_ui.search_in_browser("today's news", "google") is True
    assert len(emitted) == 2

    emitted.clear()
    monkeypatch.setattr(ui, "HAVE_WEB", False)
    monkeypatch.setattr(ui, "_edge_available", lambda: False)
    assert aura_ui.can_use_in_app_browser() is False
    assert aura_ui.open_in_browser("youtube") is False
    assert aura_ui.search_in_browser("today's news", "google") is False
    assert emitted == []
