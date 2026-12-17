import json
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication

import ui


class _Timer:
    def __init__(self, interval=0):
        self.interval = interval
        self.started = None

    def start(self, value=None):
        self.started = self.interval if value is None else value

    def stop(self):
        self.started = None

    def isActive(self):
        return self.started is not None


class _View:
    def __init__(self):
        self.url = None
        self.javascript = []

    def setUrl(self, url):
        self.url = url.toString()

    def page(self):
        return self

    def runJavaScript(self, script):
        self.javascript.append(script)


def test_news_player_starts_live_channel_in_app_with_muted_autoplay():
    url = ui.NewsVideoPanel._watch_url(SimpleNamespace(
        _channel_id=None,
        CHANNEL_HANDLE=ui.NewsVideoPanel.CHANNEL_HANDLE,
    ))
    assert url == "https://www.youtube.com/@RepublicWorld/live?autoplay=1&mute=1"

    candidate_timer = _Timer()
    view = _View()
    panel = SimpleNamespace(
        _closed=False,
        _main_minimized=False,
        _candidate_seq=0,
        _retry_timer=_Timer(30_000),
        _candidate_timer=candidate_timer,
        _poll_timer=_Timer(),
        _view=view,
        _set_title=lambda _title: None,
        _watch_url=lambda: url,
    )

    ui.NewsVideoPanel._play_next(panel)

    assert view.url == url
    assert candidate_timer.started == 60_000


def test_minimize_pauses_and_restore_reloads_live_page():
    url = "https://www.youtube.com/@RepublicWorld/live?autoplay=1&mute=1"
    view = _View()
    candidate_timer = _Timer()
    retry_timer = _Timer(30_000)
    poll_timer = _Timer()
    panel = SimpleNamespace(
        _closed=False,
        _main_minimized=False,
        _candidate_seq=0,
        _candidate_timer=candidate_timer,
        _retry_timer=retry_timer,
        _poll_timer=poll_timer,
        _view=view,
        _set_title=lambda _title: None,
        _watch_url=lambda: url,
        isMinimized=lambda: False,
        isVisible=lambda: True,
        showNormal=lambda: None,
        show=lambda: None,
        raise_=lambda: None,
    )
    panel._play_next = lambda: ui.NewsVideoPanel._play_next(panel)
    panel._pause_page = lambda: (
        panel._view.page().runJavaScript(
            "window.__auraPausedByAura=true;"
            "var v=document.querySelector('video.html5-main-video')||"
            "document.querySelector('video');if(v)v.pause();"
        )
    )

    ui.NewsVideoPanel.pause_for_minimize(panel)

    assert panel._main_minimized
    assert "window.__auraPausedByAura=true" in view.javascript[-1]
    assert candidate_timer.started is None
    assert poll_timer.started is None

    ui.NewsVideoPanel.resume_after_minimize(panel)

    assert not panel._main_minimized
    assert view.url == url
    assert candidate_timer.started == 60_000


def test_webview2_javascript_probe_returns_player_state():
    app = QApplication.instance() or QApplication([])
    loop = QEventLoop()
    results = []

    class _Task:
        IsCompleted = True
        Result = json.dumps({"playing": True})

    class _Core:
        def ExecuteScriptAsync(self, _script):
            return _Task()

    view = SimpleNamespace(_core=_Core())
    ui._EdgeView.runJavaScript(
        view,
        "(function(){return {playing:true};})()",
        lambda result: (results.append(result), loop.quit()),
    )
    QTimer.singleShot(1000, loop.quit)
    loop.exec()

    assert results == [{"playing": True}]


