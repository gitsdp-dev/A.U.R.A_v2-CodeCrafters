"""Validated Screen Agent settings backed by A.U.R.A.'s plugin config store."""

from __future__ import annotations

from typing import Any

from memory.config_manager import get_plugin_config, save_plugin_config

NAMESPACE = "screen_agent"
PROVIDER_MODES = ("aura_gemini", "dedicated_gemini", "coding_agent")
CODING_AGENTS = ("antigravity", "claude", "codex")
REASONING_EFFORTS = ("none", "low", "medium", "high")
DEDICATED_GEMINI_MODELS = (
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
)

_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "backend": "rust",
    "provider_mode": "aura_gemini",
    "coding_agent": "antigravity",
    "coding_agent_model": "",
    "reasoning_effort": "none",
    "dedicated_gemini_api_key": "",
    "dedicated_gemini_model": "gemini-2.5-flash",
    "engine": "auto",
    "max_steps": 8,
    "max_model_turns": 12,
    "show_cursor_overlay": True,
    "token_budget": 900,
    "gemini_token_budget": 3000,
    "escalate_enabled": False,
    "escalation_after": 3,
    "headed_input": False,
    "allow_apps": [],
    "deny_apps": [],
    "cloud_opt_in": False,
}


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(value)))
    except (TypeError, ValueError):
        return default


def _app_list(value: Any) -> list[str]:
    if isinstance(value, str):
        values = value.split(",")
    elif isinstance(value, list):
        values = value
    else:
        values = []
    return list(dict.fromkeys(str(item).strip() for item in values if str(item).strip()))


def get_settings() -> dict[str, Any]:
    """Return sanitized settings with safe defaults for missing or invalid values."""
    raw = get_plugin_config(NAMESPACE)
    if not isinstance(raw, dict):
        raw = {}
    settings = dict(_DEFAULTS)
    settings.update(raw)
    settings["enabled"] = bool(settings["enabled"])
    backend = settings.get("backend")
    settings["backend"] = (
        backend if isinstance(backend, str) and backend in {"auto", "rust", "legacy"}
        else "rust"
    )
    pmode = str(settings.get("provider_mode") or "aura_gemini").strip().lower()
    settings["provider_mode"] = pmode if pmode in PROVIDER_MODES else "aura_gemini"
    cagent = str(settings.get("coding_agent") or "antigravity").strip().lower()
    settings["coding_agent"] = cagent if cagent in CODING_AGENTS else "antigravity"
    settings["coding_agent_model"] = str(settings.get("coding_agent_model") or "").strip()
    effort = str(settings.get("reasoning_effort") or "none").strip().lower()
    settings["reasoning_effort"] = effort if effort in REASONING_EFFORTS else "none"
    settings["dedicated_gemini_api_key"] = str(settings.get("dedicated_gemini_api_key") or "").strip()
    dmodel = str(settings.get("dedicated_gemini_model") or "gemini-2.5-flash").strip()
    settings["dedicated_gemini_model"] = dmodel or "gemini-2.5-flash"
    engine = settings.get("engine")
    settings["engine"] = (
        engine if isinstance(engine, str) and engine in {"auto", "local", "gemini"}
        else "auto"
    )
    settings["max_steps"] = _bounded_int(settings["max_steps"], 8, 1, 20)
    settings["max_model_turns"] = _bounded_int(settings["max_model_turns"], 12, 1, 30)
    settings["show_cursor_overlay"] = bool(settings["show_cursor_overlay"])
    settings["token_budget"] = _bounded_int(settings["token_budget"], 900, 128, 4096)
    settings["gemini_token_budget"] = _bounded_int(
        settings["gemini_token_budget"], 3000, 128, 8192
    )
    settings["escalation_after"] = _bounded_int(
        settings["escalation_after"], 3, 1, 20
    )
    settings["escalate_enabled"] = bool(settings["escalate_enabled"])
    settings["headed_input"] = bool(settings["headed_input"])
    settings["allow_apps"] = _app_list(settings["allow_apps"])
    settings["deny_apps"] = _app_list(settings["deny_apps"])
    settings["cloud_opt_in"] = bool(settings["cloud_opt_in"])
    return settings


