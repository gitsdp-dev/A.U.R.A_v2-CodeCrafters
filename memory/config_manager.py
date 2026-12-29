import copy
import json
import sys
import threading
from pathlib import Path


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"

_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE_KEY: tuple[str, int, int] | None = None
_CONFIG_CACHE_DATA: dict = {}


def invalidate_config_cache() -> None:
    global _CONFIG_CACHE_KEY, _CONFIG_CACHE_DATA
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE_KEY = None
        _CONFIG_CACHE_DATA = {}

def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def config_exists() -> bool:
    return CONFIG_FILE.exists()

def save_api_keys(gemini_api_key: str) -> None:
    ensure_config_dir()

    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}

    data["gemini_api_key"] = gemini_api_key.strip()

    CONFIG_FILE.write_text(
        json.dumps(data, indent=2),
        encoding="utf-8"
    )

def load_api_keys() -> dict:
    global _CONFIG_CACHE_KEY, _CONFIG_CACHE_DATA
    try:
        st = CONFIG_FILE.stat()
    except OSError:
        with _CONFIG_CACHE_LOCK:
            _CONFIG_CACHE_KEY = None
            _CONFIG_CACHE_DATA = {}
        return {}

    cache_key = (str(CONFIG_FILE), st.st_mtime_ns, st.st_size)
    with _CONFIG_CACHE_LOCK:
        if _CONFIG_CACHE_KEY == cache_key:
            return copy.deepcopy(_CONFIG_CACHE_DATA)

    try:
        parsed = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            parsed = {}
    except Exception as e:
        print(f"❌ Failed to load api_keys.json: {e}")
        return {}

    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE_KEY = cache_key
        _CONFIG_CACHE_DATA = copy.deepcopy(parsed)
    return parsed

def get_gemini_key() -> str | None:
    return load_api_keys().get("gemini_api_key")

def is_configured() -> bool:
    key = get_gemini_key()
    return bool(key and len(key) > 15)


def get_local_llm_config() -> dict:
    """Return validated local-AI settings with backwards-compatible defaults."""
    api_config = load_api_keys()
    raw = api_config.get("local_llm", {}) if isinstance(api_config, dict) else {}
    if not isinstance(raw, dict):
        raw = {}
    mode = raw.get("mode", "gemini")
    if not isinstance(mode, str) or mode not in {"gemini", "local", "fallback"}:
        mode = "gemini"
    provider = raw.get("provider", "ollama")
    if not isinstance(provider, str) or provider not in {"ollama", "lmstudio"}:
        provider = "ollama"
    base_url = str(raw.get(
        "base_url",
        "http://127.0.0.1:11434" if provider == "ollama"
        else "http://127.0.0.1:1234/v1",
    )).strip().rstrip("/")
    voices = raw.get("voice_by_model", {})
    if not isinstance(voices, dict):
        voices = {}
    engine_voices = raw.get("tts_voice_by_engine", {})
    if not isinstance(engine_voices, dict):
        engine_voices = {}
    try:
        deep_daily_budget = int(raw.get("deep_daily_budget", 50))
    except (TypeError, ValueError):
        deep_daily_budget = 50
    deep_daily_budget = max(1, min(10000, deep_daily_budget))
    return {
        "mode": mode,
        "provider": provider,
        "base_url": base_url,
        "model": str(raw.get("model", "")).strip(),
        "auto_model_switching": bool(raw.get("auto_model_switching", True)),
        "deep_daily_budget": deep_daily_budget,
        "voice_id": str(raw.get("voice_id", "")).strip(),
        "voice_by_model": {
            str(model): str(voice) for model, voice in voices.items()
        },
        "stt_engine": "vosk",
        "vosk_model": str(
            raw.get("vosk_model", "vosk-model-small-en-us-0.15")
        ).strip() or "vosk-model-small-en-us-0.15",
        "tts_engine": str(raw.get("tts_engine", "kokoro")).strip().lower(),
        "tts_voice": str(raw.get("tts_voice", "af_heart")).strip(),
        "tts_voice_by_engine": {
            str(engine): str(voice) for engine, voice in engine_voices.items()
        },
        "local_voice_override": bool(raw.get("local_voice_override", False)),
    }


def is_setup_configured(data: dict) -> bool:
    """Check whether the selected brain mode has the credentials/settings it needs."""
    if not isinstance(data, dict) or not data.get("os_system"):
        return False
    local = data.get("local_llm", {})
    if not isinstance(local, dict):
        local = {}
    mode = local.get("mode", "gemini")
    if mode == "local":
        return bool(str(local.get("model", "")).strip())
    if mode == "fallback":
        return bool(data.get("gemini_api_key")) and bool(
            str(local.get("model", "")).strip()
        )
    return mode == "gemini" and bool(data.get("gemini_api_key"))


