import platform as _platform
import subprocess as _subprocess

# ── Nuclear: force CREATE_NO_WINDOW on EVERY subprocess call on Windows ───────
# This patches Popen itself, so no per-file flag is needed anywhere.
if _platform.system() == "Windows":
    _OrigPopen = _subprocess.Popen

    class _Popen(_OrigPopen):
        def __init__(self, args, **kw):
            kw["creationflags"] = kw.get("creationflags", 0) | _subprocess.CREATE_NO_WINDOW
            kw.pop("startupinfo", None)   # drop any stale/shared STARTUPINFO
            super().__init__(args, **                       kw)

    _subprocess.Popen = _Popen


# ── Console must survive non-UTF-8 code pages ────────────────────────────────
# Every status line in this file carries an emoji, and on a legacy Windows
# console the active code page is the system one — cp1254 in Turkey, cp1251 in
# Russia, cp932 in Japan. Printing an emoji there raises UnicodeEncodeError, and
# because most of these prints sit inside the receive loop it takes the session
# down on startup. Reconfiguring to UTF-8 with a replacement fallback costs
# nothing and makes the app launch the same way in every locale.
import sys as _sys

for _stream in ("stdout", "stderr"):
    try:
        _s = getattr(_sys, _stream, None)
        if _s is not None and hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass          # pythonw / redirected pipes / anything exotic — never fatal

# ─────────────────────────────────────────────────────────────────────────────

import asyncio
import builtins
import queue as _queue
import threading
import time
import json
import sys
import traceback
import re
from datetime import datetime
from pathlib import Path

from compat import TaskGroup, check_python_version

check_python_version()

import sounddevice as sd
import numpy as np
from google import genai
from google.genai import types
from ui import AuraUI
from memory.memory_manager import (
    load_memory, update_memory, format_memory_for_prompt,
    save_session_summary, pop_last_session,
    search_memory, set_trim_notifier,
)
from memory.service import MemoryService
from memory.models import MemoryCategory, MemorySource, utc_now

# The file-backed tools (open_app, web_search, browser_control, …) are no longer
# imported or declared here — they self-describe via a TOOL dict in their own
# actions/*.py file and are auto-discovered by core.action_loader at startup.
# Only tools that are tied to live-session state stay inline in this file
# (screen_process, close_camera, save_memory, manage_monitor, shutdown_aura,
# system_status).
from actions.screen_processor  import _capture_camera, _capture_screen
from actions.system_monitor    import SystemMonitor, get_system_status
from actions.proactive         import ProactiveEngine
from actions.background_monitor import (
    add_monitor, remove_monitor, list_monitors, check_all as monitor_check_all,
)
from actions.web_search        import _news as _fetch_news_sync
from memory.config_manager     import (
    get_background_assistant_config, get_brief_enabled, get_media_resolution,
    get_network_efficiency_config, get_proactive_audio_enabled,
    get_push_to_talk_enabled, get_thinking_enabled, get_turn_tuning, get_voice,
    get_input_device, get_output_device,
    get_local_llm_config, get_notifications_config, get_system_controls_config,
    get_user_name,
    get_memory_config,
)
from core.camera import is_camera_paused, set_camera_paused
from core.notifications.intent import match_notification_intent
from core.system_controls.intent import match_system_control_intent
from core.notifications.priority import LOW, priority_level, sort_notifications
# Model ladder + quota fallback (core/gemini.py). Guarded so the assistant still
# starts on the fixed LIVE_MODEL below if that module is not in this project.
try:
    from core                  import gemini as _gemini
except Exception as _gemini_err:
    _gemini = None
    print(f"[AURA] core.gemini unavailable — using fixed live model: {_gemini_err}")
from core.plugin_loader        import discover_plugins
from core                      import undo as undo_stack
from core                      import confirm as confirm_gate
from core                      import audio_devices
from core.audio_buffer         import (
    AudioJitterBuffer, MicBandwidthGate, coalesce_realtime_audio,
)
from core.action_loader        import discover_actions
from core.web_browser import parse_direct_search_command, search_prefer_in_app
from core.echo                 import EchoGuard
from core.viseme               import VisemeStream
from core.agent.registry       import AgentToolRegistry
from screen_agent.config import settings_section as screen_agent_settings_section
from screen_agent.fastpath import is_screen_agent_request
from core.screen_intelligence.screen_settings import settings_section as screen_intelligence_settings_section
# [AURA-FEATURE: presence-awareness]
from aura_clap import (
    DADDYS_HOME_REPLY,
    YOU_UP_REPLY,
    is_daddys_home_partial_prefix,
    is_daddys_home_phrase,
    is_you_up_partial_prefix,
    is_you_up_phrase,
)
from aura_features import get_feature_registry
from aura_presence import match_presence_intent

_OPEN_AURA_COMMAND = re.compile(
    r"^\s*(?:(?:hey|hi)\s+(?:aura|ora|aurora)[, ]+)?"
    r"(?:please\s+)?(?:open|show|launch|bring up|display)\s+"
    r"(?:the\s+)?(?:aura(?:'s)?|a\.u\.r\.a\.?)"
    r"(?:\s+(?:(?:main\s+)?(?:window|app|application)))?[.!? ]*\s*$",
    re.IGNORECASE,
)
_WAKE_GREETING = "Hey, how can I help you today?"
_CLOSE_BACKGROUND_COMMAND = re.compile(
    r"^\s*(?:(?:hey|hi)\s+aura[, ]+)?"
    r"(?:please\s+)?(?:close|dismiss|bye(?:\s+aura)?|that's\s+all|"
    r"thats\s+all|we're\s+done|we\s+are\s+done)[.!? ]*$",
    re.IGNORECASE,
)


def _is_open_aura_command(text: str) -> bool:
    return bool(_OPEN_AURA_COMMAND.fullmatch(text or ""))


def _is_close_background_command(text: str) -> bool:
    return bool(_CLOSE_BACKGROUND_COMMAND.fullmatch(text or ""))


def _capture_camera_shared(ui):
    """Grab a webcam frame while the always-on room watch briefly lets go of the device."""
    _pause  = getattr(ui, "pause_room_watch", None)
    _resume = getattr(ui, "resume_room_watch", None)
    try:
        if callable(_pause):
            _pause()
    except Exception as _e:
        print(f"[RoomWatch] pause failed: {_e}")
    try:
        return _capture_camera()
    finally:
        try:
            if callable(_resume):
                _resume()
        except Exception as _e:
            print(f"[RoomWatch] resume failed: {_e}")

def get_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent

BASE_DIR        = get_base_dir()

# ── Startup log: the console is detached on Windows, so a crash or a silent
# "another instance is running" exit would otherwise leave NO trace at all.
STARTUP_LOG = BASE_DIR / "aura_startup.log"


def _startup_log(msg: str) -> None:
    try:
        with open(STARTUP_LOG, "a", encoding="utf-8") as _f:
            _f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except Exception:
        pass


def _hard_exit_watchdog(delay: float = 6.0) -> None:
    """Used ONLY for a real Quit (tray menu -> Quit). "close yourself" / "Hey
    AURA" dismissal never reaches this: that just hides to the background and
    keeps the process alive. After a real Quit, make sure the process really
    dies instead of lingering invisibly."""
    def _kill():
        time.sleep(delay)
        _startup_log("watchdog: process still alive after shutdown, forcing exit")
        import os as _os
        _os._exit(0)
    threading.Thread(target=_kill, daemon=True, name="aura-exit-watchdog").start()


def _install_crash_logging() -> None:
    def _hook(exc_type, exc, tb):
        _startup_log("UNCAUGHT: " + "".join(traceback.format_exception(exc_type, exc, tb)))
    sys.excepthook = _hook

API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"
PROMPT_PATH     = BASE_DIR / "core" / "prompt.txt"
# The conversation's model. A NAME, not a decision: the ladder lives in
# core/gemini.py and this is only whichever rung is currently in use, kept here
# as a module attribute because plugins read it (chat_takeover asks main for it
# so that upgrading the assistant upgrades the plugin too).
#
# It is reassigned on every connect, so a model that runs out of quota is
# stepped over and the assistant keeps talking instead of failing to start.
LIVE_MODEL          = "models/gemini-3.1-flash-live-preview"
CHANNELS            = 1
SEND_SAMPLE_RATE    = 16000 
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE          = 1024
GEMINI_INPUT_AUDIO_MIME = f"audio/pcm;rate={SEND_SAMPLE_RATE}"


def _wait_for_wake_mic_release(timeout: float = 1.0) -> None:
    """Wait off the Qt thread if the background wake listener stream is still closing."""
    try:
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance()
        bg_ctrl = getattr(app, "_aura_background_controller", None) if app is not None else None
        wait_fn = getattr(bg_ctrl, "wait_wake_listener_closed", None)
        if callable(wait_fn):
            wait_fn(timeout)
    except Exception:
        pass


def _open_input_stream(callback, device=None):
    """Open a microphone with Windows format conversion and rate fallback."""
    import platform

    _wait_for_wake_mic_release()
    rates = [SEND_SAMPLE_RATE]
    try:
        info = sd.query_devices(device, "input")
        native_rate = int(float(info["default_samplerate"]))
        if native_rate not in rates:
            rates.append(native_rate)
    except Exception:
        pass

    last_error = None
    for rate in rates:
        if rate != SEND_SAMPLE_RATE:
            def stream_callback(indata, _frames, time_info, status, _rate=rate):
                samples = np.asarray(indata, dtype=np.float32)
                source_len = samples.shape[0]
                target_len = max(1, round(source_len * SEND_SAMPLE_RATE / _rate))
                source_x = np.linspace(0.0, 1.0, source_len, endpoint=False)
                target_x = np.linspace(0.0, 1.0, target_len, endpoint=False)
                converted = np.interp(
                    target_x, source_x, samples[:, 0]
                ).astype(np.int16).reshape(-1, 1)
                # [AURA-FEATURE: clap-detection]
                try:
                    from aura_features import get_feature_registry
                    _clap = get_feature_registry().clap_detector
                    if _clap is not None:
                        _clap.process_pcm_frame(converted, SEND_SAMPLE_RATE)
                except Exception:
                    pass
                callback(converted, target_len, time_info, status)
        else:
            def stream_callback(indata, frames, time_info, status):
                # [AURA-FEATURE: clap-detection]
                try:
                    from aura_features import get_feature_registry
                    _clap = get_feature_registry().clap_detector
                    if _clap is not None:
                        _clap.process_pcm_frame(indata, SEND_SAMPLE_RATE)
                except Exception:
                    pass
                callback(indata, frames, time_info, status)
        try:
            extra_settings = None
            if platform.system() == "Windows" and hasattr(sd, "WasapiSettings"):
                # Host-specific settings cannot be passed to a different
                # PortAudio backend. The device picker commonly selects
                # DirectSound, while WasapiSettings is only valid for WASAPI.
                host_api = ""
                try:
                    device_info = sd.query_devices(device, "input")
                    host_apis = sd.query_hostapis()
                    host_index = int(device_info.get("hostapi", -1))
                    if 0 <= host_index < len(host_apis):
                        host_api = str(host_apis[host_index].get("name", "")).lower()
                except Exception:
                    pass
                if "wasapi" in host_api:
                    extra_settings = sd.WasapiSettings()
            kwargs = {
                "samplerate": rate,
                "channels": CHANNELS,
                "dtype": "int16",
                "blocksize": round(CHUNK_SIZE * rate / SEND_SAMPLE_RATE),
                "device": device,
                "callback": stream_callback,
            }
            if extra_settings is not None:
                kwargs["extra_settings"] = extra_settings
            return sd.InputStream(**kwargs)
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"Could not open microphone at supported rates: {last_error}") from last_error

# RMS below which 16-bit PCM is treated as room silence; above _LEVEL_FULL it
# reads as a full-height waveform. Tuned so ordinary speech lands mid-range and
# the bars still move for a quiet talker — language- and device-independent.
_LEVEL_FLOOR = 60.0
_LEVEL_FULL  = 2600.0
_LOCAL_VOICE_FLOOR = 18.0


def _is_gemini_quota_error(error: BaseException) -> bool:
    text = str(error).lower()
    return any(marker in text for marker in (
        "exceeded your current quota",
        "resource_exhausted",
        "quota exceeded",
        "rate limit",
        "429",
    ))


def _pcm_level(samples) -> float:
    """Map a block of int16 PCM samples to a 0.0–1.0 loudness level for the HUD
    waveform. Returns 0.0 on empty/invalid input so it can never raise."""
    try:
        x = np.asarray(samples, dtype=np.float32)
        if x.size == 0:
            return 0.0
        rms = float(np.sqrt(np.mean(x * x)))
    except Exception:
        return 0.0
    if rms <= _LEVEL_FLOOR:
        return 0.0
    return min(1.0, (rms - _LEVEL_FLOOR) / (_LEVEL_FULL - _LEVEL_FLOOR))


def _background_vad_threshold(noise_rms: float, sensitivity: float) -> float:
    """Adapt the local VAD energy threshold to the configured sensitivity."""
    sensitivity = max(0.1, min(1.0, float(sensitivity)))
    return max(_LOCAL_VOICE_FLOOR, noise_rms * (3.5 - 2.0 * sensitivity))


# ── Viseme extraction ─────────────────────────────────────────────────────────
# The avatar's mouth used to be driven by one RMS value per ~200 ms write batch,
# which is five updates a second averaged over a fifth of a second — it could
# only ever flap. These read the *shape* of each 20 ms slice straight from the
# spectrum of the audio being played, so no transcript, no forced alignment and
# no language assumption: it works the same for Turkish and English.
#
# Two numbers come out. Openness tracks the first formant — F1 climbs as the jaw
# drops, so /a/ reads open and /i/ or /u/ read closed. Width tracks the second —
# F2 is high for spread vowels (/i/, /e/) and low for rounded ones (/u/, /o/).
# Extra time beyond the device's reported output latency before the microphone
# is trusted again: covers room decay and the speaker's own settling.
_TAIL_MARGIN = 0.25

_VIS_WIN = 1024        # ~43 ms analysis window at 24 kHz: enough for formants
_VIS_HOP = 480         # 20 ms between frames, i.e. 50 shapes a second

# Delay from handing the first bytes of a reply to an already-running output
# stream to hearing them: one callback period, plus whatever the DAC adds.
_FIRST_SOUND = CHUNK_SIZE / RECEIVE_SAMPLE_RATE      # ~43 ms
# How far past the device's own buffer the mouth's timeline may drift before it
# is re-anchored. The buffer is the hard limit on how much audio can be queued
# ahead, so anything beyond it plus a margin for clock error is impossible.
_CURSOR_SLACK = 0.15

# Erring early is the safe direction. A viewer tolerates a mouth that moves
# slightly before the sound far better than one that moves after it — the
# broadcast limits are about 45 ms of lag against 125 ms of lead — so where
# this is uncertain it is biased to lead.


def _pcm_visemes(samples, sr: int = 24000):
    """Slice a PCM block into (level, openness, width) frames, one per 20 ms.

    Returns [] on anything unexpected — the mouth falls back to loudness-only
    articulation rather than the caller having to handle an error.
    """
    try:
        x = np.asarray(samples, dtype=np.float32)
        if x.size < _VIS_WIN:
            return []
        win = np.hanning(_VIS_WIN).astype(np.float32)
        freqs = np.fft.rfftfreq(_VIS_WIN, 1.0 / sr)
        b_f1_lo = (freqs >= 150) & (freqs < 450)     # F1 of close vowels
        b_f1_hi = (freqs >= 450) & (freqs < 1100)    # F1 of open vowels
        b_f2_bk = (freqs >= 600) & (freqs < 1300)    # F2 of rounded vowels
        b_f2_fr = (freqs >= 1700) & (freqs < 3200)   # F2 of spread vowels
        b_hiss = (freqs >= 3800) & (freqs < 8000)    # fricatives

        # One frame per hop across the *whole* block. Stepping only while a full
        # window fits stopped 1024 - 480 samples short of the end, so a 200 ms
        # batch yielded 160 ms of schedule: the mouth ran out of frames before
        # the audio ran out of sound, and each batch no longer lined up with the
        # end of the one before it. Losing 20 % of every batch is most of why
        # the mouth did not track the words.
        out = []
        for start in range(0, x.size, _VIS_HOP):
            # The level gates closures, so it is measured over exactly this
            # 20 ms and never looks ahead. The spectrum needs a longer window
            # to resolve formants and may be short-filled at the very end.
            level = _pcm_level(x[start:start + _VIS_HOP])
            seg = x[start:start + _VIS_WIN]
            if seg.size < _VIS_WIN:
                seg = np.concatenate([seg, np.zeros(_VIS_WIN - seg.size,
                                                    dtype=np.float32)])
            if level <= 0.0:
                out.append((0.0, 0.0, 0.0))
                continue
            mag = np.abs(np.fft.rfft((seg - seg.mean()) * win))
            f1l, f1h = float(mag[b_f1_lo].sum()), float(mag[b_f1_hi].sum())
            f2b, f2f = float(mag[b_f2_bk].sum()), float(mag[b_f2_fr].sum())
            hiss = float(mag[b_hiss].sum())

            openness = f1h / (f1l + f1h + 1e-6)
            width = (f2f - f2b) / (f2f + f2b + 1e-6)
            # A wide-open jaw physically cannot purse, so openness damps width.
            # /a/ has a low enough F2 to read as "rounded" on the bands alone;
            # letting openness suppress the width term is what keeps an open
            # vowel from pursing.
            width *= (1.0 - openness) ** 0.8
            # Fricatives are formed with a nearly closed mouth.
            h = hiss / (f1l + f1h + f2b + f2f + hiss + 1e-6)
            openness *= 1.0 - 0.65 * min(1.0, h * 2.5)
            out.append((level,
                        float(min(1.0, max(0.0, openness))),
                        float(min(1.0, max(-1.0, width)))))
        return out
    except Exception:
        return []


def _describe_tools(declarations) -> str:
    """One line per capability, straight from the live tool declarations.

    Derived rather than written down: the action and plugin registries are
    discovered at startup, so whatever the user has installed is what the model
    is told it can do. Adding a plugin extends this by itself, and removing one
    stops the model from claiming an ability it no longer has.
    """
    lines = []
    for d in declarations or ():
        try:
            name = d.get("name") if isinstance(d, dict) else getattr(d, "name", None)
            desc = (d.get("description") if isinstance(d, dict)
                    else getattr(d, "description", "")) or ""
        except Exception:
            continue
        if not name:
            continue
        desc = " ".join(str(desc).split())
        lines.append(f"- {name}: {desc[:150]}" if desc else f"- {name}")
    return "\n".join(lines)


def _describe_limits(has_vision: bool, has_mic: bool) -> str:
    """The other half of self-knowledge: what is out of reach, and why.

    Derived from how the program is actually built, not from a list of refusals.
    A model that knows its boundaries stops improvising around them, and stating
    them as architecture rather than as rules keeps the answer honest in any
    language.
    """
    out = [
        "- Anything not listed above is outside your reach. Say so in one clause "
        "and offer the nearest thing you can actually do — never mime an action "
        "you cannot take, and never report a result you did not get.",
        "- You act on this machine only. You cannot reach the user's other "
        "devices, accounts or hardware except through the tools listed above.",
        "- You remember what is in the memory block and what has been said this "
        "session. Anything else you were told before is gone unless it was saved.",
    ]
    if has_vision:
        out.append(
            "- Your sight is not continuous. You see nothing until you call a "
            "vision tool, and then only that single frame at that moment — you "
            "cannot watch, monitor or notice something changing on screen.")
    else:
        out.append("- You have no sight at all in this build.")
    if has_mic:
        out.append(
            "- You hear nothing while the microphone is muted, and you cannot "
            "unmute it yourself.")
    return "\n".join(out)


def _render_prompt(template: str, values: dict) -> str:
    """Fill {tokens} in the prompt template.

    A plain replace rather than str.format: the file is meant to be edited by
    hand, and a stray brace in someone's own wording must never take the app
    down at startup.
    """
    out = template or ""
    for key, val in values.items():
        out = out.replace("{" + key + "}", str(val))
    return out


def _get_api_key() -> str:
    from memory.config_manager import get_gemini_key
    key = get_gemini_key()
    if not key:
        try:
            with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
                key = str(json.load(f).get("gemini_api_key", ""))
        except Exception:
            key = ""
    return str(key or "").strip().strip('"').strip("'")


def _load_system_prompt() -> str:
    try:
        return PROMPT_PATH.read_text(encoding="utf-8")
    except Exception:
        return (
            "You are AURA, CodeCrafter's AI assistant. "
            "Be concise, direct, and always use the provided tools to complete tasks. "
            "Never simulate or guess results — always call the appropriate tool."
        )

_CTRL_RE = re.compile(r"<ctrl\d+>", re.IGNORECASE)

# Transcript chunks shorter than this may legitimately repeat ("evet, evet"),
# so only longer ones are treated as duplicates.
_REPEAT_MIN = 12


def _is_repeat_chunk(txt: str, buf: list) -> bool:
    """True if this transcript chunk has already been seen this turn.

    Guards against the API re-sending the tail of a response across the several
    turn_completes a tool-using turn produces.
    """
    if len(txt) < _REPEAT_MIN:
        return bool(buf) and txt == buf[-1]
    joined = " ".join(buf)
    return txt in joined

def _clean_transcript(text: str) -> str:    
    text = _CTRL_RE.sub("", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f]", "", text)
    return text.strip()

TOOL_DECLARATIONS = [
    # ── Inline tools ─────────────────────────────────────────────────────────
    # These stay here (rather than in an actions/*.py TOOL dict) because their
    # handling is woven into live-session state — vision capture/injection,
    # camera stream, memory writes, the monitor engine, and shutdown. All other
    # tools live in their own action file and are auto-discovered by
    # core.action_loader (see AuraLive.__init__).
    {
        "name": "system_status",
        "description": (
            "Returns real-time system metrics: CPU usage, RAM, GPU load, CPU temperature, "
            "uptime, and process count. Use when the user asks about computer performance, "
            "temperature, memory, or resource usage."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    },
    {
        "name": "screen_process",
        "description": (
            "Captures the screen or webcam image and lets you analyze it. "
            "MUST be called when user asks what is on screen, what you see, "
            "look at camera, analyze my screen, etc. "
            "You have NO visual ability without this tool. "
            "After the image is captured it is sent directly to you — describe what you see and answer the user's question. "
            "When using camera: the live view stays open until user says close it or calls close_camera."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "angle": {"type": "STRING", "description": "'screen' to capture display, 'camera' for webcam. Default: 'screen'"},
                "text":  {"type": "STRING", "description": "The question or instruction about the captured image"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "close_camera",
        "description": (
            "Closes the live camera view shown on screen. "
            "Call when the user says (in ANY language): close camera, stop camera, "
            "turn off camera, that's creepy, etc."
        ),
        "parameters": {"type": "OBJECT", "properties": {}, "required": []}
    },
    {
        "name": "manage_monitor",
        "description": (
            "Add, remove, or list background monitoring topics. "
            "AURA checks these topics once a day and alerts the user when there is a new development. "
            "Use 'add' when the user says 'monitor X', 'track X', 'follow X'. "
            "Use 'remove' when the user says 'stop monitoring X'. "
            "Use 'list' when the user asks what is being monitored. "
            "Do NOT add crypto, financial, or trading topics."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type":        "STRING",
                    "description": "add | remove | list",
                },
                "topic": {
                    "type":        "STRING",
                    "description": "Topic to monitor or stop monitoring (e.g. 'space exploration', 'AI news')",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "shutdown_aura",
        "description": (
            "Closes the assistant's window and sends it back to the background, "
            "where it keeps listening for the wake word 'Hey AURA' (it does NOT "
            "quit the app). "
            "Call this when the user expresses intent to end the conversation, "
            "close the assistant, say goodbye, or stop AURA. "
            "The user can say this in ANY language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    },
    {
        "name": "save_memory",
        "description": (
            "Save an important personal fact about the user to long-term memory. "
            "Call this silently whenever the user reveals something worth remembering: "
            "name, age, city, job, preferences, hobbies, relationships, projects, or future plans. "
            "Do NOT call for: weather, reminders, searches, or one-time commands. "
            "Do NOT announce that you are saving — just call it silently. "
            "Values must be in English regardless of the conversation language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": (
                        "identity — name, age, birthday, city, job, language, nationality | "
                        "preferences — favorite food/color/music/film/game/sport, hobbies | "
                        "projects — active projects, goals, things being built | "
                        "relationships — friends, family, partner, colleagues | "
                        "wishes — future plans, things to buy, travel dreams | "
                        "notes — habits, schedule, anything else worth remembering"
                    )
                },
                "key":   {"type": "STRING", "description": "Short snake_case key (e.g. name, favorite_food, sister_name)"},
                "value": {"type": "STRING", "description": "Concise value in English (e.g. Fatih, pizza, older sister)"},
            },
            "required": ["category", "key", "value"]
        }
    },
    {
        "name": "recall_memory",
        "description": (
            "Look up a fact you have stored about the user but which is NOT in "
            "the memory block of your system prompt. "
            "The prompt lists the keys it did not have room for under "
            "'[ALSO REMEMBERED]' — if the user asks about anything named there, "
            "call this FIRST. "
            "Also call it before saying you do not know something personal, and "
            "when the user asks what you remember about them (leave query empty "
            "for everything). "
            "This is a local file search: it is instant and costs nothing."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": (
                        "Keyword to search for — a name, a topic, a category "
                        "(e.g. 'ayse', 'coffee', 'projects'). "
                        "Leave empty to list everything stored."
                    ),
                },
            },
            "required": [],
        },
    },
    # [AURA-FEATURE: conversation-recall]
    {
        "name": "recall_conversation",
        "description": (
            "Search past conversation history across turns, days, or weeks by keywords and date range. "
            "Call this whenever the user asks about something mentioned earlier, in past sessions, or past days "
            "(e.g. 'what was that book I mentioned last week?', 'what did we discuss yesterday?', 'recall our chat about X'). "
            "Never invent a past conversation: if nothing is returned, report honestly that you could not find it."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "Topic, keyword, or phrase to search for in past chat history.",
                },
                "date_range": {
                    "type": "STRING",
                    "description": "Optional natural language date or timeframe, e.g. 'yesterday', 'last week', 'in March', 'two days ago'.",
                },
            },
            "required": ["query"],
        },
    },
            {
                "name": "memory_save",
                "description": "Save or update a categorized long-term memory. Use voice as the source.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "category": {"type": "STRING", "description": "protocol, reminder, lifestyle, or instruction"},
                        "title": {"type": "STRING", "description": "Name or label"},
                        "description": {"type": "STRING", "description": "Exact task, fact, reminder, or rule"},
                        "priority": {"type": "STRING", "description": "critical, high, normal, or low"},
                    },
                    "required": ["category", "title", "description"],
                },
            },
            {
                "name": "memory_update",
                "description": "Update an existing memory by its title.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "title": {"type": "STRING"}, "category": {"type": "STRING"},
                        "description": {"type": "STRING"}, "priority": {"type": "STRING"},
                    },
                    "required": ["title"],
                },
            },
            {
                "name": "memory_delete",
                "description": "Delete a memory by title only after the user has confirmed.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"title": {"type": "STRING"}, "category": {"type": "STRING"},
                                   "confirmed": {"type": "BOOLEAN"}},
                    "required": ["title"],
                },
            },
            {
                "name": "memory_list",
                "description": "List a concise summary of stored memories.",
                "parameters": {"type": "OBJECT", "properties": {"category": {"type": "STRING"}}},
            },
            {
                "name": "memory_recall",
                "description": "Recall the most relevant stored memories for a query.",
                "parameters": {"type": "OBJECT", "properties": {"query": {"type": "STRING"}},
                               "required": ["query"]},
            },
            {
                "name": "run_protocol",
                "description": (
                    "Run one user-created protocol through the normal assistant action "
                    "pipeline. The title must be the user's protocol name from Memory "
                    "Manager; do not invent or hardcode a protocol name."
                ),
                "parameters": {"type": "OBJECT", "properties": {"title": {"type": "STRING"}},
                               "required": ["title"]},
            },
    {
        "name": "undo",
        "description": (
            "Reverse the last change YOU made to this computer — a file you "
            "moved, renamed, created or wrote, or a setting you changed such as "
            "volume, brightness, dark mode or WiFi. "
            "Call this whenever the user says undo, revert, take it back, put it "
            "back, cancel that, or tells you that you did the wrong thing, in ANY "
            "language. "
            "Use action='list' when they ask what can be undone. "
            "This only covers your own actions — it is not the Ctrl+Z of whatever "
            "application is on screen (that is computer_settings with action 'undo')."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "undo (default) — reverse the last change | list — show what can be undone",
                },
            },
            "required": [],
        },
    },
    {
        "name": "orchestrate_task",
        "description": (
            "Plan and execute complex, multi-step, or parallelizable objectives across "
            "A.U.R.A.'s tools with dependency resolution, resource locks, permission "
            "checks, and independent verification. Use when the user gives a compound "
            "request (e.g. searching while checking system status and reading files), "
            "or wants to inspect/pause/resume/retry/cancel active orchestrated tasks."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "objective": {
                    "type": "STRING",
                    "description": "The natural-language goal or multi-step objective to plan and execute.",
                },
                "action": {
                    "type": "STRING",
                    "description": "run (default) | status | pause | resume | retry | cancel",
                },
                "mode": {
                    "type": "STRING",
                    "description": "sync (default, wait for verified summary) | background (start asynchronously)",
                },
                "plan_id": {
                    "type": "STRING",
                    "description": "Optional plan ID when pausing, resuming, retrying, or cancelling.",
                },
            },
            "required": [],
        },
    },
]

class _ReconnectSignal(Exception):
    """Raised inside the session TaskGroup to force a clean, voluntary reconnect
    (e.g. the user picked a new voice — the voice is fixed at connect time, so
    the session must be rebuilt).

    Carries `keep_context`: True for an ordinary rebuild, where the stored
    resumption handle is replayed and the conversation continues; False when the
    new session must genuinely start clean (see the voice-change note in
    _on_voice_change)."""

    def __init__(self, keep_context: bool = True):
        super().__init__()
        self.keep_context = keep_context