def test_edge_view_registers_document_scripts_on_init_and_disposes():
    _app = QApplication.instance() or QApplication([])
    registered = []

    class _Settings:
        IsStatusBarEnabled = True
        AreDevToolsEnabled = True

    class _Hook:
        def __iadd__(self, _cb):
            return self

    class _Core:
        Settings = _Settings()
        NavigationStarting = _Hook()
        NavigationCompleted = _Hook()
        ProcessFailed = _Hook()
        SourceChanged = _Hook()
        DocumentTitleChanged = _Hook()
        HistoryChanged = _Hook()
        NewWindowRequested = _Hook()
        ContainsFullScreenElementChanged = _Hook()
        IsDocumentPlayingAudioChanged = _Hook()
        IsMuted = False

        def AddScriptToExecuteOnDocumentCreatedAsync(self, script):
            registered.append(script)

    class _WV:
        CoreWebView2 = _Core()

        def Dispose(self):
            pass

    class _Form:
        def Dispose(self):
            pass

    view = ui._EdgeView()
    view.add_document_script("window.__testScript=1;")
    view.add_document_script("window.__testScript=1;")  # deduplicated
    view._wv = _WV()
    view._form = _Form()
    view._on_init(None, SimpleNamespace(IsSuccess=True))

    assert registered == ["window.__testScript=1;"]
    view.dispose()
    assert view._core is None
    assert view._wv is None
    assert view._doc_scripts == []