def save_local_llm_config(settings: dict) -> None:
    """Persist local-AI settings without dropping unrelated API configuration."""
    if not isinstance(settings, dict):
        raise TypeError("Local AI settings must be a dictionary")
    ensure_config_dir()
    data = load_api_keys()
    current = get_local_llm_config()
    current.update(settings)
    provider = current.get("provider")
    if provider not in {"ollama", "lmstudio"}:
        raise ValueError("provider must be 'ollama' or 'lmstudio'")
    if (not isinstance(current.get("mode"), str)
            or current.get("mode") not in {"gemini", "local", "fallback"}):
        raise ValueError("mode must be 'gemini', 'local', or 'fallback'")
    current["base_url"] = str(current.get("base_url", "")).strip().rstrip("/")
    current["auto_model_switching"] = bool(
        current.get("auto_model_switching", True)
    )
    try:
        deep_daily_budget = int(current.get("deep_daily_budget", 50))
    except (TypeError, ValueError) as exc:
        raise ValueError("deep_daily_budget must be an integer from 1 to 10000") from exc
    if not 1 <= deep_daily_budget <= 10000:
        raise ValueError("deep_daily_budget must be an integer from 1 to 10000")
    current["deep_daily_budget"] = deep_daily_budget
    if not current["base_url"]:
        current["base_url"] = (
            "http://127.0.0.1:11434" if provider == "ollama"
            else "http://127.0.0.1:1234/v1"
        )
    if not isinstance(current.get("voice_by_model"), dict):
        raise TypeError("voice_by_model must be a dictionary")
    current["voice_by_model"] = {
        str(model): str(voice)
        for model, voice in current["voice_by_model"].items()
    }
    if not isinstance(current.get("tts_voice_by_engine"), dict):
        raise TypeError("tts_voice_by_engine must be a dictionary")
    current["tts_voice_by_engine"] = {
        str(engine): str(voice)
        for engine, voice in current["tts_voice_by_engine"].items()
    }
    current["stt_engine"] = "vosk"
    current.pop("stt_model", None)
    current["vosk_model"] = str(
        current.get("vosk_model", "vosk-model-small-en-us-0.15")
    ).strip() or "vosk-model-small-en-us-0.15"
    current["local_voice_override"] = bool(current.get("local_voice_override", False))
    data["local_llm"] = current
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


ASSISTANT_NAME = "A.U.R.A"


def get_assistant_name() -> str:
    """Return the fixed assistant name ('A.U.R.A')."""
    return ASSISTANT_NAME


def get_user_name() -> str:
    """Return the configured user name for addressing."""
    return load_api_keys().get("user_name", "")


def save_user_name(user_name: str) -> None:
    """Persist the user's name while keeping the assistant name fixed to A.U.R.A."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["assistant_name"] = ASSISTANT_NAME
    data["user_name"] = (user_name or "").strip()
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    invalidate_config_cache()


def save_assistant_config(assistant_name: str = ASSISTANT_NAME, user_name: str = "") -> None:
    """Persist user name to config while keeping assistant name fixed to 'A.U.R.A'."""
    del assistant_name
    save_user_name(user_name)


# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede"]
DEFAULT_VOICE    = "Charon"


def get_voice() -> str:
    """Return the configured Live voice, falling back to the default if unset
    or if the stored value is not a voice we recognise."""
    v = load_api_keys().get("voice_name", DEFAULT_VOICE) or DEFAULT_VOICE
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to the default so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    v = (voice_name or "").strip()
    data["voice_name"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def get_wake_word_enabled() -> bool:
    """Whether the offline background wake-word listener is enabled."""
    return bool(load_api_keys().get("wake_word_enabled", True))


def save_wake_word_enabled(enabled: bool) -> None:
    _save_flag("wake_word_enabled", bool(enabled))


def get_wake_word_sensitivity() -> float:
    """Return wake-listener sensitivity, clamped to the supported 0.1–1.0 range."""
    try:
        value = float(load_api_keys().get("wake_word_sensitivity", 0.65))
    except (TypeError, ValueError):
        value = 0.65
    return max(0.1, min(1.0, value))


def save_wake_word_sensitivity(sensitivity: float) -> None:
    try:
        value = float(sensitivity)
    except (TypeError, ValueError) as exc:
        raise ValueError("Wake-word sensitivity must be between 0.1 and 1.0") from exc
    if not 0.1 <= value <= 1.0:
        raise ValueError("Wake-word sensitivity must be between 0.1 and 1.0")
    _save_flag("wake_word_sensitivity", round(value, 2))


_BACKGROUND_ASSISTANT_DEFAULTS = {
    "end_of_speech_ms": 1800,
    "max_utterance_seconds": 120,
    "response_timeout_seconds": 120,
    "vad_sensitivity": 0.65,
    "auto_hide_enabled": False,
    "auto_hide_minutes": 10,
    "speak_responses": True,
    "conversation_mode": True,
    "voice_interrupt_enabled": True,
}


def get_background_assistant_config() -> dict:
    """Return bounded background-assistant preferences with safe defaults."""
    raw = load_api_keys().get("background_assistant", {})
    if not isinstance(raw, dict):
        raw = {}
    values = dict(_BACKGROUND_ASSISTANT_DEFAULTS)
    values.update(raw)
    for key, default, minimum, maximum in (
        ("end_of_speech_ms", 1800, 500, 5000),
        ("max_utterance_seconds", 120, 10, 600),
        ("response_timeout_seconds", 120, 10, 600),
        ("auto_hide_minutes", 10, 1, 120),
    ):
        try:
            values[key] = max(minimum, min(maximum, int(values[key])))
        except (TypeError, ValueError):
            values[key] = default
    try:
        values["vad_sensitivity"] = max(
            0.1, min(1.0, float(values["vad_sensitivity"]))
        )
    except (TypeError, ValueError):
        values["vad_sensitivity"] = _BACKGROUND_ASSISTANT_DEFAULTS[
            "vad_sensitivity"
        ]
    for key in (
        "auto_hide_enabled", "speak_responses", "conversation_mode",
        "voice_interrupt_enabled",
    ):
        values[key] = (
            values[key]
            if isinstance(values[key], bool)
            else _BACKGROUND_ASSISTANT_DEFAULTS[key]
        )
    return values


def save_background_assistant_config(values: dict) -> None:
    """Merge validated background-assistant preferences into existing config."""
    if not isinstance(values, dict):
        raise TypeError("Background assistant settings must be a dictionary")
    current = get_background_assistant_config()
    current.update(values)
    for key, minimum, maximum in (
        ("end_of_speech_ms", 500, 5000),
        ("max_utterance_seconds", 10, 600),
        ("response_timeout_seconds", 10, 600),
        ("auto_hide_minutes", 1, 120),
    ):
        try:
            current[key] = int(current[key])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer") from exc
        if not minimum <= current[key] <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}")
    try:
        current["vad_sensitivity"] = float(current["vad_sensitivity"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("vad_sensitivity must be between 0.1 and 1.0") from exc
    if not 0.1 <= current["vad_sensitivity"] <= 1.0:
        raise ValueError("vad_sensitivity must be between 0.1 and 1.0")
    for key in (
        "auto_hide_enabled", "speak_responses", "conversation_mode",
        "voice_interrupt_enabled",
    ):
        current[key] = bool(current[key])

    ensure_config_dir()
    data = load_api_keys()
    data["background_assistant"] = current
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def get_start_with_windows_enabled() -> bool:
    """Whether A.U.R.A. should be started at login (legacy API name)."""
    return bool(load_api_keys().get("start_with_windows", False))


def save_start_with_windows_enabled(enabled: bool) -> None:
    _save_flag("start_with_windows", bool(enabled))


def get_start_at_login_enabled() -> bool:
    """Whether A.U.R.A.'s platform-specific login startup is enabled."""
    return get_start_with_windows_enabled()