class _BackgroundSessionEnded(Exception):
    """Unwind the current voice session after dismissal or background timeout."""


class _BackgroundSessionPaused(Exception):
    """Unwind the current voice session so its microphone is released."""


class _ApplicationShutdown(Exception):
    """Unwind all session tasks before the application exits."""


def _contains_exception(exc: BaseException, expected: type[BaseException]) -> bool:
    if isinstance(exc, expected):
        return True
    group_type = getattr(builtins, "BaseExceptionGroup", ())
    if isinstance(exc, group_type):
        return any(_contains_exception(item, expected) for item in exc.exceptions)
    return False


def _is_reconnect_signal(exc: BaseException) -> bool:
    """True if `exc` is a _ReconnectSignal, or a(n) (Base)ExceptionGroup that
    wraps one — TaskGroup bundles child exceptions into a group."""
    if isinstance(exc, _ReconnectSignal):
        return True
    group_type = getattr(builtins, "BaseExceptionGroup", ())
    if isinstance(exc, group_type):
        return any(_is_reconnect_signal(sub) for sub in exc.exceptions)
    return False


def _keep_context_of(exc: BaseException) -> bool:
    """Read `keep_context` off a reconnect signal, unwrapping the group the
    TaskGroup put it in. Defaults to True: an unexpected shape must not silently
    wipe the conversation."""
    if isinstance(exc, _ReconnectSignal):
        return getattr(exc, "keep_context", True)
    group_type = getattr(builtins, "BaseExceptionGroup", ())
    if isinstance(exc, group_type):
        for sub in exc.exceptions:
            if _is_reconnect_signal(sub):
                return _keep_context_of(sub)
    return True


