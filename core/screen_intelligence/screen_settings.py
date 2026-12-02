"""Validated settings for A.U.R.A. v2 Screen Intelligence."""

from __future__ import annotations

from typing import Any

from memory.config_manager import get_plugin_config, save_plugin_config

NAMESPACE = "screen_intelligence"

_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mode": "polite",                  # silent | polite | direct
    "idle_threshold_s": 5.0,           # seconds of user inactivity before Polite physical input
    "emergency_stop_hotkey": "ctrl+alt+shift+x",
    "show_indicator": True,
    "confidence_threshold": 0.72,      # auto-execute threshold (calibrated, not probability)
    "max_steps": 15,
    "max_retries_per_step": 3,
    "action_timeout_s": 10.0,
    "browser_headless": False,
    "browser_profile_dir": "",         # blank -> ~/.aura_screen_profile
    "enable_ocr_fallback": False,      # heavy component: off by default, lazy-loaded
    "enable_visual_grounding": False,  # heavy local vision: off by default, lazy-loaded
    "enable_virtual_desktop": False,   # experimental Windows virtual desktop isolation
    "enable_learning": True,
    "audit_log_enabled": True,
    "allow_apps": [],
    "deny_apps": [],
}


def _bounded_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        val = float(value)
        if val != val:  # NaN
            return default
        return min(high, max(low, val))
    except (TypeError, ValueError):
        return default


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(value)))
    except (TypeError, ValueError):
        return default


def _app_list(value: Any) -> list[str]:
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, list):
        items = value
    else:
        items = []
    return list(dict.fromkeys(str(item).strip() for item in items if str(item).strip()))


def get_settings() -> dict[str, Any]:
    """Return sanitized Screen Intelligence settings with safe defaults."""
    raw = get_plugin_config(NAMESPACE)
    if not isinstance(raw, dict):
        raw = {}
    cfg = dict(_DEFAULTS)
    cfg.update(raw)

    cfg["enabled"] = bool(cfg.get("enabled", True))
    mode = str(cfg.get("mode", "polite")).strip().lower()
    cfg["mode"] = mode if mode in {"silent", "polite", "direct"} else "polite"
    cfg["idle_threshold_s"] = _bounded_float(cfg.get("idle_threshold_s"), 5.0, 1.0, 120.0)
    hotkey = str(cfg.get("emergency_stop_hotkey") or "ctrl+alt+shift+x").strip().lower()
    cfg["emergency_stop_hotkey"] = hotkey or "ctrl+alt+shift+x"
    cfg["show_indicator"] = bool(cfg.get("show_indicator", True))
    cfg["confidence_threshold"] = _bounded_float(
        cfg.get("confidence_threshold"), 0.72, 0.30, 0.99
    )
    cfg["max_steps"] = _bounded_int(cfg.get("max_steps"), 15, 1, 50)
    cfg["max_retries_per_step"] = _bounded_int(cfg.get("max_retries_per_step"), 3, 1, 10)
    cfg["action_timeout_s"] = _bounded_float(cfg.get("action_timeout_s"), 10.0, 1.0, 60.0)
    cfg["browser_headless"] = bool(cfg.get("browser_headless", False))
    cfg["browser_profile_dir"] = str(cfg.get("browser_profile_dir") or "").strip()
    cfg["enable_ocr_fallback"] = bool(cfg.get("enable_ocr_fallback", False))
    cfg["enable_visual_grounding"] = bool(cfg.get("enable_visual_grounding", False))
    cfg["enable_virtual_desktop"] = bool(cfg.get("enable_virtual_desktop", False))
    cfg["enable_learning"] = bool(cfg.get("enable_learning", True))
    cfg["audit_log_enabled"] = bool(cfg.get("audit_log_enabled", True))
    cfg["allow_apps"] = _app_list(cfg.get("allow_apps"))
    cfg["deny_apps"] = _app_list(cfg.get("deny_apps"))
    return cfg