def save_start_at_login_enabled(enabled: bool) -> None:
    """Persist the login-startup preference using the backwards-compatible key."""
    save_start_with_windows_enabled(enabled)


def get_push_to_talk_enabled() -> bool:
    """Hold-a-key-to-speak. When on, the mic is closed unless the chord is held."""
    return load_api_keys().get("push_to_talk_enabled", False)


def save_push_to_talk_enabled(enabled: bool) -> None:
    _save_flag("push_to_talk_enabled", enabled)


HUD_STYLES = ("face", "core")


def get_hud_style() -> str:
    """Which centrepiece the HUD draws: the animated head, or the reactor core.

    Taste, not capability — both render in the same software painter and cost
    about the same. Defaults to the head because that is what MARK LIV shipped
    with; anyone who preferred the older look can switch back in ⚙ and the
    choice survives a restart.
    """
    v = str(load_api_keys().get("hud_style", "face")).strip().lower()
    return v if v in HUD_STYLES else "face"


def save_hud_style(style: str) -> None:
    s = str(style or "").strip().lower()
    _save_flag("hud_style", s if s in HUD_STYLES else "face")


# ── Live-session tuning ──────────────────────────────────────────────────────
# Everything here is optional and has a working default, so an untouched
# config behaves exactly like a configured one. Each value is also a way out:
# if a future model dislikes one of these, set it back and nothing else changes.

def get_thinking_enabled() -> bool:
    """Whether the Live model may spend tokens thinking before it answers.

    Off by default. A voice assistant is judged on how fast it starts talking,
    and the reasoning that actually needs deliberation in this app is delegated
    to the planning tools, which run on a separate non-Live model.
    """
    return bool(load_api_keys().get("thinking_enabled", False))


def save_thinking_enabled(enabled: bool) -> None:
    _save_flag("thinking_enabled", enabled)


def get_turn_tuning() -> dict:
    """How eagerly the server decides you have stopped speaking.

    OFF by default, and that default was earned. Cutting turns shorter looks
    like a free speed win and is not: proactive audio has to judge whether an
    utterance was even addressed to the assistant, and a turn clipped early
    gives it less to judge, so it stays quiet — and the reply to your first
    sentence only arrives once your second one has given it enough context.
    That reads as the assistant being a turn behind, which is far worse than
    the fraction of a second the tuning saves.

    Turn it on with "turn_tuning": {"enabled": true} if your own microphone and
    speaking pace suit it. `silence_ms` is the one that is felt: the pause the
    server sits through before accepting your turn is over.
    """
    cfg = load_api_keys().get("turn_tuning")
    cfg = cfg if isinstance(cfg, dict) else {}

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(cfg.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        "enabled":    bool(cfg.get("enabled", False)),
        "silence_ms": _int("silence_ms", 550, 200, 3000),
        "prefix_ms":  _int("prefix_ms", 150, 0, 1000),
        # "high" = quicker to decide speech has ended.
        "end_sensitivity":   str(cfg.get("end_sensitivity", "high")).lower(),
        "start_sensitivity": str(cfg.get("start_sensitivity", "default")).lower(),
    }