class AuraLive:
    def __init__(self, ui: AuraUI, background_mode: bool = False):
        self.ui             = ui
        self._background_mode = bool(background_mode)
        self._shutdown_event = threading.Event()
        self._manual_pause_event = threading.Event()
        self._wake_requested_event = threading.Event()
        self._wake_async_event: asyncio.Event | None = None
        self._wake_greeting_pending = threading.Event()
        self._you_up_greeting_pending = threading.Event()
        self._daddys_home_greeting_pending = threading.Event()
        self._wake_briefing_pending = threading.Event()
        self._briefing_lock = threading.Lock()
        self._session_end_event = threading.Event()
        self._session_active_event = threading.Event()
        self._session_end_reason = ""
        self._session_control_lock = threading.Lock()
        self._sleep_until_wake = self._background_mode
        self._background_idle_mode = self._background_mode
        self._memory_service = MemoryService()
        self._asst_name     = "A.U.R.A"
        self._face_welcome_pending = bool(getattr(ui, "face_unlock_verified", False))
        self.session              = None
        self.audio_in_queue       = None
        self.out_queue            = None
        self._loop                     = None
        self._is_speaking         = False
        self._speaking_lock       = threading.Lock()
        self._phone_active        = False   # True while phone mic is streaming; pauses PC mic
        self._pending_vision       = None    # (img_bytes, mime_type, question, angle) to inject after tool response
        self._vision_cam_active    = False   # True if camera was opened for vision → auto-close after response
        self._vision_close_pending = False   # True after vision injected; next turn_complete closes camera
        self._vision_last_time     = 0.0     # monotonic time of last screen_process call (cooldown guard)
        self._vision_busy          = False   # True while a vision capture/inject cycle is in flight
        self._interrupted          = False   # True while draining audio after user interrupt
        # Transcript-driven mouth shapes for the avatar. Fed from the receive
        # loop as words arrive, drained by the playback loop against the audio.
        self._visemes              = VisemeStream()
        self._last_out_logged      = ""      # de-dupes a re-sent transcript tail
        # Push-to-talk
        self._ptt_enabled          = False
        self._ptt_held             = False
        self._ptt                  = None    # core.hotkey.PushToTalk
        self._out_level            = 0.0     # level of the audio being played right now
        self._echo                 = EchoGuard()
        # `stream.write()` returns when the buffer accepts the audio, not when the
        # speaker has finished with it, so sound is still in the room after the
        # speaking flag drops. Streaming the microphone during that gap is how an
        # assistant ends up answering itself. Measured from the device rather than
        # guessed; see _play_audio.
        self._out_latency          = 0.20    # seconds, replaced with the real value
        self._tail_until           = 0.0     # monotonic time the echo tail expires
        # Wall-clock time at which the audio written next will begin to sound.
        # The mouth is scheduled against this, never against "now": batches are
        # handed to the device far faster than they play, so "now" ran the lips
        # ahead of the words and cut every schedule short. 0 = nothing playing.
        self._play_cursor          = 0.0
        self._jitter_buffer: AudioJitterBuffer | None = None
        self._go_away_reconnect_pending = False
        self.ui.on_push_to_talk   = self.set_push_to_talk
        self.ui.ptt_hold          = self._on_ptt
        self.ui.on_text_command   = self._on_text_command
        self.ui.on_voice_text     = self._on_voice_text
        try:
            from core.confirmation import get_confirmation_broker
            _broker = get_confirmation_broker()
            if _broker is not None:
                _broker.speak_provider = self.speak
                _broker.before_present = self.ui.show_main_window
        except Exception:
            pass
        self.ui.on_system_control_action = self.handle_system_control_action
        self.ui.on_remote_clicked = self._make_remote_key
        self.ui.on_interrupt      = self.interrupt
        self.ui.on_notification_read = self.read_notifications
        self.ui.on_notification_stop = self.stop_notification_readout
        self.ui.on_notification_skip = self.skip_notification
        self.ui.on_voice_change   = self._on_voice_change     # voice picker → rebuild session
        self.ui.on_audio_device_change = self._on_audio_device_change
        self.ui.on_brain_change  = self._on_brain_change
        self._reconnect_event: asyncio.Event | None = None
        self._reconnect_keep = True   # False → next rebuild drops the resumption handle
        self._local_brain = None
        self._local_mode_active = False
        self._local_tts_engine = None
        self._local_tts_init_task: asyncio.Task | None = None
        self._local_tts_failed = False
        self._gemini_local_voice_override = False
        self._notification_stop = threading.Event()
        self._notification_skip = threading.Event()
        self._notification_read_lock = threading.Lock()
        self._notification_thread: threading.Thread | None = None
        self._notification_tts_engine = None
        self._gemini_mic_audio_confirmed = False
        self._local_turn_task: asyncio.Task | None = None
        self._local_turn_active = threading.Event()
        self._local_turn_started_at = 0.0
        self._local_first_audio_pending = False
        self._local_tts_timing_reported = False
        self._pending_system_change = None
        self._system_change_lock = threading.RLock()

        # ── Session resumption ─────────────────────────────────────────
        # The server issues a resumption handle every few seconds and reissues
        # it as the conversation moves on. Before this, session_resumption was
        # switched ON in the config and the update was never read, so the handle
        # was thrown away and EVERY reconnect — a dropped packet, a voice change,
        # switching microphone — started an empty session. "Unlimited sessions"
        # leaked through exactly this hole.
        #
        # Deliberately in RAM only, never written to disk. Persisting it would
        # make a fresh launch continue yesterday's conversation, which sounds
        # appealing but breaks the session-summary flow: _save_session_summary
        # runs at shutdown and the morning briefing pops it the next day. A
        # conversation that never ends never produces a summary, and the
        # "yesterday we talked about…" line silently disappears.
        self._resume_handle: str | None = None
        self._turn_done_event: asyncio.Event | None = None
        self._pending_text_commands: list[str] = []
        self._pending_text_lock = threading.Lock()
        self._turn_spoke_before_tool = False
        self._dashboard     = None
        self._briefing_sent    = False          # morning briefing fires once per process
        self._sys_monitor      = SystemMonitor()  # persistent cooldown state
        self._proactive        = ProactiveEngine()
        self._last_user_speech = time.monotonic()  # updated on every user utterance
        self._session_log: list[str] = []          # conversation turns for end-of-session summary
        self._background_state = None
        self._background_assistant_config = get_background_assistant_config()
        self._background_response_started: asyncio.Event | None = None
        self._background_response_watch: asyncio.Task | None = None
        self._background_retrying = False

        self._enhanced_live = True  # proactive audio; auto-disabled if the server rejects it
        self._tuned_live    = True  # turn-taking / media / thinking knobs; same fallback

        _base_dir = Path(__file__).resolve().parent
        _inline_names = {t["name"] for t in TOOL_DECLARATIONS}

        # File-backed tools: every actions/*.py with a TOOL dict, discovered the
        # same way plugins are. Reserved names = the inline tools above, so an
        # action can never shadow one.
        self._action_registry = discover_actions(
            actions_dir=_base_dir / "actions",
            reserved_names=_inline_names,
            logger=lambda msg: print(f"[Actions] {msg}"),
        )
        from aura_cad.integration.hooks import register_cad_hooks

        self._cad_hooks = register_cad_hooks(self.ui)
        self.ui.on_cad_cancel = self._cad_hooks.service.cancel

        # Plugins must not collide with either an inline tool or a discovered action.
        _core_names = _inline_names | self._action_registry.names()
        self._plugin_registry = discover_plugins(
            plugins_dir=_base_dir / "plugins",
            core_tool_names=_core_names,
            # Console gets the full boot transcript; the activity log gets only
            # what the user has to know about. Every plugin loading correctly is
            # the expected case and does not belong in their conversation.
            logger=lambda msg: print(f"[Plugins] {msg}"),
            notify=lambda msg: self.ui.write_log(f"SYS: {msg}"),
        )
        # Phase 1 adapter: expose the existing registries through the new async
        # agent contract without changing the legacy Gemini dispatch path.
        self._agent_registry = AgentToolRegistry.from_existing(
            self._action_registry, self._plugin_registry,
            context={"player": self.ui, "speak": self.speak,
                     "response": None, "session_memory": None},
        )
        # [AURA-FEATURE: parallel-orchestration]
        self._orchestrator = None
        try:
            from core.orchestration import Orchestrator, PermissionGate, ToolRegistry
            from core.notifications.bus import notify as _orch_notify

            _orch_reg = ToolRegistry()
            _orch_reg.register_from_action_registry(
                self._action_registry,
                ctx_factory=lambda: {"player": self.ui, "speak": self.speak,
                                     "response": None, "session_memory": None},
            )
            _orch_reg.register_from_plugin_registry(
                self._plugin_registry, player=self.ui, session_memory=None
            )
            _orch_reg.register_from_declarations(
                TOOL_DECLARATIONS,
                self._local_tool_execute,
                exclude={"screen_process", "close_camera", "shutdown_aura", "run_protocol", "orchestrate_task"},
            )
            _orch_gate = PermissionGate(speak=self.speak)
            self._orchestrator = Orchestrator(
                _orch_reg,
                permission_gate=_orch_gate,
                notify_status=lambda title, body: _orch_notify(
                    "A.U.R.A.", title, body, priority=35
                ),
                on_monitor_update=lambda snap: (
                    self.ui.update_orchestration_monitor(snap)
                    if hasattr(self.ui, "update_orchestration_monitor") else None
                ),
            )
            if hasattr(self.ui, "set_orchestration_cancel"):
                self.ui.set_orchestration_cancel(self._cancel_all_tasks_from_ui)
            if hasattr(self.ui, "set_orchestration_pause"):
                self.ui.set_orchestration_pause(self._pause_all_tasks_from_ui)
            if hasattr(self.ui, "set_orchestration_resume"):
                self.ui.set_orchestration_resume(self._resume_all_tasks_from_ui)
            if hasattr(self.ui, "set_screen_control_callbacks"):
                self.ui.set_screen_control_callbacks(
                    on_pause=self._pause_all_tasks_from_ui,
                    on_resume=self._resume_all_tasks_from_ui,
                    on_stop=self._cancel_all_tasks_from_ui,
                )
            _resumable = self._orchestrator.list_resumable_plans()
            if _resumable:
                self.ui.write_log(
                    f"SYS: {len(_resumable)} paused/interrupted orchestration plan(s) available to resume."
                )
        except Exception as _orch_exc:
            print(f"[Orchestration] Disabled due to init error: {_orch_exc}")
        # [AURA-FEATURE: background-research]
        self._task_engine = None
        try:
            from core.tasks import desktop as _task_desktop
            self._task_engine = _task_desktop.attach(self.ui)
            if hasattr(self.ui, "update_background_tasks"):
                self.ui.update_background_tasks(self._task_engine.monitor_snapshot())
        except Exception as _task_exc:
            print(f"[Tasks] Background research engine unavailable: {_task_exc}")
        self.ui.get_plugins = self._plugin_registry.list_for_ui
        self.ui.get_plugin_settings = lambda: (
            self._plugin_registry.settings_schemas()
            + [screen_agent_settings_section()]
            + [screen_intelligence_settings_section()]
            + [self._cad_hooks.part_cache_settings_section()]
        )
        self.ui.request_say = self.plugin_say   # plugins: mid-task speech channel
        # Restore the saved push-to-talk preference after its handlers exist.
        if not self._background_mode and get_push_to_talk_enabled():
            try:
                self.set_push_to_talk(True)
            except Exception as e:
                print(f"[AURA] ⚠ Push-to-talk unavailable: {e}")

    def is_session_active(self) -> bool:
        return self._session_active_event.is_set()

    def is_waiting_for_wake(self) -> bool:
        return self._sleep_until_wake

    def _signal_wake_loop(self) -> None:
        loop = self._loop
        ev = self._wake_async_event
        if loop is not None and ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def _claim_morning_briefing(self) -> bool:
        """Atomically claim the one-time morning briefing for this process."""
        if getattr(self, "_briefing_sent", None) is not False:
            return False
        if not get_brief_enabled():
            return False
        lock = getattr(self, "_briefing_lock", None)
        if lock is not None:
            with lock:
                if self._briefing_sent:
                    return False
                self._briefing_sent = True
                return True
        if self._briefing_sent:
            return False
        self._briefing_sent = True
        return True

    def _take_wake_briefing(self) -> bool:
        ev = getattr(self, "_wake_briefing_pending", None)
        if ev is None or not ev.is_set():
            return False
        ev.clear()
        return True

    def wake_from_word(self, greeting: bool = False) -> None:
        if not self._shutdown_event.is_set() and not self._manual_pause_event.is_set():
            daddys_pending = (
                getattr(self, "_daddys_home_greeting_pending", None) is not None
                and self._daddys_home_greeting_pending.is_set()
            )
            briefing_pending = (
                getattr(self, "_wake_briefing_pending", None) is not None
                and self._wake_briefing_pending.is_set()
            )
            if (
                greeting
                and not self._you_up_greeting_pending.is_set()
                and not daddys_pending
                and not briefing_pending
            ):
                self._wake_greeting_pending.set()
            self._wake_requested_event.set()
            self._signal_wake_loop()

    def wake_from_you_up(self) -> bool:
        """Wake via 'AURA, You Up?' — speak exact reply, and brief on first wake."""
        if self._shutdown_event.is_set() or self._manual_pause_event.is_set():
            return False
        self._wake_greeting_pending.clear()
        if getattr(self, "_daddys_home_greeting_pending", None) is not None:
            self._daddys_home_greeting_pending.clear()
        self._you_up_greeting_pending.set()
        run_briefing = self._claim_morning_briefing()
        if run_briefing and getattr(self, "_wake_briefing_pending", None) is not None:
            self._wake_briefing_pending.set()
        self._wake_requested_event.set()
        self._signal_wake_loop()
        return run_briefing

    def wake_from_daddys_home(self) -> bool:
        """Wake via 'Wake Up, Daddy's Home' — speak exact reply, and brief on first wake."""
        if self._shutdown_event.is_set() or self._manual_pause_event.is_set():
            return False
        self._wake_greeting_pending.clear()
        self._you_up_greeting_pending.clear()
        if getattr(self, "_daddys_home_greeting_pending", None) is not None:
            self._daddys_home_greeting_pending.set()
        run_briefing = self._claim_morning_briefing()
        if run_briefing and getattr(self, "_wake_briefing_pending", None) is not None:
            self._wake_briefing_pending.set()
        self._wake_requested_event.set()
        self._signal_wake_loop()
        return run_briefing

    def wake_from_clap(self) -> bool:
        """Wake via double-clap — trigger morning briefing on first wake only."""
        if self._shutdown_event.is_set() or self._manual_pause_event.is_set():
            return False
        run_briefing = self._claim_morning_briefing()
        if run_briefing:
            self._wake_greeting_pending.clear()
            self._you_up_greeting_pending.clear()
            if getattr(self, "_daddys_home_greeting_pending", None) is not None:
                self._daddys_home_greeting_pending.clear()
            loop = getattr(self, "_loop", None)
            if loop is not None and not loop.is_closed():
                if getattr(self, "_local_mode_active", False) and getattr(self, "_local_brain", None) is not None:
                    asyncio.run_coroutine_threadsafe(
                        self._send_local_morning_briefing(), loop
                    )
                    self._wake_requested_event.set()
                    self._signal_wake_loop()
                    return True
                if getattr(self, "session", None) is not None:
                    asyncio.run_coroutine_threadsafe(
                        self._send_startup_briefing(), loop
                    )
                    self._wake_requested_event.set()
                    self._signal_wake_loop()
                    return True
            if getattr(self, "_wake_briefing_pending", None) is not None:
                self._wake_briefing_pending.set()
        self._wake_requested_event.set()
        self._signal_wake_loop()
        return run_briefing

    def _take_wake_greeting(self) -> bool:
        if not self._wake_greeting_pending.is_set():
            return False
        self._wake_greeting_pending.clear()
        return True

    def _take_you_up_greeting(self) -> bool:
        if not self._you_up_greeting_pending.is_set():
            return False
        self._you_up_greeting_pending.clear()
        return True

    def _take_daddys_home_greeting(self) -> bool:
        ev = getattr(self, "_daddys_home_greeting_pending", None)
        if ev is None or not ev.is_set():
            return False
        ev.clear()
        return True

    def _wake_main_hud(self) -> None:
        """Open/restore main HUD above all windows without opening the background orb."""
        fn = getattr(self.ui, "wake_main_hud", None)
        if callable(fn):
            fn()
        else:
            self.ui.show_main_window()

    async def _deliver_you_up_and_maybe_briefing(
        self, run_briefing: bool, phrase: str = YOU_UP_REPLY
    ) -> None:
        await self._deliver_wake_greeting(phrase)
        if run_briefing and not self._session_end_event.is_set():
            await asyncio.sleep(0.5)
            await self._send_startup_briefing()

    async def _handle_you_up_local(self) -> None:
        self.set_background_idle_mode(False)
        self._wake_main_hud()
        self.ui.write_log(f"{self._asst_name}: {YOU_UP_REPLY}")
        self._local_first_audio_pending = False
        turn_done = getattr(self, "_turn_done_event", None)
        if turn_done is not None:
            turn_done.clear()
        self.set_speaking(True)
        spoken = await self._local_speak_sentence(YOU_UP_REPLY)
        if self._turn_done_event is not None:
            self._turn_done_event.set()
        if not spoken:
            self.set_speaking(False)
        if self._claim_morning_briefing():
            await asyncio.sleep(0.3)
            await self._send_local_morning_briefing()

    def _handle_you_up_command(self) -> None:
        self.set_background_idle_mode(False)
        self._wake_main_hud()
        if self._local_mode_active and self._local_brain is not None and self._loop:
            asyncio.run_coroutine_threadsafe(self._handle_you_up_local(), self._loop)
            return
        if self.session is not None and self._loop:
            run_briefing = self._claim_morning_briefing()
            asyncio.run_coroutine_threadsafe(
                self._deliver_you_up_and_maybe_briefing(run_briefing, YOU_UP_REPLY),
                self._loop,
            )
            return
        self.wake_from_you_up()

    async def _handle_daddys_home_local(self) -> None:
        self.set_background_idle_mode(False)
        self._wake_main_hud()
        self.ui.write_log(f"{self._asst_name}: {DADDYS_HOME_REPLY}")
        self._local_first_audio_pending = False
        turn_done = getattr(self, "_turn_done_event", None)
        if turn_done is not None:
            turn_done.clear()
        self.set_speaking(True)
        spoken = await self._local_speak_sentence(DADDYS_HOME_REPLY)
        if self._turn_done_event is not None:
            self._turn_done_event.set()
        if not spoken:
            self.set_speaking(False)
        if self._claim_morning_briefing():
            await asyncio.sleep(0.3)
            await self._send_local_morning_briefing()

    def _handle_daddys_home_command(self) -> None:
        self.set_background_idle_mode(False)
        self._wake_main_hud()
        if self._local_mode_active and self._local_brain is not None and self._loop:
            asyncio.run_coroutine_threadsafe(self._handle_daddys_home_local(), self._loop)
            return
        if self.session is not None and self._loop:
            run_briefing = self._claim_morning_briefing()
            asyncio.run_coroutine_threadsafe(
                self._deliver_you_up_and_maybe_briefing(run_briefing, DADDYS_HOME_REPLY),
                self._loop,
            )
            return
        self.wake_from_daddys_home()

    def _show_background_feedback(self, message: str) -> None:
        if self._background_idle_mode:
            self.ui.show_background_reply(str(message or "")[:400])

    def _set_background_state(self, state: str, reason: str) -> None:
        if (
            not getattr(self, "_background_idle_mode", False)
            or state == getattr(self, "_background_state", None)
        ):
            return
        self._background_state = state
        self.ui.write_log(f"SYS: Background assistant {state}: {reason}")
        self.ui.set_state(state)

    async def _deliver_wake_greeting(self, phrase: str = _WAKE_GREETING) -> None:
        session = self.session
        if session is None or self._session_end_event.is_set():
            return
        turn_done = getattr(self, "_turn_done_event", None)
        if turn_done is not None:
            turn_done.clear()
        self.set_speaking(True)
        try:
            await session.send_client_content(
                turns={
                    "role": "user",
                    "parts": [{
                        "text": (
                            f'Say exactly this and nothing else: "{phrase}" '
                            "Then listen for the user's request."
                        )
                    }],
                },
                turn_complete=True,
            )
            if self._turn_done_event is not None:
                await asyncio.wait_for(self._turn_done_event.wait(), timeout=25.0)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self.ui.write_log("SYS: Timed out waiting for the wake greeting audio.")
            self._show_background_feedback(
                "AURA connected, but the greeting timed out. Try speaking a command."
            )
            if self._turn_done_event is not None:
                self._turn_done_event.set()
            self.set_speaking(False)
        except Exception as exc:
            self.ui.write_log(f"SYS: Wake greeting unavailable: {exc}")
            self._show_background_feedback(
                f"Connected, but couldn't play the greeting: {str(exc)[:180]}"
            )
            if self._turn_done_event is not None:
                self._turn_done_event.set()
            self.set_speaking(False)

    def set_listening_paused(self, paused: bool) -> None:
        paused = bool(paused)
        set_camera_paused(paused)
        if paused:
            self._manual_pause_event.set()
            try:
                from core.vision.service import get_vision_service
                get_vision_service().stop_active()
            except Exception:
                pass
            cam_pause_fn = getattr(self.ui, "set_camera_paused", None)
            if callable(cam_pause_fn):
                cam_pause_fn(True)
            self._end_active_session("pause")
        else:
            self._manual_pause_event.clear()
            cam_pause_fn = getattr(self.ui, "set_camera_paused", None)
            if callable(cam_pause_fn):
                cam_pause_fn(False)

    def set_background_idle_mode(self, enabled: bool) -> None:
        self._background_idle_mode = bool(enabled)

    def dismiss_active_session(self) -> None:
        self._sleep_until_wake = True
        self._wake_requested_event.clear()
        self._wake_greeting_pending.clear()
        self._you_up_greeting_pending.clear()
        if getattr(self, "_daddys_home_greeting_pending", None) is not None:
            self._daddys_home_greeting_pending.clear()
        if getattr(self, "_wake_briefing_pending", None) is not None:
            self._wake_briefing_pending.clear()
        self._end_active_session("dismiss")

    def request_shutdown(self) -> None:
        self._shutdown_event.set()
        self._wake_requested_event.set()
        self._signal_wake_loop()
        self._wake_greeting_pending.clear()
        self._you_up_greeting_pending.clear()
        if getattr(self, "_daddys_home_greeting_pending", None) is not None:
            self._daddys_home_greeting_pending.clear()
        if getattr(self, "_wake_briefing_pending", None) is not None:
            self._wake_briefing_pending.clear()
        self._end_active_session("shutdown")

    def _end_active_session(self, reason: str) -> None:
        with self._session_control_lock:
            self._session_end_reason = reason
        self._session_end_event.set()

    async def _wait_to_open_session(self) -> bool:
        if self._wake_async_event is None:
            self._wake_async_event = asyncio.Event()
        while not self._shutdown_event.is_set():
            if self._manual_pause_event.is_set():
                await asyncio.sleep(0.15)
                continue
            if not self._sleep_until_wake:
                self._session_end_event.clear()
                with self._session_control_lock:
                    self._session_end_reason = ""
                self._background_state = None
                return True
            if self._wake_requested_event.wait(0.0):
                self._wake_requested_event.clear()
                self._session_end_event.clear()
                with self._session_control_lock:
                    self._session_end_reason = ""
                self._sleep_until_wake = False
                self._background_state = None
                return True
            self._wake_async_event.clear()
            if self._wake_requested_event.wait(0.0) or self._shutdown_event.is_set():
                continue
            try:
                await asyncio.wait_for(self._wake_async_event.wait(), timeout=0.15)
            except asyncio.TimeoutError:
                pass
        return False

    async def _watch_session_lifecycle(self) -> None:
        while True:
            if self._shutdown_event.is_set():
                raise _ApplicationShutdown()
            if self._manual_pause_event.is_set():
                raise _BackgroundSessionPaused()
            if self._session_end_event.is_set():
                with self._session_control_lock:
                    reason = self._session_end_reason
                if reason == "shutdown":
                    raise _ApplicationShutdown()
                if reason == "pause":
                    raise _BackgroundSessionPaused()
                raise _BackgroundSessionEnded()
            await asyncio.sleep(0.15)

    def _close_to_background(self) -> None:
        # [AURA-FEATURE: presence-awareness]
        try:
            pm = get_feature_registry().presence_manager
            if pm and pm.is_away:
                return
        except Exception:
            pass

        try:
            from PyQt6.QtCore import QMetaObject, Qt
            from PyQt6.QtWidgets import QApplication

            app = QApplication.instance()
            if app is not None and app.property("_aura_tray_resident"):
                # Called from the asyncio thread -> queue onto the Qt thread.
                QMetaObject.invokeMethod(
                    self.ui._win, "close", Qt.ConnectionType.QueuedConnection
                )
                return
        except Exception as exc:
            print(f"[AURA] Could not hide to background: {exc}")
        self.ui.request_quit()

    def close(self) -> None:
        self.request_shutdown()
        # [AURA-FEATURE: advanced-vision]
        try:
            from core.vision.service import get_vision_service
            get_vision_service().shutdown()
        except Exception:
            pass
        # [AURA-FEATURE: presence-awareness]
        try:
            get_feature_registry().shutdown()
        except Exception:
            pass
        if self._ptt is not None:
            self._ptt.stop()
            self._ptt = None
        self.stop_notification_readout()

    # [AURA-FEATURE: presence-awareness]
    def speak_presence_reply(self, text: str, butler_instruction: str = "") -> None:
        """Deliver spoken presence confirmations and catch-up through the active AI engine."""
        ai_prompt = butler_instruction or text

        # 1. Route to the active AI engine (Gemini Live or Local AI)
        if self._local_mode_active and self._local_brain is not None and self._loop:
            asyncio.run_coroutine_threadsafe(
                self._local_turn(ai_prompt, log_user=False, record_user=False), self._loop
            )
            return

        if self._loop and self.session:
            asyncio.run_coroutine_threadsafe(
                self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": ai_prompt}]},
                    turn_complete=True
                ),
                self._loop
            )
            return

        # 2. Offline fallback: Kokoro ONNX neural engine (Never Windows Voice Settings/pyttsx3)
        def _speak_kokoro():
            try:
                self._notification_stop.clear()
                self._notification_skip.clear()
                engine = self._make_notification_tts()
                if engine:
                    self.ui.set_state("SPEAKING")
                    from core.tts import _play_np
                    output_device = audio_devices.resolve(get_output_device(), "output")
                    for samples in engine.audio_chunks(text):
                        if self._notification_stop.is_set():
                            break
                        _play_np(samples, 24_000, device=output_device)
                    self.ui.set_state("LISTENING")
            except Exception as exc:
                print(f"[AURA-PRESENCE] Kokoro speech error: {exc}")

        threading.Thread(target=_speak_kokoro, name="aura-presence-kokoro", daemon=True).start()

    def speak_catchup(self, text: str) -> None:
        """Alias for speak_presence_reply."""
        self.speak_presence_reply(text)

    # [AURA-FEATURE: faster-response-warmup]
    def warmup_engine(self) -> None:
        """Pre-warm neural speech or local models for instant response."""
        try:
            if self._local_mode_active:
                if self._loop and not self._loop.is_closed():
                    asyncio.run_coroutine_threadsafe(self._preload_local_tts(), self._loop)
        except Exception:
            pass

    def _is_vision_scan_active(self) -> bool:
        try:
            from core.vision.object_scan import get_scan_session

            sess = get_scan_session()
            if sess.is_active:
                return True
        except Exception:
            pass
        fn = getattr(self.ui, "is_vision_scan_open", None)
        return bool(callable(fn) and fn())

    def _try_handle_vision_scan_text(self, text: str) -> bool:
        """Route 'Scan This' and Vision Scan voice/text commands immediately."""
        try:
            from core.vision.object_scan.intents import match_vision_scan_intent

            vs_intent = match_vision_scan_intent(
                text, scan_active=self._is_vision_scan_active()
            )
        except Exception:
            return False
        if vs_intent is None:
            return False
        self._dispatch_vision_scan_intent(vs_intent)
        return True

    def _dispatch_vision_scan_intent(self, vs_intent) -> None:
        if getattr(vs_intent, "needs_clarification", False):
            msg = "Did you want me to activate the camera and scan the object in front of you?"
            self.ui.write_log(f"SYS: Vision Scan — {msg}")
            if callable(self.speak):
                try:
                    self.speak(msg)
                except Exception:
                    pass
            return
        action = str(getattr(vs_intent, "action", "") or "start")
        target_hint = str(getattr(vs_intent, "target_hint", "") or "")
        self.ui.write_log(f"SYS: Vision Scan command -> {action}")

        def _run():
            try:
                out = self._action_registry.run(
                    "vision_scan",
                    {"action": action, "target_hint": target_hint},
                    {
                        "player": self.ui,
                        "speak": self.speak,
                        "response": None,
                        "session_memory": None,
                    },
                )
                if out:
                    self.ui.write_log(f"SYS: Vision Scan — {str(out)[:220]}")
            except Exception as exc:
                self.ui.write_log(f"SYS: Vision Scan error ({type(exc).__name__}).")

        threading.Thread(target=_run, name="aura-vision-scan-cmd", daemon=True).start()

    def _handle_presence_command(self, intent: str) -> None:
        pm = get_feature_registry().presence_manager
        if not pm:
            return

        if intent == "away":
            pm.enter_away("User command: heading out")
            reply = "Understood. Away Mode is now active. I am holding all notifications, reminders, and background tasks safely until you return. Locking workstation."
            directive = "[SYSTEM NOTIFICATION - ACT AS AURA BUTLER]: The user is heading out. Respond aloud immediately as AURA, their loyal AI assistant and butler: in one short, polished sentence, confirm that Away Mode is engaged, all notifications and tasks are safely held, and you are locking the workstation now."
            # Display holographic card (no chat display clutter)
            self.ui.show_presence_card(
                "AWAY MODE ACTIVE",
                "Away Mode is active.\nAll notifications, reminders, and background tasks are safely held.\nWorkstation is locked.\n\nSay 'I\\'m back' or unlock Windows when you return.",
                status_pill="LOCKED",
                duration_ms=8000,
            )
            self.ui.show_background_reply("Away Mode active. Notifications held.")
            self.speak_presence_reply(reply, butler_instruction=directive)

            # Lock the Windows workstation (Win + L) while keeping AURA running
            def _lock():
                import platform, ctypes
                if platform.system() == "Windows":
                    try:
                        ctypes.windll.user32.LockWorkStation()
                    except Exception as err:
                        print(f"[AURA-PRESENCE] LockWorkStation error: {err}")

            threading.Timer(2.8, _lock).start()

        elif intent == "back":
            from aura_presence import is_workstation_locked
            if is_workstation_locked():
                unlocked = pm.unlock_desktop()
                if not unlocked:
                    prompt = "Welcome back. I have awakened your sign-in screen. Please complete authentication to unlock your workstation."
                    auth_directive = "[SYSTEM NOTIFICATION - ACT AS AURA BUTLER]: The user is returning to their locked workstation. Respond aloud immediately as AURA: in one short polite sentence, let them know you have awakened the sign-in screen and are ready to verify their authentication to unlock."
                    self.ui.show_presence_card(
                        "SIGN-IN SCREEN AWAKENED",
                        "Sign-in screen awakened.\nPlease authenticate via Windows Hello, PIN, or Password to unlock.",
                        status_pill="AUTHENTICATING",
                        duration_ms=8000,
                    )
                    self.ui.show_background_reply(prompt)
                    self.speak_presence_reply(prompt, butler_instruction=auth_directive)
                    return

            catchup = pm.exit_away("User command: returned")
            count = catchup.get("count", 0) if catchup else 0
            if count > 0:
                summary = catchup.get("summary", "")
                reply = f"{summary} Say 'read details' to hear everything."
                card_body = f"{summary}\n\nSay 'read details' to hear the itemized breakdown."
                status_pill = f"{count} HELD"
                directive = f"[SYSTEM NOTIFICATION - ACT AS AURA BUTLER]: The user has returned. Greet them warmly like a loyal butler and deliver this catch-up summary: '{summary}'. Ask if they would like you to read the details."
            else:
                reply = "Welcome back! I kept watch while you were away. You have no missed notifications or reminders—all systems are quiet and up to date."
                card_body = "Welcome back!\nNo missed notifications, reminders, or tasks while you were away.\nAll systems are quiet and up to date."
                status_pill = "ALL CAUGHT UP"
                directive = "[SYSTEM NOTIFICATION - ACT AS AURA BUTLER]: The user has returned. Greet them warmly and respectfully like a loyal butler, and let them know all systems remained quiet with no missed notifications or tasks while they were away."

            # Display holographic card (no chat display clutter)
            self.ui.show_presence_card(
                "WELCOME BACK",
                card_body,
                status_pill=status_pill,
                duration_ms=9000,
            )
            self.ui.show_background_reply(reply)
            self.speak_presence_reply(reply, butler_instruction=directive)

        elif intent == "read_details":
            details = pm.get_last_catchup_details()
            if details:
                text_content = "Here is what arrived while you were away:\n\n" + "\n".join(f"• {d}" for d in details)
                speech_text = "Here are the details from while you were away: " + ". ".join(details)
                status_pill = f"{len(details)} ITEMS"
                directive = f"[SYSTEM NOTIFICATION - ACT AS AURA BUTLER]: The user requested their away catch-up details. Read these itemized items aloud in a refined, organized butler style: '{speech_text}'."
            else:
                text_content = "There are no unread away notifications or tasks to detail.\nYour queue is completely clear and up to date."
                speech_text = "There are no unread away notifications or tasks to detail. Your queue is completely clear."
                status_pill = "CLEAR"
                directive = "[SYSTEM NOTIFICATION - ACT AS AURA BUTLER]: Inform the user politely like a loyal butler that their away queue is completely clear with no unread items to report."

            # Display holographic card (no chat display clutter)
            self.ui.show_presence_card(
                "CATCH-UP DETAILS",
                text_content,
                status_pill=status_pill,
                duration_ms=12000,
            )
            self.ui.show_background_reply(speech_text)
            self.speak_presence_reply(speech_text, butler_instruction=directive)

    def plugin_say(self, instruction: str) -> None:
        """
        Thread-safe speech channel for plugins: lets a plugin ask AURA to
        say something short WHILE its run() is still executing (plugins block
        their executor thread, so they can't speak through the tool response
        until they finish). The instruction is injected into the Live session
        exactly like a proactive check-in; Gemini phrases it naturally in the
        user's language. Silently a no-op when no session is connected.
        """
        loop = getattr(self, "_loop", None)
        if not loop or not self.session:
            return

        async def _say():
            try:
                await self._dispatch_live_text(self.session, instruction)
            except Exception as e:
                print(f"[PluginSay] {e}")

        try:
            asyncio.run_coroutine_threadsafe(_say(), loop)
        except Exception as e:
            print(f"[PluginSay] {e}")

    def request_reconnect(self, keep_context: bool = True, reason: str = ""):
        """Thread-safe: ask the run loop to tear down and rebuild the Live
        session. Called from the Qt thread. No-op until the async loop and
        reconnect event exist.

        `keep_context=False` drops the resumption handle so the new session
        starts empty — only for changes the server cannot apply to a resumed
        session."""
        loop = getattr(self, "_loop", None)
        ev   = self._reconnect_event
        self._reconnect_keep   = keep_context
        self._reconnect_reason = reason
        if loop and ev is not None:
            loop.call_soon_threadsafe(ev.set)

    def _on_voice_change(self):
        """Voice picker applied.

        The voice is baked into the session at connect time, so a rebuild is
        required. It is rebuilt WITHOUT the resumption handle on purpose:
        resuming restores the server's own session state, and the safe reading
        is that it restores the voice with it — which would make the picker
        appear to do nothing. Losing context here is acceptable because changing
        voice is a deliberate, rare act; losing it on a dropped packet was not."""
        self.request_reconnect(keep_context=False, reason="new voice")

    def _on_audio_device_change(self):
        """Microphone or speaker changed. Both streams are opened inside the
        session TaskGroup, so they can only be re-opened by rebuilding it —
        but the conversation is kept, which is the whole reason resumption
        landed before this feature did."""
        self.request_reconnect(keep_context=True, reason="audio device")

    def _on_brain_change(self):
        self._local_tts_engine = None
        self._local_tts_init_task = None
        self._local_tts_failed = False
        self._resume_handle = None
        self.request_reconnect(keep_context=False, reason="brain/API key change")

    async def _preload_local_tts(self):
        try:
            self._local_tts_engine = await asyncio.to_thread(self._make_local_tts)
        except Exception as exc:
            self.ui.write_log(f"SYS: Local voice unavailable: {exc}")
            self._local_tts_failed = True
            self._show_background_feedback(
                f"Selected voice is unavailable: {str(exc)[:180]}"
            )

    async def _speak_face_welcome(self) -> None:
        if not self._face_welcome_pending:
            return
        self._face_welcome_pending = False
        try:
            user_name = (get_user_name() or "Sir").strip() or "Sir"
            message = f"Welcome Home, {user_name}."
            if self._local_mode_active:
                await self._local_speak_sentence(message)
            elif self.session:
                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{
                        "text": f'Say exactly this and nothing else: "{message}"'
                    }]},
                    turn_complete=True,
                )
        except Exception as exc:
            self.ui.write_log(f"SYS: Welcome greeting unavailable: {exc}")

    # [AURA-FEATURE: background-research]
    def _pause_all_tasks_from_ui(self, plan_id: str | None = None) -> None:
        try:
            from screen_agent import pause_active
            pause_active()
        except Exception:
            pass
        try:
            from core.vision.session_manager import get_vision_session_manager
            get_vision_session_manager().pause_active()
        except Exception:
            pass
        if getattr(self, "_orchestrator", None) is not None:
            self._orchestrator.pause_active(plan_id)
        try:
            from core.tasks import desktop as _task_desktop
            active = _task_desktop.active_research()
            eng = _task_desktop.engine()
            if active and eng:
                eng.pause(active["id"])
        except Exception:
            pass

    def _cancel_all_tasks_from_ui(self, plan_id: str | None = None) -> None:
        try:
            from screen_agent import request_stop
            request_stop()
        except Exception:
            pass
        try:
            from core.vision.session_manager import get_vision_session_manager
            get_vision_session_manager().stop_all("Stopped from A.U.R.A. overlay.")
        except Exception:
            pass
        if getattr(self, "_orchestrator", None) is not None:
            self._orchestrator.cancel_active(plan_id)
        try:
            from core.tasks import desktop as _task_desktop
            active = _task_desktop.active_research()
            eng = _task_desktop.engine()
            if active and eng:
                eng.cancel(active["id"])
        except Exception:
            pass

    def _resume_all_tasks_from_ui(self, plan_id: str | None = None) -> None:
        try:
            from screen_agent import resume_active
            resume_active()
        except Exception:
            pass
        try:
            from core.vision.session_manager import get_vision_session_manager
            get_vision_session_manager().resume_active()
        except Exception:
            pass
        self._resume_orchestration_from_ui(plan_id)
        try:
            from core.tasks import desktop as _task_desktop
            active = _task_desktop.active_research()
            eng = _task_desktop.engine()
            if active and eng and active.get("status") in ("paused", "waiting_quota"):
                eng.resume(active["id"])
        except Exception:
            pass

    def _try_handle_research_intent(self, text: str) -> str | None:
        """Route explicit deep-research & active-research control commands directly
        without blocking normal conversation or restarting ongoing work."""
        try:
            from core.tasks import desktop as _task_desktop
            from core.tasks.intent import classify_research_intent, format_status_reply
            from core.tasks.research import infer_request_spec

            eng = getattr(self, "_task_engine", None) or _task_desktop.engine()
            active = _task_desktop.active_research()
            match = classify_research_intent(text, has_active_research=active is not None)
            if not match:
                return None

            if eng is None:
                eng = _task_desktop.ensure(self.ui)

            kind = match["intent"]
            if kind == "status_research":
                summary = eng.progress_summary(active["id"]) if active else None
                return format_status_reply(summary)

            if kind == "pause_research":
                if active and eng.pause(active["id"]):
                    return f"Certainly — I've paused '{active['title']}' and saved its progress, sir."
                return "There isn't a running research task to pause right now, sir."

            if kind == "resume_research":
                if active and eng.resume(active["id"]):
                    return f"Right away — resuming '{active['title']}' from the saved checkpoint."
                if active:
                    return f"'{active['title']}' is already active in the background, sir."
                return "There is no paused research task to resume, sir."

            if kind == "cancel_research":
                if active and eng.cancel(active["id"]):
                    return f"Understood — I've cancelled '{active['title']}'."
                return "There is no active research task to cancel, sir."

            if kind == "finish_research":
                if active and eng.cancel(active["id"], finish=True):
                    return f"Understood — wrapping up '{active['title']}' now and preparing the document from what's gathered."
                return "There is no active research task to wrap up, sir."

            if kind == "steer_research":
                if active and eng.steer(active["id"], match["note"]):
                    return f"Noted — I've added that direction to '{active['title']}' without restarting it."
                return None

            if kind == "start_research":
                spec = infer_request_spec(match["task"])
                minutes = 12 if spec["doc_type"] in ("academic_paper", "comprehensive_research", "technical_paper", "literature_review") else 8
                task = eng.start(
                    task=match["task"],
                    agent="researcher",
                    minutes=minutes,
                    deliver="voice",
                    priority="background",
                    extra={"research_options": spec},
                )
                dest = (
                    f" and save it for {spec['editor'].title()}"
                    if spec.get("editor") and spec["editor"] != "default"
                    else f" as a formatted {spec['output_format'].upper()} document"
                )
                return (
                    f"Certainly, sir. I've started background research on '{task['title']}'{dest}. "
                    "I'll share milestone updates as it progresses, and I remain available for conversation or other tasks."
                )
        except Exception as exc:
            print(f"[ResearchIntent] {exc}")
        return None

    # [AURA-FEATURE: parallel-orchestration]
    def _resume_orchestration_from_ui(self, plan_id: str | None = None) -> None:
        if not getattr(self, "_orchestrator", None) or not getattr(self, "_loop", None):
            return
        target_id = plan_id
        if not target_id:
            resumable = self._orchestrator.list_resumable_plans()
            if not resumable:
                self.ui.write_log("SYS: No paused or interrupted tasks to resume.")
                return
            target_id = resumable[0]

        async def _resume() -> None:
            outcome = await self._orchestrator.resume_plan(target_id)
            if outcome is not None:
                await self._on_background_orchestration_done(outcome)

        asyncio.run_coroutine_threadsafe(_resume(), self._loop)

    async def _on_background_orchestration_done(self, outcome) -> None:
        """Deliver verified background orchestration results in a butler register."""
        if not getattr(outcome, "handled", False) or not getattr(outcome, "reply", ""):
            return
        agg = getattr(outcome, "aggregated", None)
        if agg is not None and not agg.success:
            header = "A brief update, sir — some background items could not be completed:"
        else:
            header = "Begging your pardon, sir — your background tasks are complete:"
        msg = f"{header}\n{outcome.reply}"
        self.ui.write_log(f"{self._asst_name}: {msg}")
        self.ui.show_background_reply(msg[:400])
        with self._speaking_lock:
            speaking = self._is_speaking
        if not speaking and getattr(self, "_local_mode_active", False):
            spoken = f"{header} {outcome.reply.splitlines()[0][:180]}"
            try:
                await self._local_speak_sentence(spoken[:320])
            except Exception:
                pass
        elif self.session is not None and not getattr(self, "_local_mode_active", False):
            try:
                await self.session.send_client_content(
                    turns={
                        "role": "user",
                        "parts": [{"text": f"[ORCHESTRATION_COMPLETE]\n{msg[:1200]}"}],
                    },
                    turn_complete=True,
                )
            except Exception:
                pass

    async def _local_tool_execute(self, name: str, args: dict) -> str:
        """Send local-model tool calls through the same confirmation/undo path."""
        from types import SimpleNamespace

        result = await self._execute_tool(SimpleNamespace(
            name=name,
            args=args,
            id=f"local-{time.monotonic_ns()}",
        ))
        payload = getattr(result, "response", {})
        return str(payload.get("result", payload) if isinstance(payload, dict) else payload)

    def _make_local_tts(self):
        config = get_local_llm_config()
        voice = config.get("tts_voice") or "af_heart"
        engine = config.get("tts_engine", "kokoro")
        if engine == "kokoro":
            model_dir = Path(__file__).resolve().parent / "models"
            quantized_model = model_dir / "kokoro-v1.0.int8.onnx"
            model = (
                quantized_model
                if quantized_model.is_file()
                else model_dir / "kokoro-v1.0.onnx"
            )
            voices = model_dir / "voices-v1.0.bin"
            if model.is_file() and voices.is_file():
                from core.tts import KokoroONNXTTSEngine
                return KokoroONNXTTSEngine(
                    voice=voice,
                    lang="en-gb" if voice.lower().startswith("b") else "en-us",
                    model_path=str(model),
                    voices_path=str(voices),
                )
            from core.tts import KokoroTTSEngine
            return KokoroTTSEngine(voice=voice)
        if engine == "edgetts":
            from core.tts import EdgeTTSEngine
            return EdgeTTSEngine(voice=voice)
        if engine == "elevenlabs":
            from core.tts import ElevenLabsTTSEngine
            from memory.config_manager import load_api_keys
            api_key = load_api_keys().get("elevenlabs_api_key", "")
            if not api_key:
                raise RuntimeError("ElevenLabs TTS needs an API key in config/api_keys.json")
            return ElevenLabsTTSEngine(api_key, voice)
        raise ValueError(f"Unsupported local TTS engine: {engine}")

    def _synthesise_local_sentence(self, sentence: str) -> bytes:
        if self._local_tts_engine is None:
            raise RuntimeError("Local TTS engine is not initialised")
        if hasattr(self._local_tts_engine, "audio_chunks"):
            chunks = []
            for samples in self._local_tts_engine.audio_chunks(sentence):
                pcm = np.asarray(samples, dtype=np.float32).reshape(-1)
                chunks.append(
                    (np.clip(pcm, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                )
            return b"".join(chunks)
        from core.tts import decode_audio_pcm24
        if hasattr(self._local_tts_engine, "synthesise"):
            generated = self._local_tts_engine.synthesise(sentence)
            if asyncio.iscoroutine(generated):
                generated = asyncio.run(generated)
            return decode_audio_pcm24(generated)
        raise RuntimeError("The selected TTS engine cannot synthesise PCM audio.")

    async def _local_speak_sentence(self, sentence: str) -> bool:
        if self._background_idle_mode:
            self._local_reply_parts.append(sentence.strip())
            self.ui.show_background_reply(" ".join(self._local_reply_parts))
            self._set_background_state("STREAMING", "a response sentence arrived")
            if not self._background_assistant_config["speak_responses"]:
                return True
        self._visemes.feed_text(sentence)
        synthesis_started = time.perf_counter()
        try:
            if self._local_tts_engine is None:
                if self._local_tts_init_task is None:
                    self._local_tts_init_task = asyncio.create_task(
                        self._preload_local_tts()
                    )
                await self._local_tts_init_task
                if self._local_tts_engine is None:
                        return False
            audio = await asyncio.to_thread(self._synthesise_local_sentence, sentence)
            if not self._local_tts_timing_reported:
                self.ui.write_log(
                    "SYS: Local TTS first sentence ready after "
                    f"{time.perf_counter() - synthesis_started:.2f}s."
                )
                self._local_tts_timing_reported = True
            for offset in range(0, len(audio), 2400):
                if self._interrupted:
                    break
                await self.audio_in_queue.put(audio[offset:offset + 2400])
            return bool(audio) and not self._interrupted
        except Exception as exc:
            if not self._local_tts_failed:
                self.ui.write_log(f"SYS: Local voice unavailable: {exc}")
                self._local_tts_failed = True
            self._show_background_feedback(
                f"Selected voice is unavailable: {str(exc)[:180]}"
            )
            return False

    async def _speak_gemini_reply_with_local_voice(self, text: str) -> bool:
        if self._local_tts_init_task is None:
            self._local_tts_init_task = asyncio.create_task(self._preload_local_tts())
        await self._local_tts_init_task
        if self._local_tts_engine is None:
            return False
        sentences = [
            sentence.strip()
            for sentence in re.split(r"(?<=[.!?])\s+", text)
            if sentence.strip()
        ]
        generated_audio = []
        for sentence in sentences:
            try:
                audio = await asyncio.to_thread(
                    self._synthesise_local_sentence, sentence
                )
            except Exception as exc:
                if not self._local_tts_failed:
                    self.ui.write_log(f"SYS: Local voice unavailable: {exc}")
                    self._local_tts_failed = True
                return False
            generated_audio.append((sentence, audio))
        for sentence, audio in generated_audio:
            self._visemes.feed_text(sentence)
            for offset in range(0, len(audio), 2400):
                if self._interrupted:
                    return False
                await self.audio_in_queue.put(audio[offset:offset + 2400])
        return bool(sentences)

    async def _watch_background_live_response(self, request_text: str) -> None:
        """Bound a Live response wait and retry one text turn if it never starts."""
        started = self._background_response_started
        if started is None:
            return
        try:
            endpoint_delay = (
                self._background_assistant_config["end_of_speech_ms"] / 1000.0
                + 0.25
            )
            await asyncio.sleep(endpoint_delay)
            if started.is_set() or self._interrupted:
                return
            timeout = self._background_assistant_config[
                "response_timeout_seconds"
            ]
            for attempt in range(2):
                try:
                    await asyncio.wait_for(started.wait(), timeout=timeout)
                    return
                except asyncio.TimeoutError:
                    if attempt == 0 and request_text.strip() and self.session:
                        self.ui.show_background_reply(
                            "AURA is taking longer than expected; retrying once…"
                        )
                        self._set_background_state(
                            "PROCESSING", "response timed out; retrying once"
                        )
                        started.clear()
                        self._background_retrying = True
                        await self.session.send_client_content(
                            turns={
                                "role": "user",
                                "parts": [{"text": request_text.strip()}],
                            },
                            turn_complete=True,
                        )
                        continue
                    self.ui.show_background_reply(
                        "AURA could not complete that response after retrying. "
                        "Please try again."
                    )
                    self._background_retrying = False
                    self._set_background_state(
                        "IDLE_ACTIVE", "response timed out after retry"
                    )
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ui.write_log(
                f"SYS: Background response retry failed: {exc}"
            )
            self.ui.show_background_reply(
                f"AURA couldn't complete that response: {str(exc)[:180]}"
            )
            self._background_retrying = False
            self._set_background_state(
                "IDLE_ACTIVE", "response retry failed"
            )

    def _finish_background_response_watch(self) -> None:
        if self._background_response_started is not None:
            self._background_response_started.set()
        watch = self._background_response_watch
        self._background_response_watch = None
        self._background_retrying = False
        if watch is not None and not watch.done():
            watch.cancel()

    async def _send_background_text(self, text: str) -> None:
        if self.session is None:
            self.ui.show_background_reply(
                "AURA is reconnecting and can't accept a text request yet."
            )
            return
        self._interrupted = False
        self._turn_spoke_before_tool = False
        self._set_background_state(
            "PROCESSING", "typed follow-up was submitted"
        )
        if self._background_response_started is not None:
            if (
                self._background_response_watch is not None
                and not self._background_response_watch.done()
            ):
                self._background_response_watch.cancel()
            self._background_response_started.clear()
            self._background_retrying = False
            self._background_response_watch = asyncio.create_task(
                self._watch_background_live_response(text)
            )
        try:
            await self._dispatch_live_text(self.session, text)
        except Exception as exc:
            self._finish_background_response_watch()
            self.ui.write_log(f"SYS: Background text request failed: {exc}")
            self.ui.show_background_reply(
                f"AURA couldn't send that request: {str(exc)[:180]}"
            )
            self._set_background_state(
                "IDLE_ACTIVE", "text request could not be sent"
            )

    def _open_aura_window(self) -> None:
        self.ui.show_main_window()

    async def _local_turn(
        self, text: str, log_user: bool = True, record_user: bool = True,
        started_at: float | None = None,
    ):
        background_idle = getattr(self, "_background_idle_mode", False)
        background_settings = getattr(
            self, "_background_assistant_config", None
        ) or get_background_assistant_config()
        if background_idle and _is_close_background_command(text):
            self.ui.dismiss_background_orb("voice command")
            return
        if is_daddys_home_phrase(text):
            await self._handle_daddys_home_local()
            return
        if is_you_up_phrase(text):
            await self._handle_you_up_local()
            return
        if _is_open_aura_command(text):
            self._open_aura_window()
            return
        # [AURA-FEATURE: presence-awareness]
        presence_intent = match_presence_intent(text)
        if presence_intent:
            self._handle_presence_command(presence_intent)
            return
        # [AURA-FEATURE: conversation-recall]
        from aura_chat_memory import match_conversation_recall_intent
        recall_intent = match_conversation_recall_intent(text)
        if recall_intent:
            cm = get_feature_registry().chat_memory_manager
            if cm:
                context_snippet = cm.recall_formatted(
                    recall_intent["query"], date_range=recall_intent["date_range"], limit=5
                )
                text = (
                    f"User asked: '{text}'\n\n"
                    f"Retrieved from local conversation history:\n{context_snippet}\n\n"
                    "Answer directly based strictly on the past conversation above. If nothing was found, state so honestly."
                )
        # [AURA-FEATURE: adaptive-learning]
        raw_text = text
        prompt_text = text
        try:
            from core.learning import get_learning_engine
            _l_ctx = get_learning_engine().retrieve_relevant_experience(raw_text)
            if _l_ctx:
                prompt_text = f"{raw_text}\n\n{_l_ctx}"
        except Exception:
            pass
        if self._local_brain is None:
            self.ui.write_log("SYS: Local brain is not ready.")
            return
        try:
            from core.confirm import last_voice_note, try_resolve_voice as _try_resolve_voice_confirm
            _src = "user_voice" if log_user else "user_text"
            _voice_confirm = _try_resolve_voice_confirm(text, source=_src)
            if _voice_confirm is None:
                from core.confirmation import get_confirmation_broker
                _br = get_confirmation_broker()
                if _br is not None:
                    _voice_confirm = _br.try_resolve_voice(text, source=_src)
            if _voice_confirm is not None:
                msg = "Confirmed." if _voice_confirm == "approved" else "Cancelled."
                self.ui.write_log(f"SYS: Voice confirmation {_voice_confirm}.")
                await self._local_speak_sentence(msg)
                return
            if last_voice_note() == "bare_yes_insufficient_for_sensitive":
                msg = "This is a sensitive action. Please say 'confirm' or 'yes, proceed', or use the HUD button."
                self.ui.write_log(f"SYS: {msg}")
                await self._local_speak_sentence(msg)
                return
        except Exception:
            pass
        notification_intent = match_notification_intent(text)
        if notification_intent and (
            notification_intent not in {"stop", "skip"}
            or self._notification_read_active()
        ):
            self.ui.handle_notification_command(notification_intent)
            return
        system_intent = match_system_control_intent(text)
        if system_intent:
            # Never swallow conversational yes/no/cancel replies when no OS
            # change is actually waiting for confirmation.
            if (
                system_intent.get("operation") == "confirm"
                and self._pending_system_change is None
            ):
                system_intent = None
        if system_intent:
            threading.Thread(
                target=self._dispatch_system_intent,
                args=(system_intent, text),
                name="aura-system-voice",
                daemon=True,
            ).start()
            return
        if is_screen_agent_request(text):
            result = await asyncio.to_thread(
                self._action_registry.run,
                "screen_agent",
                {"goal": text},
                {"player": self.ui, "speak": self.speak,
                 "response": None, "session_memory": None},
            )
            self.ui.write_log(f"SYS: Screen Control — {str(result)[:220]}" if result else "SYS: Screen Control task finished.")
            if result:
                await self._local_speak_sentence(str(result)[:320])
            return
        # [AURA-FEATURE: vision-scan]
        if self._try_handle_vision_scan_text(text):
            return
        from core.vision.intents import match_computer_use_intent
        _cu_goal = match_computer_use_intent(text)
        if _cu_goal:
            result = await asyncio.to_thread(
                self._action_registry.run,
                "vision_computer_use",
                {"action": "run", "goal": _cu_goal},
                {"player": self.ui, "speak": self.speak,
                 "response": None, "session_memory": None},
            )
            self.ui.write_log("SYS: Vision computer-use task finished.")
            if result:
                await self._local_speak_sentence(str(result)[:320])
            return
        try:
            from core.calendar.intents import match_and_run_calendar_intent

            cal_reply = await asyncio.to_thread(
                match_and_run_calendar_intent, text, player=self.ui
            )
            if cal_reply:
                self.ui.write_log(f"{self._asst_name}: {cal_reply}")
                self.ui.show_background_reply(cal_reply)
                await self._local_speak_sentence(cal_reply[:320])
                return
        except Exception:
            pass
        if not hasattr(self, "_local_turn_lock"):
            self._local_turn_lock = asyncio.Lock()
        if log_user:
            self._begin_model_task()
        async with self._local_turn_lock:
            self._local_turn_task = asyncio.current_task()
            self._local_turn_active.set()
            if self._turn_done_event is not None:
                self._turn_done_event.clear()
            self._interrupted = False
            self._local_turn_started_at = started_at or time.perf_counter()
            self._local_first_audio_pending = True
            self._local_tts_timing_reported = False
            self._local_reply_parts = []
            self._set_background_state("PROCESSING", "the utterance endpoint was confirmed")
            if not background_idle:
                self.ui.set_state("THINKING")
            if log_user:
                self.ui.write_log(f"You: {raw_text}")
            self._last_user_speech = time.monotonic()
            try:
                timeout = background_settings["response_timeout_seconds"]
                reply = ""
                # [AURA-FEATURE: parallel-orchestration]
                if getattr(self, "_orchestrator", None) is not None and self._orchestrator.should_handle(raw_text):
                    try:
                        _launch = await asyncio.wait_for(
                            self._orchestrator.start_background(
                                raw_text,
                                on_complete=self._on_background_orchestration_done,
                            ),
                            timeout=timeout,
                        )
                        if _launch.started and _launch.acknowledgement:
                            reply = _launch.acknowledgement
                            await self._local_speak_sentence(reply[:320])
                    except Exception:
                        reply = ""
                if not reply:
                    for attempt in range(2):
                        try:
                            reply = await asyncio.wait_for(
                                self._local_brain.ask(prompt_text), timeout=timeout
                            )
                            break
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self.ui.write_log(
                                f"SYS: Local AI request attempt {attempt + 1}/2 failed: {exc}"
                            )
                            if attempt == 1:
                                raise
                            await asyncio.sleep(0.5)
                if reply:
                    self.ui.write_log(f"{self._asst_name}: {reply}")
                    self.ui.show_background_reply(reply)
                    if record_user:
                        self._session_log.append(f"User: {raw_text}")
                    self._session_log.append(f"{self._asst_name}: {reply}")
                    # [AURA-FEATURE: conversation-recall]
                    cm = get_feature_registry().chat_memory_manager
                    if cm:
                        if record_user:
                            cm.log_turn("user", raw_text)
                        cm.log_turn("assistant", reply)
                    # [AURA-FEATURE: adaptive-learning]
                    try:
                        from core.learning import get_learning_engine
                        _le = get_learning_engine()
                        if record_user:
                            _le.process_feedback(raw_text)
                        _le.record_experience(
                            task=raw_text, outcome=reply, task_type="local_turn",
                            duration_ms=int((time.perf_counter() - self._local_turn_started_at) * 1000),
                            success=True,
                        )
                    except Exception:
                        pass
                else:
                    self.ui.show_background_reply(
                        "AURA couldn't produce a response. Please try again."
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ui.write_log(
                    f"SYS: Local AI request failed after retry: {exc}"
                )
                self.ui.show_background_reply(
                    "AURA couldn't complete that response after retrying. "
                    f"Details: {str(exc)[:180]}"
                )
            finally:
                self.ui.write_log(
                    "SYS: Local turn processing completed in "
                    f"{time.perf_counter() - self._local_turn_started_at:.2f}s "
                    "(from end of speech; excludes playback)."
                )
                self._local_turn_task = None
                self._local_turn_active.clear()
                if self._turn_done_event is not None:
                    self._turn_done_event.set()
                if not self._is_speaking and not self.ui.muted:
                    if background_idle:
                        self._set_background_state(
                            "IDLE_ACTIVE",
                            "response finished; follow-up listening is active",
                        )
                    else:
                        self.ui.set_state("LISTENING")

    async def _listen_local_audio(self):
        """Endpoint mic speech locally; raw audio never leaves the device."""
        if self._manual_pause_event.is_set():
            return
        config = get_local_llm_config()
        try:
            from core.stt import VoskSTT
            from core.vosk_models import (
                DEFAULT_VOSK_MODEL, ensure_vosk_model,
            )
            model_name = config.get("vosk_model", DEFAULT_VOSK_MODEL)
            self.ui.write_log(
                f"SYS: Preparing Vosk model '{model_name}' "
                "(first use may download it)."
            )
            model_path = await asyncio.to_thread(
                ensure_vosk_model, model_name
            )
            stt = await asyncio.to_thread(VoskSTT, model_path=model_path)
            if self._local_tts_init_task is None:
                self._local_tts_init_task = asyncio.create_task(
                    self._preload_local_tts()
                )
        except Exception as exc:
            self.ui.write_log(f"SYS: Local STT could not start: {exc}")
            self._show_background_feedback(
                f"Voice recognition could not start: {str(exc)[:180]}"
            )
            if self._reconnect_event is not None:
                await asyncio.sleep(2)
                self._reconnect_event.set()
            return

        frames: _queue.Queue[bytes] = _queue.Queue(maxsize=40)
        loop = asyncio.get_running_loop()

        def callback(indata, _count, _time_info, status):
            if self._manual_pause_event.is_set():
                return
            if status:
                loop.call_soon_threadsafe(
                    self.ui.write_log, f"SYS: Local microphone status: {status}"
                )
            loop.call_soon_threadsafe(
                self.ui.set_audio_level, _pcm_level(indata)
            )
            with self._speaking_lock:
                speaking = self._is_speaking
            if (
                speaking
                or self._local_turn_active.is_set()
                or self.ui.muted
                or self._phone_active
            ):
                return
            if self._ptt_enabled and not self._ptt_held:
                return
            if self._tail_active():
                try:
                    if not self._echo.is_user_speech(indata, SEND_SAMPLE_RATE,
                                                     _pcm_level(indata)):
                        return
                    self._tail_until = 0.0
                except Exception:
                    return
            elif self._echo._hist:
                self._echo.reset()
            try:
                frames.put_nowait(indata.tobytes())
            except _queue.Full:
                pass

        def open_mic(device):
            return _open_input_stream(callback, device)

        if self._manual_pause_event.is_set():
            return
        mic_name = get_input_device()
        mic_device = audio_devices.resolve(mic_name, "input")
        try:
            try:
                mic_stream = open_mic(mic_device)
            except Exception as exc:
                if mic_device is None:
                    raise
                self.ui.write_log(f"SYS: Microphone '{mic_name}' unavailable ({exc}); using default.")
                mic_stream = open_mic(None)
            self.ui.write_log("SYS: Local microphone active; speech remains on this device.")
            with mic_stream:
                preroll: list[bytes] = []
                voiced = False
                silence_seconds = 0.0
                speech_seconds = 0.0
                utterance_started = 0.0
                noise_rms = _LOCAL_VOICE_FLOOR
                transcript_parts: list[str] = []
                settings = self._background_assistant_config
                end_silence = settings["end_of_speech_ms"] / 1000.0
                max_utterance = float(settings["max_utterance_seconds"])
                sensitivity = settings["vad_sensitivity"]
                while not self._manual_pause_event.is_set():
                    try:
                        block = await asyncio.to_thread(frames.get, True, 0.15)
                    except _queue.Empty:
                        continue
                    samples = np.frombuffer(block, dtype=np.int16)
                    rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))
                    block_seconds = samples.size / SEND_SAMPLE_RATE
                    threshold = _background_vad_threshold(noise_rms, sensitivity)
                    blocks_to_feed: tuple[bytes, ...] = ()
                    if rms > threshold:
                        if not voiced:
                            blocks_to_feed = (*preroll, block)
                            preroll = []
                            transcript_parts = []
                            utterance_started = time.monotonic()
                            speech_seconds = 0.0
                            self._set_background_state(
                                "USER_SPEAKING", "voice activity detected"
                            )
                        else:
                            blocks_to_feed = (block,)
                        voiced = True
                        silence_seconds = 0.0
                        speech_seconds += block_seconds
                    elif voiced:
                        silence_seconds += block_seconds
                        blocks_to_feed = (block,)
                    else:
                        noise_rms = noise_rms * 0.95 + rms * 0.05
                        preroll.append(block)
                        if len(preroll) > 3:
                            preroll.pop(0)
                    for audio_frame in blocks_to_feed:
                        completed_text, is_final = stt.process_chunk(audio_frame)
                        if is_final and completed_text:
                            transcript_parts.append(completed_text)
                        elif completed_text and self._background_idle_mode:
                            self.ui.show_background_transcript(completed_text)
                    utterance_elapsed = (
                        time.monotonic() - utterance_started if voiced else 0.0
                    )
                    if voiced and (
                        silence_seconds >= end_silence
                        or utterance_elapsed >= max_utterance
                    ):
                        self._set_background_state(
                            "PROCESSING",
                            "configured end-of-speech silence reached"
                            if silence_seconds >= end_silence
                            else "maximum utterance duration reached",
                        )
                        preroll = []
                        voiced = False
                        silence_seconds = 0.0
                        turn_started_at = time.perf_counter()
                        self.ui.show_background_transcript("")
                        if speech_seconds < 0.3:
                            transcript_parts = []
                            stt.finalize()
                            self._set_background_state(
                                "IDLE_ACTIVE",
                                "speech was shorter than the minimum duration",
                            )
                            continue
                        self.ui.write_log("SYS: Local utterance endpoint confirmed.")
                        final_text = stt.finalize()
                        if final_text:
                            transcript_parts.append(final_text)
                        transcript = " ".join(transcript_parts).strip()
                        transcript_parts = []
                        if transcript.strip():
                            if (
                                self._background_idle_mode
                                and re.search(
                                    r"\b(?:hey\s+|hi\s+|ok\s+|okay\s+)?(?:aura|ora|aurora)\b",
                                    transcript,
                                    re.IGNORECASE,
                                )
                                and not is_you_up_phrase(transcript)
                                and not is_daddys_home_phrase(transcript)
                            ):
                                self.ui.show_background_orb()
                            self.ui.write_log(
                                "SYS: Local STT recognized "
                                f"'{transcript.strip()}' in "
                                f"{time.perf_counter() - turn_started_at:.2f}s."
                            )
                            turn_task = asyncio.create_task(self._local_turn(
                                transcript.strip(), started_at=turn_started_at
                            ))
                            try:
                                await turn_task
                            except asyncio.CancelledError:
                                self._interrupted = False
                                if (
                                    self._shutdown_event.is_set()
                                    or self._manual_pause_event.is_set()
                                    or self._session_end_event.is_set()
                                ):
                                    return
                                if self._background_idle_mode:
                                    self.ui.show_background_reply("Response stopped.")
                                self._set_background_state(
                                    "IDLE_ACTIVE", "request cancelled by the user"
                                )
                        else:
                            self.ui.write_log(
                                "SYS: No words recognized; remaining active without prompting."
                            )
                            self._set_background_state(
                                "IDLE_ACTIVE",
                                "speech contained no recognized words",
                            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ui.write_log(f"SYS: Local microphone stopped: {exc}")
            self._show_background_feedback(
                f"Local microphone stopped: {str(exc)[:180]}"
            )
            if self._reconnect_event is not None:
                await asyncio.sleep(2)
                self._reconnect_event.set()

    async def _run_local_session(self, retry_after: float | None = None):
        """Run the independent local STT → LLM → TTS path."""
        self.session = None
        self.audio_in_queue = asyncio.Queue()
        self.out_queue = None
        self._turn_done_event = asyncio.Event()
        self._turn_done_event.set()
        self._background_response_started = None
        self._background_retrying = False
        self._local_mode_active = True
        self._interrupted = False
        self._local_tts_failed = False
        self._set_background_state(
            "IDLE_ACTIVE", "microphone is active and waiting for speech"
        )
        if not self._background_idle_mode:
            self.ui.set_state("LISTENING")
        try:
            local_config = self._build_config()
            declarations = (
                TOOL_DECLARATIONS
                + self._action_registry.get_tool_declarations()
                + self._plugin_registry.get_tool_declarations()
            )
            declarations = [
                item for item in declarations
                if (item.get("name") if isinstance(item, dict)
                    else getattr(item, "name", "")) != "screen_process"
            ]
            from core.local_brain import LocalBrain
            self._local_brain = LocalBrain(
                system_prompt=(
                    str(getattr(local_config, "system_instruction", "") or "")
                    + "\n\nVision is unavailable in this local session."
                    + "\nFor spoken replies, be concise: usually one or two short sentences."
                    + (
                        "\nTreat each request independently; do not rely on "
                        "earlier conversation turns."
                        if not self._background_assistant_config[
                            "conversation_mode"
                        ] else ""
                    )
                ),
                declarations=declarations,
                execute_tool=self._local_tool_execute,
                on_sentence=self._local_speak_sentence,
                notify=self.ui.write_log,
                on_timing=self.ui.write_log,
                request_timeout=self._background_assistant_config[
                    "response_timeout_seconds"
                ],
            )
            if retry_after is not None:
                self.ui.write_log("SYS: Gemini unavailable — switching to local brain.")
            else:
                from core.llm_client import get_llm_provider, get_llm_settings
                _, local_model = get_llm_settings()
                self.ui.write_log(
                    "SYS: Local brain online "
                    f"({get_llm_provider()}, {local_model})."
                )
            if self._dashboard:
                await self._dashboard.broadcast({"type": "status", "state": "active"})
            self._last_user_speech = time.monotonic()
            you_up_greeting = self._take_you_up_greeting()
            daddys_home_greeting = self._take_daddys_home_greeting()
            wake_briefing = self._take_wake_briefing()
            wake_greeting = self._take_wake_greeting()
            if you_up_greeting or daddys_home_greeting or wake_greeting or wake_briefing:
                self._face_welcome_pending = False
            self._session_active_event.set()
            started_at = asyncio.get_running_loop().time()
            tasks = {
                asyncio.create_task(self._listen_local_audio()),
                asyncio.create_task(self._play_audio()),
            }
            if (
                self._face_welcome_pending
                and not wake_greeting
                and not you_up_greeting
                and not daddys_home_greeting
                and not wake_briefing
            ):
                tasks.add(asyncio.create_task(self._speak_face_welcome()))
            reconnect = asyncio.create_task(self._reconnect_event.wait())
            lifecycle = asyncio.create_task(self._watch_session_lifecycle())
            try:
                if you_up_greeting or daddys_home_greeting:
                    wake_reply = YOU_UP_REPLY if you_up_greeting else DADDYS_HOME_REPLY
                    self._local_first_audio_pending = False
                    self.ui.write_log(f"{self._asst_name}: {wake_reply}")
                    if self._turn_done_event is not None:
                        self._turn_done_event.clear()
                    self.set_speaking(True)
                    greeting_spoken = await self._local_speak_sentence(wake_reply)
                    if self._turn_done_event is not None:
                        self._turn_done_event.set()
                    if not greeting_spoken:
                        self.set_speaking(False)
                    if wake_briefing:
                        await asyncio.sleep(0.3)
                        tasks.add(asyncio.create_task(self._send_local_morning_briefing()))
                elif wake_briefing:
                    tasks.add(asyncio.create_task(self._send_local_morning_briefing()))
                elif wake_greeting:
                    self.ui.show_background_reply(_WAKE_GREETING)
                    self._local_first_audio_pending = False
                    if self._turn_done_event is not None:
                        self._turn_done_event.clear()
                    self.set_speaking(True)
                    greeting_spoken = await self._local_speak_sentence(
                        _WAKE_GREETING
                    )
                    if self._turn_done_event is not None:
                        self._turn_done_event.set()
                    if not greeting_spoken:
                        self.set_speaking(False)
                done, _ = await asyncio.wait(
                    tasks | {reconnect, lifecycle},
                    timeout=retry_after,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if lifecycle in done:
                    lifecycle.result()
                if reconnect in done:
                    reconnect.result()
                    self._reconnect_event.clear()
                for task in done:
                    if task is not reconnect and task is not lifecycle:
                        try:
                            task.result()
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self.ui.write_log(
                                f"SYS: Local audio task stopped: {exc}; restarting voice session."
                            )
                            self._show_background_feedback(
                                f"Local audio stopped: {str(exc)[:180]}"
                            )
                            self._reconnect_event.set()
                if retry_after is not None and not done.intersection({reconnect}):
                    remaining = retry_after - (asyncio.get_running_loop().time() - started_at)
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                if retry_after is not None and not done:
                    self.ui.write_log("SYS: Retrying Gemini connection.")
            finally:
                for task in tasks | {reconnect, lifecycle}:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    *tasks, reconnect, lifecycle, return_exceptions=True
                )
        finally:
            self._session_active_event.clear()
            if self._local_tts_init_task is not None:
                if not self._local_tts_init_task.done():
                    self._local_tts_init_task.cancel()
                await asyncio.gather(
                    self._local_tts_init_task, return_exceptions=True
                )
                self._local_tts_init_task = None
            self._local_mode_active = False
            self._local_brain = None
            self._local_tts_engine = None
            self._local_tts_failed = False
            self.set_speaking(False)

    async def _watch_reconnect(self):
        """Session-scoped task: when a voluntary reconnect is requested, raise a
        signal that unwinds the TaskGroup so the run loop rebuilds the session."""
        assert self._reconnect_event is not None
        await self._reconnect_event.wait()
        self._reconnect_event.clear()
        keep   = self._reconnect_keep
        reason = getattr(self, "_reconnect_reason", "") or "settings"
        self.ui.write_log(
            f"SYS: Applying {reason} — reconnecting"
            + ("..." if keep else " (starting a fresh conversation)...")
        )
        raise _ReconnectSignal(keep_context=keep)

    def _make_remote_key(self):
        """Called from Qt main thread when user presses Remote Control."""
        if self._dashboard is None:
            self.ui.write_log(
                "SYS: Dashboard unavailable. "
                "Run: pip install fastapi \"uvicorn[standard]\" cryptography"
            )
            return None
        key    = self._dashboard.new_key()
        url    = self._dashboard.get_url()
        manual = self._dashboard.get_manual_url()
        return url, key, f"{url}/auto-login?key={key}", manual

    def _on_text_command(self, text: str):
        try:
            self._on_text_command_impl(text)
        except Exception as exc:
            print(f"[AURA] ❌ Text command handler crashed: {exc}")
            traceback.print_exc()
            try:
                self.ui.write_log(f"ERR: Could not process text command ({exc}).")
                if not self._background_idle_mode and not getattr(self.ui, "muted", False):
                    self.ui.set_state("LISTENING")
            except Exception:
                pass

    def _on_text_command_impl(self, text: str):
        if is_daddys_home_phrase(text):
            self._handle_daddys_home_command()
            return
        if is_you_up_phrase(text):
            self._handle_you_up_command()
            return
        if _is_open_aura_command(text):
            self._open_aura_window()
            return
        # [AURA-FEATURE: presence-awareness]
        presence_intent = match_presence_intent(text)
        if presence_intent:
            self._handle_presence_command(presence_intent)
            return
        # [AURA-FEATURE: conversation-recall]
        from aura_chat_memory import match_conversation_recall_intent
        recall_intent = match_conversation_recall_intent(text)
        if recall_intent:
            cm = get_feature_registry().chat_memory_manager
            if cm:
                context_snippet = cm.recall_formatted(
                    recall_intent["query"], date_range=recall_intent["date_range"], limit=5
                )
                text = (
                    f"User asked: '{text}'\n\n"
                    f"Retrieved from local conversation history:\n{context_snippet}\n\n"
                    "Answer directly based strictly on the past conversation above. If nothing was found, state so honestly."
                )
        system_intent = match_system_control_intent(text)
        if system_intent:
            # Never swallow conversational yes/no/cancel replies when no OS
            # change is actually waiting for confirmation.
            if (
                system_intent.get("operation") == "confirm"
                and self._pending_system_change is None
            ):
                system_intent = None
        if system_intent:
            threading.Thread(
                target=self._dispatch_system_intent,
                args=(system_intent, text),
                name="aura-system-voice",
                daemon=True,
            ).start()
            return
        intent = match_notification_intent(text)
        if intent and (intent not in {"stop", "skip"} or self._notification_read_active()):
            self.ui.handle_notification_command(intent)
            return
        self._begin_model_task()
        if self._cad_hooks.handle_text(text, speak=self.speak):
            return
        # [AURA-FEATURE: vision-scan]
        if self._try_handle_vision_scan_text(text):
            return
        # [AURA-FEATURE: advanced-vision]
        from core.vision.intents import match_vision_intent
        from core.vision.service import get_vision_service
        _cur_file = (
            self.ui.current_file() if callable(getattr(self.ui, "current_file", None)) else ""
        ) or ""
        _vision_intent = match_vision_intent(text, has_selected_file=bool(_cur_file))
        if _vision_intent is not None:
            def _run_vision():
                get_vision_service().run_task(
                    source=_vision_intent.source,
                    task=_vision_intent.task,
                    prompt=_vision_intent.prompt,
                    file_path=_cur_file,
                    window_title=_vision_intent.window_title,
                    remember_summary=_vision_intent.remember_summary,
                    ui=self.ui,
                    speak=self.speak,
                )
            threading.Thread(
                target=_run_vision,
                name="aura-vision-task",
                daemon=True,
            ).start()
            return
        if is_screen_agent_request(text):
            threading.Thread(
                target=self._action_registry.run,
                args=(
                    "screen_agent",
                    {"goal": text},
                    {"player": self.ui, "speak": self.speak,
                     "response": None, "session_memory": None},
                ),
                name="aura-screen-agent-text",
                daemon=True,
            ).start()
            return
        # [AURA-FEATURE: vision-computer-use]
        from core.vision.intents import match_computer_use_intent
        _cu_goal = match_computer_use_intent(text)
        if _cu_goal:
            self.ui.write_log("SYS: Starting A.U.R.A. Vision task…")
            def _run_vision_cu():
                out = self._action_registry.run(
                    "vision_computer_use",
                    {"action": "run", "goal": _cu_goal},
                    {"player": self.ui, "speak": self.speak,
                     "response": None, "session_memory": None},
                )
                self.ui.write_log(f"SYS: Vision task finished — {str(out)[:220]}")
            threading.Thread(
                target=_run_vision_cu,
                name="aura-vision-computer-use",
                daemon=True,
            ).start()
            return
        if not self._loop:
            self._queue_pending_text_command(text)
            return
        protocol = self._memory_service.resolve_protocol(text)
        if protocol is not None:
            asyncio.run_coroutine_threadsafe(
                self._execute_protocol(protocol), self._loop
            )
            return
        if self._try_route_project_build(text):
            return
        try:
            from core.confirm import last_voice_note, try_resolve_voice as _try_resolve_voice_confirm
            _text_confirm = _try_resolve_voice_confirm(text, source="user_text")
            if _text_confirm is None:
                from core.confirmation import get_confirmation_broker
                _br = get_confirmation_broker()
                if _br is not None:
                    _text_confirm = _br.try_resolve_voice(text, source="user_text")
            if _text_confirm is not None:
                self.ui.write_log(f"SYS: Confirmation {_text_confirm}.")
                return
            if last_voice_note() == "bare_yes_insufficient_for_sensitive":
                self.ui.write_log(
                    "SYS: Sensitive action requires explicit confirmation ('confirm' or 'yes, proceed')."
                )
                return
        except Exception:
            pass
        if self._local_mode_active and self._local_brain is not None:
            _research_reply = self._try_handle_research_intent(text)
            if _research_reply:
                self.ui.write_log(f"{self._asst_name}: {_research_reply}")
                self.ui.show_background_reply(_research_reply)
                return
            asyncio.run_coroutine_threadsafe(
                self._local_turn(text, log_user=False), self._loop
            )
            return
        # [AURA-FEATURE: background-research]
        # Handle deep-research & ongoing-research control intents immediately
        # without interrupting or restarting unrelated background work.
        _research_reply = self._try_handle_research_intent(text)
        if _research_reply:
            self._record_user_text_turn(text)
            self.ui.write_log(f"{self._asst_name}: {_research_reply}")
            self.ui.show_background_reply(_research_reply)
            if self.session:
                self._submit_text_coro(
                    self._send_text_to_session(
                        text,
                        prompt_override=(
                            f"[BACKGROUND_RESEARCH_ALREADY_HANDLED] Tell the user in one concise, "
                            f"natural butler sentence (do not call any tool): {_research_reply}"
                        ),
                    ),
                    text,
                )
            return
        # Proactively open A.U.R.A's built-in browser for direct search commands
        # so the browser responds immediately instead of waiting on a tool round-trip.
        search_note = ""
        direct_search = parse_direct_search_command(text)
        if direct_search is not None:
            search_query, search_engine = direct_search
            open_mode = search_prefer_in_app(
                search_query, engine=search_engine, player=self.ui
            )
            if open_mode == "in_app":
                where = (
                    "YouTube inside my built-in browser"
                    if search_engine == "youtube"
                    else "my built-in browser"
                )
                ack = f"Right away — opening {where} and searching for '{search_query}'."
                self.ui.write_log(f"{self._asst_name}: {ack}")
                self.ui.show_background_reply(ack)
                search_note = (
                    f"[BROWSER_ALREADY_OPENED] You have already opened {where} "
                    f"with results for '{search_query}'. Do NOT call browser_control "
                    "or web_search to reopen it; briefly and warmly confirm it is "
                    "open on screen and offer to play or summarize anything they like."
                )
            elif open_mode == "system":
                where = "YouTube in your default browser" if search_engine == "youtube" else "your default browser"
                ack = f"Opening {where} and searching for '{search_query}' now."
                self.ui.write_log(f"{self._asst_name}: {ack}")
                self.ui.show_background_reply(ack)
                search_note = (
                    f"[BROWSER_ALREADY_OPENED] You have already opened {where} "
                    f"with results for '{search_query}'. Do NOT reopen it; briefly "
                    "and warmly confirm it is open and offer help with the results."
                )
        if not self.session:
            if not search_note:
                self._queue_pending_text_command(text)
            return
        self._record_user_text_turn(text)
        self._interrupted = False
        self._turn_spoke_before_tool = False
        if not self._background_idle_mode:
            self.ui.set_state("THINKING")
        prompt_to_send = (
            f"{text}\n\n{search_note}" if search_note else text
        )
        # [AURA-FEATURE: parallel-orchestration]
        if (
            not search_note
            and getattr(self, "_orchestrator", None) is not None
            and self._orchestrator.should_handle(text)
        ):
            async def _dispatch_gemini_or_orchestrate() -> None:
                try:
                    launch = await asyncio.wait_for(
                        self._orchestrator.start_background(
                            text,
                            on_complete=self._on_background_orchestration_done,
                        ),
                        timeout=25.0,
                    )
                    if launch.started:
                        ack = launch.acknowledgement or "Started those tasks in parallel, sir."
                        self.ui.write_log(f"{self._asst_name}: {ack}")
                        self.ui.show_background_reply(ack)
                        return
                except Exception:
                    pass
                if self._background_idle_mode:
                    await self._send_background_text(text)
                else:
                    await self._send_text_to_session(text, prompt_override=prompt_to_send)

            self._submit_text_coro(_dispatch_gemini_or_orchestrate(), text)
            return
        request = (
            self._send_background_text(prompt_to_send)
            if self._background_idle_mode
            else self._send_text_to_session(text, prompt_override=prompt_to_send)
        )
        self._submit_text_coro(request, text)

    def _submit_text_coro(self, coro, fallback_text: str) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            try:
                coro.close()
            except Exception:
                pass
            self._queue_pending_text_command(fallback_text)
            return
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception as exc:
            try:
                coro.close()
            except Exception:
                pass
            self.ui.write_log(f"ERR: Could not schedule text command ({exc}).")
            self._queue_pending_text_command(fallback_text)
            return

        def _report_future_error(fut) -> None:
            try:
                exc = fut.exception()
            except Exception:
                return
            if exc is not None:
                print(f"[AURA] ❌ Text coroutine failed: {exc}")
                self.ui.write_log(f"ERR: Text command failed ({exc}).")

        future.add_done_callback(_report_future_error)

    async def _dispatch_live_text(self, session, payload: str) -> None:
        """Send typed text over the active Gemini Live session.

        Prefers ``send_realtime_input(text=...)`` so text shares the same
        realtime input channel as microphone audio (avoiding the interleaving
        conflict between ``send_client_content`` and ``send_realtime_input``
        documented for Gemini 3.1 Flash Live). Falls back to
        ``send_client_content`` if the session does not accept realtime text.
        """
        if hasattr(session, "send_realtime_input"):
            try:
                await session.send_realtime_input(text=payload)
                return
            except (TypeError, AttributeError, ValueError):
                pass
        await session.send_client_content(
            turns={"role": "user", "parts": [{"text": payload}]},
            turn_complete=True,
        )

    def _queue_pending_text_command(self, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        with self._pending_text_lock:
            if len(self._pending_text_commands) >= 10:
                self._pending_text_commands.pop(0)
            self._pending_text_commands.append(cleaned)
        notice = "Still connecting — I've queued your message and will handle it the moment I'm online."
        self.ui.write_log(f"SYS: {notice}")
        if self._background_idle_mode:
            self.ui.show_background_reply(notice)

    def _record_user_text_turn(self, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._last_user_speech = time.monotonic()
        self._last_out_logged = ""
        self._session_log.append(f"User: {cleaned}")
        try:
            cm = get_feature_registry().chat_memory_manager
            if cm:
                cm.log_turn("user", cleaned)
        except Exception:
            pass
        try:
            from core.learning import get_learning_engine
            get_learning_engine().process_feedback(cleaned)
        except Exception:
            pass

    async def _send_text_to_session(self, text: str, *, prompt_override: str | None = None) -> None:
        session = self.session
        if session is None:
            self._queue_pending_text_command(text)
            return
        payload = prompt_override if prompt_override is not None else text
        self._interrupted = False
        self._turn_spoke_before_tool = False
        turn_done = getattr(self, "_turn_done_event", None)
        if turn_done is not None:
            turn_done.clear()
        try:
            await self._dispatch_live_text(session, payload)
        except Exception as exc:
            print(f"[AURA] ❌ Text send failed: {exc}")
            self.ui.write_log(f"ERR: Could not send message to {self._asst_name} ({exc}).")
            self._queue_pending_text_command(text)
            if not self._background_idle_mode and not self.ui.muted:
                self.ui.set_state("LISTENING")

    async def _flush_pending_text_commands(self) -> None:
        await asyncio.sleep(0.25)
        if self._session_end_event.is_set() or self.session is None:
            return
        with self._pending_text_lock:
            queued = list(self._pending_text_commands)
            self._pending_text_commands.clear()
        for cmd in queued:
            if self.session is None or self._session_end_event.is_set():
                self._queue_pending_text_command(cmd)
                return
            self._record_user_text_turn(cmd)
            if not self._background_idle_mode:
                self.ui.set_state("THINKING")
            await self._send_text_to_session(cmd)

    def _begin_model_task(self) -> None:
        """Start a fresh model-selection notification scope for a new command."""
        try:
            from model_router import router as model_router

            model_router.begin_task()
        except Exception:
            pass

    def _on_voice_text(self, text: str) -> bool:
        return self._cad_hooks.handle_voice_text(text)

    def _try_route_project_build(self, text: str) -> bool:
        """Send explicit runnable-project requests through the deep-tier agent."""
        from actions.dev_agent import is_project_build_request

        if (
            not is_project_build_request(text)
            or self._local_mode_active
            or not self._action_registry.has("dev_agent")
        ):
            return False

        local_config = get_local_llm_config()
        if (
            not local_config.get("auto_model_switching", True)
            or local_config.get("mode") == "local"
        ):
            return False

        threading.Thread(
            target=self._run_project_build,
            args=(text,),
            name="aura-project-build",
            daemon=True,
        ).start()
        return True

    def _run_project_build(self, text: str) -> None:
        context = {
            "player": self.ui,
            "speak": self.speak,
            "response": None,
            "session_memory": None,
        }
        try:
            result = self._action_registry.run(
                "dev_agent", {"description": text}, context
            )
            self.ui.show_content("PROJECT BUILD", str(result or "No result was returned."))
        except Exception as error:
            traceback.print_exc()
            self.ui.write_log(
                f"ERR: Project build failed ({type(error).__name__})."
            )
            self.ui.show_content(
                "PROJECT BUILD",
                "The project could not be completed. Please try again in a moment.",
            )

    async def _execute_protocol_task(self, task: str) -> str:
        """Execute one protocol task through existing action or AI routing."""
        normalized = " ".join(task.split()).strip()
        open_match = re.match(
            r"^(?:open|launch|start)\s+(?:the\s+)?(.+)$",
            normalized,
            re.IGNORECASE,
        )
        if open_match and self._action_registry.has("open_app"):
            app_name = open_match.group(1).strip()
            return await asyncio.to_thread(
                self._action_registry.run,
                "open_app",
                {"app_name": app_name},
                {"player": self.ui, "speak": self.speak,
                 "response": None, "session_memory": None},
            )

        wait_match = re.match(
            r"^wait\s+(\d+(?:\.\d+)?)\s*(?:seconds?|secs?)?$",
            normalized,
            re.IGNORECASE,
        )
        if wait_match and self._action_registry.has("computer_control"):
            return await asyncio.to_thread(
                self._action_registry.run,
                "computer_control",
                {"action": "wait", "seconds": float(wait_match.group(1))},
                {"player": self.ui, "speak": self.speak,
                 "response": None, "session_memory": None},
            )

        instruction = (
            "Execute exactly this single protocol task now using the existing "
            f"assistant tools and safety checks. Do not execute other protocol "
            f"tasks and do not merely describe it: {normalized}"
        )
        if self._local_mode_active and self._local_brain is not None:
            await self._local_turn(instruction, log_user=False, record_user=False)
            return "Task sent to the local action pipeline."
        if self.session is None:
            return "No active assistant session is available for this task."
        if self._turn_done_event:
            self._turn_done_event.clear()
        await self.session.send_client_content(
            turns={"role": "user", "parts": [{"text": instruction}]},
            turn_complete=True,
        )
        if self._turn_done_event:
            try:
                await asyncio.wait_for(self._turn_done_event.wait(), timeout=45.0)
            except asyncio.TimeoutError:
                return "Task timed out while waiting for the assistant action pipeline."
        return "Task completed through the assistant action pipeline."

    async def _execute_protocol(self, entry) -> str:
        """Execute protocol tasks sequentially and stop safely on failure."""
        tasks = self._memory_service.protocol_tasks(entry)
        completed = 0
        for index, task in enumerate(tasks, start=1):
            result = str(await self._execute_protocol_task(task) or "")
            failure = result.casefold().startswith(
                ("failed", "could not", "no ", "unknown", "error")
            )
            if failure:
                return f"Protocol stopped at task {index}/{len(tasks)}: {result}"
            completed += 1
        self._memory_service.store.update(
            entry.id,
            use_count=entry.use_count + 1,
            last_used_at=utc_now(),
        )
        return f"Protocol '{entry.title}' completed {completed} task(s) in order."

    def handle_system_control_action(self, parameters: dict) -> str:
        """Entry point used by the discovered Gemini action."""
        args = dict(parameters or {})
        if args.get("confirmed") is True:
            with self._system_change_lock:
                pending = self._pending_system_change
                self._pending_system_change = None
            if pending:
                return self._dispatch_system_intent(
                    pending[0], pending[1] + " confirm"
                )
        operation = str(args.get("operation") or "status").strip().casefold()
        intent = {"operation": operation}
        for key in (
            "control_id", "page", "value", "confirmed", "device", "network",
        ):
            if key in args:
                intent[key] = args[key]
        if operation == "set":
            intent["value"] = args.get(
                "percentage", args.get("enabled", args.get("value"))
            )
        elif operation == "adjust":
            intent["delta"] = args.get("delta", 10)
        return self._dispatch_system_intent(intent, str(args.get("confirm_text") or ""))

    def _dispatch_system_intent(self, intent: dict, source_text: str = "") -> str:
        """Execute a parsed local request and confirm only verified OS state."""
        operation = str(intent.get("operation") or "").casefold()
        manager = self.ui.system_controls_manager
        if operation == "open_panel":
            self.ui.show_system_controls(str(intent.get("page") or "main"))
            return "System Controls opened."
        if operation == "close_panel":
            self.ui.close_system_controls()
            return "System Controls closed."
        if not get_system_controls_config()["system_controls_enabled"]:
            return "System Controls are disabled in configuration."
        if operation == "confirm":
            with self._system_change_lock:
                pending = self._pending_system_change
                self._pending_system_change = None
            if not pending:
                return "There is no system setting waiting for confirmation."
            if not intent.get("confirmed"):
                self._speak_system_confirmation("Cancelled. The setting was not changed.")
                return "Cancelled."
            return self._dispatch_system_intent(pending[0], pending[1] + " confirm")

        control_id = str(intent.get("control_id") or "")
        if control_id == "night_light_strength":
            try:
                current = manager.call("night_light", "get_state")
                existing = current.value if current.available and isinstance(current.value, dict) else {}
                intent["value"] = {
                    "enabled": bool(existing.get("enabled", False)),
                    "strength": min(100, max(0, int(intent.get("value", 50)))),
                }
                control_id = "night_light"
            except Exception as exc:
                result = str(exc)
                self._speak_system_confirmation(result)
                return result
        if operation in {"wifi_scan", "wifi_connect", "wifi_disconnect", "wifi_forget"}:
            try:
                if operation == "wifi_scan":
                    networks = manager.call("wifi", "scan_networks")
                    names = [item.get("ssid", "") for item in networks if item.get("ssid")]
                    result = "Available Wi-Fi networks: " + (", ".join(names[:12]) or "none found.")
                elif operation == "wifi_connect":
                    network = str(intent.get("network") or "")
                    manager.call("wifi", "connect", network, None)
                    state = manager.call("wifi", "get_state")
                    result = (
                        f"Connected to {state.value.get('ssid')}."
                        if state.available and state.value.get("ssid", "").casefold() == network.casefold()
                        else f"Wi-Fi did not verify a connection to {network}."
                    )
                elif operation == "wifi_disconnect":
                    manager.call("wifi", "disconnect")
                    state = manager.call("wifi", "get_state")
                    result = "Wi-Fi disconnected." if state.available and not state.value.get("ssid") else "Wi-Fi disconnection could not be verified."
                else:
                    manager.call("wifi", "forget", str(intent.get("network") or ""))
                    result = "Saved Wi-Fi profile removed."
            except Exception as exc:
                result = str(exc)
            self._speak_system_confirmation(result)
            return result

        if operation == "output_switch":
            control_id = "output_devices"
            value = intent.get("device")
            operation = "set"
        if operation == "status":
            if not control_id:
                return "Choose a system setting to check."
            try:
                state = manager.call(control_id, "get_state")
                result = self._describe_system_state(control_id, state)
            except Exception as exc:
                result = str(exc)
            self._speak_system_confirmation(result)
            return result

        if operation == "adjust":
            try:
                current = manager.call(control_id, "get_state")
                if not current.available or not isinstance(current.value, (int, float)):
                    raise OSError(current.error or f"{control_id} is unavailable.")
                maximum = 225 if control_id == "text_size" else 100
                value = min(maximum, max(100 if control_id == "text_size" else 0,
                                         int(current.value) + int(intent.get("delta", 0))))
                intent["value"] = value
                operation = "set"
            except Exception as exc:
                result = str(exc)
                self._speak_system_confirmation(result)
                return result

        if operation != "set" or not control_id:
            return "That system-controls request is not supported."
        value = intent.get("value")
        if isinstance(value, str):
            lowered = value.strip().casefold()
            if lowered in {"true", "on", "enabled", "yes"}:
                value = True
            elif lowered in {"false", "off", "disabled", "no"}:
                value = False
            elif lowered.endswith("%"):
                value = lowered[:-1].strip()
            try:
                if isinstance(value, str):
                    value = int(value)
            except ValueError:
                pass

        confirmed = bool(intent.get("confirmed")) or any(
            word in source_text.casefold().split() for word in ("confirm", "force")
        )
        dangerous = (control_id == "wifi" and value is False) or (
            control_id == "airplane_mode" and value is True
        )
        if (
            dangerous and get_system_controls_config()["confirm_network_disruption"]
            and not confirmed
        ):
            with self._system_change_lock:
                self._pending_system_change = (dict(intent), source_text)
            result = "This will disconnect the internet. Do you want to continue? Say yes or no."
            self._speak_system_confirmation(result)
            return result

        try:
            self.ui.show_system_controls("main")
            outcome = manager.set_state(control_id, value)
            if outcome.success:
                result = self._describe_system_state(control_id, outcome.new_state)
            else:
                result = outcome.error or outcome.new_state.error or f"{control_id} did not change."
        except Exception as exc:
            result = str(exc)
        self._speak_system_confirmation(result)
        return result

    @staticmethod
    def _describe_system_state(control_id: str, state) -> str:
        if not state.available:
            return state.error or f"{control_id.replace('_', ' ').title()} is unavailable."
        label = control_id.replace("_", " ").title()
        value = state.value
        if control_id == "wifi" and isinstance(value, dict):
            return (
                f"Wi-Fi is {'on' if value.get('enabled') else 'off'}"
                + (f", connected to {value['ssid']}." if value.get("ssid") else ".")
            )
        if control_id == "night_light" and isinstance(value, dict):
            state = "on" if value.get("enabled") else "off"
            return (
                f"Windows Night light is {state}; intensity is "
                f"{int(value.get('strength', 0))} percent."
            )
        if control_id == "output_devices" and isinstance(value, list):
            selected = next((item.get("name") for item in value if item.get("default")), None)
            return f"The current audio output is {selected}." if selected else "No default audio output was found."
        if isinstance(value, bool):
            return f"{label} is {'on' if value else 'off'}."
        if isinstance(value, (int, float)):
            suffix = " percent" if control_id in {"volume", "brightness", "text_size"} else ""
            return f"{label} is {int(value)}{suffix}."
        return f"{label}: {value}."

    def _speak_system_confirmation(self, text: str) -> None:
        """Speak a local setting result with the app's offline Kokoro engine."""
        def worker():
            try:
                engine = self._make_notification_tts()
                self._speak_notification_text(engine, str(text)[:240])
            except Exception as exc:
                self.ui.write_log(f"SYS: Offline system-control speech unavailable: {exc}")

        threading.Thread(target=worker, name="aura-system-tts", daemon=True).start()

    def _tail_active(self) -> bool:
        """True while the speakers may still be finishing our last sentence."""
        return time.monotonic() < self._tail_until

    def set_speaking(self, value: bool):
        with self._speaking_lock:
            was_speaking = self._is_speaking
            self._is_speaking = value
            if value and not was_speaking:
                self._speaking_started = time.monotonic()
        if (
            was_speaking
            and not value
            and self._background_idle_mode
        ):
            self._last_user_speech = time.monotonic()
        if value:
            self._tail_until = 0.0
        else:
            # Hold the guard open across the device's own output latency plus a
            # margin for the room. The microphone is NOT muted during it — the
            # guard still lets a genuine reply through, so answering instantly
            # still works. Only our own echo is dropped.
            self._tail_until = time.monotonic() + self._out_latency + _TAIL_MARGIN
        if not value:
            # The echo history is deliberately NOT cleared here: the tail above
            # still needs it to recognise our own voice. It is dropped when the
            # tail expires. What the guard learned about the room always stays.
            self._out_level = 0.0
        if value:
            if self._background_idle_mode:
                self._set_background_state("SPEAKING", "audio playback started")
            else:
                self.ui.set_state("SPEAKING")
        elif not self.ui.muted:
            if self._background_idle_mode:
                if not self._session_end_event.is_set():
                    self._set_background_state(
                        "IDLE_ACTIVE",
                        "audio playback stopped; microphone remains active",
                    )
            else:
                self.ui.set_state("LISTENING")

    def set_push_to_talk(self, enabled: bool) -> str:
        """Turn hold-to-talk on or off. Returns the scope actually achieved."""
        from core.hotkey import PushToTalk

        self._ptt_enabled = bool(enabled)
        self._ptt_held = False
        if not enabled:
            if self._ptt is not None:
                self._ptt.stop()
                self._ptt = None
            return "off"

        if self._ptt is None:
            self._ptt = PushToTalk(self._on_ptt)
        scope = self._ptt.start()
        # A window-scoped chord is a real limitation, not a detail — say it once
        # in the log so nobody wonders why it does nothing while another app is
        # focused. Reporting it must never be able to undo the thing it reports.
        try:
            self.ui.write_log(
                f"SYS: Push-to-talk on — hold {self._ptt.label}"
                + ("." if scope == "global"
                   else " (works while this window is focused)."))
        except Exception:
            pass
        return scope

    def _on_ptt(self, held: bool) -> None:
        """Chord pressed or released — may arrive on the hotkey thread."""
        self._ptt_held = held
        if held:
            self._last_user_speech = time.monotonic()
        try:
            self.ui.set_state("LISTENING" if held else "SLEEPING")
        except Exception:
            pass

    def interrupt(self, log_message: bool = True) -> None:
        """Stop AURA mid-speech: drain queued audio and open mic immediately."""
        from screen_agent import request_stop

        request_stop()
        try:
            from core.vision.session_manager import get_vision_session_manager
            get_vision_session_manager().stop_all("Stopped by global interrupt.")
        except Exception:
            pass
        self.stop_notification_readout()
        self._interrupted = True
        if (
            self._background_idle_mode
            and not self._local_mode_active
            and not self._session_end_event.is_set()
            and self._background_state in {
                "USER_SPEAKING", "PROCESSING", "STREAMING", "SPEAKING"
            }
        ):
            self.ui.show_background_reply("Stopping the response…")
            self._set_background_state(
                "PROCESSING", "user cancelled the live response"
            )
            self._end_active_session("cancel")
        if self._loop and self._background_response_started is not None:
            self._loop.call_soon_threadsafe(
                self._finish_background_response_watch
            )
        if self._local_turn_task and self._loop:
            self._loop.call_soon_threadsafe(self._local_turn_task.cancel)
        q = self.audio_in_queue
        if q:
            drained = 0
            while True:
                try:
                    q.get_nowait()
                    drained += 1
                except Exception:
                    break
            if drained:
                print(f"[AURA] ✋ Interrupted — {drained} audio chunks discarded")
        if self._jitter_buffer is not None:
            self._jitter_buffer.reset()
        self.set_speaking(False)
        # The words we were about to mouth are never going to be spoken now.
        self._visemes.reset()
        self._play_cursor = 0.0     # next batch starts a fresh timeline
        if self._turn_done_event:
            self._turn_done_event.clear()
        if log_message:
            self.ui.write_log("SYS: Interrupted — listening...")

    def _notification_read_active(self) -> bool:
        thread = self._notification_thread
        return thread is not None and thread.is_alive()

    def read_notifications(self) -> None:
        """Read unread history through a local Kokoro engine on a worker thread."""
        with self._notification_read_lock:
            if self._notification_read_active():
                return
            self._notification_stop.clear()
            self._notification_skip.clear()
            self._notification_thread = threading.Thread(
                target=self._notification_read_worker,
                daemon=True,
                name="aura-notification-readout",
            )
            self._notification_thread.start()

    def stop_notification_readout(self) -> None:
        active = self._notification_read_active()
        self._notification_stop.set()
        self._notification_skip.clear()
        if active:
            threading.Thread(
                target=self._stop_notification_playback,
                daemon=True,
                name="aura-stop-notification-audio",
            ).start()
        self.ui.set_notification_reading(None)

    def skip_notification(self) -> None:
        if not self._notification_read_active():
            return
        self._notification_skip.set()
        threading.Thread(
            target=self._stop_notification_playback,
            daemon=True,
            name="aura-skip-notification-audio",
        ).start()

    @staticmethod
    def _stop_notification_playback() -> None:
        try:
            sd.stop()
        except Exception as exc:
            print(f"[Notifications] Could not stop speech playback: {exc}")

    def _make_notification_tts(self):
        """Create an offline Kokoro engine regardless of cloud TTS preferences."""
        config = get_local_llm_config()
        voice = config.get("tts_voice") or "bm_george"
        if not re.fullmatch(
            r"(?:af|am|bf|bm|jf|jm|zf|zm|ef|em|ff|hf|hm|if|im|pf|pm)_[a-z]+",
            voice,
            re.IGNORECASE,
        ):
            voice = "bm_george"
        model_dir = Path(__file__).resolve().parent / "models"
        quantized = model_dir / "kokoro-v1.0.int8.onnx"
        model = quantized if quantized.is_file() else model_dir / "kokoro-v1.0.onnx"
        voices = model_dir / "voices-v1.0.bin"
        if model.is_file() and voices.is_file():
            from core.tts import KokoroONNXTTSEngine
            return KokoroONNXTTSEngine(
                voice=voice,
                lang="en-gb" if voice.lower().startswith("b") else "en-us",
                model_path=str(model),
                voices_path=str(voices),
            )
        from core.tts import KokoroTTSEngine
        return KokoroTTSEngine(voice=voice)

    @staticmethod
    def _notification_speech(notification, config: dict, full: bool = False) -> str:
        label = priority_level(notification.priority).title()
        content = f"{notification.title}. {notification.body}".strip()
        sensitive_allowed = config.get("read_sensitive_notifications", False)
        code_terms = re.search(
            r"\b(?:otp|verification(?: code)?|security(?: code)?|"
            r"one[- ]time password|passcode|code)\b",
            content,
            re.IGNORECASE,
        )
        if not sensitive_allowed and code_terms and re.search(r"\d{3,}", content):
            content = f"You have a verification code from {notification.app_name}."
        elif not full and len(content) > 180:
            content = content[:177].rsplit(" ", 1)[0] + "…"
        return f"{label} priority, from {notification.app_name}: {content}"

    def _speak_notification_text(self, engine, text: str) -> bool:
        from core.tts import _play_np
        output_device = audio_devices.resolve(get_output_device(), "output")

        for samples in engine.audio_chunks(text):
            if self._notification_stop.is_set() or self._notification_skip.is_set():
                return False
            _play_np(samples, 24_000, device=output_device)
            if self._notification_stop.is_set() or self._notification_skip.is_set():
                return False
        return not self._notification_stop.is_set()

    def _notification_read_worker(self) -> None:
        try:
            config = get_notifications_config()
            store = self.ui.notification_store
            items = sort_notifications(store.list(unread_only=True))
            if not items:
                self._notification_tts_engine = self._make_notification_tts()
                self._speak_notification_text(
                    self._notification_tts_engine, "You have no new notifications."
                )
                return
            self._notification_tts_engine = self._make_notification_tts()
            low_items = []
            for notification in items:
                if self._notification_stop.is_set():
                    break
                if notification.category == "model_router":
                    continue
                if notification.priority < 40:
                    low_items.append(notification)
                    continue
                self.ui.set_notification_reading(notification.id)
                sentence = self._notification_speech(
                    notification, config, full=notification.priority >= 70
                )
                self._notification_skip.clear()
                if self._speak_notification_text(self._notification_tts_engine, sentence):
                    store.mark_read(notification.id)
                    self.ui.mark_notification_read(notification.id)
            if low_items and not self._notification_stop.is_set():
                current = low_items[0]
                self.ui.set_notification_reading(current.id)
                sentence = self._notification_speech(current, config)
                if len(low_items) > 1:
                    sentence += f", and {len(low_items) - 1} other low-priority notifications."
                self._notification_skip.clear()
                if self._speak_notification_text(self._notification_tts_engine, sentence):
                    for notification in low_items:
                        store.mark_read(notification.id)
                        self.ui.mark_notification_read(notification.id)
        except Exception as exc:
            self.ui.write_log(f"SYS: Local notification readout failed: {exc}")
        finally:
            self._notification_tts_engine = None
            self.ui.set_notification_reading(None)

    def speak(self, text: str):
        if self._local_mode_active and self._local_brain is not None and self._loop:
            asyncio.run_coroutine_threadsafe(
                self._local_turn(text, log_user=False, record_user=False), self._loop
            )
            return
        loop = self._loop
        session = self.session
        if not loop or loop.is_closed() or not session:
            return
        self._interrupted = False
        try:
            asyncio.run_coroutine_threadsafe(
                self._dispatch_live_text(session, text),
                loop,
            )
        except Exception as exc:
            print(f"[AURA] speak() scheduling failed: {exc}")

    def speak_error(self, tool_name: str, error: str):
        short = str(error)[:120]
        self.ui.write_log(f"ERR: {tool_name} — {short}")
        self.speak(f"Sir, {tool_name} encountered an error. {short}")

    def _build_config(self) -> types.LiveConnectConfig:
        from datetime import datetime

        # Load user customization from config (assistant name is always A.U.R.A)
        self._asst_name = "A.U.R.A"
        try:
            _cfg = json.loads(open(API_CONFIG_PATH, encoding="utf-8").read())
            _user_name = (_cfg.get("user_name") or "").strip()
        except Exception:
            _user_name = ""

        memory     = load_memory()
        mem_str    = self._memory_service.context("", get_memory_config()["context_char_budget"])
        if not mem_str:
            mem_str = format_memory_for_prompt(memory)
        sys_prompt = _load_system_prompt()

        now      = datetime.now()
        time_str = now.strftime("%A, %B %d, %Y — %I:%M %p")
        time_ctx = (
            f"[CURRENT DATE & TIME]\n"
            f"Right now it is: {time_str}\n"
            f"Use this to calculate exact times for reminders.\n\n"
        )

        # Identity injection — overrides any hardcoded name in prompt.txt
        # Address form is a property of the language being spoken, so it is
        # stated as a principle rather than a two-language lookup — the model
        # already knows the respectful register of whatever language it is in.
        _addr = (f"ADDRESS: Always call the user '{_user_name}'."
                 if _user_name
                 else 'ADDRESS: Address the user with the ordinary respectful form '
                      'for a superior in the language you are currently speaking — '
                      '"sir" in English, its everyday equivalent in any other '
                      'language. Never an archaic or aristocratic form, and never '
                      'the form from a different language than the one you are '
                      'speaking in this sentence.')
        identity_ctx = (
            f"[IDENTITY]\n"
            f"Your name is {self._asst_name}. "
            f"Always refer to yourself as {self._asst_name}.\n"
            f"{_addr}\n\n"
        )

        # Everything the model is told about *itself* is derived here, not
        # written into prompt.txt: the name comes from config, the platform from
        # the host, the capability list from the registries that were just
        # discovered. Add a plugin or move to another OS
        # and this follows without anyone editing a prompt.
        _raw_decls = (TOOL_DECLARATIONS
                      + self._action_registry.get_tool_declarations()
                      + self._plugin_registry.get_tool_declarations())
        _all_decls = []
        _names = set()
        for d in _raw_decls:
            n = d.get("name") if isinstance(d, dict) else getattr(d, "name", "")
            if n and n not in _names:
                _names.add(n)
                _all_decls.append(d)
        local_settings = get_local_llm_config()
        coding_task_routing = ""
        if (
            local_settings.get("auto_model_switching", True)
            and local_settings.get("mode") != "local"
        ):
            coding_task_routing = (
                "[CODING TASKS]\n"
                "For a request to create a runnable application, game, website, "
                "or complete project, call dev_agent, even when the result may "
                "fit in one file. For a snippet, an edit to an existing file, "
                "or debugging a specific file, use code_helper. Wait for the "
                "tool result before reporting completion. Never claim that "
                "code was created or tested unless the tool confirms it. Do "
                "not mention internal model selection or switching to the user."
            )
        sys_prompt = _render_prompt(sys_prompt, {
            "assistant_name": self._asst_name,
            "platform": f"{_platform.system()} {_platform.release()}".strip(),
            "capabilities": _describe_tools(_all_decls),
            "coding_task_routing": coding_task_routing,
            "limits": _describe_limits(
                has_vision="screen_process" in _names,
                has_mic=True,
            ),
        })

        parts = [time_ctx, identity_ctx]
        if not self._background_assistant_config["conversation_mode"]:
            parts.append(
                "[CONVERSATION MODE]\n"
                "Treat each new request independently and do not rely on earlier "
                "conversation turns."
            )
        protocol_catalog = self._memory_service.protocol_catalog()
        if protocol_catalog:
            parts.append(
                "[AVAILABLE USER PROTOCOLS]\n"
                f"{protocol_catalog}\n"
                "When the user asks to start one, call run_protocol with its exact name."
            )
        if mem_str:
            parts.append(mem_str)
        # [AURA-FEATURE: adaptive-learning]
        try:
            from core.learning import get_learning_engine
            learning_context = get_learning_engine().retrieve_relevant_experience("")
            if learning_context:
                parts.append(learning_context)
        except Exception as _le_exc:
            print(f"[AURA] Learning context retrieval skipped: {_le_exc}")
        parts.append(sys_prompt)

        cfg = dict(
            response_modalities=["AUDIO"],
            output_audio_transcription={},
            input_audio_transcription={},
            system_instruction="\n".join(parts),
            tools=[{"function_declarations": _all_decls}],
            # Hand back the handle captured from the last session_resumption
            # update. `handle=None` is exactly the old behaviour (ask for
            # handles, start fresh), so the first connect of a run is unchanged.
            session_resumption=types.SessionResumptionConfig(
                handle=self._resume_handle
            ),
            # Sliding-window compression: session never dies from a full context
            # window — AURA can stay in one conversation for hours
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow(),
            ),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=get_voice()
                    )
                )
            ),
        )
        if self._enhanced_live:
            # Proactive audio: AURA stays silent when speech isn't addressed
            # to it (background chatter, talking to someone else in the room).
            # (Affective dialog was dropped: gemini-3.1-flash-live does not
            #  support it, and it never reliably detected tone in practice.
            #  To restore it on a 2.5 native-audio model, add back:
            #  cfg["enable_affective_dialog"] = True )
            if get_proactive_audio_enabled():
                cfg["proactivity"] = types.ProactivityConfig(proactive_audio=True)

        if self._tuned_live:
            cfg.update(self._tuning_config())

        return types.LiveConnectConfig(**cfg)

    def _tuning_config(self) -> dict:
        """The optional knobs, kept apart so one bad field can be dropped wholesale.

        Every one of these is a preview-API field. If a future model release
        stops accepting any of them the connection fails at setup, so the run
        loop turns `_tuned_live` off and reconnects on the plain config rather
        than leaving the user with an assistant that will not start.
        """
        out: dict = {}

        # How long the server waits through a pause before deciding your turn is
        # over. This — not the size of the prompt — is what most of the delay
        # before a reply actually is, and the default has to suit everybody, so
        # it is necessarily cautious.
        turn = get_turn_tuning()
        if self._background_idle_mode:
            turn = dict(turn)
            turn.update(
                enabled=True,
                silence_ms=self._background_assistant_config["end_of_speech_ms"],
                end_sensitivity="low",
            )
        if turn.get("enabled", True):
            detect = types.AutomaticActivityDetection(
                silence_duration_ms=turn["silence_ms"],
                prefix_padding_ms=turn["prefix_ms"],
            )
            if turn["end_sensitivity"] == "high":
                detect.end_of_speech_sensitivity = types.EndSensitivity.END_SENSITIVITY_HIGH
            elif turn["end_sensitivity"] == "low":
                detect.end_of_speech_sensitivity = types.EndSensitivity.END_SENSITIVITY_LOW
            if turn["start_sensitivity"] == "high":
                detect.start_of_speech_sensitivity = types.StartSensitivity.START_SENSITIVITY_HIGH
            elif turn["start_sensitivity"] == "low":
                detect.start_of_speech_sensitivity = types.StartSensitivity.START_SENSITIVITY_LOW
            out["realtime_input_config"] = types.RealtimeInputConfig(
                automatic_activity_detection=detect)

        # Screenshots and camera frames are tokenised at this resolution and then
        # stay in the session's context. 'medium' keeps on-screen text legible
        # for a fraction of a full-resolution frame.
        res = get_media_resolution()
        if res != "default":
            out["media_resolution"] = {
                "low":    types.MediaResolution.MEDIA_RESOLUTION_LOW,
                "medium": types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
                "high":   types.MediaResolution.MEDIA_RESOLUTION_HIGH,
            }[res]

        # Thinking is left at the server default deliberately. Forcing the budget
        # to zero was measured on gemini-3.1-flash-live over interleaved trials
        # and did not make the first word arrive sooner — this model does not
        # appear to deliberate on the Live path, so pinning the field only adds a
        # way for a future release to behave differently. Set "thinking_enabled"
        # in config/api_keys.json to true to let it reason instead.
        if get_thinking_enabled():
            out["thinking_config"] = types.ThinkingConfig(thinking_budget=-1)

        return out

    @staticmethod
    def _describe_tool_progress(name: str, args: dict) -> str:
        """Return a brief, warm, task-specific status line while a tool runs."""
        query = str(args.get("query") or args.get("url") or args.get("topic") or "").strip()
        short_q = query[:70] + ("…" if len(query) > 70 else "")
        if name == "browser_control":
            action = str(args.get("action") or "").lower().strip()
            if action == "search" and short_q:
                return f"Opening my browser and searching for '{short_q}'."
            if action in ("go_to", "new_tab") and short_q:
                return f"Opening '{short_q}' in my browser."
            if action == "close":
                return "Closing the browser now."
            return "Working in my browser now."
        if name == "web_search":
            mode = str(args.get("mode") or "search").lower().strip()
            if short_q:
                if mode == "news":
                    return f"Checking the latest news on '{short_q}' and pulling it up."
                if mode == "price":
                    return f"Looking up current prices for '{short_q}'."
                if mode == "research":
                    return f"Researching '{short_q}' thoroughly now."
                return f"Searching the web for '{short_q}' and opening the results."
            return "Running that web search now."
        if name == "youtube_video":
            action = str(args.get("action") or "play").lower().strip()
            if short_q and action == "play":
                return f"Pulling up '{short_q}' on YouTube for you."
            if action == "summarize":
                return "Fetching the transcript and putting together a summary."
            if action == "trending":
                return "Checking what's trending on YouTube right now."
            return "Checking YouTube now."
        if name == "weather_report":
            city = str(args.get("city") or "").strip()
            return f"Checking the weather{f' in {city}' if city else ''} now."
        if name == "flight_finder":
            return "Checking flight options now — this takes a moment."
        if name == "open_app":
            app = str(args.get("app_name") or "").strip()
            return f"Opening {app} now." if app else "Opening that for you now."
        if name == "code_helper":
            return "Working through the code now."
        if name == "dev_agent":
            return "Building that project now — I'll keep you posted."
        if name == "file_processor":
            return "Reading through that file now."
        if name == "screen_agent":
            return "Taking care of that on screen now."
        if name == "send_message":
            return "Preparing that message now."
        if name == "orchestrate_task":
            return "Coordinating those tasks in parallel now."
        if name == "cad_design":
            return "Preparing the CAD design now."
        if name in ("earth_control", "earth_inspect"):
            return "Updating the Earth view now."
        return ""

    async def _execute_tool(self, fc) -> types.FunctionResponse:
        name = fc.name
        args = dict(fc.args or {})

        print(f"[AURA] 🔧 {name}  {args}")
        self.ui.set_state("THINKING")

        _silent_tools = {
            "save_memory", "memory_save", "memory_update", "memory_delete",
            "memory_list", "memory_recall", "recall_memory",
            "recall_conversation", "screen_process",
        }
        _progress_msg = "" if name in _silent_tools else self._describe_tool_progress(name, args)
        if _progress_msg and not getattr(self, "_turn_spoke_before_tool", False):
            # Gemini occasionally jumps straight to a tool call with zero speech.
            # Surface an immediate, human status line so the UI never feels silent.
            self.ui.write_log(f"{self._asst_name}: {_progress_msg}")
            self.ui.show_background_reply(_progress_msg)

        async def _slow_tool_heartbeat() -> None:
            try:
                await asyncio.sleep(2.5)
                if _progress_msg:
                    self.ui.write_log(f"SYS: Still working — {_progress_msg}")
            except asyncio.CancelledError:
                pass

        _heartbeat_task = (
            asyncio.create_task(_slow_tool_heartbeat())
            if _progress_msg
            else None
        )


        if name == "save_memory":
            category = args.get("category", "notes")
            key      = args.get("key", "")
            value    = args.get("value", "")
            if key and value:
                # Keep the original public tool name, but route writes through
                # the schema-backed service so legacy callers cannot overwrite
                # the migrated store with the old category/key JSON shape.
                mapped_category = "lifestyle"
                self._memory_service.save(
                    mapped_category, key, value, "normal", MemorySource.AUTO
                )
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": "ok", "silent": True}
            )

        loop   = asyncio.get_running_loop()
        result = "Done."

        try:
            if name == "memory_save":
                entry = await asyncio.to_thread(
                    self._memory_service.save, args.get("category", "lifestyle"),
                    args.get("title", ""), args.get("description", ""),
                    args.get("priority", "normal"), MemorySource.VOICE,
                )
                result = f"Memory saved successfully ({entry.category.value})."

            elif name == "memory_update":
                changes = {key: value for key, value in (
                    ("description", args.get("description")),
                    ("priority", args.get("priority")),
                ) if value is not None}
                entry = await asyncio.to_thread(
                    self._memory_service.update_by_title, args.get("title", ""),
                    args.get("category"), **changes,
                )
                result = f"Memory '{entry.title}' updated."

            elif name == "memory_delete":
                title = args.get("title", "")
                candidates = self._memory_service.recall(title, 3)
                protected = any(e.title.casefold() == title.casefold() and
                                (e.pinned or e.priority.value == "critical" or
                                 e.category.value == "protocol") for e in candidates)
                if protected and not bool(args.get("confirmed", False)):
                    result = "Confirmation is required before deleting this protected memory."
                else:
                    deleted = await asyncio.to_thread(
                        self._memory_service.delete_by_title, title, args.get("category")
                    )
                    result = "Memory deleted." if deleted else "Memory was not found."

            elif name == "memory_list":
                category = args.get("category")
                entries = self._memory_service.store.list(
                    category=MemoryCategory(category.casefold()) if category else None,
                    include_disabled=False,
                )
                result = ("No memories are stored." if not entries else
                          "Stored memories: " + "; ".join(e.title for e in entries[:10]))

            elif name == "memory_recall":
                entries = self._memory_service.recall(args.get("query", ""), 8)
                result = ("No matching memories found." if not entries else
                          "\n".join(f"{e.title}: {e.description}" for e in entries))

            elif name == "run_protocol":
                entry = self._memory_service.resolve_protocol(args.get("title", ""))
                if entry is None:
                    result = "No unambiguous protocol matched that title."
                else:
                    result = await self._execute_protocol(entry)

            elif name == "recall_memory":
                # Local file search: no network, no second model. Kept out of
                # the executor deliberately — it is a dictionary scan over a few
                # hundred short strings, and a thread hop would cost more than
                # the work itself.
                result = search_memory(args.get("query", ""), limit=8)

            elif name == "recall_conversation":
                # [AURA-FEATURE: conversation-recall]
                cm = get_feature_registry().chat_memory_manager
                if cm:
                    result = cm.recall_formatted(
                        args.get("query", ""),
                        date_range=args.get("date_range", ""),
                        limit=5,
                    )
                else:
                    result = "Conversation history memory is currently disabled."

            elif name == "undo":
                if str(args.get("action", "")).lower().strip() == "list":
                    items = undo_stack.history()
                    result = ("Things I can undo, most recent first:\n"
                              + "\n".join(f"{i+1}. {t}" for i, t in enumerate(items))
                              ) if items else "I have not changed anything I can undo yet."
                else:
                    result = await loop.run_in_executor(None, undo_stack.undo_last)

            elif name == "screen_process":
                import time as _t_mod
                _now = _t_mod.monotonic()
                _cooldown = 4.0  # seconds — covers echo window after speaking ends
                if self._vision_busy or (_now - self._vision_last_time) < _cooldown:
                    _wait = max(0, _cooldown - (_now - self._vision_last_time))
                    print(f"[Vision] ⏳ Cooldown active ({_wait:.1f}s remaining) — ignoring duplicate call")
                    result = "Vision is still processing the previous request. I will not call this again."
                else:
                    from core.vision.models import VisionCapability
                    from core.vision.permissions import VisionPermissionDeniedError
                    from core.vision.service import get_vision_service

                    angle = args.get("angle", "screen").lower()
                    user_text = args.get("text", "What do you see?")
                    if angle == "camera" and (self._manual_pause_event.is_set() or is_camera_paused()):
                        result = "Camera access is paused while Pause Listening is enabled."
                        continue_vision = False
                    else:
                        _cap = VisionCapability.CAMERA if angle == "camera" else VisionCapability.SCREEN
                        _mode_lbl = "CAMERA" if angle == "camera" else "SCREEN"
                        try:
                            await loop.run_in_executor(
                                None,
                                lambda: get_vision_service().permissions.ensure_allowed(
                                    _cap,
                                    source_label=angle,
                                    task_label="live_vision",
                                ),
                            )
                        except VisionPermissionDeniedError as _perm_err:
                            result = str(_perm_err)
                            continue_vision = False
                        else:
                            continue_vision = True

                    if continue_vision:
                        self._vision_busy = True
                        self._vision_last_time = _now
                        _ind = getattr(self.ui, "show_vision_indicator", None)
                        if callable(_ind):
                            _ind(_mode_lbl, True)
                        try:
                            if angle == "camera":
                                img_b, mime_t = await loop.run_in_executor(None, _capture_camera_shared, self.ui)
                                self.ui.start_camera_stream()
                                self._vision_cam_active = True
                                print(f"[Vision] 📷 Camera: {len(img_b):,} bytes")
                                _stall = "camera"
                            else:
                                img_b, mime_t = await loop.run_in_executor(None, _capture_screen)
                                print(f"[Vision] 🖥️  Screen: {len(img_b):,} bytes")
                                _stall = "screen"
                            self._pending_vision = (img_b, mime_t, user_text, angle)
                            result = (
                                f"[VISION_ACTIVE] {_stall.capitalize()} captured and attached to this "
                                f"same exchange. Do not acknowledge and do not answer yet — the image "
                                f"is arriving with this result. Reply once, from what you actually see "
                                f"in it."
                            )
                        except Exception as _cap_err:
                            self._vision_busy = False
                            result = f"Vision capture failed: {_cap_err}"
                        finally:
                            if callable(_ind):
                                _ind(_mode_lbl, False)

            elif name == "close_camera":
                self.ui.stop_camera_stream()
                result = "Camera closed."

            elif name == "system_status":
                r = await loop.run_in_executor(None, get_system_status)
                result = str(r)

            elif name == "manage_monitor":
                action = args.get("action", "").lower().strip()
                topic  = args.get("topic", "").strip()
                if action == "add" and topic:
                    result = await asyncio.to_thread(add_monitor, topic)
                elif action == "remove" and topic:
                    result = await asyncio.to_thread(remove_monitor, topic)
                elif action == "list":
                    topics = await asyncio.to_thread(list_monitors)
                    result = ("Monitoring: " + ", ".join(topics)) if topics else "No topics are being monitored."
                else:
                    result = "Specify action (add/remove/list) and a topic."

            elif name == "orchestrate_task":
                if getattr(self, "_orchestrator", None) is None:
                    result = "Orchestration engine is currently unavailable."
                else:
                    orch_action = str(args.get("action") or "run").strip().lower()
                    plan_id = str(args.get("plan_id") or "").strip() or None
                    if orch_action == "status":
                        snap = self._orchestrator.get_monitor_snapshot()
                        metrics = self._orchestrator.memory.get_metrics()
                        resumable = self._orchestrator.list_resumable_plans()
                        result = json.dumps({
                            "snapshot": snap,
                            "metrics": metrics,
                            "resumable_plans": resumable,
                        }, default=str)
                    elif orch_action == "pause":
                        ok = self._orchestrator.pause_active(plan_id)
                        result = "Paused active orchestration plan." if ok else "No active plan to pause."
                    elif orch_action == "cancel":
                        ok = self._orchestrator.cancel_active(plan_id)
                        result = "Cancelled active orchestration plan." if ok else "No active plan to cancel."
                    elif orch_action == "resume":
                        target_id = plan_id or (self._orchestrator.list_resumable_plans()[:1] or [None])[0]
                        if not target_id:
                            result = "No paused or interrupted plan found to resume."
                        else:
                            out = await self._orchestrator.resume_plan(target_id)
                            result = out.reply if out else f"Plan '{target_id}' not found."
                    elif orch_action == "retry":
                        target_id = plan_id or (self._orchestrator.list_resumable_plans()[:1] or [None])[0]
                        if not target_id:
                            result = "No plan found to retry."
                        else:
                            out = await self._orchestrator.retry_plan(target_id)
                            result = out.reply if out else f"Plan '{target_id}' not found."
                    else:
                        objective = str(args.get("objective") or "").strip()
                        if not objective:
                            result = "Specify an objective for orchestrate_task."
                        elif str(args.get("mode") or "sync").strip().lower() == "background":
                            launch = await self._orchestrator.start_background(
                                objective,
                                on_complete=self._on_background_orchestration_done,
                                force=True,
                            )
                            result = launch.acknowledgement if launch.started else f"Could not start background orchestration: {launch.fallback_reason}"
                        else:
                            out = await self._orchestrator.handle_request(objective, force=True)
                            result = out.reply if out.handled else f"Orchestration fallback: {out.fallback_reason}"

            elif name == "shutdown_aura":
                # [AURA-FEATURE: presence-awareness]
                pm = get_feature_registry().presence_manager
                if pm and pm.is_away:
                    self.ui.write_log("SYS: Away Mode is active — ignoring shutdown request so AURA stays on guard.")
                    result = "Away Mode is currently active and the workstation is secure. AURA remains running on watch."
                else:
                    self.ui.write_log("SYS: Shutdown requested.")
                    async def _do_shutdown():
                        await self._save_session_summary()
                        if self.session:
                            try:
                                await self.session.send_client_content(
                                    turns={"role": "user", "parts": [{"text": "Say a brief natural goodbye to the user."}]},
                                    turn_complete=True,
                                )
                            except Exception as exc:
                                self.ui.write_log(
                                    f"SYS: Could not send the shutdown goodbye: {exc}"
                                )
                        # Let the goodbye finish before the window hides (hiding
                        # ends the session and would cut the speech off).
                        await asyncio.sleep(2.0)
                        _waited = 0.0
                        while self._is_speaking and _waited < 8.0:
                            await asyncio.sleep(0.2)
                            _waited += 0.2
                        # Like "Hey Google" on Android: close the window and go back
                        # to waiting for the wake word. The background process, tray
                        # icon and wake-word listener keep running.
                        self._close_to_background()
                    asyncio.create_task(_do_shutdown())
                    result = (
                        "A.U.R.A. is closing its window and going back to the "
                        "background; it will wake again on 'Hey AURA'. Say a brief goodbye."
                    )

            elif self._action_registry.has(name):
                if name == "cad_design":
                    self.ui.show_main_window()
                # file_processor: fall back to the currently-uploaded file when none is given
                if name == "file_processor" and not args.get("file_path") and self.ui.current_file:
                    args["file_path"] = self.ui.current_file
                _ctx = {"player": self.ui, "speak": self.speak,
                        "response": None, "session_memory": None}
                r = await loop.run_in_executor(None, lambda: self._action_registry.run(name, args, _ctx))
                result = r or "Done."
                # web_search: mirror results to the on-screen content panel
                if (name == "web_search" and r
                        and not r.startswith("No results")
                        and not r.startswith("Search failed")):
                    _mode  = args.get("mode", "search")
                    _query = args.get("query") or ", ".join(args.get("items", []))
                    _label = f"{_mode.upper()} — {_query[:38]}" if _query else _mode.upper()
                    self.ui.show_content(_label, r)

            else:
                if self._plugin_registry.has(name):
                    r = await loop.run_in_executor(
                        None,
                        lambda: self._plugin_registry.run(name, args, player=self.ui, session_memory=None)
                    )
                    result = r or "Done."
                else:
                    result = f"Unknown tool: {name}"

        except Exception as e:
            result = f"Tool '{name}' failed: {e}"
            traceback.print_exc()
            self.speak_error(name, e)
        finally:
            if _heartbeat_task is not None and not _heartbeat_task.done():
                _heartbeat_task.cancel()

        if not self.ui.muted:
            self.ui.set_state("LISTENING")

        _log_result = "[redacted]" if name == "screen_agent" else str(result)[:80]
        print(f"[AURA] 📤 {name} → {_log_result}")

        # [AURA-FEATURE: adaptive-learning]
        try:
            from core.learning import get_learning_engine
            _is_succ = not (isinstance(result, str) and (result.startswith("Tool '") and " failed:" in result))
            get_learning_engine().record_experience(
                task=f"Tool call: {name}",
                outcome=str(result)[:500],
                task_type=name,
                approach=str(args)[:300],
                tools_used=[name],
                success=_is_succ,
                error_text=str(result)[:300] if not _is_succ else None,
            )
        except Exception:
            pass

        # A tool that declared itself NON_BLOCKING also says when its answer may
        # re-enter the conversation. Without this the model finishes whatever it
        # was saying and then reads the result out on top of it — which, for
        # something like a phone call already ringing, is exactly the noise the
        # non-blocking call was meant to avoid. Tools that declared nothing get
        # the API default and behave as they always have.
        _sched = (self._action_registry.scheduling(name)
                  or self._plugin_registry.scheduling(name))
        _extra = {"scheduling": _sched} if _sched else {}
        return types.FunctionResponse(
            id=fc.id, name=name,
            response={"result": result},
            **_extra
        )

    async def _send_realtime(self):
        net_cfg = get_network_efficiency_config()
        mic_batch_ms = int(net_cfg.get("mic_batch_ms", 128))
        target_batch_bytes = max(2048, (SEND_SAMPLE_RATE * 2 * mic_batch_ms) // 1000)
        coalesce_wait_s = max(0.0, (mic_batch_ms - 64) / 1000.0)

        while True:
            first_msg = await self.out_queue.get()
            pending = []
            if (
                coalesce_wait_s > 0.0
                and "data" in first_msg
                and not first_msg.get("audio_stream_end")
                and len(first_msg["data"]) < target_batch_bytes
                and self.out_queue.empty()
            ):
                try:
                    nxt = await asyncio.wait_for(
                        self.out_queue.get(), timeout=coalesce_wait_s
                    )
                    pending.append(nxt)
                except asyncio.TimeoutError:
                    pass

            while not self.out_queue.empty() and len(pending) < 32:
                try:
                    pending.append(self.out_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break

            msg, leftover = coalesce_realtime_audio(
                first_msg, pending, max_bytes=16384
            )
            for item in [msg, *leftover]:
                if item.get("audio_stream_end"):
                    await self.session.send_realtime_input(audio_stream_end=True)
                    continue
                # Gemini 3.x Live rejects the old realtime_input.media_chunks field
                # (what `media=...` maps to) and closes the socket with a 1007. Send
                # mic / phone PCM through the new `audio` field instead.
                await self.session.send_realtime_input(
                    audio=types.Blob(
                        data=item["data"],
                        mime_type=item.get("mime_type", "audio/pcm"),
                    )
                )
                if item.get("source") == "mic" and not self._gemini_mic_audio_confirmed:
                    self._gemini_mic_audio_confirmed = True
                    print("[AURA] 🎤 First microphone audio chunk sent to Gemini.")
                    self.ui.write_log("SYS: Microphone audio reached the Gemini session.")

    async def _listen_audio(self):
        print("[AURA] 🎤 Mic started")
        loop = asyncio.get_running_loop()
        net_cfg = get_network_efficiency_config()
        turn_cfg = get_turn_tuning()
        hangover_s = max(2.0, turn_cfg.get("silence_ms", 550) / 1000.0 + 1.0)
        if self._background_idle_mode:
            hangover_s = max(
                hangover_s,
                self._background_assistant_config["end_of_speech_ms"] / 1000.0 + 0.8,
            )
        mic_gate = MicBandwidthGate(
            enabled=bool(net_cfg.get("silence_suppression", True)),
            hangover_seconds=hangover_s,
        )
        background_noise_rms = _LOCAL_VOICE_FLOOR
        background_candidate_seconds = 0.0
        background_voice_active = False
        background_last_voice = 0.0
        background_utterance_started = 0.0
        background_force_silence_until = 0.0

        def _enqueue_out(payload: dict) -> None:
            q = self.out_queue
            if q is None:
                return
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # Drop oldest buffered frame during transient network stalls so
                # the newest voice audio / stream-end signal can get through.
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    pass

        def _pause_mic_stream() -> None:
            if mic_gate.pause():
                loop.call_soon_threadsafe(_enqueue_out, {"audio_stream_end": True})

        def callback(indata, frames, time_info, status):
            nonlocal background_noise_rms
            nonlocal background_candidate_seconds
            nonlocal background_voice_active
            nonlocal background_last_voice
            nonlocal background_utterance_started
            nonlocal background_force_silence_until
            with self._speaking_lock:
                aura_speaking = self._is_speaking

            # ── Barge-in ─────────────────────────────────────────────────────
            # While AURA talks the mic is not streamed, but it is still worth
            # listening to locally: if the user starts speaking, cut the answer
            # short the way a person would stop when interrupted.
            #
            # The whole difficulty is echo — on speakers the mic hears AURA.
            # So the test is not "is the mic loud" but "is the mic louder than
            # the echo of what we are playing right now", sustained long enough
            # that a cough or a keystroke cannot trigger it.
            if aura_speaking or self._manual_pause_event.is_set():
                # Nothing is streamed while AURA talks or listening is paused.
                #
                # Interrupting by voice used to live here: `EchoGuard` can pick a
                # user out from under our own echo, and `core/echo.py` still does
                # that for the tail below. Re-enabling is small — classify each
                # block here and call interrupt() after `required_blocks` of
                # agreement — but it depends on the listener's room, so it stays
                # out until it can be tried on real hardware.
                _pause_mic_stream()
                return

            # ── Echo tail ────────────────────────────────────────────────────
            # The speaking flag has dropped but the speakers have not finished.
            # Sending this to the model is how an assistant hears itself, decides
            # it was addressed, and answers its own last sentence. The microphone
            # stays OPEN — the guard only drops blocks that are our own voice, so
            # replying the instant it stops still works.
            if self._tail_active():
                try:
                    if not self._echo.is_user_speech(
                            indata, SEND_SAMPLE_RATE, _pcm_level(indata)):
                        _pause_mic_stream()
                        return
                    self._tail_until = 0.0      # a real voice ends the tail early
                except Exception:
                    _pause_mic_stream()
                    return
            elif self._echo._hist:
                self._echo.reset()

            # ── Push-to-talk ─────────────────────────────────────────────────
            # When it is on the microphone is closed by default and the chord
            # opens it, which is the whole point: nothing leaves the machine
            # unless you are holding the key.
            if self._ptt_enabled and not self._ptt_held:
                _pause_mic_stream()
                return

            if not self.ui.muted and not self._phone_active:
                samples = np.asarray(indata, dtype=np.float32).reshape(-1)
                rms = (
                    float(np.sqrt(np.mean(samples * samples)))
                    if samples.size else 0.0
                )
                now = time.monotonic()
                if self._background_idle_mode:
                    block_seconds = samples.size / SEND_SAMPLE_RATE
                    threshold = _background_vad_threshold(
                        background_noise_rms,
                        self._background_assistant_config["vad_sensitivity"],
                    )
                    if rms > threshold:
                        background_candidate_seconds += block_seconds
                        background_last_voice = now
                        if (
                            not background_voice_active
                            and background_candidate_seconds >= 0.3
                        ):
                            background_voice_active = True
                            background_utterance_started = (
                                now - background_candidate_seconds
                            )
                            loop.call_soon_threadsafe(
                                self._set_background_state,
                                "USER_SPEAKING",
                                "microphone VAD detected speech",
                            )
                    if (
                        background_voice_active
                        and now - background_utterance_started
                        >= self._background_assistant_config[
                            "max_utterance_seconds"
                        ]
                    ):
                        background_voice_active = False
                        background_candidate_seconds = 0.0
                        background_utterance_started = 0.0
                        background_force_silence_until = now + (
                            self._background_assistant_config[
                                "end_of_speech_ms"
                            ] / 1000.0
                        )
                        loop.call_soon_threadsafe(
                            self._set_background_state,
                            "PROCESSING",
                            "maximum utterance duration reached",
                        )
                    else:
                        if rms <= threshold:
                            background_candidate_seconds = max(
                                0.0, background_candidate_seconds - block_seconds * 2
                            )
                            if background_voice_active:
                                if (
                                    now - background_last_voice
                                    >= self._background_assistant_config[
                                        "end_of_speech_ms"
                                    ] / 1000.0
                                ):
                                    background_voice_active = False
                                    background_candidate_seconds = 0.0
                                    background_utterance_started = 0.0
                                    loop.call_soon_threadsafe(
                                        self._set_background_state,
                                        "PROCESSING",
                                        "configured end-of-speech silence reached",
                                    )
                            else:
                                background_noise_rms = (
                                    background_noise_rms * 0.95 + rms * 0.05
                                )
                force_silence = (
                    self._background_idle_mode
                    and now < background_force_silence_until
                )
                raw_bytes = (
                    bytes(np.asarray(indata).nbytes)
                    if force_silence else indata.tobytes()
                )
                if force_silence:
                    frames_to_send = [raw_bytes]
                    send_end = False
                else:
                    frames_to_send, send_end = mic_gate.process(raw_bytes, rms, now)

                if frames_to_send:
                    payload_bytes = (
                        frames_to_send[0]
                        if len(frames_to_send) == 1
                        else b"".join(frames_to_send)
                    )
                    loop.call_soon_threadsafe(
                        _enqueue_out,
                        {
                            "data": payload_bytes,
                            "mime_type": GEMINI_INPUT_AUDIO_MIME,
                            "source": "mic",
                        },
                    )
                if send_end:
                    loop.call_soon_threadsafe(
                        _enqueue_out,
                        {"audio_stream_end": True},
                    )
                # Feed the live mic level to the HUD so the waveform reacts to
                # the user's actual voice while listening. Purely cosmetic — any
                # failure here must never disturb the mic.
                try:
                    self.ui.set_audio_level(_pcm_level(indata))
                except Exception:
                    pass
            else:
                _pause_mic_stream()

        try:
            def _open_mic(dev):
                return _open_input_stream(callback, dev)

            # Which microphone. resolve() returns None for "system default" and
            # for a saved device that is no longer present — so a headset
            # unplugged since the last run falls back to the built-in mic
            # instead of raising on startup and taking the session with it.
            if self._manual_pause_event.is_set():
                return
            _mic_name = get_input_device()
            _mic_dev  = audio_devices.resolve(_mic_name, "input")
            if _mic_dev is not None:
                print(f"[AURA] 🎤 Input device: {_mic_name}")
            try:
                _mic_stream = _open_mic(_mic_dev)
            except Exception as _e:
                # A device the picker listed but the driver will not open right
                # now — exclusive mode, a webcam already in use, a virtual mic
                # whose source went away. Chosen hardware failing must never
                # mean the assistant cannot hear at all.
                if _mic_dev is None:
                    raise
                print(f"[AURA] ⚠️  Mic '{_mic_name}' failed: {_e} — using default")
                self.ui.write_log(
                    f"SYS: Microphone '{_mic_name}' unavailable — using system default."
                )
                _mic_stream = _open_mic(None)

            with _mic_stream:
                print("[AURA] 🎤 Mic stream open")
                self.ui.write_log(
                    "SYS: Gemini microphone forwarding active "
                    f"({SEND_SAMPLE_RATE} Hz PCM)."
                )
                while not self._manual_pause_event.is_set():
                    await asyncio.sleep(0.1)
        except Exception as e:
            print(f"[AURA] ❌ Mic: {e}")
            self.ui.write_log(f"SYS: Microphone unavailable — {e}")
            self.ui.write_log(
                "SYS: Gemini is still connected, but voice input is unavailable. "
                "Check the selected microphone in Audio Settings."
            )
            self._show_background_feedback(
                f"Voice input unavailable: {str(e)[:180]}. Check Audio Settings."
            )

    async def _flush_pending_vision(self) -> bool:
        """Send a captured frame immediately after its tool response.

        The frame is already in hand by the time `screen_process` returns — the
        capture happened inside the tool call. The old flow still made the model
        speak a turn first and only injected the image on that turn's
        turn_complete, which cost a whole extra round trip AND produced two
        spoken answers: one improvised without the picture, then the real one.
        Sending it here means the model has the tool result and the image before
        it generates anything, so the user gets one answer, sooner.
        """
        if not (self._pending_vision and self.session):
            return False

        import base64 as _b64
        img_b, mime_t, question, angle = self._pending_vision
        self._pending_vision = None
        b64 = _b64.b64encode(img_b).decode("ascii")
        print(f"[Vision] 📤 {len(img_b):,} bytes (angle={angle}) → main session")

        # Label the source. Without it the image arrives carrying nothing but
        # the user's own sentence, and a screenshot of this app — which has a
        # face in the middle of it — got read as a photo of the user. What the
        # label *means* is explained once, in the generated [SELF] block.
        src = ("[IMAGE SOURCE: WEBCAM]" if angle == "camera"
               else "[IMAGE SOURCE: SCREEN CAPTURE]")
        await self.session.send_client_content(
            turns={"role": "user", "parts": [
                {"inline_data": {"mime_type": mime_t, "data": b64}},
                {"text": f"{src}\n\n{question}"},
            ]},
            turn_complete=True,
        )

        if self._vision_cam_active:
            # Camera: stay busy until AURA has finished speaking the answer,
            # then close the preview.
            self._vision_cam_active    = False
            self._vision_close_pending = True
        else:
            self._vision_busy = False
        return True

    async def _receive_audio(self):
        print("[AURA] 👂 Recv started")
        out_buf, in_buf = [], []
        gemini_audio_buffer: list[bytes] = []
        you_up_handled_for_turn = False
        daddys_home_handled_for_turn = False

        try:
            while True:
                async for response in self.session.receive():

                    # ── Session resumption ───────────────────────────────────
                    # The server sends this periodically. `resumable` goes false
                    # while a turn is mid-flight — replaying a handle from that
                    # moment is what the flag exists to prevent — so only
                    # resumable handles are kept. This is three lines and it is
                    # the entire fix for "every reconnect forgets everything".
                    _sru = getattr(response, "session_resumption_update", None)
                    if _sru is not None:
                        if getattr(_sru, "resumable", False) and getattr(_sru, "new_handle", None):
                            if self._resume_handle is None:
                                print("[AURA] 🔗 Session resumption armed")
                            self._resume_handle = _sru.new_handle

                    if getattr(response, "go_away", None) is not None and not self._go_away_reconnect_pending:
                        self._go_away_reconnect_pending = True
                        self.ui.write_log("SYS: Refreshing live voice session seamlessly...")

                        async def _graceful_go_away_reconnect():
                            deadline = time.monotonic() + 5.0
                            while time.monotonic() < deadline:
                                q_empty = self.audio_in_queue is None or self.audio_in_queue.empty()
                                j_empty = self._jitter_buffer is None or self._jitter_buffer.buffered_bytes == 0
                                if not self._is_speaking and q_empty and j_empty:
                                    break
                                await asyncio.sleep(0.1)
                            self.request_reconnect(keep_context=True, reason="session renewal")

                        asyncio.create_task(_graceful_go_away_reconnect())

                    if response.data:
                        self._turn_spoke_before_tool = True
                        if self._background_response_started is not None:
                            self._background_response_started.set()
                            self._background_retrying = False
                        if self._interrupted or you_up_handled_for_turn or daddys_home_handled_for_turn:
                            pass  # discard: interrupted or superseded by main-HUD wake phrase
                        elif (
                            self._background_idle_mode
                            and not self._background_assistant_config[
                                "speak_responses"
                            ]
                        ):
                            pass
                        else:
                            if self._turn_done_event and self._turn_done_event.is_set():
                                self._turn_done_event.clear()
                            # Split into ~50 ms chunks so interrupt() stops audio within 50 ms
                            # (24000 Hz × 2 bytes/sample × 0.05 s = 2400 bytes per slice)
                            _audio_data = response.data
                            _SLICE = 2400
                            for _i in range(0, len(_audio_data), _SLICE):
                                chunk = _audio_data[_i : _i + _SLICE]
                                if self._gemini_local_voice_override:
                                    gemini_audio_buffer.append(chunk)
                                else:
                                    self.audio_in_queue.put_nowait(chunk)

                    if response.server_content:
                        sc = response.server_content

                        if getattr(sc, "interrupted", False):
                            self._turn_spoke_before_tool = False
                            you_up_handled_for_turn = False
                            daddys_home_handled_for_turn = False
                            if self.audio_in_queue is not None:
                                while True:
                                    try:
                                        self.audio_in_queue.get_nowait()
                                    except asyncio.QueueEmpty:
                                        break
                            if self._jitter_buffer is not None:
                                self._jitter_buffer.reset()
                            gemini_audio_buffer.clear()
                            out_buf = []
                            self._visemes.reset()
                            self._play_cursor = 0.0
                            self.set_speaking(False)
                            if self._turn_done_event:
                                self._turn_done_event.set()
                            continue

                        if (
                            not self._interrupted
                            and not you_up_handled_for_turn
                            and not daddys_home_handled_for_turn
                            and sc.output_transcription
                            and sc.output_transcription.text
                        ):
                            txt = _clean_transcript(sc.output_transcription.text)
                            # A turn that involves a tool call passes through
                            # several turn_completes, and the API re-sends the
                            # tail of the transcript across them. Comparing only
                            # against the previous chunk missed that — once
                            # out_buf had been flushed and emptied, the repeat
                            # sailed straight back in, which logged the answer
                            # twice AND made the avatar mouth it twice.
                            if txt and not _is_repeat_chunk(txt, out_buf):
                                self._turn_spoke_before_tool = True
                                out_buf.append(txt)
                                if self._background_response_started is not None:
                                    self._background_response_started.set()
                                    self._background_retrying = False
                                self._set_background_state(
                                    "STREAMING", "response text arrived"
                                )
                                if self._background_idle_mode:
                                    self.ui.show_background_reply(" ".join(out_buf))
                                # Hand the words to the mouth as they arrive, so
                                # the avatar can form the consonants the audio
                                # alone cannot show. Pure string work — it adds
                                # nothing measurable to the response path. This
                                # runs the same whether Gemini's or the local
                                # voice is speaking — it's driven by the words,
                                # not by which audio is playing.
                                if not self._gemini_local_voice_override:
                                    self._visemes.feed_text(txt)

                        if sc.input_transcription and sc.input_transcription.text:
                            txt = _clean_transcript(sc.input_transcription.text)
                            if txt:
                                if not in_buf:
                                    self._begin_model_task()
                                in_buf.append(txt)
                                self._last_user_speech = time.monotonic()
                                self._set_background_state(
                                    "USER_SPEAKING", "live transcription detected speech"
                                )
                                if self._background_idle_mode:
                                    self.ui.show_background_transcript(" ".join(in_buf))
                                    if (
                                        self._background_response_started is not None
                                        and not self._background_retrying
                                    ):
                                        if (
                                            self._background_response_watch is not None
                                            and not self._background_response_watch.done()
                                        ):
                                            self._background_response_watch.cancel()
                                        self._background_response_started.clear()
                                        self._background_response_watch = asyncio.create_task(
                                            self._watch_background_live_response(
                                                " ".join(in_buf)
                                            )
                                        )
                                partial_in = " ".join(in_buf).strip()
                                if (
                                    not daddys_home_handled_for_turn
                                    and not you_up_handled_for_turn
                                    and is_daddys_home_phrase(partial_in)
                                ):
                                    daddys_home_handled_for_turn = True
                                    self._finish_background_response_watch()
                                    self.set_background_idle_mode(False)
                                    self._wake_main_hud()
                                    self.ui.write_log(
                                        "SYS: 'Wake Up, Daddy's Home' detected — opening main HUD."
                                    )
                                    if self.audio_in_queue is not None:
                                        while True:
                                            try:
                                                self.audio_in_queue.get_nowait()
                                            except asyncio.QueueEmpty:
                                                break
                                    if self._jitter_buffer is not None:
                                        self._jitter_buffer.reset()
                                    gemini_audio_buffer.clear()
                                    out_buf = []
                                    self._visemes.reset()
                                    self._play_cursor = 0.0
                                    self.set_speaking(False)
                                elif (
                                    not you_up_handled_for_turn
                                    and not daddys_home_handled_for_turn
                                    and is_you_up_phrase(partial_in)
                                ):
                                    you_up_handled_for_turn = True
                                    self._finish_background_response_watch()
                                    self.set_background_idle_mode(False)
                                    self._wake_main_hud()
                                    self.ui.write_log(
                                        "SYS: 'AURA, You Up?' detected — routing reply to Gemini."
                                    )
                                    if self.audio_in_queue is not None:
                                        while True:
                                            try:
                                                self.audio_in_queue.get_nowait()
                                            except asyncio.QueueEmpty:
                                                break
                                    if self._jitter_buffer is not None:
                                        self._jitter_buffer.reset()
                                    gemini_audio_buffer.clear()
                                    out_buf = []
                                    self._visemes.reset()
                                    self._play_cursor = 0.0
                                    self.set_speaking(False)
                                elif (
                                    self._background_idle_mode
                                    and re.search(
                                        r"\b(?:hey\s+|hi\s+|ok\s+|okay\s+)?(?:aura|ora|aurora)\b",
                                        partial_in,
                                        re.IGNORECASE,
                                    )
                                    and not is_you_up_phrase(partial_in)
                                    and not is_you_up_partial_prefix(partial_in)
                                    and not is_daddys_home_phrase(partial_in)
                                    and not is_daddys_home_partial_prefix(partial_in)
                                ):
                                    self.ui.show_background_orb()

                        if sc.turn_complete:
                            self._finish_background_response_watch()
                            # If this turn_complete ends an interrupted response, clear the
                            # flag and skip all further processing for that turn.
                            if self._interrupted:
                                self._interrupted = False
                                you_up_handled_for_turn = False
                                daddys_home_handled_for_turn = False
                                in_buf    = []
                                out_buf   = []
                                gemini_audio_buffer.clear()
                                self._visemes.reset()
                                if self._turn_done_event:
                                    self._turn_done_event.set()
                                continue

                            if daddys_home_handled_for_turn:
                                daddys_home_handled_for_turn = False
                                in_buf    = []
                                out_buf   = []
                                gemini_audio_buffer.clear()
                                self._visemes.reset()
                                if self._turn_done_event:
                                    self._turn_done_event.set()
                                run_briefing = self._claim_morning_briefing()
                                asyncio.create_task(
                                    self._deliver_you_up_and_maybe_briefing(
                                        run_briefing, DADDYS_HOME_REPLY
                                    )
                                )
                                continue

                            if you_up_handled_for_turn:
                                you_up_handled_for_turn = False
                                in_buf    = []
                                out_buf   = []
                                gemini_audio_buffer.clear()
                                self._visemes.reset()
                                if self._turn_done_event:
                                    self._turn_done_event.set()
                                run_briefing = self._claim_morning_briefing()
                                asyncio.create_task(
                                    self._deliver_you_up_and_maybe_briefing(run_briefing)
                                )
                                continue

                            full_in = " ".join(in_buf).strip()
                            if full_in:
                                if (
                                    self._background_idle_mode
                                    and _is_close_background_command(full_in)
                                ):
                                    self.ui.dismiss_background_orb("voice command")
                                    in_buf = []
                                    out_buf = []
                                    if self._turn_done_event:
                                        self._turn_done_event.set()
                                    continue
                                if _is_open_aura_command(full_in):
                                    self._open_aura_window()
                                # [AURA-FEATURE: vision-scan]
                                if self._try_handle_vision_scan_text(full_in):
                                    self.ui.write_log(f"You: {full_in}")
                                    in_buf = []
                                    out_buf = []
                                    gemini_audio_buffer.clear()
                                    if self._turn_done_event:
                                        self._turn_done_event.set()
                                    continue
                                # [AURA-FEATURE: presence-awareness]
                                presence_intent = match_presence_intent(full_in)
                                if presence_intent:
                                    self._handle_presence_command(presence_intent)
                                    in_buf = []
                                    out_buf = []
                                    gemini_audio_buffer.clear()
                                    if self._turn_done_event:
                                        self._turn_done_event.set()
                                    continue
                                notification_intent = match_notification_intent(full_in)
                                if (notification_intent in {"stop", "skip"}
                                        and self._notification_read_active()):
                                    self.ui.handle_notification_command(
                                        notification_intent
                                    )
                                try:
                                    from core.confirm import last_voice_note, try_resolve_voice as _try_resolve_voice_confirm
                                    _voice_confirm = _try_resolve_voice_confirm(full_in, source="user_voice")
                                    if _voice_confirm is None:
                                        from core.confirmation import get_confirmation_broker
                                        _br = get_confirmation_broker()
                                        if _br is not None:
                                            _voice_confirm = _br.try_resolve_voice(full_in, source="user_voice")
                                    if _voice_confirm is not None:
                                        self.ui.write_log(f"SYS: Voice confirmation {_voice_confirm}.")
                                    elif last_voice_note() == "bare_yes_insufficient_for_sensitive":
                                        self.ui.write_log(
                                            "SYS: Sensitive action requires explicit confirmation ('confirm' or 'yes, proceed')."
                                        )
                                        self.speak(
                                            "[CONFIRMATION_REQUIRED] Tell the user briefly that sensitive actions require saying 'confirm' or 'yes, proceed', or using the on-screen button."
                                        )
                                except Exception:
                                    pass
                                confirmation_intent = match_system_control_intent(full_in)
                                if (
                                    confirmation_intent
                                    and confirmation_intent.get("operation") == "confirm"
                                    and self._pending_system_change is not None
                                ):
                                    threading.Thread(
                                        target=self._dispatch_system_intent,
                                        args=(confirmation_intent, full_in),
                                        name="aura-system-confirmation",
                                        daemon=True,
                                    ).start()
                                self._last_out_logged = ""   # new exchange
                                self.ui.write_log(f"You: {full_in}")
                                self._session_log.append(f"User: {full_in}")
                                # [AURA-FEATURE: conversation-recall]
                                cm = get_feature_registry().chat_memory_manager
                                if cm:
                                    cm.log_turn("user", full_in)
                                # [AURA-FEATURE: adaptive-learning]
                                try:
                                    from core.learning import get_learning_engine
                                    get_learning_engine().process_feedback(full_in)
                                except Exception:
                                    pass
                                if self._dashboard:
                                    asyncio.create_task(self._dashboard.broadcast({
                                        "type": "log", "speaker": "user",
                                        "text": full_in,
                                        "ts": datetime.now().isoformat(),
                                    }))
                            in_buf = []
                            if self._background_idle_mode:
                                self.ui.show_background_transcript("")

                            full_out = " ".join(out_buf).strip()
                            # Second line of defence: even if a repeat slips
                            # into a *fresh* buffer after a flush, never log the
                            # same answer (or a tail of it) twice in a row.
                            if full_out and len(full_out) >= _REPEAT_MIN and self._last_out_logged:
                                if full_out in self._last_out_logged:
                                    full_out = ""
                            if full_out:
                                self._last_out_logged = full_out
                                self.ui.write_log(f"{self._asst_name}: {full_out}")
                                if self._background_idle_mode:
                                    self.ui.show_background_reply(full_out)
                                self._session_log.append(f"{self._asst_name}: {full_out}")
                                # [AURA-FEATURE: conversation-recall]
                                cm = get_feature_registry().chat_memory_manager
                                if cm:
                                    cm.log_turn("assistant", full_out)
                                if self._dashboard:
                                    asyncio.create_task(self._dashboard.broadcast({
                                        "type": "log", "speaker": "aura",
                                        "text": full_out,
                                        "ts": datetime.now().isoformat(),
                                    }))
                            if self._gemini_local_voice_override:
                                used_local_voice = False
                                if full_out:
                                    self._local_tts_timing_reported = False
                                    if (
                                        not self._background_idle_mode
                                        or self._background_assistant_config[
                                            "speak_responses"
                                        ]
                                    ):
                                        used_local_voice = (
                                            await self._speak_gemini_reply_with_local_voice(
                                                full_out
                                            )
                                        )
                                if (
                                    not used_local_voice
                                    and not self._interrupted
                                    and gemini_audio_buffer
                                ):
                                    self.ui.write_log(
                                        "SYS: Local voice override unavailable for this reply; "
                                        "using Gemini voice."
                                    )
                                    for chunk in gemini_audio_buffer:
                                        self.audio_in_queue.put_nowait(chunk)
                                elif not used_local_voice and not self._interrupted:
                                    self.ui.write_log(
                                        "SYS: Local voice override could not synthesize this reply, "
                                        "and Gemini supplied no audio fallback."
                                    )
                            gemini_audio_buffer.clear()
                            out_buf = []
                            self._turn_spoke_before_tool = False
                            if self._turn_done_event:
                                self._turn_done_event.set()

                            if self._vision_close_pending:
                                # This turn_complete IS the vision answer — close camera + release busy flag
                                self._vision_close_pending = False
                                self._vision_busy = False
                                async def _cam_close():
                                    await asyncio.sleep(2.0)
                                    self.ui.stop_camera_stream()
                                asyncio.create_task(_cam_close())
                            if self._background_idle_mode and not self._is_speaking:
                                self._set_background_state(
                                    "IDLE_ACTIVE",
                                    "model turn completed; follow-up listening remains active",
                                )

                    if response.tool_call:
                        fn_responses = []
                        for fc in response.tool_call.function_calls:
                            print(f"[AURA] 📞 {fc.name}")
                            fr = await self._execute_tool(fc)
                            fn_responses.append(fr)
                        self._turn_spoke_before_tool = False
                        await self.session.send_tool_response(
                            function_responses=fn_responses
                        )
                        await self._flush_pending_vision()
        except Exception as e:
            print(f"[AURA] ❌ Recv: {e}")
            traceback.print_exc()
            raise
        finally:
            self._finish_background_response_watch()

    async def _play_audio(self):
        print("[AURA] 🔊 Play started")

        _spk_name = get_output_device()
        _spk_dev  = audio_devices.resolve(_spk_name, "output")
        if _spk_dev is not None:
            print(f"[AURA] 🔊 Output device: {_spk_name}")

        def _open_spk(dev):
            st = sd.RawOutputStream(
                samplerate=RECEIVE_SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=CHUNK_SIZE,
                device=dev,
            )
            st.start()
            return st

        try:
            stream = _open_spk(_spk_dev)
        except Exception as _e:
            # A chosen output that the host API accepts by name but refuses to
            # open (exclusive mode, wrong sample rate, device asleep) must not
            # cost the user their voice. Fall back to the default and say so.
            if _spk_dev is None:
                raise
            print(f"[AURA] ⚠️  Output device '{_spk_name}' failed: {_e} — using default")
            self.ui.write_log(f"SYS: Speaker '{_spk_name}' unavailable — using system default.")
            stream = _open_spk(None)

        # Ask the device how far behind the speakers actually are, rather than
        # assuming. This is what the echo tail is sized from, so a machine with a
        # large audio buffer gets a correspondingly longer guard — and one with a
        # tiny buffer is not penalised with a delay it does not need.
        try:
            lat = float(getattr(stream, "latency", 0.0) or 0.0)
            if 0.0 < lat < 1.0:
                self._out_latency = lat
            print(f"[AURA] 🔊 Output latency {self._out_latency*1000:.0f} ms "
                  f"→ echo tail {(self._out_latency + _TAIL_MARGIN)*1000:.0f} ms")
        except Exception:
            pass

        net_cfg = get_network_efficiency_config()
        jitter = AudioJitterBuffer(
            sample_rate=RECEIVE_SAMPLE_RATE,
            channels=CHANNELS,
            sample_width=2,
            initial_buffer_ms=net_cfg["jitter_buffer_ms"],
            max_buffer_ms=net_cfg["max_jitter_buffer_ms"],
            write_slice_ms=140,
        )
        self._jitter_buffer = jitter

        last_chunk_at = time.monotonic()
        try:
            while True:
                # Drain any chunks already waiting in the queue into the jitter buffer.
                while not self.audio_in_queue.empty():
                    try:
                        jitter.push(self.audio_in_queue.get_nowait(), time.monotonic())
                        last_chunk_at = time.monotonic()
                    except asyncio.QueueEmpty:
                        break

                if jitter.buffered_bytes == 0:
                    try:
                        chunk = await asyncio.wait_for(
                            self.audio_in_queue.get(),
                            timeout=0.08,
                        )
                        now_mono = time.monotonic()
                        last_chunk_at = now_mono
                        jitter.push(chunk, now_mono)
                        while not self.audio_in_queue.empty():
                            try:
                                jitter.push(self.audio_in_queue.get_nowait(), now_mono)
                            except asyncio.QueueEmpty:
                                break
                    except asyncio.TimeoutError:
                        now_mono = time.monotonic()
                        turn_done = bool(
                            self._turn_done_event and self._turn_done_event.is_set()
                        )
                        # Watchdog: "speaking" with no audio arriving must not
                        # leave the mic gated and the orb stuck on SPEAKING.
                        if (
                            self._is_speaking
                            and self.audio_in_queue.empty()
                            and now_mono - max(
                                last_chunk_at,
                                getattr(self, "_speaking_started", 0.0),
                            ) > 8.0
                        ):
                            self.ui.write_log(
                                "SYS: No audio received while speaking; "
                                "returning to listening."
                            )
                            jitter.reset()
                            self.set_speaking(False)
                            if self._turn_done_event:
                                self._turn_done_event.set()
                            continue
                        if (
                            self._is_speaking
                            and not turn_done
                            and jitter.primed
                            and (now_mono - last_chunk_at) >= 0.09
                        ):
                            new_target = jitter.note_underrun(now_mono)
                            if new_target is not None:
                                self.ui.write_log(
                                    f"SYS: Slow connection detected — buffering {new_target} ms "
                                    "of voice audio to prevent cuts."
                                )
                        if (
                            turn_done
                            and self.audio_in_queue.empty()
                        ):
                            jitter.finish_turn()
                            self.set_speaking(False)
                            self._turn_done_event.clear()
                        continue

                # Pre-buffer incoming speech chunks until ready (target depth,
                # turn_complete, or bounded wait) so network jitter doesn't cut audio.
                turn_done = bool(self._turn_done_event and self._turn_done_event.is_set())
                while jitter.buffered_bytes > 0 and not jitter.ready_to_play(
                    turn_done=turn_done,
                    now=time.monotonic(),
                ):
                    try:
                        chunk = await asyncio.wait_for(
                            self.audio_in_queue.get(),
                            timeout=0.04,
                        )
                        now_mono = time.monotonic()
                        last_chunk_at = now_mono
                        jitter.push(chunk, now_mono)
                        while not self.audio_in_queue.empty():
                            try:
                                jitter.push(self.audio_in_queue.get_nowait(), now_mono)
                            except asyncio.QueueEmpty:
                                break
                    except asyncio.TimeoutError:
                        pass
                    if self._interrupted:
                        jitter.reset()
                        break
                    turn_done = bool(
                        self._turn_done_event and self._turn_done_event.is_set()
                    )

                batch = jitter.pop_write_batch()
                if not batch:
                    continue

                if self._local_mode_active and self._local_first_audio_pending:
                    self._local_first_audio_pending = False
                    self.ui.write_log(
                        "SYS: Local first audio started after "
                        f"{time.perf_counter() - self._local_turn_started_at:.2f}s "
                        "from end of speech."
                    )
                self.set_speaking(True)

                # Drive the HUD waveform and the avatar's mouth from AURA's
                # own voice. Each slice is <= 140 ms long, so we hand over a
                # *schedule* of 20 ms viseme frames instead of a single averaged
                # level and let the HUD play it out in step with the audio.
                try:
                    pcm = np.frombuffer(batch, dtype=np.int16)
                    hop = _VIS_HOP / RECEIVE_SAMPLE_RATE
                    frames = _pcm_visemes(pcm, sr=RECEIVE_SAMPLE_RATE)
                    # When does this batch become audible? The stream was
                    # started at launch and its callback has been pulling
                    # silence ever since, so the first bytes of a reply reach
                    # the speaker about one callback period later — NOT one
                    # buffer later. `stream.latency` reports the buffer's
                    # capacity, which is how much can be queued ahead, and on
                    # Windows that is commonly 300-500 ms. Anchoring on it put
                    # the entire schedule a buffer late; that is the half second
                    # of lag, and it grew with whatever the device reported.
                    #
                    # After the anchor nothing needs measuring: the device
                    # consumes at exactly realtime, so each batch sounds one
                    # batch-duration after the one before it. The cursor is
                    # re-anchored only when it leaves the range physically
                    # possible — behind `now` means the device drained and this
                    # batch starts a fresh stretch of speech, while further
                    # ahead than the buffer can hold means it has drifted.
                    now = time.time()
                    horizon = self._out_latency + _CURSOR_SLACK
                    if not (now <= self._play_cursor <= now + horizon):
                        self._play_cursor = now + _FIRST_SOUND
                    at = self._play_cursor
                    # Advance by the batch's own duration whether or not it
                    # yielded frames, so a block too short to analyse cannot
                    # shift everything after it out of step with the audio.
                    self._play_cursor += pcm.size / RECEIVE_SAMPLE_RATE
                    if frames:
                        frames = self._visemes.frames(frames, hop)
                        self.ui.push_visemes(frames, hop, at)
                        # Barge-in needs to know what we are playing, not just
                        # how loud: the guard subtracts this from the microphone.
                        self._out_level = max(f[0] for f in frames)
                        self._echo.note_output(pcm, RECEIVE_SAMPLE_RATE,
                                               self._out_level)
                    else:
                        lvl = _pcm_level(pcm)
                        self.ui.set_audio_level(lvl)
                        self._out_level = lvl
                        self._echo.note_output(pcm, RECEIVE_SAMPLE_RATE, lvl)
                except Exception:
                    pass

                try:
                    await asyncio.to_thread(stream.write, batch)
                except (RuntimeError, asyncio.CancelledError):
                    break   # executor shutting down — exit cleanly
        except Exception as e:
            print(f"[AURA] ❌ Play: {e}")
            raise
        finally:
            self._jitter_buffer = None
            self.set_speaking(False)
            stream.stop()
            stream.close()

    # ── Morning briefing ────────────────────────────────────────────────────────

    async def _send_startup_briefing(self) -> None:
        """
        Two-phase briefing optimized for speed:
          Phase 1 — instant greeting (no tools) → speech starts in <1s
          Phase 2 — news pre-fetched in a background thread while Phase 1 plays,
                    delivered as ready text (no Gemini tool-call round-trip) and
                    shown on the UI content panel. Waits for turn_complete event
                    instead of a fixed sleep so there is no unnecessary gap.
        """
        memory   = load_memory()
        identity = memory.get("identity", {})

        def _val(k: str) -> str:
            e = identity.get(k, {})
            return (e.get("value", "") if isinstance(e, dict) else str(e)).strip()

        lang = _val("language")
        name = _val("name")
        time_str = datetime.now().strftime("%H:%M")

        # Start fetching news and cached calendar summary immediately — runs in parallel while phase 1 plays
        loop = asyncio.get_running_loop()
        news_future = loop.run_in_executor(None, _fetch_news_sync, "top world news today")

        def _fetch_calendar_briefing_sync() -> str:
            try:
                from core.calendar.service import get_calendar_service

                return get_calendar_service().briefing_section()
            except Exception:
                return ""

        cal_future = loop.run_in_executor(None, _fetch_calendar_briefing_sync)

        await asyncio.sleep(0.3)
        if not self.session:
            return

        # ── Phase 1: instant greeting ─────────────────────────────────────────
        # The briefing fires before the user has said anything, so the
        # remembered language is the only signal there is. It is a starting
        # point, not a setting: the moment they reply, their language wins.
        lang_clause = (f" Speak this greeting in {lang}, then follow the "
                       f"user's own language from their first reply onward."
                       if lang else "")
        name_clause = f" Address the user as {name}." if name else ""

        # Inject last session context if available — pop removes it so it's never repeated
        last = await asyncio.to_thread(pop_last_session)
        session_clause = ""
        if last:
            try:
                _delta = (datetime.now() - datetime.strptime(last["date"], "%Y-%m-%d")).days
                _when  = "earlier today" if _delta == 0 else ("yesterday" if _delta == 1 else f"{_delta} days ago")
            except Exception:
                _when = "last time"
            session_clause = (
                f" Also briefly and naturally mention that {_when}: {last['summary']}"
            )

        p1 = (
            f"Greet the user warmly, mention it is {time_str}, and say you are fetching today's news now.{session_clause} "
            f"Keep it to 2 short sentences max. Do not call any tools.{lang_clause}{name_clause}"
        )

        # Clear the turn-done event so we can wait for Phase 1 to finish
        if self._turn_done_event:
            self._turn_done_event.clear()

        await self.session.send_client_content(
            turns={"role": "user", "parts": [{"text": p1}]},
            turn_complete=True,
        )
        print("[AURA] Briefing phase 1 (greeting) sent.")

        # ── Phase 2: fire as soon as Phase 1 audio is done ───────────────────
        async def _deliver_news():
            try:
                lang_str = (f" Speak in {lang} unless the user has since "
                            f"spoken another language, in which case use theirs."
                            if lang else "")

                # Wait for news fetch (already running) and Phase 1 turn-complete
                # in parallel — whichever takes longer determines the wait time
                news_done   = asyncio.wrap_future(news_future)
                turn_waited = False
                if self._turn_done_event:
                    try:
                        await asyncio.wait_for(self._turn_done_event.wait(), timeout=6.0)
                        turn_waited = True
                    except asyncio.TimeoutError:
                        pass

                # Extra buffer: turn_complete fires when Gemini finishes *generating*
                # Phase 1, but audio may still be playing.  Waiting a beat here
                # prevents Phase 2 audio from arriving while Phase 1 is mid-sentence
                # (which sounds like a "repeated first response" to the user).
                if turn_waited:
                    await asyncio.sleep(0.8)
                else:
                    await asyncio.sleep(1.0)

                try:
                    news_text = await asyncio.wait_for(news_done, timeout=8.0)
                except Exception as e:
                    self.ui.write_log(f"SYS: News fetch timed out/failed: {e!r}")
                    news_text = ""

                cal_text = ""
                try:
                    cal_text = await asyncio.wait_for(asyncio.wrap_future(cal_future), timeout=1.5)
                except Exception:
                    cal_text = ""

                if not self.session:
                    return

                cal_clause = f"\n\nSchedule: {cal_text}" if cal_text else ""
                cal_speak = (
                    f" Also briefly mention their schedule: {cal_text}."
                    if cal_text else ""
                )

                failed = (not news_text) or news_text.startswith(
                    ("No news found", "Search failed", "Please provide")
                )
                if not failed:
                    # Show on UI content panel immediately
                    self.ui.show_content("NEWS — top world news today", news_text + cal_clause)

                    p2 = (
                        f"[BRIEFING] Here are today's top news headlines:\n{news_text}\n\n"
                        "Pick ONE headline, summarise it in one sentence, then say the full list "
                        f"is displayed on screen.{cal_speak} Do not call any tools.{lang_str}"
                    )
                else:
                    self.ui.write_log(
                        f"SYS: News unavailable — backend returned: {news_text[:120]!r}"
                    )
                    p2 = (
                        "News headlines could not be fetched right now. "
                        f"Let the user know briefly.{cal_speak}{lang_str}"
                    )

                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": p2}]},
                    turn_complete=True,
                )
                print("[AURA] Briefing phase 2 (news) sent.")
            except Exception as e:
                print(f"[Briefing] Phase 2 error: {e}")
                print(f"[AURA] Briefing phase 2 failed: {e}")
                self.ui.write_log("SYS: Could not fetch the news for the briefing.")

        asyncio.create_task(_deliver_news())

    async def _send_local_morning_briefing(self) -> None:
        """Deliver morning briefing and news in Local AI mode."""
        loop = asyncio.get_running_loop()
        news_future = loop.run_in_executor(None, _fetch_news_sync, "top world news today")

        def _fetch_calendar_briefing_sync() -> str:
            try:
                from core.calendar.service import get_calendar_service

                return get_calendar_service().briefing_section()
            except Exception:
                return ""

        cal_future = loop.run_in_executor(None, _fetch_calendar_briefing_sync)
        time_str = datetime.now().strftime("%H:%M")
        last = await asyncio.to_thread(pop_last_session)
        greeting = f"Good day. It is {time_str}. I am fetching today's news now."
        if last and last.get("summary"):
            greeting += f" Last time: {last['summary']}"

        self.ui.write_log(f"{self._asst_name}: {greeting}")
        self._local_first_audio_pending = False
        turn_done = getattr(self, "_turn_done_event", None)
        if turn_done is not None:
            turn_done.clear()
        self.set_speaking(True)
        spoken = await self._local_speak_sentence(greeting)
        if self._turn_done_event is not None:
            self._turn_done_event.set()
        if not spoken:
            self.set_speaking(False)

        try:
            news_text = await asyncio.wait_for(asyncio.wrap_future(news_future), timeout=8.0)
        except Exception as e:
            self.ui.write_log(f"SYS: News fetch timed out/failed: {e!r}")
            news_text = ""

        try:
            cal_text = await asyncio.wait_for(asyncio.wrap_future(cal_future), timeout=1.5)
        except Exception:
            cal_text = ""

        cal_clause = f"\n\nSchedule: {cal_text}" if cal_text else ""
        failed = (not news_text) or news_text.startswith(
            ("No news found", "Search failed", "Please provide")
        )
        if not failed:
            self.ui.show_content("NEWS — top world news today", news_text + cal_clause)
            first_line = next(
                (ln.strip().lstrip("•-*0123456789.) ") for ln in news_text.splitlines() if ln.strip()),
                "",
            )
            news_speech = (
                f"Top headline: {first_line}. The full news list is displayed on screen."
                if first_line
                else "Today's top news headlines are displayed on screen."
            )
        else:
            news_speech = "News headlines could not be fetched right now."
        if cal_text:
            news_speech += f" Schedule: {cal_text}"

        self.ui.write_log(f"{self._asst_name}: {news_speech}")
        turn_done = getattr(self, "_turn_done_event", None)
        if turn_done is not None:
            turn_done.clear()
        self.set_speaking(True)
        spoken = await self._local_speak_sentence(news_speech)
        if self._turn_done_event is not None:
            self._turn_done_event.set()
        if not spoken:
            self.set_speaking(False)

    # ── Session memory ──────────────────────────────────────────────────────────

    async def _save_session_summary(self) -> None:
        """Summarise the current session in 1-2 sentences and save to long_term.json."""
        log = self._session_log
        if len(log) < 3:          # need at least one exchange to be worth saving
            return
        self._session_log = []    # reset immediately so the next session starts clean

        memory = load_memory()
        lang_entry = memory.get("identity", {}).get("language", {})
        lang = (lang_entry.get("value", "") if isinstance(lang_entry, dict) else str(lang_entry)).strip()
        lang = lang or "English"

        convo = "\n".join(log[-40:])   # cap at last 40 turns to stay within token budget
        prompt = (
            f"Summarize this conversation in 1-2 sentences in {lang}. "
            "Focus on what the user accomplished or discussed. "
            "Output ONLY the summary text, nothing else:\n\n" + convo
        )
        try:
            from core import gemini
            summary = await asyncio.to_thread(
                gemini.text, prompt, gemini.SMART, None, 30_000,
                task_type="short_summary",
            )
            if summary:
                save_session_summary(summary, lang)
        except Exception as e:
            print(f"[Memory] ⚠️ Session summary failed: {e}")

    # ── System monitor ──────────────────────────────────────────────────────────

    async def _run_system_monitor(self) -> None:
        """Background task: voice alerts when metrics exceed thresholds."""
        while True:
            await asyncio.sleep(10)
            alert = await asyncio.to_thread(self._sys_monitor.check)
            if not alert or not self.session:
                continue
            # Don't interrupt an active conversation
            with self._speaking_lock:
                speaking = self._is_speaking
            if speaking or (time.monotonic() - self._last_user_speech) < 10:
                continue
            try:
                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": alert}]},
                    turn_complete=True,
                )
            except Exception as e:
                print(f"[Monitor] ⚠️ Could not send alert: {e}")

    # ── Background monitor ──────────────────────────────────────────────────────

    async def _run_background_monitor(self) -> None:
        """Check user-configured topics once per day; speak alerts when new headlines appear."""
        await asyncio.sleep(300)          # wait 5 min after startup before first check
        while True:
            if self.session:
                # Don't interrupt if user spoke recently or AURA is mid-sentence
                with self._speaking_lock:
                    speaking = self._is_speaking
                recent_speech = (time.monotonic() - self._last_user_speech) < 30
                if not speaking and not recent_speech:
                    try:
                        alerts = await asyncio.to_thread(monitor_check_all)
                        memory = load_memory()
                        lang_e = memory.get("identity", {}).get("language", {})
                        lang   = (lang_e.get("value", "") if isinstance(lang_e, dict) else str(lang_e)).strip() or "English"
                        for alert in alerts:
                            msg = (
                                f"{alert}\n\n"
                                f"Inform the user about this development naturally in {lang}. "
                                "One brief sentence only."
                            )
                            await self.session.send_client_content(
                                turns={"role": "user", "parts": [{"text": msg}]},
                                turn_complete=True,
                            )
                            print("[AURA] Monitor alert sent.")
                            await asyncio.sleep(6)   # gap between consecutive alerts
                    except Exception as e:
                        print(f"[Monitor] ⚠️ Background check error: {e}")
            await asyncio.sleep(1800)     # check every 30 minutes

    # ── Proactive mode ──────────────────────────────────────────────────────────

    async def _run_proactive_mode(self) -> None:
        """
        Background task: periodically checks if the user has been silent long enough,
        then hands time + memory context to Gemini so it can decide what (if anything)
        to say proactively. No hardcoded rules — Gemini makes the call.
        """
        while True:
            await asyncio.sleep(60)   # evaluate once per minute

            if not self.session:
                continue

            with self._speaking_lock:
                speaking = self._is_speaking
            if speaking:
                continue

            # [AURA-FEATURE: presence-awareness]
            pm = get_feature_registry().presence_manager
            if pm and pm.is_away:
                continue

            if not self._proactive.should_trigger(self._last_user_speech):
                continue

            self._proactive.mark_triggered()

            try:
                memory       = await asyncio.to_thread(load_memory)
                monitors     = await asyncio.to_thread(list_monitors)
                recent_turns = self._session_log[-8:] if self._session_log else []
                active_tasks = None
                if getattr(self, "_orchestrator", None) is not None:
                    snap = self._orchestrator.get_monitor_snapshot()
                    active_tasks = [
                        t["description"]
                        for t in snap.get("tasks", [])
                        if t.get("status") in ("running", "waiting", "pending")
                    ] or None
                try:
                    from core.tasks import desktop as _task_desktop
                    bg_snap = _task_desktop.monitor_snapshot()
                    bg_active = [
                        f"{t['title']} ({t['stage']})"
                        for t in bg_snap.get("tasks", [])
                        if t.get("status") in ("running", "queued", "paused", "waiting_quota")
                    ]
                    if bg_active:
                        active_tasks = list(active_tasks or []) + bg_active
                except Exception:
                    pass
                prompt = self._proactive.build_prompt(
                    memory       = memory,
                    monitors     = monitors or None,
                    recent_turns = recent_turns or None,
                    active_tasks = active_tasks,
                    user_name    = get_user_name() or None,
                )
                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": prompt}]},
                    turn_complete=True,
                )
                print("[AURA] Proactive check-in.")
            except Exception as e:
                print(f"[Proactive] ⚠️ {e}")

    async def _run_calendar_loop(self) -> None:
        """Background calendar tick: due reminders (including tray mode), feed refresh, and proactive heads-up."""
        last_refresh = 0.0
        announced_events: set[str] = set()
        announced_conflicts: set[str] = set()
        while True:
            await asyncio.sleep(60)
            try:
                from core.calendar.service import get_calendar_service
                from core.calendar.summarizer import format_time_natural, summarize_conflicts
                from core.notifications.bus import notify

                svc = get_calendar_service()
                await asyncio.to_thread(svc.tick_reminders)

                settings = await asyncio.to_thread(svc.store.get_settings)
                refresh_secs = max(5, int(settings.get("feed_refresh_minutes", 30))) * 60
                now_mono = time.monotonic()
                if now_mono - last_refresh >= refresh_secs:
                    last_refresh = now_mono
                    results = await asyncio.to_thread(svc.refresh_all)
                    if results:
                        now_dt = datetime.now().astimezone()
                        conflicts = await asyncio.to_thread(
                            svc.find_conflicts, now_dt, now_dt + timedelta(days=7)
                        )
                        for c in conflicts:
                            ckey = f"{c.event_a.id}|{c.event_b.id}|{c.overlap_start.isoformat()}"
                            if ckey not in announced_conflicts:
                                announced_conflicts.add(ckey)
                                notify(
                                    "AURA Calendar",
                                    "Schedule overlap noticed",
                                    summarize_conflicts([c]),
                                    priority=30,
                                )

                # Proactive heads-up for next event (respects proactive setting & silence/away)
                if settings.get("proactive_enabled", True) and self.session:
                    with self._speaking_lock:
                        speaking = self._is_speaking
                    pm = get_feature_registry().presence_manager
                    away = bool(pm and pm.is_away)
                    if not speaking and not away and self._proactive.should_trigger(self._last_user_speech):
                        lead = int(settings.get("proactive_lead_minutes", 15))
                        nxt = await asyncio.to_thread(svc.next_event)
                        if nxt is not None:
                            now_dt = datetime.now(nxt.start.tzinfo)
                            mins_until = (nxt.start - now_dt).total_seconds() / 60.0
                            ekey = f"{nxt.id}|{nxt.start.isoformat()}"
                            if 0 < mins_until <= lead and ekey not in announced_events:
                                announced_events.add(ekey)
                                self._proactive.mark_triggered()
                                t_str = format_time_natural(nxt.start, nxt.start.tzinfo)
                                await self.session.send_client_content(
                                    turns={
                                        "role": "user",
                                        "parts": [{
                                            "text": (
                                                f"[PROACTIVE_CHECK] Briefly remind the user in 1 short sentence "
                                                f"that '{nxt.title}' starts at {t_str}."
                                            )
                                        }],
                                    },
                                    turn_complete=True,
                                )
            except Exception as exc:
                print(f"[Calendar] Background tick error: {exc}")

    # ── Phone audio relay ────────────────────────────────────────────────────────

    async def _relay_phone_audio(self) -> None:
        """Forward phone mic PCM chunks from dashboard queue into the Gemini Live session."""
        q = self._dashboard._phone_audio_queue
        while True:
            try:
                chunk = await asyncio.wait_for(q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                # No audio for 1 s → phone mic inactive, give PC mic back
                self._phone_active = False
                continue
            self._phone_active = True   # phone is streaming — silence PC mic
            with self._speaking_lock:
                speaking = self._is_speaking
            if not speaking and not self.ui.muted:
                try:
                    self.out_queue.put_nowait(chunk)
                except asyncio.QueueFull:
                    pass

    def _on_phone_connected(self) -> None:
        self.ui.write_log("SYS: Phone connected via Remote Dashboard.")
        self.ui.notify_phone_connected()

    # ── dashboard command relay ─────────────────────────────────────────────

    async def _process_dashboard_commands(self) -> None:
        while True:
            try:
                text = await asyncio.wait_for(
                    self._dashboard._command_queue.get(), timeout=0.5
                )
                if not text:
                    continue
                # Wait up to 8s for the session to become ready
                for _ in range(80):
                    if self.session or (self._local_mode_active and self._local_brain):
                        break
                    await asyncio.sleep(0.1)
                if self.session:
                    await self.session.send_client_content(
                        turns={"role": "user", "parts": [{"text": text}]},
                        turn_complete=True,
                    )
                    self.ui.write_log(f"[Web]: {text}")
                elif self._local_mode_active and self._local_brain:
                    await self._local_turn(text, log_user=False)
                    self.ui.write_log(f"[Web]: {text}")
                else:
                    print(f"[Dashboard] Dropped command (no session): {text}")
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                print(f"[Dashboard] Command error: {e}")
                await asyncio.sleep(0.5)

    # ── main loop ───────────────────────────────────────────────────────────

    async def run(self):
        self._loop = asyncio.get_running_loop()
        self._reconnect_event = asyncio.Event()

        while not self._shutdown_event.is_set() and not self.ui._win._ready:
            await asyncio.sleep(0.2)
        if self._shutdown_event.is_set():
            return

        # ── Wire the shared core services to the interface ───────────────────
        # The confirmation gate is useless without a way to ask, and a memory
        # trim is invisible without a way to say so. Both are bound once here
        # rather than passed down through every action signature.
        confirm_gate.bind(
            show = self.ui.show_confirm,
            hide = self.ui.hide_confirm,
            log  = self.ui.write_log,
        )
        set_trim_notifier(self.ui.write_log)

        # Tell the device picker the exact rates the streams open at, from the
        # constants that actually open them — so it can never list a device that
        # cannot be opened at them.
        audio_devices.configure(SEND_SAMPLE_RATE, RECEIVE_SAMPLE_RATE)

        # Enumerate audio devices off-thread. The settings drawer must never pay
        # for host-API enumeration on the Qt thread.
        audio_devices.prefetch()

        # A background launch stays completely offline until its wake word.
        if not self._background_mode:
            try:
                from dashboard.server import DashboardServer
                self._dashboard = DashboardServer()
                self._dashboard.set_connect_callback(self._on_phone_connected)
                asyncio.create_task(self._dashboard.serve())
                asyncio.create_task(self._process_dashboard_commands())
            except Exception as e:
                print(f"[Dashboard] Disabled: {e}")
                self._dashboard = None

        while True:
            if not await self._wait_to_open_session():
                return
            try:
                local_settings = get_local_llm_config()
                current_mode = local_settings.get("mode", "gemini")
                self._gemini_local_voice_override = (
                    current_mode == "fallback"
                    and bool(local_settings.get("local_voice_override", False))
                )
                if current_mode == "local":
                    self._gemini_local_voice_override = False
                    await self._run_local_session()
                    if get_local_llm_config().get("mode") == "local":
                        await asyncio.sleep(2)
                    continue

                print("[AURA] Connecting...")
                self._set_background_state(
                    "PROCESSING", "opening the assistant conversation"
                )
                if not self._background_idle_mode:
                    self.ui.set_state("THINKING")

                # Pick the rung to open the conversation on. A model resting
                # off a quota limit is skipped; the name is published back to
                # LIVE_MODEL so plugins follow whatever is actually in use.
                global LIVE_MODEL
                if _gemini is not None:
                    try:
                        LIVE_MODEL = _gemini.live_model()
                    except Exception as _e:
                        print(f"[AURA] live_model() failed, keeping {LIVE_MODEL}: {_e}")
                live_model = LIVE_MODEL
                print(f"[AURA] Live model: {live_model}")

                _resumed_with = self._resume_handle is not None
                config = self._build_config()

                # Fresh client on every reconnect — avoids stale HTTP session state
                # v1alpha carries proactive audio; if it gets rejected we fall
                # back to v1beta.
                client = genai.Client(
                    api_key=_get_api_key(),
                    http_options={"api_version": "v1alpha" if self._enhanced_live else "v1beta"}
                )

                async with (
                    client.aio.live.connect(model=live_model, config=config) as session,
                    TaskGroup() as tg,
                ):
                    self.session          = session
                    self.audio_in_queue   = asyncio.Queue()
                    self.out_queue        = asyncio.Queue(maxsize=200)
                    self._turn_done_event = asyncio.Event()
                    self._background_response_started = asyncio.Event()
                    self._background_response_watch = None
                    self._background_retrying = False
                    self._gemini_mic_audio_confirmed = False

                    # Reset transient state that must not carry over from a previous session
                    self._pending_vision       = None
                    self._vision_cam_active    = False
                    self._vision_close_pending = False
                    self._vision_busy          = False
                    self._vision_last_time     = 0.0
                    self._interrupted          = False
                    self._go_away_reconnect_pending = False
                    self._last_user_speech     = time.monotonic()
                    you_up_greeting = self._take_you_up_greeting()
                    daddys_home_greeting = self._take_daddys_home_greeting()
                    wake_briefing = self._take_wake_briefing()
                    wake_greeting = self._take_wake_greeting()
                    if you_up_greeting or daddys_home_greeting or wake_greeting or wake_briefing:
                        self._face_welcome_pending = False
                    self._session_active_event.set()

                    print("[AURA] Connected.")
                    if _resumed_with:
                        # Say it plainly: the difference between "it reconnected"
                        # and "it reconnected and still knows what we were doing"
                        # is the whole point, and it is invisible otherwise.
                        self.ui.write_log("SYS: Reconnected — conversation restored.")

                    self._set_background_state(
                        "IDLE_ACTIVE",
                        "conversation connected; microphone is waiting for speech",
                    )
                    if not self._background_idle_mode:
                        self.ui.set_state("LISTENING")
                    self.ui.write_log("SYS: AURA online.")
                    tg.create_task(self._flush_pending_text_commands())

                    if self._dashboard:
                        await self._dashboard.broadcast({"type": "status", "state": "active"})

                    self._reconnect_event.clear()  # ignore requests from before this session
                    tg.create_task(self._watch_reconnect())
                    tg.create_task(self._watch_session_lifecycle())
                    tg.create_task(self._send_realtime())
                    tg.create_task(self._listen_audio())
                    tg.create_task(self._receive_audio())
                    tg.create_task(self._play_audio())
                    tg.create_task(self._run_system_monitor())
                    tg.create_task(self._run_background_monitor())
                    tg.create_task(self._run_proactive_mode())
                    tg.create_task(self._run_calendar_loop())
                    # Morning briefing — fires once per process launch (if enabled):
                    #   - normal (non-background) launch, OR
                    #   - first wake-up via 'AURA, You Up?', 'Wake Up, Daddy's Home', or double-clap.
                    run_briefing = wake_briefing or (
                        not self._background_mode
                        and self._claim_morning_briefing()
                    )
                    if you_up_greeting:
                        tg.create_task(
                            self._deliver_you_up_and_maybe_briefing(
                                run_briefing, YOU_UP_REPLY
                            )
                        )
                    elif daddys_home_greeting:
                        tg.create_task(
                            self._deliver_you_up_and_maybe_briefing(
                                run_briefing, DADDYS_HOME_REPLY
                            )
                        )
                    elif run_briefing:
                        tg.create_task(self._send_startup_briefing())
                    elif wake_greeting:
                        tg.create_task(self._deliver_wake_greeting())
                    if self._face_welcome_pending:
                        tg.create_task(self._speak_face_welcome())
                    if self._dashboard:
                        tg.create_task(self._relay_phone_audio())

            except KeyboardInterrupt:
                raise
            except SystemExit:
                raise
            except BaseException as e:
                if _contains_exception(e, _ApplicationShutdown):
                    return
                if _contains_exception(e, _BackgroundSessionPaused):
                    continue
                if _contains_exception(e, _BackgroundSessionEnded):
                    continue
                # Catches both Exception and BaseExceptionGroup (Python 3.11+
                # TaskGroup raises BaseExceptionGroup when tasks are cancelled
                # externally, which `except Exception` would miss, letting the
                # exception escape the while-loop and causing asyncio.run() to
                # start shutdown — resulting in "executor after shutdown" errors).
                # Voluntary reconnect (voice change) — not an error. Rebuild the
                # session immediately with no backoff and no scary logs.
                if _is_reconnect_signal(e):
                    print("[AURA] Voluntary reconnect requested.")
                    if not _keep_context_of(e):
                        # A deliberate clean slate (voice change) — drop the
                        # handle so the next connect really does start empty.
                        self._resume_handle = None
                    self._conn_backoff = 0
                    continue

                # A resumption handle the server will not accept — expired, or
                # belonging to a session it has since dropped. Without this, the
                # same dead handle would be replayed on every retry and the
                # assistant would never come back at all: the feature meant to
                # survive a reconnect would be the thing preventing one. Drop it
                # once and let the next attempt start clean.
                if _resumed_with and (
                    "resum" in str(e).lower()
                    or "handle" in str(e).lower()
                    or "INVALID_ARGUMENT" in str(e)
                    or "NOT_FOUND" in str(e)
                ):
                    print("[AURA] 🔗 Resumption handle rejected — starting a fresh session")
                    self.ui.write_log("SYS: Could not restore the conversation — starting fresh.")
                    self._resume_handle = None
                    self._conn_backoff = 0
                    continue

                err_str = str(e)
                local_settings = get_local_llm_config()
                from core.local_brain import should_fallback_to_local
                if should_fallback_to_local(local_settings.get("mode", "gemini"), e):
                    print("[AURA] Gemini Live connection failed; switching to local voice mode.")
                    self.ui.write_log(
                        "SYS: Gemini Live disconnected — local voice fallback is listening."
                    )
                    self._show_background_feedback(
                        "Gemini is unavailable; switching to your configured local brain."
                    )
                    await self._run_local_session(retry_after=60)
                    continue

                print(f"[AURA] Error ({type(e).__name__}): {e}")
                traceback.print_exc()
                self._show_background_feedback(
                    f"Couldn't connect to the configured AURA brain: {err_str[:180]}"
                )

                # Turn-taking / media / thinking knobs rejected by the server
                # (preview API drift) — drop them first, because they are the
                # newest fields and the cheapest to lose. Proactive audio is
                # tried again on the next pass if the error persists.
                if self._tuned_live and (
                    "INVALID_ARGUMENT" in err_str
                    or "Unknown name" in err_str
                    or "unexpected keyword" in err_str
                    or "realtime_input" in err_str.lower()
                    or "media_resolution" in err_str.lower()
                    or "thinking" in err_str.lower()
                ):
                    self._tuned_live = False
                    print("[AURA] Live tuning rejected — reconnecting without it.")
                    continue

                # Proactive audio rejected by the server (preview API drift) —
                # drop it and reconnect with the plain config.
                if self._enhanced_live and (
                    "INVALID_ARGUMENT" in err_str
                    or "proactiv" in err_str.lower()
                    or "Unknown name" in err_str
                    or "unexpected keyword" in err_str
                ):
                    self._enhanced_live = False
                    self.ui.write_log(
                        "SYS: Proactive audio unavailable — reconnecting without it."
                    )
                    continue

                # Invalid API key — stop hammering the API, prompt re-configuration
                if "API key not valid" in err_str or "API_KEY_INVALID" in err_str:
                    self.ui.write_log("ERR: API key invalid — please re-enter your key.")
                    self.ui.set_state("SLEEPING")
                    self.ui.prompt_reconfig()
                    while not self.ui._win._ready:
                        await asyncio.sleep(1)
                    print("[AURA] New API key saved — reconnecting...")
                    self._conn_backoff = 3
                    self._resume_handle = None
                    continue

                # Quota exhaustion is not transient. Retrying the same key
                # every few seconds only creates a reconnect storm and cannot
                # restore the session until the key or billing plan changes.
                if _is_gemini_quota_error(e):
                    message = (
                        "ERR: Gemini API quota exhausted — change the API key "
                        "or billing plan before reconnecting."
                    )
                    self.ui.write_log(message)
                    print(f"[AURA] {message}")
                    self.ui.set_state("SLEEPING")
                    self.ui.prompt_reconfig()
                    while not self.ui._win._ready:
                        await asyncio.sleep(1)
                    print("[AURA] API key changed — reconnecting...")
                    self._conn_backoff = 3
                    continue

                # Network / timeout errors — log clearly and back off
                is_net_err = any(k in err_str for k in (
                    "TimeoutError", "timed out", "getaddrinfo", "CancelledError",
                    "ConnectionRefusedError", "OSError", "Cannot connect",
                ))
                if is_net_err:
                    _conn_backoff = min(getattr(self, "_conn_backoff", 3) * 2, 60)
                    self._conn_backoff = _conn_backoff
                    self.ui.write_log(
                        f"NET: Connection failed — retrying in {_conn_backoff}s. "
                        "(a VPN may be required)"
                    )
                else:
                    self._conn_backoff = 3
            finally:
                self.session = None
                self._session_active_event.clear()
                # Only save if there was a real conversation (≥3 turns)
                if len(self._session_log) >= 3:
                    asyncio.create_task(self._save_session_summary())

            if self._shutdown_event.is_set():
                return
            if self._session_end_event.is_set() or self._manual_pause_event.is_set():
                continue
            self.set_speaking(False)
            self.ui.set_state("SLEEPING")

            if self._dashboard:
                await self._dashboard.broadcast({"type": "status", "state": "sleeping"})

            delay = getattr(self, "_conn_backoff", 3)
            print(f"[AURA] Reconnecting in {delay}s...")
            await asyncio.sleep(delay)

def main():
    import argparse

    parser = argparse.ArgumentParser(description="A.U.R.A AI")
    parser.add_argument(
        "--voice", action="store_true",
        help="Run the offline Vosk-to-local-LLM voice assistant.",
    )
    parser.add_argument(
        "--provider", choices=("ollama", "lmstudio", "auto"),
        help="Override the local LLM provider in voice mode.",
    )
    parser.add_argument(
        "--background", action="store_true",
        help="Start A.U.R.A. in the system tray and wait for its offline wake word.",
    )
    parser.add_argument(
        "--open", action="store_true",
        help="Open A.U.R.A.'s main window without requesting startup elevation.",
    )
    args = parser.parse_args()

    if args.voice:
        import yaml

        from aura.voice.pipeline import VoicePipeline

        config_path = Path(__file__).resolve().parent / "config.yaml"
        try:
            config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            print(f"[Config] Cannot read {config_path}: {exc}")
            return
        config["_base_dir"] = str(config_path.parent)
        try:
            VoicePipeline(config, args.provider).run()
        except (RuntimeError, ValueError) as exc:
            print(f"[Voice] {exc}")
        return

    _install_crash_logging()
    _startup_log(f"launch (background={args.background})")
    _detach_windows_console()

    from PyQt6.QtWidgets import QApplication, QMessageBox

    from background_assistant import BackgroundController, SingleInstance

    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    single_instance = SingleInstance()
    try:
        if not single_instance.start():
            _startup_log(
                "another A.U.R.A. instance already holds the lock - exiting. "
                "The existing instance can be activated by launching A.U.R.A. again."
            )
            return
    except RuntimeError as exc:
        QMessageBox.critical(None, "A.U.R.A. startup error", str(exc))
        return

    ui = None
    aura = None
    try:
        ui = AuraUI(
            "face.png",
            show_window=not args.background,
            background_mode=args.background,
        )
        aura = AuraLive(ui, background_mode=args.background)
        runner_done = threading.Event()
        app._aura_background_controller = BackgroundController(
            app,
            ui,
            aura,
            single_instance,
            background_mode=args.background,
            runner_done=runner_done,
        )
        # [AURA-FEATURE: presence-awareness]
        feature_registry = get_feature_registry()
        feature_registry.initialize(app, ui, aura, app._aura_background_controller)
        # [AURA-FEATURE: cinematic-opening]
        if not args.background and ui and getattr(ui._win, "_ready", True):
            ui.show_cinematic_opening()
    except Exception as exc:
        _startup_log("init failed:\n" + traceback.format_exc())
        if aura is not None:
            aura.close()
        single_instance.close()
        QMessageBox.critical(
            None,
            "A.U.R.A. startup error",
            f"A.U.R.A. could not initialize:\n\n{exc}",
        )
        return

    def runner():
        try:
            while not aura._shutdown_event.is_set():
                if ui._win._ready and ui._win._face_gate.wait(0.1):
                    break
                time.sleep(0.1)
            if aura._shutdown_event.is_set():
                return
            asyncio.run(aura.run())
        except KeyboardInterrupt:
            print("\n🔴 Shutting down...")
        except Exception:
            _startup_log("runner crashed:\n" + traceback.format_exc())
        finally:
            aura.close()
            runner_done.set()
            if aura._shutdown_event.is_set():
                _hard_exit_watchdog()

    threading.Thread(target=runner, daemon=True).start()
    ui.root.mainloop()


def _detach_windows_console() -> None:
    """Keep the GUI process alive and quiet when its launching console closes."""
    if _platform.system() != "Windows":
        return

    import ctypes
    import os

    try:
        null_stdout = open(  # noqa: SIM115 - retained as sys.stdout for process lifetime
            os.devnull, "w", encoding="utf-8"
        )
        null_stderr = open(  # noqa: SIM115 - retained as sys.stderr for process lifetime
            os.devnull, "w", encoding="utf-8"
        )
        null_stdin = open(  # noqa: SIM115 - retained as sys.stdin for process lifetime
            os.devnull, "r", encoding="utf-8"
        )
    except OSError as exc:
        if sys.stderr is not None:
            print(f"[AURA] Could not redirect console streams: {exc}", file=sys.stderr)
        return

    original_streams = (
        sys.stdin, sys.stdout, sys.stderr,
        sys.__stdin__, sys.__stdout__, sys.__stderr__,
    )
    sys.stdin = sys.__stdin__ = null_stdin
    sys.stdout = sys.__stdout__ = null_stdout
    sys.stderr = sys.__stderr__ = null_stderr

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.FreeConsole.restype = ctypes.c_int
        if not kernel32.FreeConsole():
            error = ctypes.get_last_error()
            if error not in (0, 6):  # ERROR_INVALID_HANDLE means no console is attached.
                raise OSError(error, "Windows could not detach A.U.R.A. from its console.")
    except (AttributeError, OSError) as exc:
        (
            sys.stdin, sys.stdout, sys.stderr,
            sys.__stdin__, sys.__stdout__, sys.__stderr__,
        ) = original_streams
        if sys.stderr is not None:
            print(f"[AURA] Could not detach from the console: {exc}", file=sys.stderr)


if __name__ == "__main__":
    if "--background" not in sys.argv and "--open" not in sys.argv:
        from core.startup import ensure_windows_administrator

        ensure_windows_administrator()
    main()