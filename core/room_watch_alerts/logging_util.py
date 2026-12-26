"""Dedicated file-only logger for silent Room Watch alerts.

Alert, network, polling, and remote-lock events MUST NOT appear in the UI log,
chat window, notification panel, TTS, or popups. Everything goes solely to
``logs/room_watch_alerts.log`` (already git-ignored and updater-protected).
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading

_LOCK = threading.Lock()
_LOGGER: logging.Logger | None = None


def _default_log_path() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent.parent.parent
    return base / "logs" / "room_watch_alerts.log"


def get_alert_logger(log_path: Path | None = None) -> logging.Logger:
    """Return the isolated rotating file logger for Room Watch alerts."""
    global _LOGGER
    with _LOCK:
        if _LOGGER is not None and log_path is None:
            return _LOGGER
        logger = logging.getLogger("aura.room_watch_alerts")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if not logger.handlers or log_path is not None:
            target = Path(log_path) if log_path is not None else _default_log_path()
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    target,
                    maxBytes=1_048_576,
                    backupCount=3,
                    encoding="utf-8",
                )
                handler.setFormatter(
                    logging.Formatter(
                        "%(asctime)s  %(levelname)s  %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S",
                    )
                )
                if log_path is not None:
                    for existing in list(logger.handlers):
                        logger.removeHandler(existing)
                        try:
                            existing.close()
                        except Exception:
                            pass
                logger.addHandler(handler)
            except OSError:
                if not logger.handlers:
                    logger.addHandler(logging.NullHandler())
        if log_path is None:
            _LOGGER = logger
        return logger