def save_turn_tuning(values: dict) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    cur = data.get("turn_tuning")
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    data["turn_tuning"] = cur
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def get_proactive_audio_enabled() -> bool:
    """Whether the model gets to decide an utterance was not aimed at it and
    stay quiet.

    On by default — it is what stops the assistant answering the room. But it
    is also the first thing to switch off if replies ever seem to arrive a turn
    late: what looks like lag is usually the model having judged your previous
    sentence as not addressed to it, and only changing its mind once the next
    one arrives.
    """
    return bool(load_api_keys().get("proactive_audio", True))


def save_proactive_audio_enabled(enabled: bool) -> None:
    _save_flag("proactive_audio", enabled)


MEDIA_RESOLUTIONS = ("default", "low", "medium", "high")


def get_media_resolution() -> str:
    """How finely the model tokenises the screenshots and camera frames it is
    sent. 'medium' keeps on-screen text readable at a fraction of the tokens a
    full-resolution frame costs; 'low' is cheaper still but starts losing small
    text, which is most of what screen captures are for."""
    v = str(load_api_keys().get("media_resolution", "medium")).strip().lower()
    return v if v in MEDIA_RESOLUTIONS else "medium"


def save_media_resolution(value: str) -> None:
    v = str(value or "").strip().lower()
    _save_flag("media_resolution", v if v in MEDIA_RESOLUTIONS else "medium")