def save_settings(values: dict[str, Any]) -> None:
    """Validate and persist form values without changing unrelated plugin settings."""
    if not isinstance(values, dict):
        raise TypeError("Screen Agent settings must be a mapping.")
    current = get_settings()
    normalized = dict(current)
    normalized.update(values)

    backend = str(normalized.get("backend", "rust")).strip().lower()
    if backend not in {"auto", "rust", "legacy"}:
        raise ValueError("Screen Agent backend must be auto, rust, or legacy.")
    normalized["backend"] = backend

    pmode = str(normalized.get("provider_mode", "aura_gemini")).strip().lower()
    if pmode not in PROVIDER_MODES:
        raise ValueError("Provider mode must be aura_gemini, dedicated_gemini, or coding_agent.")
    normalized["provider_mode"] = pmode

    cagent = str(normalized.get("coding_agent", "antigravity")).strip().lower()
    if cagent not in CODING_AGENTS:
        raise ValueError("Coding agent must be antigravity, claude, or codex.")
    normalized["coding_agent"] = cagent
    normalized["coding_agent_model"] = str(normalized.get("coding_agent_model") or "").strip()

    effort = str(normalized.get("reasoning_effort", "low")).strip().lower()
    normalized["reasoning_effort"] = effort if effort in REASONING_EFFORTS else "low"

    normalized["dedicated_gemini_api_key"] = str(
        normalized.get("dedicated_gemini_api_key") or ""
    ).strip()
    dmodel = str(normalized.get("dedicated_gemini_model") or "gemini-2.5-flash").strip()
    normalized["dedicated_gemini_model"] = dmodel or "gemini-2.5-flash"

    normalized["engine"] = str(normalized.get("engine", "auto")).strip().lower()
    if normalized["engine"] not in {"auto", "local", "gemini"}:
        raise ValueError("Screen Agent engine must be auto, local, or gemini.")
    normalized["max_steps"] = _bounded_int(normalized.get("max_steps"), 8, 1, 20)
    normalized["max_model_turns"] = _bounded_int(normalized.get("max_model_turns"), 12, 1, 30)
    normalized["show_cursor_overlay"] = bool(normalized.get("show_cursor_overlay", True))
    normalized["token_budget"] = _bounded_int(
        normalized.get("token_budget"), 900, 128, 4096
    )
    normalized["gemini_token_budget"] = _bounded_int(
        normalized.get("gemini_token_budget"), 3000, 128, 8192
    )
    normalized["escalation_after"] = _bounded_int(
        normalized.get("escalation_after"), 3, 1, 20
    )
    normalized["enabled"] = bool(normalized.get("enabled", True))
    normalized["escalate_enabled"] = bool(normalized.get("escalate_enabled", False))
    normalized["headed_input"] = bool(normalized.get("headed_input", False))
    normalized["cloud_opt_in"] = bool(normalized.get("cloud_opt_in", False))
    normalized["allow_apps"] = _app_list(normalized.get("allow_apps"))
    normalized["deny_apps"] = _app_list(normalized.get("deny_apps"))
    save_plugin_config(NAMESPACE, normalized)


def _check_provider_action(values: dict[str, Any]) -> tuple[bool, str]:
    """Check selected provider availability without leaking any API key."""
    from .aura_engine import AuraEngineError, get_shared_engine

    cfg = get_settings()
    if isinstance(values, dict):
        cfg.update({k: v for k, v in values.items() if k in _DEFAULTS})
    mode = str(cfg.get("provider_mode") or "aura_gemini").lower()
    engine = get_shared_engine()
    if not engine.available:
        return False, "BUADive sidecar (bin/aura-engine.exe) is missing."

    try:
        health = engine.start(timeout_s=8.0)
    except AuraEngineError as exc:
        return False, f"Engine failed to start: {exc}"

    if mode == "aura_gemini":
        from memory.config_manager import get_gemini_key
        if not get_gemini_key():
            return False, "No main A.U.R.A. Gemini API key is configured."
        return True, f"Ready — BUADive {health.get('version', '')} + A.U.R.A. Gemini API Key."

    if mode == "dedicated_gemini":
        key = str(cfg.get("dedicated_gemini_api_key") or "").strip()
        model = str(cfg.get("dedicated_gemini_model") or "gemini-2.5-flash").strip()
        if not key:
            return False, "Enter a separate free-tier Gemini API key for Screen Control."
        return True, f"Ready — Dedicated Screen-Control key set ({model})."

    # coding_agent mode: probe real CLI installs via BUADive sidecar.
    selected = str(cfg.get("coding_agent") or "antigravity").lower()
    try:
        providers = engine.probe_providers(check_login=True)
    except Exception as exc:
        return False, f"Could not check Coding Agent CLIs: {exc}"
    match = next((p for p in providers if p.get("id") == selected), None)
    if not match:
        return False, f"Unknown coding agent: {selected}"
    if not match.get("installed"):
        cmd = match.get("command") or selected
        return False, f"{match.get('label', selected)} ('{cmd}') is not installed on this PC."
    if match.get("signed_in") is False:
        return False, f"{match.get('label', selected)} installed — run: {match.get('login_command')}"
    status = "signed in" if match.get("signed_in") else "installed"
    return True, f"Ready — {match.get('label', selected)} ({status})."


