import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QUrl, pyqtSignal
from PyQt6.QtWebEngineCore import QWebEnginePage
from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget

from earth.earth_widget import EarthWidget

_APP = QApplication.instance() or QApplication(sys.argv or ["pytest"])


class _CompactPanelProbe(QWidget):
    _position_compact = EarthWidget._position_compact
    move_clamped = EarthWidget.move_clamped


class _FakeMainWindow(QMainWindow):
    _stream_cmd_sig = pyqtSignal(str, str, str)
    _browser_cmd_sig = pyqtSignal(str, str, str, str)


def _pump_until(predicate, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _APP.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _make_loaded_earth_widget(monkeypatch=None):
    main = _FakeMainWindow()
    stream_calls = []
    browser_calls = []
    main._stream_cmd_sig.connect(lambda *args: stream_calls.append(args))
    main._browser_cmd_sig.connect(lambda *args: browser_calls.append(args))

    if monkeypatch is not None:
        from PyQt6.QtWebEngineCore import QWebEngineProfile
        monkeypatch.setattr(
            EarthWidget,
            "_create_profile",
            lambda self: QWebEngineProfile(self),
        )

    widget = EarthWidget(main)
    widget._started = True
    widget._check_http_status = lambda: widget._overlay.hide()
    widget._probe_webgl = lambda: None

    load_site_calls = []
    widget._load_site = lambda: load_site_calls.append(True)

    orig_accept = widget._page.acceptNavigationRequest

    def _allow_initial_html(url, navigation_type, is_main_frame):
        if url.scheme().lower() == "data":
            return True
        return orig_accept(url, navigation_type, is_main_frame)

    widget._page.acceptNavigationRequest = _allow_initial_html
    main.show()
    widget.show()
    widget._view.setHtml(
        "<html><body>"
        "<a id='same' href='https://www.youtube.com/watch?v=IimtbuqYIE8'>same</a>"
        "<a id='blank' target='_blank' href='https://www.youtube.com/watch?v=abc123def45'>blank</a>"
        "<script>window._osirisState = 'active';</script>"
        "</body></html>",
        QUrl("https://osirisai.live/"),
    )
    assert _pump_until(lambda: widget._loaded_once and not widget._overlay.isVisible())
    widget._page.acceptNavigationRequest = orig_accept
    load_site_calls.clear()
    return main, widget, stream_calls, browser_calls, load_site_calls


def test_site_domain_check_rejects_lookalike_hosts():
    assert EarthWidget._is_site_url(QUrl("https://osirisai.live"))
    assert EarthWidget._is_site_url(QUrl("https://tiles.osirisai.live"))
    assert not EarthWidget._is_site_url(QUrl("https://osirisai.live.example.org"))
    assert not EarthWidget._is_site_url(QUrl("https://notosirisai.live"))


def test_common_load_errors_get_human_readable_messages():
    assert "internet connection" in EarthWidget._human_error(
        "ERR_NAME_NOT_RESOLVED"
    )
    assert "secure connection" in EarthWidget._human_error("TLS certificate error")


def test_compact_panel_aligns_to_room_watch_without_clipping():
    parent = QWidget()
    parent.resize(1080, 700)
    room = QWidget(parent)
    room.setObjectName("RoomWatchBox")
    room.setGeometry(824, 64, 240, 200)
    parent.show()
    room.show()
    _APP.processEvents()

    panel = _CompactPanelProbe(parent)
    panel.resize(*EarthWidget._MIN_SIZE)
    panel._position_compact()

    assert panel.x() + panel.width() == room.x() + room.width()
    assert panel.x() >= 0
    assert panel.x() + panel.width() <= parent.width()

    panel.close()
    parent.close()


def test_earth_widget_hud_frame_mask_and_maximize(monkeypatch):
    main, widget, _stream_calls, _browser_calls, _load_site_calls = _make_loaded_earth_widget(monkeypatch)
    try:
        main.resize(1280, 800)
        _APP.processEvents()

        # Compact mode applies chamfered mask and paints the HUD frame cleanly.
        assert not widget._maximized
        assert not widget._fullscreen
        assert not widget.mask().isEmpty()
        assert not widget.grab().isNull()
        assert widget._layout.contentsMargins().left() == 8

        # maximize() uses Neural Map-style centered floating mode (84% x 82%), NOT fullscreen.
        widget.maximize()
        _APP.processEvents()
        assert widget._maximized
        assert not widget._fullscreen
        assert widget.width() == int(main.width() * 0.84)
        assert widget.height() == int(main.height() * 0.82)
        assert not widget.mask().isEmpty()
        assert widget._layout.contentsMargins().left() == 8
        assert widget._fullscreen_button.text() == "▢"

        # Explicit fullscreen toggle covers parent.rect() and clears the mask.
        widget.toggle_fullscreen()
        _APP.processEvents()
        assert widget._maximized
        assert widget._fullscreen
        assert widget.geometry() == main.rect()
        assert widget.mask().isEmpty()
        assert widget._layout.contentsMargins().left() == 2
        assert widget._fullscreen_button.text() == "❐"

        # Second toggle returns to centered 84% x 82% floating mode.
        widget.toggle_fullscreen()
        _APP.processEvents()
        assert widget._maximized
        assert not widget._fullscreen
        assert widget.width() == int(main.width() * 0.84)
        assert not widget.mask().isEmpty()
        assert widget._layout.contentsMargins().left() == 8

        # minimize() restores compact mode with chamfered frame mask.
        widget.minimize()
        _APP.processEvents()
        assert not widget._maximized
        assert not widget._fullscreen
        assert (widget.width(), widget.height()) == EarthWidget._MIN_SIZE
        assert not widget.mask().isEmpty()
        assert widget._layout.contentsMargins().left() == 8
    finally:
        _cleanup_widget(main, widget)


def _cleanup_widget(main: QMainWindow, widget: EarthWidget) -> None:
    widget._retry_timer.stop()
    for popup in list(widget._page._pending_popups):
        popup._dispose()
    widget.close()
    main.close()
    _APP.processEvents()


def _eval_js(page: QWebEnginePage, script: str):
    box = []
    page.runJavaScript(script, lambda val: box.append(val))
    assert _pump_until(lambda: bool(box))
    return box[0]


def test_popup_stream_links_preserve_osiris_session_and_do_not_reload(monkeypatch):
    main, widget, stream_calls, browser_calls, load_site_calls = _make_loaded_earth_widget(monkeypatch)
    try:
        load_started_events = []
        widget._view.loadStarted.connect(lambda: load_started_events.append(True))

        widget._page.runJavaScript(
            "window.open('https://www.youtube.com/watch?v=IimtbuqYIE8', '_blank');"
        )
        assert _pump_until(lambda: len(stream_calls) == 1)

        widget._page.runJavaScript(
            "var w = window.open('', '_blank'); if (w) w.location = 'https://www.twitch.tv/nasa';"
        )
        assert _pump_until(lambda: len(stream_calls) == 2)

        widget._page.runJavaScript("document.getElementById('blank').click();")
        assert _pump_until(lambda: len(stream_calls) == 3)
        assert _pump_until(lambda: len(widget._page._pending_popups) == 0)

        assert stream_calls == [
            ("open", "https://www.youtube.com/watch?v=IimtbuqYIE8", "www.youtube.com"),
            ("open", "https://www.twitch.tv/nasa", "www.twitch.tv"),
            ("open", "https://www.youtube.com/watch?v=abc123def45", "www.youtube.com"),
        ]
        assert browser_calls == []
        assert load_started_events == []
        assert load_site_calls == []
        assert not widget._overlay.isVisible()
        assert not widget._retry_timer.isActive()
        assert _eval_js(widget._page, "window._osirisState") == "active"
    finally:
        _cleanup_widget(main, widget)


def test_same_tab_stream_link_preserves_osiris_session_and_does_not_reload(monkeypatch):
    main, widget, stream_calls, browser_calls, load_site_calls = _make_loaded_earth_widget(monkeypatch)
    try:
        loading_overlay_shown = []
        orig_show_loading = widget._show_loading
        widget._show_loading = lambda: (loading_overlay_shown.append(True), orig_show_loading())

        widget._page.runJavaScript("document.getElementById('same').click();")
        assert _pump_until(lambda: len(stream_calls) == 1)
        # Allow any deferred loadFinished / retry scheduling to settle.
        _pump_until(lambda: not widget._suppressed_abort_url, timeout_s=1.0)

        assert stream_calls == [
            ("open", "https://www.youtube.com/watch?v=IimtbuqYIE8", "www.youtube.com"),
        ]
        assert browser_calls == []
        assert loading_overlay_shown == []
        assert load_site_calls == []
        assert not widget._overlay.isVisible()
        assert not widget._retry_timer.isActive()
        assert _eval_js(widget._page, "window._osirisState") == "active"
    finally:
        _cleanup_widget(main, widget)


def test_popup_same_site_routes_to_main_page_and_disposes_popup(monkeypatch):
    main, widget, stream_calls, browser_calls, _load_site_calls = _make_loaded_earth_widget(monkeypatch)
    try:
        routed = []
        widget._page.setUrl = lambda url: routed.append(url.toString())

        popup = widget._page.createWindow(QWebEnginePage.WebWindowType.WebBrowserTab)
        assert popup is not widget._page
        assert popup in widget._page._pending_popups

        accepted = popup.acceptNavigationRequest(
            QUrl("https://osirisai.live/region/tokyo"),
            QWebEnginePage.NavigationType.NavigationTypeLinkClicked,
            True,
        )
        assert accepted is False
        assert routed == ["https://osirisai.live/region/tokyo"]
        assert stream_calls == []
        assert browser_calls == []
        assert _pump_until(lambda: len(widget._page._pending_popups) == 0)
    finally:
        _cleanup_widget(main, widget)


def test_genuine_load_failure_still_shows_error_and_schedules_retry(monkeypatch):
    main, widget, _stream_calls, _browser_calls, _load_site_calls = _make_loaded_earth_widget(monkeypatch)
    try:
        widget._last_load_error = "ERR_INTERNET_DISCONNECTED"
        widget._load_finished(False)
        assert widget._overlay.isVisible()
        assert "internet connection" in widget._overlay_detail.text().lower()
        assert widget._retry_timer.isActive()
    finally:
        _cleanup_widget(main, widget)


def test_floating_earth_widget_uses_global_geometry_and_opaque_paint(monkeypatch):
    from PyQt6.QtCore import QPoint, QRect, Qt
    from PyQt6.QtWebEngineCore import QWebEngineProfile

    monkeypatch.setattr(
        EarthWidget,
        "_create_profile",
        lambda self: QWebEngineProfile(self),
    )

    main = _FakeMainWindow()
    main.resize(1280, 800)
    main.move(80, 60)
    central = QWidget(main)
    main.setCentralWidget(central)
    stream_calls = []
    main._stream_cmd_sig.connect(lambda *args: stream_calls.append(args))

    widget = EarthWidget(central, floating=True)
    widget._started = True
    try:
        main.show()
        widget.show()
        _APP.processEvents()

        assert widget.isWindow()
        assert widget.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        assert not widget.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert widget._host_window() is main

        origin = central.mapToGlobal(QPoint(0, 0))
        widget.maximize()
        _APP.processEvents()
        expected_w = int(central.width() * 0.84)
        expected_h = int(central.height() * 0.82)
        assert widget.width() == expected_w
        assert widget.height() == expected_h
        assert widget.x() == origin.x() + (central.width() - expected_w) // 2
        assert widget.y() == origin.y() + (central.height() - expected_h) // 2
        assert not widget.mask().isEmpty()

        widget.toggle_fullscreen()
        _APP.processEvents()
        assert widget.geometry() == QRect(origin, central.size())
        assert widget.mask().isEmpty()

        widget._open_external_in_aura(QUrl("https://www.youtube.com/watch?v=IimtbuqYIE8"))
        assert stream_calls == [
            ("open", "https://www.youtube.com/watch?v=IimtbuqYIE8", "www.youtube.com")
        ]
    finally:
        _cleanup_widget(main, widget)