def _save_flag(key: str, value) -> None:
    """Read-modify-write one key without disturbing the rest of the config."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data[key] = bool(value) if isinstance(value, bool) else value
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def get_brief_enabled() -> bool:
    return load_api_keys().get("morning_brief_enabled", True)


def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["morning_brief_enabled"] = enabled
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

def _patch_config(**fields) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data.update(fields)
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def get_input_device() -> str:
    """Microphone device name, or '' for the system default."""
    return (load_api_keys().get("input_device", "") or "").strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


def get_camera_device() -> tuple[int, str]:
    """Selected camera (index, name). Name may be '' for legacy index-only configs."""
    cfg = load_api_keys()
    try:
        index = max(0, int(cfg.get("camera_index", 0)))
    except (TypeError, ValueError):
        index = 0
    name = (cfg.get("camera_name", "") or "").strip()
    return index, name


def save_camera_device(index: int, name: str = "") -> None:
    """Persist selected camera index (backward compatible) and display name."""
    _patch_config(
        camera_index=max(0, int(index)),
        camera_name=(name or "").strip(),
    )


def get_memory_config() -> dict:
    """Return bounded long-term-memory settings with safe defaults."""
    raw = load_api_keys().get("memory", {})
    if not isinstance(raw, dict):
        raw = {}
    try:
        budget = min(20000, max(500, int(raw.get("context_char_budget", 3500))))
    except (TypeError, ValueError):
        budget = 3500
    try:
        reminders = min(20, max(1, int(raw.get("max_wakeup_reminders", 5))))
    except (TypeError, ValueError):
        reminders = 5
    try:
        backups = min(20, max(1, int(raw.get("backup_count", 5))))
    except (TypeError, ValueError):
        backups = 5
    path = str(raw.get("file_path", "")).strip()
    return {
        "file_path": path,
        "context_char_budget": budget,
        "max_wakeup_reminders": reminders,
        "backup_count": backups,
    }


def save_memory_config(settings: dict) -> None:
    """Persist validated long-term-memory settings."""
    current = get_memory_config()
    current.update(settings)
    _patch_config(memory=current)


_NOTIFICATION_DEFAULTS = {
    "notifications_enabled": True,
    "toast_timeout_seconds": 4.5,
    "max_visible_toasts": 4,
    "max_stored_notifications": 200,
    "read_sensitive_notifications": False,
    "app_priority_overrides": {},
    "blocked_apps": [],
}


def get_notifications_config() -> dict:
    """Return notification preferences with bounded, safe defaults."""
    raw = load_api_keys()
    result = dict(_NOTIFICATION_DEFAULTS)
    for key in result:
        if key in raw:
            result[key] = raw[key]
    try:
        result["toast_timeout_seconds"] = min(
            5.0, max(4.0, float(result["toast_timeout_seconds"]))
        )
    except (TypeError, ValueError):
        result["toast_timeout_seconds"] = 4.5
    try:
        result["max_visible_toasts"] = min(
            12, max(1, int(result["max_visible_toasts"]))
        )
    except (TypeError, ValueError):
        result["max_visible_toasts"] = 4
    try:
        result["max_stored_notifications"] = min(
            5000, max(1, int(result["max_stored_notifications"]))
        )
    except (TypeError, ValueError):
        result["max_stored_notifications"] = 200
    if not isinstance(result["notifications_enabled"], bool):
        result["notifications_enabled"] = True
    if not isinstance(result["read_sensitive_notifications"], bool):
        result["read_sensitive_notifications"] = False
    overrides = result["app_priority_overrides"]
    result["app_priority_overrides"] = dict(overrides) if isinstance(overrides, dict) else {}
    blocked = result["blocked_apps"]
    result["blocked_apps"] = (
        [str(app) for app in blocked if str(app).strip()]
        if isinstance(blocked, list) else []
    )
    return result


def save_notifications_config(settings: dict) -> dict:
    """Merge validated notification preferences without replacing other settings."""
    if not isinstance(settings, dict):
        raise TypeError("Notification settings must be a dictionary")
    allowed = set(_NOTIFICATION_DEFAULTS)
    unknown = set(settings) - allowed
    if unknown:
        raise ValueError(f"Unknown notification setting(s): {', '.join(sorted(unknown))}")
    current = get_notifications_config()
    current.update(settings)
    # Use the same normalization on writes as on reads.
    temp = dict(current)
    for key in ("notifications_enabled", "read_sensitive_notifications"):
        if not isinstance(temp[key], bool):
            raise TypeError(f"{key} must be a boolean")
    normalized = {
        "notifications_enabled": temp["notifications_enabled"],
        "toast_timeout_seconds": min(5.0, max(4.0, float(temp["toast_timeout_seconds"]))),
        "max_visible_toasts": min(12, max(1, int(temp["max_visible_toasts"]))),
        "max_stored_notifications": min(
            5000, max(1, int(temp["max_stored_notifications"]))
        ),
        "read_sensitive_notifications": temp["read_sensitive_notifications"],
        "app_priority_overrides": temp["app_priority_overrides"],
        "blocked_apps": temp["blocked_apps"],
    }
    if not isinstance(normalized["app_priority_overrides"], dict):
        raise TypeError("app_priority_overrides must be a dictionary")
    if not isinstance(normalized["blocked_apps"], list):
        raise TypeError("blocked_apps must be a list")
    ensure_config_dir()
    data = load_api_keys()
    data.update(normalized)
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    return normalized


_SYSTEM_CONTROLS_DEFAULTS = {
    "system_controls_enabled": True,
    "system_controls_refresh_seconds": 3,
    "confirm_network_disruption": True,
    "disabled_controls": [],
    "operation_timeout_seconds": 8,
}


def get_system_controls_config() -> dict:
    """Return validated preferences for local system settings."""
    raw = load_api_keys()
    result = dict(_SYSTEM_CONTROLS_DEFAULTS)
    if isinstance(raw, dict):
        for key in result:
            if key in raw:
                result[key] = raw[key]
    if not isinstance(result["system_controls_enabled"], bool):
        result["system_controls_enabled"] = True
    if not isinstance(result["confirm_network_disruption"], bool):
        result["confirm_network_disruption"] = True
    try:
        result["system_controls_refresh_seconds"] = min(
            60, max(1, int(result["system_controls_refresh_seconds"]))
        )
    except (TypeError, ValueError):
        result["system_controls_refresh_seconds"] = 3
    try:
        result["operation_timeout_seconds"] = min(
            30.0, max(0.5, float(result["operation_timeout_seconds"]))
        )
    except (TypeError, ValueError):
        result["operation_timeout_seconds"] = 8
    disabled = result["disabled_controls"]
    result["disabled_controls"] = (
        [str(item) for item in disabled if str(item).strip()]
        if isinstance(disabled, list) else []
    )
    return result


def save_system_controls_config(settings: dict) -> dict:
    """Merge validated system-controls preferences without dropping other config."""
    if not isinstance(settings, dict):
        raise TypeError("System controls settings must be a dictionary")
    unknown = set(settings) - set(_SYSTEM_CONTROLS_DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown system-controls setting(s): {', '.join(sorted(unknown))}")
    current = get_system_controls_config()
    current.update(settings)
    if not isinstance(current["system_controls_enabled"], bool):
        raise TypeError("system_controls_enabled must be a boolean")
    if not isinstance(current["confirm_network_disruption"], bool):
        raise TypeError("confirm_network_disruption must be a boolean")
    if not isinstance(current["disabled_controls"], list):
        raise TypeError("disabled_controls must be a list")
    normalized = {
        "system_controls_enabled": current["system_controls_enabled"],
        "system_controls_refresh_seconds": min(
            60, max(1, int(current["system_controls_refresh_seconds"]))
        ),
        "confirm_network_disruption": current["confirm_network_disruption"],
        "disabled_controls": [
            str(item) for item in current["disabled_controls"] if str(item).strip()
        ],
        "operation_timeout_seconds": min(
            30.0, max(0.5, float(current["operation_timeout_seconds"]))
        ),
    }
    ensure_config_dir()
    data = load_api_keys()
    data.update(normalized)
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    return normalized


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return load_api_keys().get("plugins_enabled", {}).get(plugin_name, True)


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# several printer plugins) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_plugin_setting(namespace: str, key: str, default=None):
    """A single value from a namespace, or `default` if unset."""
    return get_plugin_config(namespace).get(key, default)


def save_plugin_config(namespace: str, values: dict) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


# [AURA-FEATURE: presence-awareness]
def get_presence_config() -> dict:
    """Return presence awareness settings with backwards-compatible defaults."""
    cfg = load_api_keys().get("presence_awareness")
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "allow_critical_while_away": bool(cfg.get("allow_critical_while_away", True)),
        "speak_summary_on_return": bool(cfg.get("speak_summary_on_return", True)),
        "auto_unlock_enabled": bool(cfg.get("auto_unlock_enabled", True)),
        "unlock_auth_type": str(cfg.get("unlock_auth_type", "hello")),
        "unlock_credential": str(cfg.get("unlock_credential", "")),
    }


def save_presence_config(values: dict) -> dict:
    """Persist presence awareness settings to config."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    cur = data.get("presence_awareness")
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    data["presence_awareness"] = cur
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    return get_presence_config()


# [AURA-FEATURE: conversation-recall]
def get_chat_memory_config() -> dict:
    """Return local conversation recall settings with backwards-compatible defaults."""
    cfg = load_api_keys().get("chat_memory")
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "paused": bool(cfg.get("paused", False)),
        "retention_days": int(cfg.get("retention_days", 90)),
    }


