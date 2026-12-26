from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

from PyQt6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QThread, QTimer, QUrl
from PyQt6.QtGui import QColor, QFont, QKeySequence, QPainter, QPen, QPolygon, QRegion, QShortcut
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkInformation, QNetworkRequest
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QSizeGrip,
    QVBoxLayout,
    QWidget,
)
from PyQt6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineSettings,
)
from PyQt6.QtWebEngineWidgets import QWebEngineView

from core.stream_resolver import is_stream_url

_LOGGER = logging.getLogger(__name__)
_SITE_URL = "https://osirisai.live/"
_SITE_HOST = "osirisai.live"
_RETRY_DELAYS = (2_000, 5_000, 10_000, 20_000, 30_000, 60_000)


class _PopupRedirectPage(QWebEnginePage):
    """Ephemeral page that captures popup targets without disturbing OSIRIS."""

    def __init__(self, profile: QWebEngineProfile, main_page: "_GodseyePage"):
        super().__init__(profile, main_page)
        self._main_page = main_page
        self._disposed = False
        self._gc_timer = QTimer(self)
        self._gc_timer.setSingleShot(True)
        self._gc_timer.timeout.connect(self._dispose)
        self._gc_timer.start(5_000)

    def _dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._gc_timer.stop()
        self._main_page._pending_popups.discard(self)
        self.deleteLater()

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        is_blank = False
        try:
            if not is_main_frame:
                return False
            scheme = url.scheme().lower()
            is_blank = scheme == "about" and url.toString() == "about:blank"
            if is_blank:
                return True
            self._main_page._route_main_frame_navigation(url, for_popup=True)
        except Exception:
            _LOGGER.exception("Could not handle an OSIRIS popup navigation request")
        finally:
            if is_main_frame and not is_blank:
                self._gc_timer.start(0)
        return False

    def createWindow(self, _window_type):
        return None


class _GodseyePage(QWebEnginePage):
    def __init__(self, profile: QWebEngineProfile, owner: "EarthWidget"):
        super().__init__(profile, owner)
        self._owner = owner
        self._pending_popups: set[QWebEnginePage] = set()

    def _route_main_frame_navigation(self, url: QUrl, *, for_popup: bool = False) -> bool:
        scheme = url.scheme().lower()
        if scheme == "about" and url.toString() == "about:blank":
            if not for_popup:
                self._owner._clear_suppressed_aborted_load()
            return True
        if scheme in {"https", "http"} and is_stream_url(url.toString()):
            self._owner._open_external_in_aura(url)
            if not for_popup and self._owner._loaded_once:
                self._owner._suppress_next_aborted_load(url)
            return False
        if scheme == "https" and self._owner._is_site_url(url):
            if for_popup:
                self.setUrl(url)
                return False
            self._owner._clear_suppressed_aborted_load()
            return True
        if scheme in {"https", "http"}:
            self._owner._open_external_in_aura(url)
        else:
            _LOGGER.info(
                "Blocked OSIRIS %snavigation using unsupported scheme %r",
                "popup " if for_popup else "",
                scheme,
            )
        if not for_popup and self._owner._loaded_once:
            self._owner._suppress_next_aborted_load(url)
        return False

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        try:
            scheme = url.scheme().lower()
            if not is_main_frame:
                return scheme in {"https", "http", "about", "data", "blob"}
            return self._route_main_frame_navigation(url, for_popup=False)
        except Exception:
            _LOGGER.exception("Could not handle an OSIRIS navigation request")
        return False

    def createWindow(self, _window_type):
        # Use a throwaway page so target="_blank" / window.open() does not
        # tear down or reload the active OSIRIS map session.
        popup = _PopupRedirectPage(self.profile(), self)
        self._pending_popups.add(popup)
        return popup

    def javaScriptConsoleMessage(self, level, message, line_number, source_id):
        try:
            text = f"{source_id}:{line_number}: {message}"
            if level == QWebEnginePage.JavaScriptConsoleMessageLevel.ErrorMessageLevel:
                _LOGGER.warning("OSIRIS JavaScript error: %s", text)
            elif os.environ.get("AURA_GODSEYE_DEBUG") == "1":
                _LOGGER.info("OSIRIS JavaScript console: %s", text)
        except Exception:
            _LOGGER.exception("Could not handle an OSIRIS JavaScript console message")


class _EarthHeader(QWidget):
    def __init__(self, owner: "EarthWidget"):
        super().__init__(owner)
        self._owner = owner
        self._drag_offset: QPoint | None = None
        self._press_position: QPoint | None = None

    def mousePressEvent(self, event):
        try:
            if event.button() == Qt.MouseButton.LeftButton and not self._owner._fullscreen:
                top_left = self._owner.mapToGlobal(QPoint(0, 0))
                self._drag_offset = event.globalPosition().toPoint() - top_left
                self._press_position = event.position().toPoint()
                event.accept()
                return
        except Exception:
            _LOGGER.exception("Could not begin moving the God's Eye panel")
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        try:
            if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
                point = event.globalPosition().toPoint() - self._drag_offset
                if not self._owner.isWindow():
                    parent = self._owner.parentWidget()
                    if parent is not None:
                        point = parent.mapFromGlobal(point)
                self._owner.move_clamped(point)
                self._owner.user_moved = True
                event.accept()
                return
        except Exception:
            _LOGGER.exception("Could not move the God's Eye panel")
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        try:
            if event.button() == Qt.MouseButton.LeftButton:
                moved = (
                    self._press_position is not None
                    and (event.position().toPoint() - self._press_position).manhattanLength() > 5
                )
                self._drag_offset = None
                self._press_position = None
                if not moved and not self._owner._maximized:
                    self._owner.maximize()
                event.accept()
                return
        except Exception:
            _LOGGER.exception("Could not finish moving the God's Eye panel")
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        try:
            if event.button() == Qt.MouseButton.LeftButton:
                if self._owner._maximized:
                    self._owner.toggle_fullscreen()
                else:
                    self._owner.maximize()
                event.accept()
                return
        except Exception:
            _LOGGER.exception("Could not toggle the God's Eye panel size")
        super().mouseDoubleClickEvent(event)


