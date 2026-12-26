"""PyQt6 pairing & settings dialog for Room Watch Telegram alerts."""

from __future__ import annotations

from datetime import datetime
import html
from io import BytesIO
import threading
from typing import Any, Callable

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from core.room_watch_alerts.client import (
    RelayClient,
    RelayError,
    build_pairing_link,
    normalize_relay_url,
)
from core.room_watch_alerts.secrets import (
    KeyringUnavailableError,
    RoomWatchSecretStore,
)


def _render_qr_pixmap(url: str, size: int = 164) -> QPixmap | None:
    """Render a QR code for ``url`` strictly in memory (uses qrcode[pil])."""
    if not url:
        return None
    try:
        import qrcode

        qr = qrcode.QRCode(
            box_size=5,
            border=2,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
        )
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = BytesIO()
        img.save(buf, format="PNG")
        px = QPixmap()
        if not px.loadFromData(buf.getvalue()):
            return None
        return px.scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    except Exception:
        return None


class RoomWatchAlertsDialog(QDialog):
    """Opt-in Room Watch Telegram alerts pairing & configuration dialog."""

    config_changed = pyqtSignal()
    _op_done = pyqtSignal(str, bool, object)  # (kind, ok, payload)

    def __init__(
        self,
        parent=None,
        *,
        config_loader: Callable[[], dict[str, Any]] | None = None,
        config_saver: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        face_enrolled_check: Callable[[], bool] | None = None,
        secret_store: RoomWatchSecretStore | None = None,
        client_factory: Callable[[str, str, str], RelayClient] | None = None,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        from memory.config_manager import (
            get_room_watch_alerts_config,
            save_room_watch_alerts_config,
        )

        self._config_loader = config_loader or get_room_watch_alerts_config
        self._config_saver = config_saver or save_room_watch_alerts_config
        self._face_enrolled_check = face_enrolled_check or (lambda: False)
        self._secret_store = secret_store or RoomWatchSecretStore()
        self._client_factory = client_factory or (
            lambda url, dev_id, secret: RelayClient(url, dev_id, secret)
        )
        if callable(on_changed):
            self.config_changed.connect(on_changed)

        self._pair_link = ""
        self._busy = False
        self._poll_in_flight = False
        self._closed = False

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2500)
        self._poll_timer.timeout.connect(self._poll_pair_status)

        self.setWindowTitle("Room Watch Alerts")
        self.setModal(True)
        self.setMinimumWidth(440)
        self.setStyleSheet("""
            QDialog { background: #070604; color: #ffdcb0; border: 1px solid #8a4f22; }
            QLabel { color: #ffdcb0; background: transparent; }
            QCheckBox { color: #ffdcb0; background: transparent; spacing: 8px; }
            QCheckBox::indicator { width: 15px; height: 15px; }
            QCheckBox::indicator:unchecked { border: 1px solid #ff9224; background: #000000; }
            QCheckBox::indicator:checked { background: #ff9224; border: 1px solid #ff9224; }
            QSpinBox {
                background: #100c08; color: #ffdcb0;
                border: 1px solid #8a4f22; padding: 3px 6px;
            }
            QPushButton {
                background: #100c08; color: #ff9224;
                border: 1px solid #8a4f22; padding: 6px 12px;
                font-family: "Courier New"; font-weight: bold;
            }
            QPushButton:hover { border-color: #ff9224; background: #2c1400; }
            QPushButton:disabled { color: #6c5138; border-color: #3d2817; }
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("◈  ROOM WATCH ALERTS (TELEGRAM)")
        title.setFont(QFont("Courier New", 11, QFont.Weight.Bold))
        title.setStyleSheet("color: #ff9224; letter-spacing: 1px;")
        root.addWidget(title)

        self._status_lbl = QLabel("")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        root.addWidget(self._status_lbl)

        self._enable_chk = QCheckBox("Enable Telegram intruder alerts (off by default)")
        self._enable_chk.setFont(QFont("Courier New", 9))
        self._enable_chk.toggled.connect(self._on_enable_toggled)
        root.addWidget(self._enable_chk)

        cool_row = QHBoxLayout()
        cool_lbl = QLabel("Alert cooldown (seconds):")
        cool_lbl.setFont(QFont("Courier New", 8))
        cool_lbl.setStyleSheet("color: #cf9a5c;")
        cool_row.addWidget(cool_lbl)
        cool_row.addStretch(1)
        self._cooldown_spin = QSpinBox()
        self._cooldown_spin.setRange(30, 3600)
        self._cooldown_spin.setSingleStep(15)
        self._cooldown_spin.valueChanged.connect(self._on_cooldown_changed)
        cool_row.addWidget(self._cooldown_spin)
        root.addLayout(cool_row)

        self._face_lbl = QLabel("")
        self._face_lbl.setWordWrap(True)
        self._face_lbl.setFont(QFont("Consolas", 8))
        self._face_lbl.setStyleSheet("color: #cf9a5c;")
        root.addWidget(self._face_lbl)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #5a341a;")
        root.addWidget(sep)

        # Pairing instructions (link + QR code — no typed username/ID!)
        self._pair_hint_lbl = QLabel(
            "Open the pairing link or scan the QR code in Telegram, then tap Start."
        )
        self._pair_hint_lbl.setWordWrap(True)
        self._pair_hint_lbl.setFont(QFont("Consolas", 8))
        self._pair_hint_lbl.setStyleSheet("color: #cf9a5c;")
        root.addWidget(self._pair_hint_lbl)

        self._qr_lbl = QLabel("")
        self._qr_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._qr_lbl.setFixedHeight(176)
        self._qr_lbl.setStyleSheet("background: #ffffff; border: 1px solid #8a4f22; color: #333;")
        self._qr_lbl.hide()
        root.addWidget(self._qr_lbl)

        link_row = QHBoxLayout()
        self._link_lbl = QLabel("")
        self._link_lbl.setOpenExternalLinks(True)
        self._link_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction
        )
        self._link_lbl.setWordWrap(True)
        self._link_lbl.setFont(QFont("Consolas", 8))
        self._link_lbl.setStyleSheet("color: #ff9224;")
        link_row.addWidget(self._link_lbl, 1)
        self._copy_btn = QPushButton("COPY LINK")
        self._copy_btn.setFixedHeight(26)
        self._copy_btn.clicked.connect(self._copy_link)
        self._copy_btn.hide()
        link_row.addWidget(self._copy_btn)
        root.addLayout(link_row)

        self._linked_lbl = QLabel("")
        self._linked_lbl.setWordWrap(True)
        self._linked_lbl.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        root.addWidget(self._linked_lbl)

        btn_row = QHBoxLayout()
        self._pair_btn = QPushButton("PAIR WITH TELEGRAM")
        self._pair_btn.clicked.connect(self._start_pairing)
        btn_row.addWidget(self._pair_btn)

        self._test_btn = QPushButton("SEND TEST ALERT")
        self._test_btn.clicked.connect(self._send_test_alert)
        btn_row.addWidget(self._test_btn)

        self._unlink_btn = QPushButton("UNLINK")
        self._unlink_btn.clicked.connect(self._unlink)
        btn_row.addWidget(self._unlink_btn)
        root.addLayout(btn_row)

        privacy = QLabel(
            "Privacy & limits: When enabled, alert photos are sent through "
            "Cloudflare and Telegram (never saved on the relay or PC disk). "
            "Tell anyone who shares this space and follow local law. Your PC "
            "must stay awake and online, the shared relay has free-tier limits, "
            "and your webcam indicator light may turn on. Device secrets are "
            "stored only in your OS credential store (keyring)."
        )
        privacy.setWordWrap(True)
        privacy.setFont(QFont("Consolas", 7))
        privacy.setStyleSheet("color: #8a5a34;")
        root.addWidget(privacy)

        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close_btn = QPushButton("CLOSE")
        close_btn.clicked.connect(self.accept)
        close_row.addWidget(close_btn)
        root.addLayout(close_row)

        self._op_done.connect(self._handle_op_done)
        self._refresh_ui()

    def _relay_ready(self, cfg: dict[str, Any]) -> tuple[bool, str]:
        raw_url = str(cfg.get("relay_url") or "").strip()
        bot_user = str(cfg.get("bot_username") or "").strip().lstrip("@")
        if not raw_url or not bot_user:
            return (
                False,
                "Relay not configured yet. Set room_watch_alerts.relay_url and "
                "bot_username in config/api_keys.json (see docs/ROOMWATCH_ALERTS.md).",
            )
        try:
            normalize_relay_url(raw_url)
        except RelayError as exc:
            return False, str(exc)
        if not self._secret_store.is_available():
            return (
                False,
                "OS credential store (keyring) is unavailable. Device secrets "
                "cannot be saved safely in plain text.",
            )
        return True, ""

    def _refresh_ui(self) -> None:
        cfg = dict(self._config_loader() or {})
        self._enable_chk.blockSignals(True)
        self._enable_chk.setChecked(bool(cfg.get("enabled", False)))
        self._enable_chk.blockSignals(False)

        self._cooldown_spin.blockSignals(True)
        try:
            self._cooldown_spin.setValue(max(30, min(3600, int(cfg.get("cooldown_seconds", 120)))))
        except (TypeError, ValueError):
            self._cooldown_spin.setValue(120)
        self._cooldown_spin.blockSignals(False)

        if self._face_enrolled_check():
            self._face_lbl.setText(
                "Face data enrolled — your face suppresses intruder alerts."
            )
        else:
            self._face_lbl.setText(
                "No face enrolled yet — any confirmed person will trigger an "
                "\"Unidentified person\" alert. Enrol Face Unlock to ignore yourself."
            )

        ready, reason = self._relay_ready(cfg)
        paired = bool(cfg.get("paired", False))
        tg_user = str(cfg.get("paired_username") or "").strip()

        if not ready:
            self._status_lbl.setText(reason)
            self._status_lbl.setStyleSheet("color: #ff6b00;")
        elif paired:
            self._status_lbl.setText(
                "Status: Linked" + (f" to {tg_user}" if tg_user else "")
            )
            self._status_lbl.setStyleSheet("color: #00ff88;")
        else:
            self._status_lbl.setText("Status: Ready to pair with Telegram.")
            self._status_lbl.setStyleSheet("color: #ffdcb0;")

        if paired:
            self._linked_lbl.setText(
                f"Linked Telegram account: {tg_user or '(connected)'}"
            )
            self._linked_lbl.setStyleSheet("color: #00ff88;")
        else:
            self._linked_lbl.setText("")

        self._pair_btn.setEnabled(ready and not self._busy)
        self._test_btn.setEnabled(ready and paired and not self._busy)
        self._unlink_btn.setEnabled(ready and paired and not self._busy)
        self._enable_chk.setEnabled(ready or bool(cfg.get("enabled", False)))

    def _on_enable_toggled(self, checked: bool) -> None:
        self._config_saver({"enabled": bool(checked)})
        self.config_changed.emit()
        self._refresh_ui()

    def _on_cooldown_changed(self, value: int) -> None:
        self._config_saver({"cooldown_seconds": int(value)})
        self.config_changed.emit()

    def _copy_link(self) -> None:
        if not self._pair_link:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._pair_link)
        self._status_lbl.setText("Pairing link copied to clipboard.")
        self._status_lbl.setStyleSheet("color: #00ff88;")

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self._busy = busy
        if message:
            self._status_lbl.setText(message)
            self._status_lbl.setStyleSheet("color: #ff9224;")
        self._pair_btn.setEnabled(not busy)
        self._test_btn.setEnabled(not busy)
        self._unlink_btn.setEnabled(not busy)

    def _start_pairing(self) -> None:
        cfg = dict(self._config_loader() or {})
        ready, reason = self._relay_ready(cfg)
        if not ready:
            self._status_lbl.setText(reason)
            self._status_lbl.setStyleSheet("color: #ff3355;")
            return

        self._poll_timer.stop()
        self._set_busy(True, "Requesting single-use pairing code…")
        relay_url = str(cfg["relay_url"]).strip()
        bot_username = str(cfg["bot_username"]).strip().lstrip("@")
        device_id = str(cfg.get("device_id") or "").strip()
        secret = self._secret_store.get_device_secret(device_id) if device_id else None

        def _worker() -> None:
            try:
                if device_id and secret:
                    client = self._client_factory(relay_url, device_id, secret)
                    try:
                        res = client.new_pair_code()
                        pair_code = str(res.get("pair_code") or "").strip()
                        if not pair_code:
                            raise RelayError("Relay did not return a pairing code.")
                        self._op_done.emit(
                            "pair_code",
                            True,
                            {
                                "device_id": device_id,
                                "bot_username": bot_username,
                                "pair_code": pair_code,
                            },
                        )
                        return
                    except RelayError as exc:
                        # Re-register only if the relay no longer recognises this device.
                        if exc.status != 401:
                            raise

                anon = self._client_factory(relay_url, "", "")
                reg = anon.register()
                new_id = str(reg.get("device_id") or "").strip()
                new_secret = str(reg.get("device_secret") or "").strip()
                pair_code = str(reg.get("pair_code") or "").strip()
                if not (new_id and new_secret and pair_code):
                    raise RelayError("Relay returned incomplete registration data.")
                self._secret_store.set_device_secret(new_secret, new_id)
                self._op_done.emit(
                    "pair_code",
                    True,
                    {
                        "device_id": new_id,
                        "bot_username": bot_username,
                        "pair_code": pair_code,
                    },
                )
            except (RelayError, KeyringUnavailableError) as exc:
                self._op_done.emit("pair_code", False, str(exc))
            except Exception as exc:
                self._op_done.emit("pair_code", False, f"Pairing failed ({type(exc).__name__}).")

        threading.Thread(target=_worker, daemon=True, name="room-watch-pair").start()

    def _poll_pair_status(self) -> None:
        if self._poll_in_flight or self._closed:
            return
        cfg = dict(self._config_loader() or {})
        relay_url = str(cfg.get("relay_url") or "").strip()
        device_id = str(cfg.get("device_id") or "").strip()
        secret = self._secret_store.get_device_secret(device_id) if device_id else None
        if not (relay_url and device_id and secret):
            self._poll_timer.stop()
            return

        self._poll_in_flight = True

        def _worker() -> None:
            try:
                client = self._client_factory(relay_url, device_id, secret)
                status = client.pair_status()
                self._op_done.emit("pair_status", True, status)
            except Exception as exc:
                self._op_done.emit("pair_status", False, str(exc))

        threading.Thread(target=_worker, daemon=True, name="room-watch-pair-poll").start()

    def _send_test_alert(self) -> None:
        cfg = dict(self._config_loader() or {})
        relay_url = str(cfg.get("relay_url") or "").strip()
        device_id = str(cfg.get("device_id") or "").strip()
        secret = self._secret_store.get_device_secret(device_id) if device_id else None
        if not (relay_url and device_id and secret):
            self._status_lbl.setText("Pair with Telegram before sending a test alert.")
            self._status_lbl.setStyleSheet("color: #ff3355;")
            return
        self._set_busy(True, "Sending test alert…")
        local_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        def _worker() -> None:
            try:
                client = self._client_factory(relay_url, device_id, secret)
                client.send_test_alert(local_time=local_time)
                self._op_done.emit("test_alert", True, None)
            except RelayError as exc:
                self._op_done.emit("test_alert", False, str(exc))
            except Exception as exc:
                self._op_done.emit("test_alert", False, f"Test failed ({type(exc).__name__}).")

        threading.Thread(target=_worker, daemon=True, name="room-watch-test").start()

    def _unlink(self) -> None:
        self._poll_timer.stop()
        cfg = dict(self._config_loader() or {})
        relay_url = str(cfg.get("relay_url") or "").strip()
        device_id = str(cfg.get("device_id") or "").strip()
        secret = self._secret_store.get_device_secret(device_id) if device_id else None
        self._set_busy(True, "Unlinking Telegram…")

        def _worker() -> None:
            err_note = ""
            if relay_url and device_id and secret:
                try:
                    client = self._client_factory(relay_url, device_id, secret)
                    client.unlink()
                except Exception as exc:
                    err_note = str(exc)
            if device_id:
                self._secret_store.delete_device_secret(device_id)
            self._op_done.emit("unlink", True, err_note)

        threading.Thread(target=_worker, daemon=True, name="room-watch-unlink").start()

    def _handle_op_done(self, kind: str, ok: bool, payload: Any) -> None:
        if self._closed:
            return
        if kind == "pair_status":
            self._poll_in_flight = False
            if ok and isinstance(payload, dict) and payload.get("paired"):
                self._poll_timer.stop()
                username = str(payload.get("telegram_username") or "").strip()
                self._config_saver(
                    {"paired": True, "paired_username": username}
                )
                self.config_changed.emit()
                self._pair_link = ""
                self._qr_lbl.hide()
                self._link_lbl.setText("")
                self._copy_btn.hide()
                self._refresh_ui()
            return

        self._busy = False
        if kind == "pair_code":
            if not ok:
                self._refresh_ui()
                self._status_lbl.setText(str(payload))
                self._status_lbl.setStyleSheet("color: #ff3355;")
                return
            device_id = payload["device_id"]
            bot_username = payload["bot_username"]
            pair_code = payload["pair_code"]
            self._config_saver(
                {
                    "device_id": device_id,
                    "paired": False,
                    "paired_username": "",
                }
            )
            self.config_changed.emit()
            self._pair_link = build_pairing_link(bot_username, pair_code)
            safe_link = html.escape(self._pair_link, quote=True)
            self._link_lbl.setText(
                f'<a href="{safe_link}" style="color:#ff9224;">{safe_link}</a>'
            )
            self._copy_btn.show()
            px = _render_qr_pixmap(self._pair_link)
            if px is not None:
                self._qr_lbl.setPixmap(px)
            else:
                self._qr_lbl.clear()
                self._qr_lbl.setText("Install qrcode[pil] to show QR code.")
            self._qr_lbl.show()
            self._refresh_ui()
            self._status_lbl.setText(
                "Waiting for you to tap Start in Telegram (link expires in 10 min)…"
            )
            self._status_lbl.setStyleSheet("color: #ff9224;")
            self._poll_timer.start()
            return

        if kind == "test_alert":
            self._refresh_ui()
            if ok:
                self._status_lbl.setText("Test alert sent. Check Telegram.")
                self._status_lbl.setStyleSheet("color: #00ff88;")
            else:
                self._status_lbl.setText(f"Test alert failed: {payload}")
                self._status_lbl.setStyleSheet("color: #ff3355;")
            return

        if kind == "unlink":
            self._pair_link = ""
            self._qr_lbl.hide()
            self._link_lbl.setText("")
            self._copy_btn.hide()
            self._config_saver(
                {"device_id": "", "paired": False, "paired_username": ""}
            )
            self.config_changed.emit()
            self._refresh_ui()
            if payload:
                self._status_lbl.setText(
                    f"Unlinked locally (relay note: {payload})."
                )
                self._status_lbl.setStyleSheet("color: #ff9224;")
            else:
                self._status_lbl.setText("Unlinked from Telegram.")
                self._status_lbl.setStyleSheet("color: #ffdcb0;")

    def _shutdown_timers(self) -> None:
        self._closed = True
        self._poll_timer.stop()

    def accept(self) -> None:
        self._shutdown_timers()
        super().accept()

    def reject(self) -> None:
        self._shutdown_timers()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._shutdown_timers()
        super().closeEvent(event)