def save_chat_memory_config(values: dict) -> dict:
    """Persist conversation recall settings to config."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    cur = data.get("chat_memory")
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    data["chat_memory"] = cur
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    return get_chat_memory_config()


# [AURA-FEATURE: clap-detection]
def get_clap_config() -> dict:
    """Return clap detection and animation settings with backwards-compatible defaults."""
    cfg = load_api_keys().get("clap_settings")
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "sensitivity": float(cfg.get("sensitivity", 0.65)),
        "allow_in_foreground": bool(cfg.get("allow_in_foreground", False)),
        "reduce_motion": bool(cfg.get("reduce_motion", False)),
    }


def save_clap_config(values: dict) -> dict:
    """Persist clap settings to config."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    cur = data.get("clap_settings")
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    data["clap_settings"] = cur
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    return get_clap_config()


# [AURA-FEATURE: adaptive-learning]
def get_learning_config() -> dict:
    """Return adaptive learning settings with backwards-compatible defaults."""
    cfg = load_api_keys().get("adaptive_learning")
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "retrieval_limit": int(cfg.get("retrieval_limit", 5)),
        "max_injected_tokens": int(cfg.get("max_injected_tokens", 400)),
        "provisional_evidence_threshold": int(cfg.get("provisional_evidence_threshold", 3)),
        "reflection_enabled": bool(cfg.get("reflection_enabled", False)),
        "max_reflections_per_day": int(cfg.get("max_reflections_per_day", 10)),
    }


def save_learning_config(values: dict) -> dict:
    """Persist adaptive learning settings to config."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    cur = data.get("adaptive_learning")
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    data["adaptive_learning"] = cur
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    return get_learning_config()


# [AURA-FEATURE: advanced-vision]
def get_vision_config() -> dict:
    """Return Advanced Vision permission and behavior settings with safe defaults."""
    cfg = load_api_keys().get("vision")
    if not isinstance(cfg, dict):
        cfg = {}
    # Default to seamless operation: do not interrupt routine screen/file tasks
    # with per-step permission dialogs. Consequential/public/irreversible actions
    # (git commit/push, posting videos, sending messages, deleting files, payments,
    # security changes) always remain gated inside VisionActionValidator.
    ask_every_time = bool(cfg.get("ask_every_time", False))
    remember_for_session = bool(cfg.get("remember_for_session", True)) and not ask_every_time
    try:
        max_steps = max(1, min(60, int(cfg.get("computer_use_max_steps", 20))))
    except (TypeError, ValueError):
        max_steps = 20
    try:
        timeout_s = max(10, min(900, int(cfg.get("computer_use_timeout_s", 180))))
    except (TypeError, ValueError):
        timeout_s = 180
    return {
        "camera_enabled": bool(cfg.get("camera_enabled", True)),
        "screen_enabled": bool(cfg.get("screen_enabled", True)),
        "file_enabled": bool(cfg.get("file_enabled", True)),
        "ask_every_time": ask_every_time,
        "remember_for_session": remember_for_session,
        "preview_before_send": bool(cfg.get("preview_before_send", False)),
        "cloud_vision_enabled": bool(cfg.get("cloud_vision_enabled", True)),
        "vision_model": str(cfg.get("vision_model", "") or "").strip(),
        "computer_use_enabled": bool(cfg.get("computer_use_enabled", True)),
        "computer_use_max_steps": max_steps,
        "computer_use_timeout_s": timeout_s,
        "save_diagnostic_screenshots": bool(cfg.get("save_diagnostic_screenshots", False)),
        "redact_sensitive_fields": bool(cfg.get("redact_sensitive_fields", True)),
        "emergency_stop_hotkey": str(cfg.get("emergency_stop_hotkey", "ctrl+alt+shift+x") or "ctrl+alt+shift+x").strip().lower(),
    }


def save_vision_config(values: dict) -> dict:
    """Persist Advanced Vision permission settings to config."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    cur = data.get("vision")
    if not isinstance(cur, dict):
        cur = {}
    if isinstance(values, dict):
        cur.update(values)
    data["vision"] = cur
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    return get_vision_config()


NETWORK_EFFICIENCY_MODES = ("auto", "low_bandwidth", "standard")

_NETWORK_EFFICIENCY_PRESETS = {
    "auto": {
        "jitter_buffer_ms": 240,
        "max_jitter_buffer_ms": 600,
        "silence_suppression": True,
        "mic_batch_ms": 128,
        "vision_max_long_side": 1024,
        "vision_jpeg_quality": 74,
        "vision_max_bytes": 140_000,
        "keep_alive_clients": True,
        "min_timeout_ms": 25_000,
    },
    "low_bandwidth": {
        "jitter_buffer_ms": 360,
        "max_jitter_buffer_ms": 800,
        "silence_suppression": True,
        "mic_batch_ms": 192,
        "vision_max_long_side": 896,
        "vision_jpeg_quality": 66,
        "vision_max_bytes": 95_000,
        "keep_alive_clients": True,
        "min_timeout_ms": 30_000,
    },
    "standard": {
        "jitter_buffer_ms": 80,
        "max_jitter_buffer_ms": 300,
        "silence_suppression": False,
        "mic_batch_ms": 64,
        "vision_max_long_side": 1568,
        "vision_jpeg_quality": 85,
        "vision_max_bytes": 0,
        "keep_alive_clients": True,
        "min_timeout_ms": 10_000,
    },
}