def test_news_video_panel_avoids_translucent_and_motion_flicker(monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QMainWindow

    app = QApplication.instance() or QApplication([])
    main = QMainWindow()
    main.resize(1400, 900)
    main.hud = SimpleNamespace(
        speaking=False,
        reactor_geometry=lambda: (700.0, 420.0, 200.0),
        mapTo=lambda _w, pt: pt,
    )
    main._title_bar = SimpleNamespace(height=lambda: 38)
    main._header_w = SimpleNamespace(height=lambda: 54)
    main._weather_widget = None
    main._stats_box = None

    monkeypatch.setattr(ui, "_edge_available", lambda: True)
    monkeypatch.setattr(ui._EdgeView, "_start", lambda self: None)

    panel = ui.NewsVideoPanel(main, None, None)
    try:
        assert not panel.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert panel.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        assert not panel.mask().isEmpty()
        assert panel._unmute_button.parentWidget() is panel._header
        assert panel._PLAYER_JS in panel._view._doc_scripts
        assert "installCss" in panel._PLAYER_JS
        # Must not use WS_EX_LAYERED windowOpacity fade on open
        assert panel.windowOpacity() == 1.0
    finally:
        panel.close()
        main.close()


def test_default_workspace_opens_news_livetv_and_fx_below_video(monkeypatch):
    from PyQt6.QtCore import QPoint, QRect, QSize
    from PyQt6.QtWidgets import QTextEdit, QLabel

    _app = QApplication.instance() or QApplication([])
    calls = []

    class _Box:
        def __init__(self, rect, vis=True):
            self._r = rect
            self._vis = vis

        def isVisible(self):
            return self._vis

        def mapToGlobal(self, pt):
            return self._r.topLeft() + pt

        def size(self):
            return self._r.size()

        def width(self):
            return self._r.width()

        def height(self):
            return self._r.height()

    class _Hud:
        def isVisible(self):
            return True

        def mapToGlobal(self, pt):
            return QPoint(0, 92) + pt

        def width(self):
            return 1920

        def height(self):
            return 940

        def reactor_geometry(self):
            return (960.0, 470.0, 220.0)

    class _ContentPanel:
        def __init__(self):
            self._vis = False

        def isVisible(self):
            return self._vis

        def mapToGlobal(self, pt):
            return QPoint(700, 100) + pt

        def size(self):
            return QSize(480, 180)

        def show(self):
            self._vis = True

        def raise_(self):
            pass

    win = SimpleNamespace(
        _default_workspace_launched=False,
        _background_mode=False,
        _news_shutting_down=False,
        _ready=True,
        _face_mode="off",
        _cinematic_opening=SimpleNamespace(isVisible=lambda: True),
        _overlay=None,
        _startup_news_placeholder="Loading...",
        _content_panel=_ContentPanel(),
        _content_title_lbl=QLabel(),
        _content_ts_lbl=QLabel(),
        _content_display=QTextEdit(),
        _weather_widget=_Box(QRect(16, 104, 244, 130)),
        _room_box=_Box(QRect(1660, 102, 244, 180)),
        _earth_box=_Box(QRect(1544, 290, 360, 300)),
        _right_panel=_Box(QRect(1570, 840, 340, 190)),
        _stats_box=_Box(QRect(10, 864, 196, 156)),
        _news_video_panel=_Box(QRect(16, 244, 560, 300)),
        _quick_drawer=None,
        _quiz_panel=None,
        _browser_win=None,
        _edge_win=None,
        hud=_Hud(),
        mapToGlobal=lambda pt: pt,
        rect=lambda: QRect(0, 0, 1920, 1032),
        isVisible=lambda: True,
        isMinimized=lambda: False,
        centralWidget=lambda: SimpleNamespace(
            height=lambda: 940,
            mapToGlobal=lambda pt: QPoint(0, 92) + pt,
        ),
        _position_corner_panels=lambda: None,
        _position_room_box=lambda: None,
        _position_earth_box=lambda: None,
        _position_content_panel=lambda: None,
        _start_startup_news_fetch=lambda: calls.append("news_fetch"),
        _open_news_video=lambda: calls.append("open_video"),
        _start_fx_graph=lambda: calls.append("start_fx"),
        _sync_reactor_buttons=lambda: calls.append("sync_ring"),
    )
    win._weather_widget.reposition = lambda: None

    # Blocked while cinematic opening is visible
    ui.MainWindow._ensure_default_workspace(win)
    assert not win._default_workspace_launched
    assert calls == []

    # Opens once cinematic finishes
    win._cinematic_opening = SimpleNamespace(isVisible=lambda: False)
    ui.MainWindow._ensure_default_workspace(win)
    assert win._default_workspace_launched
    assert win._content_panel.isVisible()
    assert calls == ["news_fetch", "open_video", "start_fx", "sync_ring"]

    # Idempotent if called again
    ui.MainWindow._ensure_default_workspace(win)
    assert calls == ["news_fetch", "open_video", "start_fx", "sync_ring"]

    # USD/INR graph places cleanly on the left directly below Live TV and above StatsBox
    monkeypatch.setattr(
        ui.QApplication,
        "screenAt",
        staticmethod(lambda _pt: SimpleNamespace(
            availableGeometry=lambda: QRect(0, 0, 1920, 1032),
            logicalDotsPerInch=lambda: 96.0,
        )),
    )
    rect = ui.MainWindow._fx_graph_placement(win, QSize(560, 340))
    assert rect is not None
    assert rect.left() == 16
    assert rect.top() == 244 + 300 + 10
    assert rect.bottom() < 864


def test_background_wake_clears_background_mode_and_opens_workspace_panels():
    _app = QApplication.instance() or QApplication([])
    started = []

    win = SimpleNamespace(
        _background_mode=True,
        _default_workspace_launched=False,
        _news_shutting_down=False,
        _ready=True,
        _face_mode="off",
        _cinematic_opening=SimpleNamespace(isVisible=lambda: False),
        _overlay=None,
        _earth_box=SimpleNamespace(isVisible=lambda: False, show=lambda: started.append("earth")),
        _earth_user_closed=False,
        _position_earth_box=lambda: None,
        _room_enabled=True,
        _room_thread=None,
        _room_start=lambda: started.append("room"),
        _weather_widget=SimpleNamespace(
            isVisible=lambda: False,
            open_widget=lambda: started.append("weather"),
            reposition=lambda: None,
        ),
        _weather_user_closed=False,
        _model_router=SimpleNamespace(start_refresh=lambda: started.append("router")),
        _notification_center=SimpleNamespace(start=lambda: started.append("notify")),
        _room_box=SimpleNamespace(isVisible=lambda: False),
        _content_panel=SimpleNamespace(isVisible=lambda: True),
        _content_panel_user_closed=False,
        _news_video_user_closed=False,
        _fx_graph_user_closed=False,
        _fx_pinned=False,
        _fx_manual_open=False,
        _position_corner_panels=lambda: None,
        _open_news_video=lambda: started.append("open_video"),
        _start_fx_graph=lambda: started.append("start_fx"),
        _sync_reactor_buttons=lambda: started.append("sync_ring"),
        isVisible=lambda: True,
        isMinimized=lambda: False,
    )

    ui.MainWindow._leave_background_mode(win)
    assert win._background_mode is False
    assert "earth" in started
    assert "room" in started
    assert "weather" in started

    ui.MainWindow._ensure_default_workspace(win)
    assert win._default_workspace_launched is True
    assert "open_video" in started
    assert "start_fx" in started
    assert win._fx_pinned is True
    assert win._fx_manual_open is True


def test_explicit_close_prevents_reopen_while_tray_hide_preserves_panels():
    from PyQt6.QtCore import QRect
    from PyQt6.QtGui import QCloseEvent

    app = QApplication.instance() or QApplication([])
    app.setProperty("_aura_tray_resident", True)
    app.setProperty("_aura_quitting", False)

    opened = []

    class _Panel:
        def __init__(self, name):
            self.name = name
            self._closed = False
            self.user_moved = False
            self.has_data = True
            self.shown = True
            self.raised = 0
            self.geom = QRect(16, 244, 560, 300)

        def isVisible(self):
            return self.shown

        def isMinimized(self):
            return False

        def show(self):
            self.shown = True

        def showNormal(self):
            pass

        def raise_(self):
            self.raised += 1

        def reposition(self):
            pass

        def setGeometry(self, r):
            self.geom = r

        def size(self):
            return self.geom.size()

        def close(self):
            self._closed = True

    try:
        video_panel = _Panel("video")
        fx_panel = _Panel("fx")
        win = SimpleNamespace(
            _background_mode=False,
            _default_workspace_launched=True,
            _news_shutting_down=False,
            _ready=True,
            _face_mode="off",
            _cinematic_opening=SimpleNamespace(isVisible=lambda: False),
            _overlay=None,
            _news_video_panel=video_panel,
            _news_video_user_closed=False,
            _fx_graph_panel=fx_panel,
            _fx_graph_user_closed=False,
            _fx_pinned=True,
            _fx_manual_open=True,
            _fx_graph_cancel=None,
            _fx_pending=None,
            _fx_graph_request_id=1,
            _fx_graph_saw_speaking=False,
            _agenda_panel=None,
            _calendar_dialog=None,
            _content_panel=SimpleNamespace(isVisible=lambda: True),
            _content_panel_user_closed=False,
            _weather_widget=SimpleNamespace(isVisible=lambda: False),
            _room_box=SimpleNamespace(isVisible=lambda: False),
            _earth_box=None,
            _open_seq=SimpleNamespace(cancel=lambda _k: None),
            _position_corner_panels=lambda: None,
            _earth_is_covering=lambda: False,
            _sync_reactor_buttons=lambda: None,
            _set_idle_timers_paused=lambda _p: None,
            _background_hidden_sig=SimpleNamespace(emit=lambda: None),
            _fx_graph_placement=lambda _sz: QRect(16, 554, 560, 260),
            isVisible=lambda: True,
            isMinimized=lambda: False,
            hide=lambda: None,
            _open_news_video=lambda: opened.append("video"),
            _start_fx_graph=lambda: opened.append("fx"),
        )
        win._close_news_video = lambda: ui.MainWindow._close_news_video(win)
        win._close_fx_graph = lambda force=False: ui.MainWindow._close_fx_graph(win, force=force)
        win._restore_workspace_panels = lambda: ui.MainWindow._restore_workspace_panels(win)

        # 1. Tray close tears down panels WITHOUT marking them user-closed,
        #    and resets _default_workspace_launched so clap-reopen restores them.
        ev = QCloseEvent()
        ui.MainWindow.closeEvent(win, ev)
        assert not ev.isAccepted()
        assert win._news_video_user_closed is False
        assert win._fx_graph_user_closed is False
        assert win._default_workspace_launched is False

        # Reopening via _ensure_default_workspace reopens both panels
        ui.MainWindow._ensure_default_workspace(win)
        assert opened == ["video", "fx"]

        # 2. If user explicitly closes Live TV & USD/INR, they stay closed on reopen/restore
        opened.clear()
        v2 = _Panel("video")
        f2 = _Panel("fx")
        win._news_video_panel = v2
        win._fx_graph_panel = f2
        ui.MainWindow._news_video_closed(win, v2)
        ui.MainWindow._fx_graph_closed(win, f2)
        assert win._news_video_user_closed is True
        assert win._fx_graph_user_closed is True

        # Restore / reopen does NOT bring back explicitly closed windows
        ui.MainWindow._restore_workspace_panels(win)
        win._default_workspace_launched = False
        ui.MainWindow._ensure_default_workspace(win)
        assert opened == []

        # 3. Explicitly toggling Live TV back on clears _news_video_user_closed
        ui.MainWindow._toggle_news_video(win)
        assert win._news_video_user_closed is False
        assert opened == ["video"]
    finally:
        app.setProperty("_aura_tray_resident", None)
        app.setProperty("_aura_quitting", None)


def test_restore_workspace_panels_resumes_and_repositions_after_minimize():
    from PyQt6.QtCore import QRect

    _app = QApplication.instance() or QApplication([])
    resumed = []

    class _Video:
        _closed = False
        _main_minimized = True
        _shown = False
        _raised = 0
        _repositioned = 0

        def resume_after_minimize(self):
            self._main_minimized = False
            self._shown = True
            resumed.append("video")

        def isMinimized(self):
            return False

        def isVisible(self):
            return self._shown

        def show(self):
            self._shown = True

        def reposition(self):
            self._repositioned += 1

        def raise_(self):
            self._raised += 1

    class _Fx:
        _closed = False
        user_moved = False
        has_data = False
        _shown = False
        _raised = 0
        geom = QRect(0, 0, 560, 340)

        def isMinimized(self):
            return False

        def isVisible(self):
            return self._shown

        def show(self):
            self._shown = True

        def size(self):
            return self.geom.size()

        def setGeometry(self, r):
            self.geom = r

        def raise_(self):
            self._raised += 1

    video = _Video()
    fx = _Fx()
    target_rect = QRect(16, 554, 560, 260)
    win = SimpleNamespace(
        _background_mode=False,
        _news_shutting_down=False,
        _face_mode="off",
        _cinematic_opening=SimpleNamespace(isVisible=lambda: False),
        _earth_is_covering=lambda: False,
        _news_video_user_closed=False,
        _fx_graph_user_closed=False,
        _news_video_panel=video,
        _fx_graph_panel=fx,
        _fx_pinned=True,
        _fx_manual_open=True,
        _fx_graph_cancel=None,
        _fx_pending=None,
        _fx_graph_request_id=2,
        _fx_graph_saw_speaking=False,
        _open_seq=SimpleNamespace(cancel=lambda _k: None),
        _fx_graph_placement=lambda _sz: target_rect,
        _sync_reactor_buttons=lambda: None,
        isVisible=lambda: True,
        isMinimized=lambda: False,
    )

    ui.MainWindow._restore_workspace_panels(win)
    assert resumed == ["video"]
    assert video._repositioned == 1
    assert video._raised == 1
    assert fx.isVisible()
    assert fx.geom == target_rect
    assert fx._raised == 1

    # Non-forced _close_fx_graph (e.g. from _show_content) must not close pinned panel
    ui.MainWindow._close_fx_graph(win, force=False)
    assert win._fx_graph_panel is fx