class EarthWidget(QWidget):
    """Persistent in-app QtWebEngine panel for the remote OSIRIS site."""

    _MIN_SIZE = (360, 300)

    def __init__(self, parent=None, *, floating: bool = False):
        if floating:
            super().__init__(
                parent,
                Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint,
            )
        else:
            super().__init__(parent)
        self._floating = bool(floating)
        self.setObjectName("EarthWidget")
        if self._floating:
            # Avoid WS_EX_LAYERED on a top-level QWebEngineView window on Windows;
            # the chamfered HUD frame uses setMask(), matching NewsVideoPanel.
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
            self.setStyleSheet("QWidget#EarthWidget { background: #040302; border: none; }")
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setStyleSheet("QWidget#EarthWidget { background: transparent; border: none; }")
        self._last_accent = ""
        self._last_mask_key = None
        self._hud_cut = 11.0
        self._hud_header_h = 28.0
        self.on_close = None
        self.user_moved = False
        self._maximized = False       # True when expanded (84%x82% centered) or fullscreen
        self._fullscreen = False      # True only when covering parent.rect()
        self._fullscreen_restore: tuple[bool, bool, QRect] | None = None
        self._started = False
        self._loaded_once = False
        self._verifying_response = False
        self._retry_count = 0
        self._last_load_error = ""
        self._suppressed_abort_url = ""
        self._retry_when_visible = False
        self._edge_fallback_attempted = False
        self._profile_storage_error = ""
        self._osiris_bridge = None

        self._profile = self._create_profile()
        self._page = _GodseyePage(self._profile, self)
        self._view = QWebEngineView(self)
        self._view.setPage(self._page)
        self._view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self._view.setStyleSheet("background: #000000; border: none;")
        self._page.setBackgroundColor(Qt.GlobalColor.black)
        self._configure_settings()

        self._network = QNetworkAccessManager(self)
        self._status_reply = None
        self._network_info = None
        self._connect_network_recovery()

        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._retry_timeout)
        self._view.loadStarted.connect(self._load_started)
        self._view.loadProgress.connect(self._load_progress)
        self._view.loadFinished.connect(self._load_finished)
        self._page.loadingChanged.connect(self._loading_changed)
        self._page.renderProcessTerminated.connect(self._renderer_terminated)
        self._page.fullScreenRequested.connect(self._fullscreen_requested)
        self._connect_permission_handlers()

        self._build_ui()
        if os.environ.get("AURA_GODSEYE_DEBUG") == "1":
            self._enable_devtools()

        self.resize(*self._MIN_SIZE)
        self.hide()

        # Construct the bridge on the Qt GUI thread so worker-thread actions
        # always dispatch QWebEnginePage calls onto the correct thread.
        try:
            from earth.osiris_bridge import OsirisBridge

            self._osiris_bridge = OsirisBridge(self)
        except Exception:
            self._osiris_bridge = None
            _LOGGER.exception("Could not initialize the OSIRIS control bridge")

    def _create_profile(self) -> QWebEngineProfile:
        profile = QWebEngineProfile("aura_godseye", self)
        base_dir = (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parents[1]
        )
        data_dir = base_dir / "config" / "aura_godseye"
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            profile.setPersistentStoragePath(str(data_dir))
            profile.setCachePath(str(cache_dir))
            profile.setPersistentCookiesPolicy(
                QWebEngineProfile.PersistentCookiesPolicy.AllowPersistentCookies
            )
            profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.DiskHttpCache)
        except Exception as exc:
            self._profile_storage_error = str(exc) or exc.__class__.__name__
            _LOGGER.exception("Could not initialize the persistent God's Eye profile")
            return profile
        try:
            if hasattr(profile, "setPersistentPermissionsPolicy"):
                profile.setPersistentPermissionsPolicy(
                    QWebEngineProfile.PersistentPermissionsPolicy.StoreOnDisk
                )
        except Exception:
            _LOGGER.exception("Could not persist God's Eye permission decisions")
        try:
            user_agent = re.sub(
                r"\s*QtWebEngine/[\d.]+", "", profile.httpUserAgent()
            ).strip()
            profile.setHttpUserAgent(user_agent)
        except Exception:
            _LOGGER.exception("Could not set the OSIRIS desktop user agent")
        return profile

    def _configure_settings(self) -> None:
        settings = self._page.settings()
        attributes = QWebEngineSettings.WebAttribute
        for name, enabled in (
            ("JavascriptEnabled", True),
            ("WebGLEnabled", True),
            ("Accelerated2dCanvasEnabled", True),
            ("LocalStorageEnabled", True),
            ("FullScreenSupportEnabled", True),
            ("PlaybackRequiresUserGesture", False),
            ("JavascriptCanAccessClipboard", True),
            ("JavascriptCanPaste", True),
            ("JavascriptCanOpenWindows", True),
        ):
            try:
                settings.setAttribute(getattr(attributes, name), enabled)
            except Exception:
                _LOGGER.exception("Could not configure QtWebEngine setting %s", name)

    def _theme_colors(self) -> tuple[str, str, str, str]:
        """Return live (pri, border, border_a, text_dim) from ui.C if available."""
        try:
            from ui import C
            return C.PRI, C.BORDER, C.BORDER_A, C.TEXT_DIM
        except Exception:
            return "#ff9224", "#5a341a", "#8a4f22", "#b8936c"

    def _style_header_btn(self, btn: QPushButton, text: str, tip: str, *, is_close: bool = False) -> None:
        pri, border, _border_a, text_dim = self._theme_colors()
        btn.setText(text)
        btn.setFixedSize(16, 16)
        btn.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tip)
        if is_close:
            try:
                from ui import _style_angular_close_btn
                _style_angular_close_btn(btn, tip)
                btn.setFixedSize(16, 16)
                return
            except Exception:
                pass
            hover_css = "color: #ff3355; border-color: #ff3355; background: rgba(255, 51, 85, 28);"
        else:
            hover_css = f"color: {pri}; border-color: {pri}; background: rgba(255, 146, 36, 32);"
        btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {text_dim};
                border: 1px solid {border}; border-radius: 0px; padding: 0px;
            }}
            QPushButton:hover {{ {hover_css} }}
        """)

    def _apply_header_theme(self) -> None:
        pri, _border, _border_a, _text_dim = self._theme_colors()
        self._last_accent = pri
        if hasattr(self, "_marker_lbl"):
            self._marker_lbl.setStyleSheet(f"color: {pri}; background: transparent; border: none;")
        if hasattr(self, "_title_lbl"):
            self._title_lbl.setStyleSheet(
                f"color: {pri}; background: transparent; border: none; "
                "font: bold 7pt 'Consolas'; letter-spacing: 0.8px;"
            )
        if hasattr(self, "_minimize_button"):
            self._style_header_btn(
                self._minimize_button, "－", "Restore compact God's Eye panel", is_close=False
            )
        if hasattr(self, "_fullscreen_button"):
            glyph = "❐" if self._fullscreen else "▢"
            tip = "Exit fullscreen" if self._fullscreen else "Maximise / restore"
            self._style_header_btn(
                self._fullscreen_button, glyph, tip, is_close=False
            )
        if hasattr(self, "_close_button"):
            self._style_header_btn(
                self._close_button, "✕", "Close God's Eye", is_close=True
            )

    def _build_ui(self) -> None:
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(8, 2, 8, 8)
        self._layout.setSpacing(2)

        header = _EarthHeader(self)
        header.setFixedHeight(26)
        header.setStyleSheet("background: transparent; border: none;")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(8, 0, 2, 0)
        header_layout.setSpacing(5)
        self._marker_lbl = QLabel("◈")
        self._marker_lbl.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        header_layout.addWidget(self._marker_lbl)
        self._title_lbl = QLabel("GOD'S EYE // OSIRIS")
        header_layout.addWidget(self._title_lbl)
        header_layout.addStretch(1)

        self._minimize_button = QPushButton("－")
        self._minimize_button.clicked.connect(self.minimize)
        self._minimize_button.hide()
        header_layout.addWidget(self._minimize_button)
        self._fullscreen_button = QPushButton("▢")
        self._fullscreen_button.clicked.connect(self.toggle_fullscreen)
        header_layout.addWidget(self._fullscreen_button)
        self._close_button = QPushButton("✕")
        self._close_button.clicked.connect(self._close_clicked)
        header_layout.addWidget(self._close_button)
        self._apply_header_theme()
        self._layout.addWidget(header)
        self._layout.addWidget(self._view, 1)

        self._overlay = QFrame(self)
        self._overlay.setObjectName("GodseyeOverlay")
        self._overlay.setStyleSheet(
            "QFrame#GodseyeOverlay { background: rgba(0, 0, 0, 238); "
            "border: none; }"
            "QLabel { color: #ffdcb0; background: transparent; border: none; "
            "font: 9pt 'Courier New'; }"
            "QLabel#GodseyeDetail { color: #b8936c; font: 8pt 'Courier New'; }"
            "QProgressBar { background: #101010; border: 1px solid #68421f; "
            "height: 5px; }"
            "QProgressBar::chunk { background: #ff9224; }"
            "QPushButton { background: #17100a; color: #ffb456; "
            "border: 1px solid #8a4f22; border-radius: 3px; padding: 5px 12px; "
            "font: bold 8pt 'Courier New'; }"
            "QPushButton:hover { background: #251508; border-color: #ff9224; }"
        )
        overlay_layout = QVBoxLayout(self._overlay)
        overlay_layout.setContentsMargins(18, 14, 18, 14)
        overlay_layout.addStretch(1)
        self._overlay_title = QLabel("ESTABLISHING SECURE CONNECTION…")
        self._overlay_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        overlay_layout.addWidget(self._overlay_title)
        self._overlay_detail = QLabel("Connecting to OSIRIS")
        self._overlay_detail.setObjectName("GodseyeDetail")
        self._overlay_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._overlay_detail.setWordWrap(True)
        overlay_layout.addWidget(self._overlay_detail)
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setTextVisible(False)
        self._progress.setFixedHeight(6)
        overlay_layout.addWidget(self._progress)
        self._retry_button = QPushButton("RETRY")
        self._retry_button.clicked.connect(self._retry_now)
        self._retry_button.hide()
        overlay_layout.addWidget(self._retry_button, alignment=Qt.AlignmentFlag.AlignCenter)
        overlay_layout.addStretch(1)
        self._overlay.hide()

        self._resize_grip = QSizeGrip(self)
        self._resize_grip.setStyleSheet("background: transparent;")
        self._resize_grip.setFixedSize(15, 15)

        if os.environ.get("AURA_GODSEYE_DEBUG") == "1":
            shortcut = QShortcut(QKeySequence("Ctrl+Shift+I"), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(self._toggle_devtools)

    def _enable_devtools(self) -> None:
        try:
            self._devtools_page = QWebEnginePage(self._profile, self)
            self._page.setDevToolsPage(self._devtools_page)
            self._devtools_view = QWebEngineView()
            self._devtools_view.setWindowTitle("God's Eye · Developer Tools")
            self._devtools_view.setPage(self._devtools_page)
            self._devtools_view.resize(900, 600)
        except Exception:
            self._devtools_page = None
            self._devtools_view = None
            _LOGGER.exception("Could not enable God's Eye developer tools")

    def _toggle_devtools(self) -> None:
        try:
            if self._devtools_view is not None:
                self._devtools_view.show()
                self._devtools_view.raise_()
        except Exception:
            _LOGGER.exception("Could not open God's Eye developer tools")

    def _connect_permission_handlers(self) -> None:
        try:
            if hasattr(self._page, "permissionRequested"):
                self._page.permissionRequested.connect(self._permission_requested)
            elif hasattr(self._page, "featurePermissionRequested"):
                self._page.featurePermissionRequested.connect(
                    self._legacy_permission_requested
                )
        except Exception:
            _LOGGER.exception("Could not connect God's Eye permission handlers")

    def _permission_requested(self, permission) -> None:
        try:
            origin = permission.origin()
            kind = permission.permissionType()
            kind_name = getattr(kind, "name", str(kind))
            trusted = origin.scheme().lower() == "https" and self._is_site_url(origin)
            if trusted and kind_name in {"Geolocation", "ClipboardReadWrite"}:
                permission.grant()
                _LOGGER.info("Granted OSIRIS %s permission", kind_name)
            else:
                permission.deny()
                _LOGGER.info("Denied OSIRIS %s permission", kind_name)
        except Exception:
            _LOGGER.exception("Could not resolve a God's Eye permission request")

    def _legacy_permission_requested(self, origin, feature) -> None:
        try:
            policy = QWebEnginePage.PermissionPolicy.PermissionDeniedByUser
            feature_name = getattr(feature, "name", str(feature))
            trusted = origin.scheme().lower() == "https" and self._is_site_url(origin)
            if trusted and feature_name == "Geolocation":
                policy = QWebEnginePage.PermissionPolicy.PermissionGrantedByUser
            elif trusted and feature_name == "ClipboardReadWrite":
                policy = QWebEnginePage.PermissionPolicy.PermissionGrantedByUser
            self._page.setFeaturePermission(origin, feature, policy)
            _LOGGER.info("Resolved OSIRIS %s permission: %s", feature_name, policy.name)
        except Exception:
            _LOGGER.exception("Could not resolve a legacy God's Eye permission request")

    def _connect_network_recovery(self) -> None:
        try:
            QNetworkInformation.loadDefaultBackend()
            self._network_info = QNetworkInformation.instance()
            if self._network_info is not None:
                self._network_info.reachabilityChanged.connect(
                    self._reachability_changed
                )
        except Exception:
            self._network_info = None
            _LOGGER.debug("Qt network reachability notifications are unavailable", exc_info=True)

    @staticmethod
    def _is_site_url(url: QUrl) -> bool:
        host = url.host().lower().rstrip(".")
        return host == _SITE_HOST or host.endswith("." + _SITE_HOST)

    def _host_window(self):
        main_window = self.window()
        if main_window is self:
            parent = self.parentWidget()
            if parent is not None:
                return parent.window()
        return main_window

    def _parent_area(self) -> QRect:
        parent = self.parentWidget()
        if parent is None:
            return QRect(0, 0, 1280, 800)
        if self.isWindow():
            return QRect(parent.mapToGlobal(QPoint(0, 0)), parent.size())
        return parent.rect()

    def _open_external_in_aura(self, url: QUrl) -> None:
        try:
            target = url.toString()
            main_window = self.window()
            if main_window is self:
                parent = self.parentWidget()
                if parent is not None:
                    main_window = parent.window()
            if is_stream_url(target):
                stream_signal = getattr(main_window, "_stream_cmd_sig", None)
                if stream_signal is not None:
                    stream_signal.emit("open", target, url.host() or target)
                    return
            command_signal = getattr(main_window, "_browser_cmd_sig", None)
            if command_signal is None:
                _LOGGER.warning("No A.U.R.A. in-app browser is available for %s", target)
                return
            command_signal.emit("open", target, "", url.host() or target)
        except Exception:
            _LOGGER.exception("Could not open an external OSIRIS link in A.U.R.A.")

    def _set_lifecycle_state(self, state_name: str) -> None:
        try:
            state = getattr(QWebEnginePage.LifecycleState, state_name, None)
            if state is not None:
                self._page.setLifecycleState(state)
        except Exception:
            _LOGGER.exception("Could not change the OSIRIS page lifecycle state")

    def _suppress_next_aborted_load(self, url: QUrl) -> None:
        self._suppressed_abort_url = url.toString()

    def _clear_suppressed_aborted_load(self) -> None:
        self._suppressed_abort_url = ""

    def _load_site(self) -> None:
        try:
            if self._profile_storage_error:
                self._show_error(
                    "Persistent browser storage is unavailable. Check A.U.R.A.'s "
                    "config folder permissions, then retry."
                )
                return
            self._started = True
            self._last_load_error = ""
            self._clear_suppressed_aborted_load()
            self._retry_timer.stop()
            self._show_loading()
            self._set_lifecycle_state("Active")
            self._view.setUrl(QUrl(_SITE_URL))
        except Exception:
            _LOGGER.exception("Could not load OSIRIS")
            self._show_error("A.U.R.A. could not start the embedded OSIRIS page.")

    def _show_loading(self) -> None:
        try:
            self._verifying_response = False
            self._overlay_title.setText("ESTABLISHING SECURE CONNECTION…")
            self._overlay_detail.setText("Connecting to OSIRIS")
            self._progress.setValue(0)
            self._progress.show()
            self._retry_button.hide()
            self._overlay.setGeometry(self._view.geometry())
            self._overlay.show()
            self._overlay.raise_()
        except Exception:
            _LOGGER.exception("Could not display the OSIRIS loading overlay")

    def _show_error(self, reason: str) -> None:
        try:
            self._verifying_response = False
            self._overlay_title.setText("CONNECTION UNAVAILABLE")
            self._overlay_detail.setText(reason)
            self._progress.hide()
            self._retry_button.show()
            self._overlay.setGeometry(self._view.geometry())
            self._overlay.show()
            self._overlay.raise_()
        except Exception:
            _LOGGER.exception("Could not display the OSIRIS error overlay")

    def _load_started(self) -> None:
        try:
            self._last_load_error = ""
            if self._suppressed_abort_url:
                return
            if self._osiris_bridge is not None:
                self._osiris_bridge.notify_page_loading()
            self._show_loading()
        except Exception:
            _LOGGER.exception("Could not handle the OSIRIS load-started event")

    def _load_progress(self, progress: int) -> None:
        try:
            if self._overlay.isVisible() and self._retry_button.isHidden():
                self._progress.setValue(max(0, min(int(progress), 100)))
        except Exception:
            _LOGGER.exception("Could not update OSIRIS load progress")

    def _loading_changed(self, info) -> None:
        try:
            if info.isErrorPage():
                self._last_load_error = info.errorString()
        except Exception:
            _LOGGER.exception("Could not read OSIRIS load error information")

    def _load_finished(self, ok: bool) -> None:
        try:
            if not ok:
                if self._suppressed_abort_url and not self._last_load_error:
                    self._suppressed_abort_url = ""
                    return
                self._suppressed_abort_url = ""
                if self._osiris_bridge is not None:
                    self._osiris_bridge.notify_page_loaded(False)
                self._show_error(self._human_error(self._last_load_error))
                self._schedule_retry()
                return
            self._suppressed_abort_url = ""
            self._loaded_once = True
            self._retry_count = 0
            self._retry_timer.stop()
            if self._osiris_bridge is not None:
                self._osiris_bridge.notify_page_loaded(True)
            self._verifying_response = True
            self._overlay_title.setText("VERIFYING SITE RESPONSE…")
            self._overlay_detail.setText("Checking the OSIRIS server response")
            self._progress.setValue(100)
            self._progress.show()
            self._check_http_status()
            QTimer.singleShot(200, self._probe_webgl)
        except Exception:
            _LOGGER.exception("Could not finish loading OSIRIS")
            self._show_error("OSIRIS loaded with an unexpected error.")

    @staticmethod
    def _human_error(error: str) -> str:
        text = (error or "").strip()
        lowered = text.lower()
        if any(token in lowered for token in ("name_not_resolved", "name not resolved", "dns")):
            return "The OSIRIS server could not be found. Check your internet connection."
        if any(token in lowered for token in ("internet_disconnected", "network is disconnected")):
            return "There is no internet connection. OSIRIS will retry automatically."
        if any(token in lowered for token in ("cert", "ssl", "tls")):
            return "A secure connection to OSIRIS could not be established. Check your network or system clock."
        if text:
            return "Could not load OSIRIS: " + text[:180]
        return "Could not connect to OSIRIS. Check your internet connection and retry."

    def _check_http_status(self) -> None:
        try:
            request = QNetworkRequest(QUrl(_SITE_URL))
            request.setAttribute(
                QNetworkRequest.Attribute.RedirectPolicyAttribute,
                QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy,
            )
            request.setRawHeader(
                b"User-Agent", self._profile.httpUserAgent().encode("utf-8")
            )
            reply = self._network.head(request)
            self._status_reply = reply
            reply.finished.connect(lambda current=reply: self._http_status_finished(current))
        except Exception:
            _LOGGER.exception("Could not verify the OSIRIS HTTP response")

    def _http_status_finished(self, reply) -> None:
        try:
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if status is not None and int(status) >= 400:
                self._verifying_response = False
                self._show_error(
                    f"The OSIRIS server returned HTTP {int(status)}. Retry in a moment."
                )
                self._schedule_retry()
            elif self._verifying_response:
                self._verifying_response = False
                self._overlay.hide()
        except Exception:
            _LOGGER.exception("Could not process the OSIRIS HTTP status")
            if self._verifying_response:
                self._verifying_response = False
                self._overlay.hide()
        finally:
            try:
                reply.deleteLater()
                if self._status_reply is reply:
                    self._status_reply = None
            except Exception:
                _LOGGER.exception("Could not release the OSIRIS status request")

    def _schedule_retry(self) -> None:
        try:
            if not self.isVisible():
                self._retry_when_visible = True
                return
            delay = _RETRY_DELAYS[min(self._retry_count, len(_RETRY_DELAYS) - 1)]
            self._retry_count += 1
            self._retry_timer.start(delay)
        except Exception:
            _LOGGER.exception("Could not schedule an OSIRIS retry")

    def _retry_timeout(self) -> None:
        try:
            if self.isVisible():
                self._load_site()
            else:
                self._retry_when_visible = True
        except Exception:
            _LOGGER.exception("Could not retry the OSIRIS page")

    def _retry_now(self) -> None:
        try:
            self._retry_count = 0
            self._retry_when_visible = False
            self._load_site()
        except Exception:
            _LOGGER.exception("Could not start an OSIRIS retry")

    def _reachability_changed(self, reachability) -> None:
        try:
            name = getattr(reachability, "name", str(reachability))
            if name in {"Online", "Site"} and self._overlay.isVisible():
                if self.isVisible():
                    QTimer.singleShot(0, self._retry_now)
                else:
                    self._retry_when_visible = True
        except Exception:
            _LOGGER.exception("Could not handle a network-reachability change")

    def _probe_webgl(self) -> None:
        try:
            if not self._loaded_once or self._edge_fallback_attempted:
                return
            script = (
                "(() => { try { const c = document.querySelector('canvas') || "
                "document.createElement('canvas'); return !!c.getContext('webgl2'); "
                "} catch (_) { return false; } })()"
            )
            self._page.runJavaScript(script, self._webgl_probe_finished)
        except Exception:
            _LOGGER.exception("Could not check OSIRIS WebGL support")

    def _webgl_probe_finished(self, supported) -> None:
        try:
            if supported:
                return
            self._edge_fallback_attempted = True
            if self._open_edge_fallback():
                self._show_error(
                    "WebGL is unavailable in QtWebEngine. OSIRIS was opened in "
                    "A.U.R.A.'s Edge-powered in-app browser."
                )
            else:
                self._show_error(
                    "This QtWebEngine renderer cannot provide WebGL, which OSIRIS "
                    "requires. An Edge-powered in-app browser is not available."
                )
        except Exception:
            _LOGGER.exception("Could not handle the OSIRIS WebGL capability check")

    def _open_edge_fallback(self) -> bool:
        try:
            main_window = self._host_window()
            if getattr(main_window, "_edge_broken", False):
                return False
            from ui import _edge_available

            if not _edge_available():
                return False
            open_in = getattr(main_window, "_open_in", None)
            if callable(open_in):
                open_in("edge", _SITE_URL, "", "OSIRIS")
                return True
            ensure_browser = getattr(main_window, "_ensure_browser", None)
            if not callable(ensure_browser):
                return False
            browser = ensure_browser("edge")
            if browser is None:
                return False
            browser.open_url(_SITE_URL)
            return True
        except Exception:
            _LOGGER.exception("Could not open OSIRIS in A.U.R.A.'s Edge browser")
            return False

    def _renderer_terminated(self, status, exit_code: int) -> None:
        try:
            _LOGGER.error(
                "OSIRIS renderer terminated (status=%s, exit_code=%s)",
                status,
                exit_code,
            )
            if self._osiris_bridge is not None:
                self._osiris_bridge.notify_page_loading()
            self._show_error("The OSIRIS renderer stopped unexpectedly. Retrying…")
            self._schedule_retry()
        except Exception:
            _LOGGER.exception("Could not recover from an OSIRIS renderer termination")

    def _fullscreen_requested(self, request) -> None:
        try:
            if request.toggleOn():
                if self._fullscreen_restore is None:
                    self._fullscreen_restore = (
                        self._maximized,
                        self._fullscreen,
                        QRect(self.geometry()),
                    )
                self._enter_fullscreen()
            elif self._fullscreen_restore is not None:
                was_maximized, was_fullscreen, geometry = self._fullscreen_restore
                self._fullscreen_restore = None
                if was_fullscreen:
                    self._enter_fullscreen()
                elif was_maximized:
                    self._enter_expanded()
                else:
                    self._maximized = False
                    self._fullscreen = False
                    self._minimize_button.hide()
                    self._fullscreen_button.setText("▢")
                    self._fullscreen_button.setToolTip("Maximise / restore")
                    if hasattr(self, "_layout"):
                        self._layout.setContentsMargins(8, 2, 8, 8)
                    self._last_mask_key = None
                    self.setGeometry(geometry)
                    self._sync_view_geometry()
            request.accept()
        except Exception:
            _LOGGER.exception("Could not handle an OSIRIS fullscreen request")
            try:
                request.reject()
            except Exception:
                _LOGGER.exception("Could not reject an OSIRIS fullscreen request")

    def _close_clicked(self) -> None:
        try:
            if callable(self.on_close):
                self.on_close()
            else:
                self.hide()
        except Exception:
            _LOGGER.exception("Could not close the God's Eye panel")

    def _sync_frame_mask(self, *, update_margins: bool = True) -> None:
        key = (bool(self._fullscreen), self.width(), self.height())
        if key == getattr(self, "_last_mask_key", None):
            return
        self._last_mask_key = key
        if self._fullscreen:
            if update_margins and hasattr(self, "_layout"):
                target_m = (2, 2, 2, 2)
                cm = self._layout.contentsMargins()
                if (cm.left(), cm.top(), cm.right(), cm.bottom()) != target_m:
                    self._layout.setContentsMargins(*target_m)
            self.clearMask()
            return
        if update_margins and hasattr(self, "_layout"):
            target_m = (8, 2, 8, 8)
            cm = self._layout.contentsMargins()
            if (cm.left(), cm.top(), cm.right(), cm.bottom()) != target_m:
                self._layout.setContentsMargins(*target_m)
        try:
            from ui import _hud_frame_region
            self.setMask(_hud_frame_region(self.rect(), cut=self._hud_cut))
        except Exception:
            w, h = self.width(), self.height()
            if w > 0 and h > 0:
                c = max(4.0, min(self._hud_cut, min(w, h) * 0.25))
                cs = c * 0.45
                poly = QPolygon([
                    QPoint(int(c), 0),
                    QPoint(int(w - cs), 0),
                    QPoint(w, int(cs)),
                    QPoint(w, int(h - c)),
                    QPoint(int(w - c), h),
                    QPoint(int(cs), h),
                    QPoint(0, int(h - cs)),
                    QPoint(0, int(c)),
                ])
                self.setMask(QRegion(poly))

    def paintEvent(self, _event) -> None:
        pri, _border, border_a, _text_dim = self._theme_colors()
        if pri != getattr(self, "_last_accent", ""):
            self._apply_header_theme()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.isWindow():
            p.fillRect(self.rect(), QColor(4, 3, 2))
        if self._fullscreen:
            r = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
            p.fillRect(self.rect(), QColor(4, 3, 2, 250))
            p.setPen(QPen(QColor(pri), 1.0))
            p.drawRect(r)
            hy = r.top() + self._hud_header_h
            p.setPen(QPen(QColor(border_a), 1.0))
            p.drawLine(QPointF(r.left(), hy), QPointF(r.right(), hy))
        else:
            rect = QRectF(self.rect())
            try:
                from ui import _paint_hud_frame
                _paint_hud_frame(
                    p,
                    rect,
                    cut=self._hud_cut,
                    accent_hex=pri,
                    header_h=self._hud_header_h,
                    ticks=True,
                    fan_side="left",
                )
            except Exception:
                r = rect.adjusted(0.75, 0.75, -0.75, -0.75)
                p.fillRect(r, QColor(4, 3, 2, 246))
                p.setPen(QPen(QColor(pri), 1.2))
                p.drawRect(r)
        p.end()

    def _sync_view_geometry(self) -> None:
        try:
            self._sync_frame_mask()
            if hasattr(self, "_overlay"):
                self._overlay.setGeometry(self._view.geometry())
                if self._overlay.isVisible():
                    self._overlay.raise_()
            if hasattr(self, "_resize_grip"):
                self._resize_grip.move(
                    max(0, self.width() - self._resize_grip.width() - 5),
                    max(0, self.height() - self._resize_grip.height() - 5),
                )
                self._resize_grip.setVisible(not self._fullscreen)
        except Exception:
            _LOGGER.exception("Could not synchronize God's Eye panel geometry")

    def resizeEvent(self, event) -> None:
        try:
            super().resizeEvent(event)
            self._sync_view_geometry()
        except Exception:
            _LOGGER.exception("Could not resize the God's Eye panel")

    def showEvent(self, event) -> None:
        try:
            super().showEvent(event)
            self._set_lifecycle_state("Active")
            self._sync_view_geometry()
            if not self._started:
                self._load_site()
            elif self._retry_when_visible:
                self._retry_when_visible = False
                self._retry_now()
        except Exception:
            _LOGGER.exception("Could not show the God's Eye panel")

    def hideEvent(self, event) -> None:
        try:
            self._set_lifecycle_state("Frozen")
            if self._retry_timer.isActive():
                self._retry_timer.stop()
                self._retry_when_visible = True
            super().hideEvent(event)
        except Exception:
            _LOGGER.exception("Could not pause the God's Eye panel")

    def closeEvent(self, event) -> None:
        try:
            self._retry_timer.stop()
            if self._osiris_bridge is not None:
                self._osiris_bridge.shutdown()
            self._set_lifecycle_state("Frozen")
            super().closeEvent(event)
        except Exception:
            _LOGGER.exception("Could not close the God's Eye panel cleanly")
            event.accept()

    def _expanded_rect(self) -> QRect:
        """Compute Neural Map-style centered floating geometry (84% x 82%)."""
        area = self._parent_area()
        w = min(area.width(), max(self._MIN_SIZE[0], int(area.width() * 0.84)))
        h = min(area.height(), max(self._MIN_SIZE[1], int(area.height() * 0.82)))
        return QRect(
            area.left() + (area.width() - w) // 2,
            area.top() + (area.height() - h) // 2,
            w,
            h,
        )

    def _enter_expanded(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        self._maximized = True
        self._fullscreen = False
        self._minimize_button.show()
        self._fullscreen_button.setText("▢")
        self._fullscreen_button.setToolTip("Maximise / restore")
        if hasattr(self, "_layout"):
            self._layout.setContentsMargins(8, 2, 8, 8)
        self._last_mask_key = None
        self.setGeometry(self._expanded_rect())
        self.raise_()
        self._sync_view_geometry()
        self.update()

    def _enter_fullscreen(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        self._maximized = True
        self._fullscreen = True
        self._minimize_button.show()
        self._fullscreen_button.setText("❐")
        self._fullscreen_button.setToolTip("Exit fullscreen")
        # Update margins & clear mask BEFORE resizing QWebEngineView so
        # we never mutate layout margins mid-resizeEvent.
        if hasattr(self, "_layout"):
            self._layout.setContentsMargins(2, 2, 2, 2)
        self.clearMask()
        area = self._parent_area()
        self._last_mask_key = (True, area.width(), area.height())
        self.setGeometry(area)
        self.raise_()
        self._sync_view_geometry()
        self.update()

    def maximize(self) -> None:
        """Expand to a centered Neural Map-style floating window (84% x 82%)."""
        try:
            parent = self.parentWidget()
            if parent is None or (self._maximized and not self._fullscreen):
                return
            self._enter_expanded()
        except Exception:
            _LOGGER.exception("Could not expand the God's Eye panel")

    def toggle_fullscreen(self) -> None:
        """Toggle between fullscreen and expanded (or compact -> fullscreen)."""
        try:
            if self._fullscreen:
                self._enter_expanded()
            else:
                self._enter_fullscreen()
        except Exception:
            _LOGGER.exception("Could not toggle God's Eye fullscreen")

    def minimize(self) -> None:
        try:
            parent = self.parentWidget()
            if parent is None or not self._maximized:
                return
            self._maximized = False
            self._fullscreen = False
            self._minimize_button.hide()
            self._fullscreen_button.setText("▢")
            self._fullscreen_button.setToolTip("Maximise / restore")
            if hasattr(self, "_layout"):
                self._layout.setContentsMargins(8, 2, 8, 8)
            self._last_mask_key = None
            self.resize(*self._MIN_SIZE)
            self._position_compact()
            self.raise_()
            self._sync_view_geometry()
            self.update()
        except Exception:
            _LOGGER.exception("Could not restore the compact God's Eye panel")

    def _position_compact(self) -> None:
        try:
            parent = self.parentWidget()
            if parent is None:
                return
            room = parent.findChild(QWidget, "RoomWatchBox")
            if self.isWindow():
                origin = parent.mapToGlobal(QPoint(0, 0))
                if room is not None and room.isVisible():
                    room_tl = room.mapToGlobal(QPoint(0, 0))
                    x = room_tl.x() + room.width() - self.width()
                    y = room_tl.y() + room.height() + 8
                else:
                    x = origin.x() + parent.width() - self.width() - 16
                    y = origin.y() + 64
            elif room is not None and room.isVisible():
                x = room.x() + room.width() - self.width()
                y = room.y() + room.height() + 8
            else:
                x, y = parent.width() - self.width() - 16, 64
            self.move_clamped(QPoint(x, y))
        except Exception:
            _LOGGER.exception("Could not position the compact God's Eye panel")

    def move_clamped(self, point: QPoint) -> None:
        try:
            parent = self.parentWidget()
            if parent is None:
                self.move(point)
                return
            if self.isWindow():
                origin = parent.mapToGlobal(QPoint(0, 0))
                min_x, min_y = origin.x(), origin.y()
            else:
                min_x, min_y = 0, 0
            max_x = min_x + max(0, parent.width() - self.width())
            max_y = min_y + max(0, parent.height() - self.height())
            x = max(min_x, min(point.x(), max_x))
            y = max(min_y, min(point.y(), max_y))
            self.move(x, y)
        except Exception:
            _LOGGER.exception("Could not move the God's Eye panel")

    def sync_parent_geometry(self) -> None:
        try:
            parent = self.parentWidget()
            if parent is None:
                return
            if self._fullscreen:
                self.setGeometry(self._parent_area())
            elif self._maximized:
                self.setGeometry(self._expanded_rect())
            elif self.isVisible():
                self.move_clamped(self.pos())
            self._sync_view_geometry()
        except Exception:
            _LOGGER.exception("Could not synchronize God's Eye parent geometry")

    def toggle(self) -> None:
        try:
            if self.isVisible():
                self.hide()
            else:
                self.show()
        except Exception:
            _LOGGER.exception("Could not toggle the God's Eye panel")

    def request_route(self, origin, destination) -> None:
        try:
            _LOGGER.debug(
                "OSIRIS has no documented route URL parameter; route request ignored: %s -> %s",
                str(origin).strip(),
                str(destination).strip(),
            )
            self.show()
            self.raise_()
            if not self._maximized:
                self.maximize()
        except Exception:
            _LOGGER.exception("Could not handle a God's Eye route request")

    def get_osiris_bridge(self):
        """Return the thread-safe OSIRIS control bridge bound to the Qt GUI thread."""
        if self._osiris_bridge is None:
            if self.thread() == QThread.currentThread():
                from earth.osiris_bridge import OsirisBridge

                self._osiris_bridge = OsirisBridge(self)
            else:
                _LOGGER.warning("OSIRIS bridge requested off the GUI thread before initialization")
        return self._osiris_bridge

    def handle_command(self, command, origin="", destination="") -> None:
        try:
            if command == "hide":
                self.hide()
            elif command == "minimize":
                if self._maximized:
                    self.minimize()
                else:
                    self.show()
            elif command == "maximize":
                self.show()
                self.maximize()
            elif command == "fullscreen":
                self.show()
                if not self._fullscreen:
                    self.toggle_fullscreen()
            elif command == "route" and origin and destination:
                self.request_route(origin, destination)
            elif command == "toggle":
                self.toggle()
            else:
                self.show()
                self.raise_()
        except Exception:
            _LOGGER.exception("Could not handle God's Eye command %r", command)
