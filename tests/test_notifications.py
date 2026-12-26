from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace

from core.notifications.intent import match_notification_intent
from core.notifications.listener import (
    _get_current_user_notification_listener,
    _notification_from_winrt,
    _notification_from_xml,
    _read_windows_database,
    _windows_toast_app_name,
)
from core.notifications.models import Notification
from core.notifications.priority import HIGH, priority_level, score_notification, sort_notifications
from core.notifications.store import NotificationStore
from core.notifications.bus import notification_bus
from core.notifications.center import NotificationCenter
from memory import config_manager


def _notification(title: str, body: str = "", app: str = "Calendar",
                  minutes_ago: int = 0, priority: int = 40) -> Notification:
    return Notification(
        source="app",
        app_name=app,
        title=title,
        body=body,
        timestamp=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        priority=priority,
    )


def test_windows_listener_supports_current_sdk_projection_member_names():
    listener = object()

    class GetCurrentProjection:
        @staticmethod
        def get_current():
            return listener

    class CurrentProjection:
        current = listener

    assert _get_current_user_notification_listener(GetCurrentProjection) is listener
    assert _get_current_user_notification_listener(CurrentProjection) is listener


def test_windows_toast_uses_generic_app_name_when_appmodel_projection_is_missing():
    class Item:
        @property
        def app_info(self):
            raise ModuleNotFoundError("winrt.windows.applicationmodel")

    assert _windows_toast_app_name(Item()) == "Windows"


def test_windows_toast_reads_app_name_when_appmodel_projection_is_available():
    item = SimpleNamespace(
        app_info=SimpleNamespace(display_info=SimpleNamespace(display_name="Calendar"))
    )
    assert _windows_toast_app_name(item) == "Calendar"


def test_priority_uses_app_and_urgency_overrides():
    message = _notification("OTP verification code", app="Unknown App")
    assert score_notification(message, now=datetime.now(timezone.utc)) >= 70
    assert priority_level(message.priority) == HIGH

    configured = _notification("New item", app="Calendar")
    score_notification(
        configured,
        {"app_priority_overrides": {"Calendar": "CRITICAL"}},
        now=datetime.now(timezone.utc),
    )
    assert priority_level(configured.priority) == "CRITICAL"


def test_store_deduplicates_and_limits_recent_history(tmp_path):
    store = NotificationStore(tmp_path / "notifications.json", max_entries=2)
    first = _notification("Same", "Body")
    assert store.add(first) is first
    duplicate = _notification("Same", "Body", minutes_ago=1)
    assert store.add(duplicate) is first
    store.add(_notification("Second", priority=90))
    store.add(_notification("Third", priority=70))
    assert [item.title for item in store.list()] == ["Same", "Second", "Third"][-2:]
    reloaded = NotificationStore(tmp_path / "notifications.json", max_entries=2)
    assert [item.title for item in reloaded.list()] == ["Second", "Third"]


def test_store_sorted_by_priority_then_recency():
    oldest = _notification("Old", minutes_ago=5, priority=70)
    newest = _notification("New", priority=70)
    top = _notification("Top", priority=90, minutes_ago=10)
    assert sort_notifications([oldest, top, newest]) == [top, newest, oldest]


def test_notification_intent_matching_is_local_and_natural():
    assert match_notification_intent("AURA, show and read all notifications") == "show_read"
    assert match_notification_intent("read all notifications") == "show_read"
    assert match_notification_intent("show my notifications") == "show_read"
    assert match_notification_intent("stop") == "stop"
    assert match_notification_intent("skip this") == "skip"
    assert match_notification_intent("tell me a joke") is None


def test_windows_toast_xml_extracts_title_and_body():
    notification = _notification_from_xml(
        "<toast><visual><binding><text>New message</text>"
        "<text>Hello, AURA</text></binding></visual></toast>",
        "Messenger",
        12,
    )
    assert notification.source == "system"
    assert notification.app_name == "Messenger"
    assert notification.title == "New message"
    assert notification.body == "Hello, AURA"