def get_network_efficiency_config() -> dict:
    """Return bounded network-efficiency and jitter-buffer settings."""
    raw = load_api_keys().get("network_efficiency")
    if not isinstance(raw, dict):
        raw = {}
    mode = str(raw.get("mode", "auto")).strip().lower()
    if mode not in NETWORK_EFFICIENCY_MODES:
        mode = "auto"

    defaults = _NETWORK_EFFICIENCY_PRESETS[mode]
    out = {"mode": mode}

    def _bounded_int(key: str, lo: int, hi: int) -> int:
        default = defaults[key]
        try:
            return max(lo, min(hi, int(raw.get(key, default))))
        except (TypeError, ValueError):
            return default

    out["jitter_buffer_ms"] = _bounded_int("jitter_buffer_ms", 0, 800)
    out["max_jitter_buffer_ms"] = max(
        out["jitter_buffer_ms"],
        _bounded_int("max_jitter_buffer_ms", 150, 1200),
    )
    silence = raw.get("silence_suppression", defaults["silence_suppression"])
    out["silence_suppression"] = (
        silence if isinstance(silence, bool) else defaults["silence_suppression"]
    )
    out["mic_batch_ms"] = _bounded_int("mic_batch_ms", 64, 256)
    out["vision_max_long_side"] = _bounded_int("vision_max_long_side", 512, 1568)
    out["vision_jpeg_quality"] = _bounded_int("vision_jpeg_quality", 40, 95)
    out["vision_max_bytes"] = _bounded_int("vision_max_bytes", 0, 1_000_000)
    keep_alive = raw.get("keep_alive_clients", defaults["keep_alive_clients"])
    out["keep_alive_clients"] = (
        keep_alive if isinstance(keep_alive, bool) else defaults["keep_alive_clients"]
    )
    out["min_timeout_ms"] = _bounded_int("min_timeout_ms", 10_000, 120_000)
    return out


def save_network_efficiency_config(values: dict) -> dict:
    """Persist validated network-efficiency settings into config."""
    if not isinstance(values, dict):
        raise TypeError("Network efficiency settings must be a dictionary")
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    cur = data.get("network_efficiency")
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    mode = str(cur.get("mode", "auto")).strip().lower()
    if mode not in NETWORK_EFFICIENCY_MODES:
        raise ValueError(
            f"mode must be one of {', '.join(NETWORK_EFFICIENCY_MODES)}"
        )
    cur["mode"] = mode
    data["network_efficiency"] = cur
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    invalidate_config_cache()
    return get_network_efficiency_config()


# [AURA-FEATURE: osiris-universal-control]
_OSIRIS_VERBOSITIES = ("concise", "standard", "detailed")
_OSIRIS_CONFIRMATION_LEVELS = ("minimal", "standard", "detailed")
_OSIRIS_NAV_MODES = ("auto", "confirm")
_OSIRIS_EXPLANATION_DETAILS = ("brief", "standard", "detailed")
_OSIRIS_INTERACTION_MODES = ("voice", "text", "auto")

_OSIRIS_DEFAULTS = {
    "response_verbosity": "standard",
    "spoken_confirmation": "standard",
    "navigation_mode": "auto",
    "context_retention_minutes": 60,
    "capability_rediscovery_seconds": 60,
    "operation_timeout_seconds": 12.0,
    "explanation_detail": "standard",
    "preferred_interaction_mode": "auto",
}


def get_osiris_config() -> dict:
    """Return validated God's Eye / OSIRIS preferences with safe defaults."""
    raw = load_api_keys().get("osiris")
    if not isinstance(raw, dict):
        raw = {}

    def _choice(key: str, allowed: tuple[str, ...]) -> str:
        val = str(raw.get(key, _OSIRIS_DEFAULTS[key])).strip().lower()
        return val if val in allowed else _OSIRIS_DEFAULTS[key]

    def _bounded_int(key: str, lo: int, hi: int) -> int:
        default = _OSIRIS_DEFAULTS[key]
        try:
            return max(lo, min(hi, int(raw.get(key, default))))
        except (TypeError, ValueError):
            return default

    try:
        timeout = max(2.0, min(30.0, float(raw.get("operation_timeout_seconds", 12.0))))
    except (TypeError, ValueError):
        timeout = 12.0

    return {
        "response_verbosity": _choice("response_verbosity", _OSIRIS_VERBOSITIES),
        "spoken_confirmation": _choice("spoken_confirmation", _OSIRIS_CONFIRMATION_LEVELS),
        "navigation_mode": _choice("navigation_mode", _OSIRIS_NAV_MODES),
        "context_retention_minutes": _bounded_int("context_retention_minutes", 5, 240),
        "capability_rediscovery_seconds": _bounded_int("capability_rediscovery_seconds", 10, 600),
        "operation_timeout_seconds": timeout,
        "explanation_detail": _choice("explanation_detail", _OSIRIS_EXPLANATION_DETAILS),
        "preferred_interaction_mode": _choice("preferred_interaction_mode", _OSIRIS_INTERACTION_MODES),
    }


