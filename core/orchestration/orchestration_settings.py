"""Settings, paths, and rotating file logger for the orchestration subsystem."""
from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

_BASE_DIR = Path(__file__).resolve().parent.parent.parent
_CONFIG_PATH = _BASE_DIR / "config" / "orchestration_settings.json"
_LOG_PATH = _BASE_DIR / "logs" / "orchestration.log"
_DB_PATH = _BASE_DIR / "memory" / "orchestration.db"

DEFAULT_RESOURCE_LIMITS: dict[str, int] = {
    "lightweight_python": 4,
    "network": 3,
    "disk": 2,
    "model": 1,
    "browser": 1,
    "desktop": 1,
    "cpu": 2,
    "general": 3,
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "orchestration_enabled": True,
    "kill_switch_triggered": False,
    "max_total_workers": 6,
    "default_task_timeout": 45.0,
    "planner_timeout": 20.0,
    "max_plan_tasks": 12,
    "verification_enabled": True,
    "memory_reuse_enabled": True,
    "memory_similarity_threshold": 0.72,
    "resource_limits": dict(DEFAULT_RESOURCE_LIMITS),
    "db_path": str(_DB_PATH),
    "log_path": str(_LOG_PATH),
}

_LOGGER: logging.Logger | None = None


def get_logger(name: str = "aura.orchestration") -> logging.Logger:
    """Return a logger that writes exclusively to a rotating log file."""
    global _LOGGER
    if _LOGGER is None:
        logger = logging.getLogger("aura.orchestration")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if not logger.handlers:
            try:
                _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    str(_LOG_PATH),
                    maxBytes=2 * 1024 * 1024,
                    backupCount=3,
                    encoding="utf-8",
                )
            except OSError:
                handler = logging.NullHandler()
            formatter = logging.Formatter(
                "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
            )
            handler.setFormatter(formatter)
            logger.addHandler(handler)
        _LOGGER = logger
    return logging.getLogger(name)


def load_settings(path: Path | None = None) -> dict[str, Any]:
    """Load orchestration settings merged with defaults."""
    target = path or _CONFIG_PATH
    merged: dict[str, Any] = {
        **DEFAULT_SETTINGS,
        "resource_limits": dict(DEFAULT_RESOURCE_LIMITS),
    }
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                limits = raw.get("resource_limits")
                for k, v in raw.items():
                    if k != "resource_limits":
                        merged[k] = v
                if isinstance(limits, dict):
                    for lk, lv in limits.items():
                        try:
                            merged["resource_limits"][str(lk)] = max(1, int(lv))
                        except (TypeError, ValueError):
                            pass
        except Exception as exc:
            get_logger().warning("Failed to load orchestration settings: %s", exc)
    return merged


def save_settings(updates: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Persist updated orchestration settings to disk."""
    target = path or _CONFIG_PATH
    current = load_settings(target)
    for k, v in updates.items():
        if k == "resource_limits" and isinstance(v, dict):
            for lk, lv in v.items():
                try:
                    current["resource_limits"][str(lk)] = max(1, int(lv))
                except (TypeError, ValueError):
                    pass
        else:
            current[k] = v
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


def is_orchestration_enabled(path: Path | None = None) -> bool:
    """Return True only when orchestration is enabled and kill switch is clear."""
    cfg = load_settings(path)
    return bool(cfg.get("orchestration_enabled", True)) and not bool(
        cfg.get("kill_switch_triggered", False)
    )