def test_windows_toast_listener_extracts_text_from_winrt_visual_binding():
    class Binding:
        template = "ToastGeneric"

        @staticmethod
        def get_text_elements():
            return [
                type("Text", (), {"text": "New message"})(),
                type("Text", (), {"text": "Hello, AURA"})(),
            ]

    binding = Binding()
    visual = type("Visual", (), {
        "bindings": [binding],
        "get_binding": staticmethod(
            lambda template: binding if template == "ToastGeneric" else None
        ),
    })()
    toast = type("Toast", (), {"visual": visual})()
    notification = _notification_from_winrt(toast, "Messenger", 12)
    assert notification.source == "system"
    assert notification.app_name == "Messenger"
    assert notification.id == "winrt-12"
    assert notification.title == "New message"
    assert notification.body == "Hello, AURA"


def test_windows_database_fallback_reads_from_copy(tmp_path):
    database = tmp_path / "wpndatabase.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE Notification (Id INTEGER, HandlerId TEXT, Payload TEXT)"
        )
        connection.execute(
            "INSERT INTO Notification VALUES (?, ?, ?)",
            (15, "Messenger", "<toast><text>Title</text><text>Body</text></toast>"),
        )
    rows = _read_windows_database(database)
    assert len(rows) == 1
    assert rows[0][1].app_name == "Messenger"
    assert rows[0][1].title == "Title"
    assert rows[0][1].body == "Body"


def test_center_filters_blocked_apps_and_publishes_local_items(tmp_path):
    class ListenerStub:
        def on_notification(self, _callback):
            pass

        def stop(self):
            pass

    store = NotificationStore(tmp_path / "history.json")
    center = NotificationCenter(
        config={
            "notifications_enabled": True,
            "max_stored_notifications": 200,
            "blocked_apps": ["Blocked App"],
            "app_priority_overrides": {},
        },
        store=store,
        listener=ListenerStub(),
    )
    forwarded = []
    center.subscribe(forwarded.append)
    try:
        notification_bus.publish(_notification("Blocked", app="Blocked App"))
        notification_bus.publish(_notification("Allowed", app="Messenger"))
        assert [item.title for item in store.list()] == ["Allowed"]
        assert [item.title for item in forwarded] == ["Allowed"]
    finally:
        center.stop()


def test_model_router_notice_is_stored_without_a_toast():
    from ui import MainWindow

    refreshed = []
    toasts = []
    window = SimpleNamespace(
        isVisible=lambda: True,
        isMinimized=lambda: False,
        _face_mode="",
        _notification_toasts=SimpleNamespace(enqueue=toasts.append),
        _notification_panel=SimpleNamespace(
            isVisible=lambda: True,
            refresh=lambda: refreshed.append(True),
        ),
    )
    notice = _notification("Assistant update", "Using a faster model.")
    notice.category = "model_router"

    MainWindow._on_notification(window, notice)

    assert toasts == []
    assert refreshed == [True]


def test_model_router_notice_shows_toast_when_panel_hidden():
    from ui import MainWindow

    toasts = []
    window = SimpleNamespace(
        isVisible=lambda: True,
        isMinimized=lambda: False,
        _face_mode="",
        _notification_toasts=SimpleNamespace(enqueue=toasts.append),
        _notification_panel=SimpleNamespace(
            isVisible=lambda: False,
            refresh=lambda: None,
        ),
    )
    notice = _notification("Model selected", "Using gemini-helium (deep) for cad design.")
    notice.category = "model_router"
    notice.priority = 15

    MainWindow._on_notification(window, notice)

    assert toasts == [notice]


def test_publish_model_router_notice_publishes_hud_notification():
    from ui import MainWindow

    published = []
    unsubscribe = notification_bus.subscribe(published.append)
    try:
        MainWindow._publish_model_router_notice(
            SimpleNamespace(), "Using gemini-helium (deep) for cad design."
        )
    finally:
        unsubscribe()

    assert len(published) == 1
    notice = published[0]
    assert notice.source == "app"
    assert notice.app_name == "A.U.R.A."
    assert notice.title == "Model selected"
    assert notice.body == "Using gemini-helium (deep) for cad design."
    assert notice.category == "model_router"
    assert notice.priority == 15