def save_settings(values: dict[str, Any]) -> None:
    """Validate and persist Screen Intelligence settings."""
    if not isinstance(values, dict):
        raise TypeError("Screen Intelligence settings must be a mapping.")
    merged = dict(get_settings())
    merged.update(values)

    mode = str(merged.get("mode", "polite")).strip().lower()
    if mode not in {"silent", "polite", "direct"}:
        raise ValueError("Control mode must be silent, polite, or direct.")
    merged["mode"] = mode
    merged["enabled"] = bool(merged.get("enabled", True))
    merged["idle_threshold_s"] = _bounded_float(merged.get("idle_threshold_s"), 5.0, 1.0, 120.0)
    merged["emergency_stop_hotkey"] = (
        str(merged.get("emergency_stop_hotkey") or "ctrl+alt+shift+x").strip().lower()
    )
    merged["show_indicator"] = bool(merged.get("show_indicator", True))
    merged["confidence_threshold"] = _bounded_float(
        merged.get("confidence_threshold"), 0.72, 0.30, 0.99
    )
    merged["max_steps"] = _bounded_int(merged.get("max_steps"), 15, 1, 50)
    merged["max_retries_per_step"] = _bounded_int(merged.get("max_retries_per_step"), 3, 1, 10)
    merged["action_timeout_s"] = _bounded_float(merged.get("action_timeout_s"), 10.0, 1.0, 60.0)
    merged["browser_headless"] = bool(merged.get("browser_headless", False))
    merged["browser_profile_dir"] = str(merged.get("browser_profile_dir") or "").strip()
    merged["enable_ocr_fallback"] = bool(merged.get("enable_ocr_fallback", False))
    merged["enable_visual_grounding"] = bool(merged.get("enable_visual_grounding", False))
    merged["enable_virtual_desktop"] = bool(merged.get("enable_virtual_desktop", False))
    merged["enable_learning"] = bool(merged.get("enable_learning", True))
    merged["audit_log_enabled"] = bool(merged.get("audit_log_enabled", True))
    merged["allow_apps"] = _app_list(merged.get("allow_apps"))
    merged["deny_apps"] = _app_list(merged.get("deny_apps"))
    save_plugin_config(NAMESPACE, merged)


def settings_section() -> dict[str, Any]:
    """Return the plugin-settings overlay schema for A.U.R.A.'s existing UI."""
    values = get_settings()
    display = dict(values)
    display["allow_apps"] = ", ".join(values["allow_apps"])
    display["deny_apps"] = ", ".join(values["deny_apps"])
    return {
        "plugin": NAMESPACE,
        "namespace": NAMESPACE,
        "title": "SCREEN INTELLIGENCE — BACKGROUND & PERCEPTION",
        "fields": [
            {"key": "enabled", "label": "Enable Screen Intelligence", "type": "toggle", "default": True},
            {
                "key": "mode",
                "label": "Background control mode",
                "type": "choice",
                "options": ["silent", "polite", "direct"],
                "default": "polite",
            },
            {"key": "idle_threshold_s", "label": "Polite mode idle threshold (seconds)", "type": "text", "default": 5.0},
            {"key": "confidence_threshold", "label": "Auto-execute confidence threshold (0.30–0.99)", "type": "text", "default": 0.72},
            {"key": "max_steps", "label": "Maximum steps per task (1–50)", "type": "text", "default": 15},
            {"key": "browser_headless", "label": "Run automation browser headless", "type": "toggle", "default": False},
            {"key": "enable_ocr_fallback", "label": "Enable local OCR fallback (lazy-loaded)", "type": "toggle", "default": False},
            {"key": "enable_visual_grounding", "label": "Enable OpenCV/visual fallback (lazy-loaded)", "type": "toggle", "default": False},
            {"key": "enable_virtual_desktop", "label": "Experimental: isolate apps in Virtual Desktop", "type": "toggle", "default": False},
            {"key": "show_indicator", "label": "Show non-intrusive activity indicator", "type": "toggle", "default": True},
            {"key": "enable_learning", "label": "Record local task outcomes for strategy tuning", "type": "toggle", "default": True},
            {"key": "emergency_stop_hotkey", "label": "Emergency stop hotkey", "type": "text", "default": "ctrl+alt+shift+x"},
            {"key": "allow_apps", "label": "Allowed apps (comma-separated, blank=all)", "type": "text", "default": ""},
            {"key": "deny_apps", "label": "Blocked apps (comma-separated)", "type": "text", "default": ""},
        ],
        "values": display,
        "on_save": save_settings,
    }