def _clear_history_action(_values: dict[str, Any]) -> tuple[bool, str]:
    from .aura_engine import get_shared_engine
    engine = get_shared_engine()
    if not engine.available:
        return False, "BUADive engine is not available."
    try:
        res = engine.clear_history()
        return bool(res.get("cleared")), "BUADive history cleared."
    except Exception as exc:
        return False, f"Could not clear history: {exc}"


def settings_section() -> dict[str, Any]:
    """Return the existing plugin-settings overlay schema for BUADive Screen Control."""
    values = get_settings()
    display_values = dict(values)
    display_values["allow_apps"] = ", ".join(values["allow_apps"])
    display_values["deny_apps"] = ", ".join(values["deny_apps"])
    return {
        "plugin": NAMESPACE,
        "namespace": NAMESPACE,
        "title": "SCREEN CONTROL — BUADIVE ENGINE",
        "fields": [
            {"key": "enabled", "label": "Enable Screen Control", "type": "toggle", "default": True},
            {
                "key": "provider_mode",
                "label": "Screen Control Provider (3 modes)",
                "type": "choice",
                "options": list(PROVIDER_MODES),
                "default": "aura_gemini",
            },
            {
                "key": "coding_agent",
                "label": "Coding Agent CLI (when mode = coding_agent)",
                "type": "choice",
                "options": list(CODING_AGENTS),
                "default": "antigravity",
            },
            {
                "key": "coding_agent_model",
                "label": "Coding Agent Model ID (optional; blank = CLI default)",
                "type": "text",
                "placeholder": "e.g. default CLI model",
                "default": "",
            },
            {
                "key": "reasoning_effort",
                "label": "Reasoning Effort (none = fastest Dive 5 preset)",
                "type": "choice",
                "options": list(REASONING_EFFORTS),
                "default": "none",
            },
            {
                "key": "dedicated_gemini_api_key",
                "label": "Dedicated Free-Tier Gemini API Key (mode = dedicated_gemini)",
                "type": "password",
                "placeholder": "Only used for Screen Control (masked)",
                "default": "",
            },
            {
                "key": "dedicated_gemini_model",
                "label": "Dedicated Screen-Control Gemini Model",
                "type": "choice",
                "options": list(DEDICATED_GEMINI_MODELS),
                "default": "gemini-2.5-flash",
            },
            {
                "key": "show_cursor_overlay",
                "label": "Show theme-matched BUADive cursor overlay",
                "type": "toggle",
                "default": True,
            },
            {
                "key": "backend",
                "label": "Engine Backend (rust = BUADive native sidecar)",
                "type": "choice",
                "options": ["rust", "auto", "legacy"],
                "default": "rust",
            },
            {"key": "max_model_turns", "label": "Max model calls per task (1–30)", "type": "text", "default": 12},
            {"key": "allow_apps", "label": "Allowed apps (comma-separated; blank = non-denied apps)", "type": "text"},
            {"key": "deny_apps", "label": "Additional denied apps (comma-separated)", "type": "text"},
            {
                "key": "cloud_opt_in",
                "label": "Allow accessibility text to be sent to Google Gemini",
                "type": "toggle",
                "default": False,
            },
        ],
        "values": display_values,
        "save": save_settings,
        "actions": [
            {"label": "CHECK / TEST PROVIDER", "run": _check_provider_action},
            {"label": "CLEAR ENGINE HISTORY", "run": _clear_history_action},
        ],
    }