def test_center_allows_distinct_command_model_selected_notices_within_dedupe_window(tmp_path):
    class ListenerStub:
        def on_notification(self, _callback):
            pass

        def stop(self):
            pass

    store = NotificationStore(tmp_path / "history.json")
    center = NotificationCenter(
        config={
            "notifications_enabled": True,
            "max_stored_notifications": 200,
            "blocked_apps": [],
            "app_priority_overrides": {},
        },
        store=store,
        listener=ListenerStub(),
    )
    forwarded = []
    center.subscribe(forwarded.append)
    try:
        for _ in range(2):
            notification_bus.publish(Notification(
                source="app",
                app_name="A.U.R.A.",
                title="Model selected",
                body="Using gemini-3.5-flash-lite (fast) for chat.",
                priority=15,
                category="model_router",
            ))
        assert len(forwarded) == 2
        assert len(store.list()) == 2
    finally:
        center.stop()


def test_notification_config_defaults_and_clamps(monkeypatch):
    monkeypatch.setattr(
        config_manager,
        "load_api_keys",
        lambda: {
            "toast_timeout_seconds": 9,
            "max_visible_toasts": 0,
            "blocked_apps": ["Messenger"],
        },
    )
    settings = config_manager.get_notifications_config()
    assert settings["notifications_enabled"] is True
    assert settings["toast_timeout_seconds"] == 5.0
    assert settings["max_visible_toasts"] == 1
    assert settings["blocked_apps"] == ["Messenger"]


def test_notification_toasts_and_panel_sit_at_bottom_beside_system_stats(tmp_path):
    from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget
    from ui import MainWindow, NotificationListPanel, NotificationToastManager, StatsBox

    _app = QApplication.instance() or QApplication([])
    central = QWidget()
    central.resize(1280, 720)

    left_panel = QWidget(central)
    lay = QVBoxLayout(left_panel)
    lay.setContentsMargins(0, 0, 0, 0)
    stats_box = StatsBox(left_panel)
    lay.addWidget(stats_box)
    left_panel.setGeometry(10, central.height() - stats_box.height() - 10,
                           stats_box.width(), stats_box.height())

    store = NotificationStore(tmp_path / "notifications.json", max_entries=50)
    center = NotificationCenter(
        config={
            "notifications_enabled": True,
            "max_stored_notifications": 50,
            "blocked_apps": [],
            "app_priority_overrides": {},
        },
        store=store,
        listener=SimpleNamespace(on_notification=lambda _cb: None, stop=lambda: None),
    )

    first = _notification("First", "First body")
    second = _notification("Second", "Second body")
    third = _notification("Third", "Third body")
    store.add(first)
    store.add(second)

    panel = NotificationListPanel(
        center,
        lambda _enabled: None,
        lambda _n: None,
        parent=central,
    )
    panel.hide()

    fake_win = SimpleNamespace(
        centralWidget=lambda: central,
        _notification_panel=panel,
        _notification_center=center,
        _stats_box=stats_box,
        _left_panel=left_panel,
        _title_bar=SimpleNamespace(height=lambda: 38),
        _header_w=SimpleNamespace(height=lambda: 54),
        isVisible=lambda: True,
        isMinimized=lambda: False,
        _face_mode="",
        on_notification_read=None,
        write_log=lambda _msg: None,
    )
    fake_win._position_notification_panel = lambda: MainWindow._position_notification_panel(fake_win)

    manager = NotificationToastManager(
        central,
        stats_box,
        timeout_seconds=3.0,
        max_visible=4,
        left_panel=left_panel,
        on_show_list=lambda: MainWindow.show_notifications_panel(fake_win, read_aloud=False),
    )
    fake_win._notification_toasts = manager

    # Single notification: only 1 toast shown, no "Show the List" box.
    manager.enqueue(first)
    assert len(manager._visible) == 1
    assert manager._list_box.isHidden()

    toast_first = manager._visible[first.id]
    stats_right = left_panel.x() + stats_box.width()
    stats_bottom = left_panel.y() + stats_box.height()

    assert toast_first.x() == stats_right + 10
    assert toast_first.y() + toast_first.height() == stats_bottom

    # Second simultaneous notification: still shows only 1 toast, plus "Show the List" box.
    manager.enqueue(second)
    assert len(manager._visible) == 1
    assert first.id in manager._visible
    assert len(manager._queue) == 1
    assert not manager._list_box.isHidden()
    assert manager._list_box.button.text() == "Show the List"
    assert manager._list_box.count_label.text() == "2"
    assert manager._list_box.x() == stats_right + 10
    assert manager._list_box.y() + manager._list_box.height() < toast_first.y()

    # Maximizing the single active notification stays beside System Stats.
    manager.maximize(first)
    card = manager._details[first.id]
    assert card.x() == stats_right + 10
    assert card.y() + card.height() == stats_bottom

    # Clicking "Show the List" clears the toast/prompt and opens the list beside System Stats.
    central.show()
    manager._list_box.button.click()
    assert not manager._visible
    assert not manager._queue
    assert manager._list_box.isHidden()
    assert panel.isVisible()
    assert panel.x() == stats_right + 10
    assert panel.y() + panel.height() == stats_bottom
    assert set(panel._rows) == {first.id, second.id}

    # New notification arriving while viewing the list is added in real time.
    store.add(third)
    MainWindow._on_notification(fake_win, third)
    assert third.id in panel._rows
    assert not manager._visible

    # When System Stats is hidden, the panel and toasts fall back to the bottom-left slot.
    panel.hide()
    stats_box.hide()
    manager.enqueue(third)
    MainWindow._position_notification_panel(fake_win)
    t3 = manager._visible[third.id]
    t3_anim = getattr(t3, "_position_animation", None)
    t3_target = t3_anim.endValue() if t3_anim is not None else t3.pos()
    assert t3_target.x() == 10
    assert panel.x() == 10
    assert panel.y() + panel.height() == central.height() - 10

    manager.clear()
    center.stop()
    central.close()