def save_osiris_config(values: dict) -> dict:
    """Merge validated OSIRIS preferences without disturbing unrelated config."""
    if not isinstance(values, dict):
        raise TypeError("OSIRIS settings must be a dictionary")
    unknown = set(values) - set(_OSIRIS_DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown OSIRIS setting(s): {', '.join(sorted(unknown))}")
    current = get_osiris_config()
    current.update(values)

    for key, allowed in (
        ("response_verbosity", _OSIRIS_VERBOSITIES),
        ("spoken_confirmation", _OSIRIS_CONFIRMATION_LEVELS),
        ("navigation_mode", _OSIRIS_NAV_MODES),
        ("explanation_detail", _OSIRIS_EXPLANATION_DETAILS),
        ("preferred_interaction_mode", _OSIRIS_INTERACTION_MODES),
    ):
        val = str(current[key]).strip().lower()
        if val not in allowed:
            raise ValueError(f"{key} must be one of {', '.join(allowed)}")
        current[key] = val

    for key, lo, hi in (
        ("context_retention_minutes", 5, 240),
        ("capability_rediscovery_seconds", 10, 600),
    ):
        try:
            ival = int(current[key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer between {lo} and {hi}") from exc
        if not lo <= ival <= hi:
            raise ValueError(f"{key} must be between {lo} and {hi}")
        current[key] = ival

    try:
        timeout = float(current["operation_timeout_seconds"])
    except (TypeError, ValueError) as exc:
        raise ValueError("operation_timeout_seconds must be between 2.0 and 30.0") from exc
    if not 2.0 <= timeout <= 30.0:
        raise ValueError("operation_timeout_seconds must be between 2.0 and 30.0")
    current["operation_timeout_seconds"] = timeout

    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["osiris"] = current
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    invalidate_config_cache()
    return get_osiris_config()


# [AURA-FEATURE: room-watch-alerts]
# Non-secret configuration only. Device secrets are stored exclusively in the
# OS credential store (keyring) via core/room_watch_alerts/secrets.py.
# Developer defaults (relay_url / bot_username) remain blank until configured.
_ROOM_WATCH_ALERTS_DEFAULTS = {
    "enabled": False,
    "relay_url": "",
    "bot_username": "",
    "device_id": "",
    "paired": False,
    "paired_username": "",
    "cooldown_seconds": 120,
    "confirm_frames": 3,
    "unidentified_after_seconds": 4.0,
}

_ROOM_WATCH_ALERTS_FORBIDDEN_KEYS = frozenset(
    {"device_secret", "bot_token", "webhook_secret", "secret", "token"}
)


def get_room_watch_alerts_config() -> dict:
    """Return validated Room Watch Telegram alerts settings (OFF by default)."""
    raw = load_api_keys().get("room_watch_alerts")
    if not isinstance(raw, dict):
        raw = {}

    def _bounded_int(key: str, lo: int, hi: int) -> int:
        default = _ROOM_WATCH_ALERTS_DEFAULTS[key]
        try:
            return max(lo, min(hi, int(raw.get(key, default))))
        except (TypeError, ValueError):
            return default

    try:
        unid_secs = max(
            1.0,
            min(30.0, float(raw.get("unidentified_after_seconds", 4.0))),
        )
    except (TypeError, ValueError):
        unid_secs = 4.0

    return {
        "enabled": bool(raw.get("enabled", False)),
        "relay_url": str(raw.get("relay_url", "") or "").strip().rstrip("/"),
        "bot_username": str(raw.get("bot_username", "") or "").strip().lstrip("@"),
        "device_id": str(raw.get("device_id", "") or "").strip(),
        "paired": bool(raw.get("paired", False)),
        "paired_username": str(raw.get("paired_username", "") or "").strip(),
        "cooldown_seconds": _bounded_int("cooldown_seconds", 30, 3600),
        "confirm_frames": _bounded_int("confirm_frames", 1, 15),
        "unidentified_after_seconds": unid_secs,
    }


def save_room_watch_alerts_config(values: dict) -> dict:
    """Merge non-secret Room Watch alerts settings into config/api_keys.json."""
    if not isinstance(values, dict):
        raise TypeError("Room Watch alerts settings must be a dictionary")
    forbidden = set(values) & _ROOM_WATCH_ALERTS_FORBIDDEN_KEYS
    if forbidden:
        raise ValueError(
            "Secrets must not be stored in api_keys.json: "
            + ", ".join(sorted(forbidden))
        )
    unknown = set(values) - set(_ROOM_WATCH_ALERTS_DEFAULTS)
    if unknown:
        raise ValueError(
            f"Unknown Room Watch alerts setting(s): {', '.join(sorted(unknown))}"
        )

    current = get_room_watch_alerts_config()
    current.update(values)

    normalized = {
        "enabled": bool(current["enabled"]),
        "relay_url": str(current["relay_url"] or "").strip().rstrip("/"),
        "bot_username": str(current["bot_username"] or "").strip().lstrip("@"),
        "device_id": str(current["device_id"] or "").strip(),
        "paired": bool(current["paired"]),
        "paired_username": str(current["paired_username"] or "").strip(),
        "cooldown_seconds": max(30, min(3600, int(current["cooldown_seconds"]))),
        "confirm_frames": max(1, min(15, int(current["confirm_frames"]))),
        "unidentified_after_seconds": max(
            1.0, min(30.0, float(current["unidentified_after_seconds"]))
        ),
    }

    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            parsed = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
    data["room_watch_alerts"] = normalized
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    invalidate_config_cache()
    return get_room_watch_alerts_config()