def test_floating_notification_panel_and_detail_card_stay_on_top(tmp_path):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget
    from ui import MainWindow, NotificationListPanel, NotificationToastManager

    _app = QApplication.instance() or QApplication([])
    main = QMainWindow()
    main.setGeometry(120, 90, 1280, 720)
    central = QWidget(main)
    main.setCentralWidget(central)
    main.show()

    store = NotificationStore(tmp_path / "notifications.json", max_entries=50)
    center = NotificationCenter(
        config={
            "notifications_enabled": True,
            "max_stored_notifications": 50,
            "blocked_apps": [],
            "app_priority_overrides": {},
        },
        store=store,
        listener=SimpleNamespace(on_notification=lambda _cb: None, stop=lambda: None),
    )
    item = _notification("Alert", "Check drive")
    store.add(item)

    panel = NotificationListPanel(
        center,
        lambda _enabled: None,
        lambda _n: None,
        parent=main,
        floating=True,
    )
    panel.hide()
    assert panel.isWindow()
    assert bool(panel.windowFlags() & Qt.WindowType.Tool)
    assert bool(panel.windowFlags() & Qt.WindowType.FramelessWindowHint)

    # Simulate an owned floating panel (like FxGraphPanel / NewsVideoPanel).
    other = QWidget(main, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
    other.setGeometry(200, 180, 400, 300)
    other.show()
    other.raise_()

    fake_win = SimpleNamespace(
        centralWidget=lambda: central,
        _notification_panel=panel,
        _notification_center=center,
        _stats_box=None,
        _left_panel=None,
        _title_bar=SimpleNamespace(height=lambda: 38),
        _header_w=SimpleNamespace(height=lambda: 54),
        on_notification_read=None,
        write_log=lambda _msg: None,
    )
    fake_win._position_notification_panel = lambda: MainWindow._position_notification_panel(fake_win)
    manager = NotificationToastManager(
        central,
        None,
        timeout_seconds=3.0,
        max_visible=1,
        on_show_list=lambda: None,
    )
    fake_win._notification_toasts = manager

    MainWindow.show_notifications_panel(fake_win, read_aloud=False)
    assert panel.isVisible()
    expected_bottom_left = central.mapToGlobal(QPoint(10, central.height() - 10))
    assert panel.x() == expected_bottom_left.x()
    assert panel.y() + panel.height() == expected_bottom_left.y()

    # Re-raising after another floating panel opens keeps the list on top.
    other.raise_()
    MainWindow._raise_notification_panel_if_visible(fake_win)
    assert panel.isVisible()

    # Maximizing from the floating list opens a floating detail card in global coords.
    manager.maximize(item, floating=True)
    card = manager._details[item.id]
    assert card.isWindow()
    assert card.isVisible()
    assert card.x() == expected_bottom_left.x()
    assert card.y() + card.height() == expected_bottom_left.y()

    manager.clear()
    panel.close()
    other.close()
    center.stop()
    main.close()
