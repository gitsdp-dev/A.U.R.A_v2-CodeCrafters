"""Persistent Python bridge to A.U.R.A.'s vendored BUADive Rust engine (`aura-engine.exe`).

Speaks versioned JSON-RPC lines (`aura-engine/1.0`) over stdin/stdout:
- API keys NEVER enter the Rust process, logs, or engine config.
- When Rust needs reasoning, it emits `model_request`. Python calls Gemini
  through A.U.R.A.'s existing `core.gemini` / `model_router` client using the
  user's own key, validates the returned decision JSON, and replies with
  `model_response` or `model_error`.
- Consequential actions emit `confirmation_request`, routed to A.U.R.A.'s
  existing `ConfirmationBroker` (deny-by-default).
- `cancel()` sends emergency stop immediately over stdin even if Gemini stalls.
- Crashes never replay an unverified action; the engine restarts cleanly on the
  next request.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .safety import redact_confidential_text

LOGGER = logging.getLogger("aura.engine")
PROTOCOL_VERSION = "aura-engine/1.0"

_ALLOWED_TOOLS = frozenset({
    "click", "click_number", "double_click", "right_click", "move", "hover",
    "relative_move", "drag", "drag_drop", "type_text", "type", "press",
    "press_key", "keypress", "key", "hotkey", "hold_key", "scroll", "select",
    "toggle", "expand", "wait", "watch_dom", "inspect", "read_page",
    "list_windows", "list_apps", "list_files", "focus_window",
    "window_control", "app_control", "open_app", "open_url", "open_path",
    "switch_tab", "screenshot", "snippet", "show_numbers", "hide_numbers",
    "highlight", "annotate_screen", "clear_annotations", "clipboard_read",
    "clipboard_write", "clipboard_copy_files", "read_file", "memory_search",
    "memory_read", "memory_save", "escape", "done", "draw_strokes",
})

_DEFAULT_BASE = (
    Path(sys.executable).parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent.parent
)


def default_engine_binary(base_dir: Path | None = None) -> Path | None:
    """Locate the bundled `aura-engine.exe` sidecar without requiring Rust."""
    root = base_dir or _DEFAULT_BASE
    candidates = (
        root / "bin" / "aura-engine.exe",
        root / "native" / "buadive" / "target" / "release" / "aura-engine.exe",
        root / "native" / "buadive" / "target" / "debug" / "aura-engine.exe",
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def default_engine_data_dir(base_dir: Path | None = None) -> Path:
    """Return A.U.R.A.'s dedicated local folder for engine traces and state."""
    root = base_dir or _DEFAULT_BASE
    return root / "memory" / "engine"


_FORBIDDEN_TOOLS = frozenset({
    "run_shell", "shell", "powershell", "pwsh", "cmd", "bash", "sh",
    "exec", "eval", "python", "script", "system", "subprocess",
})


def _extract_json_objects(text: str) -> list[dict[str, Any]]:
    """Parse JSONL decision lines, single JSON, or fenced JSON cleanly."""
    # Check multi-line JSONL FIRST so `parse_json()` doesn't return only line 1.
    line_objs: list[dict[str, Any]] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    line_objs.append(obj)
            except Exception:
                continue
    if len(line_objs) >= 2:
        return line_objs
    if len(line_objs) == 1:
        return line_objs
    try:
        from core.gemini import parse_json
        single = parse_json(text, default=None)
        if isinstance(single, dict):
            return [single]
    except Exception:
        pass
    try:
        single = json.loads(text)
        if isinstance(single, dict):
            return [single]
    except Exception:
        pass
    return []


def validate_model_decision(raw_text: str) -> tuple[bool, str]:
    """Validate model output against security policy without breaking BUADive formats.

    Accepts single JSON, fenced JSON, and JSONL streams (letting BUADive's Rust
    `extract_decision` handle final parsing/repair) while strictly rejecting
    arbitrary shell/code-execution tools and disallowed tool names.
    """
    text = str(raw_text or "").strip()
    if not text:
        return False, "Empty model response."
    objs = _extract_json_objects(text)
    if not objs:
        return False, "Model response was not valid JSON."
    has_valid_payload = False
    for obj in objs:
        if "done" in obj:
            has_valid_payload = True
            continue
        steps = obj.get("steps")
        if isinstance(steps, list) and steps:
            for step in steps:
                if not isinstance(step, dict):
                    return False, "Each step must be a JSON object."
                tool = str(step.get("tool") or "").strip()
                if tool in _FORBIDDEN_TOOLS or tool not in _ALLOWED_TOOLS:
                    return False, f"Disallowed tool '{tool}' rejected by bridge schema validator."
                if "args" in step and not isinstance(step["args"], dict):
                    return False, f"Arguments for tool '{tool}' must be an object."
            has_valid_payload = True
            continue
        tool = obj.get("tool")
        if isinstance(tool, str):
            tool = tool.strip()
            if tool in _FORBIDDEN_TOOLS or tool not in _ALLOWED_TOOLS:
                return False, f"Disallowed tool '{tool}' rejected by bridge schema validator."
            if "args" in obj and not isinstance(obj["args"], dict):
                return False, f"Arguments for tool '{tool}' must be an object."
            has_valid_payload = True
            continue
    if not has_valid_payload:
        return False, "Model decision missing 'steps', 'tool', or 'done'."
    if len(objs) == 1:
        return True, json.dumps(objs[0], ensure_ascii=False)
    return True, "\n".join(json.dumps(o, ensure_ascii=False) for o in objs)


def get_aura_ui_color() -> str:
    """Read A.U.R.A.'s live theme accent color hex (falls back to #ff9300)."""
    try:
        from memory.config_manager import load_api_keys
        raw = str(load_api_keys().get("ui_color") or "").strip()
        if raw.startswith("#") and len(raw) == 7:
            return raw
    except Exception:
        pass
    return "#ff9300"


# Shared keep-alive Gemini REST client cache & per-(key_hash, model) 429 cooldowns.
# Both `aura_gemini` and `dedicated_gemini` share this exact fast path while keeping
# completely separate API keys and separate cooldown buckets.
_GEMINI_POOL_LOCK = threading.Lock()
_GEMINI_CLIENTS: dict[str, Any] = {}
_GEMINI_COOLDOWNS: dict[tuple[str, str], float] = {}
_GEMINI_COOLDOWN_S = 180.0
_FAST_GEMINI_LADDER = (
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)


def _key_digest(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _get_pooled_gemini_client(api_key: str, *, client_factory=None) -> Any:
    kh = _key_digest(api_key)
    with _GEMINI_POOL_LOCK:
        cached = _GEMINI_CLIENTS.get(kh)
        if cached is not None:
            return cached
    if client_factory is not None:
        created = client_factory(api_key)
    else:
        from google import genai
        from google.genai import types as gtypes
        created = genai.Client(
            api_key=api_key,
            http_options=gtypes.HttpOptions(timeout=20_000),
        )
    with _GEMINI_POOL_LOCK:
        if len(_GEMINI_CLIENTS) >= 6:
            _GEMINI_CLIENTS.pop(next(iter(_GEMINI_CLIENTS)))
        _GEMINI_CLIENTS[kh] = created
    return created


def _is_model_cooling(api_key: str, model: str) -> bool:
    kh = _key_digest(api_key)
    now = time.monotonic()
    with _GEMINI_POOL_LOCK:
        until = _GEMINI_COOLDOWNS.get((kh, model), 0.0)
        if until and now < until:
            return True
        _GEMINI_COOLDOWNS.pop((kh, model), None)
        return False


def _cool_model(api_key: str, model: str, seconds: float = _GEMINI_COOLDOWN_S) -> None:
    kh = _key_digest(api_key)
    with _GEMINI_POOL_LOCK:
        _GEMINI_COOLDOWNS[(kh, model)] = time.monotonic() + max(5.0, float(seconds))


def _build_gemini_ladder(preferred_model: str) -> list[str]:
    ordered: list[str] = []
    if preferred_model and preferred_model.strip().lower() not in {"", "gemini"}:
        ordered.append(preferred_model.strip())
    for fallback in _FAST_GEMINI_LADDER:
        if fallback not in ordered:
            ordered.append(fallback)
    return ordered


def _call_fast_gemini(
    contents: list[Any],
    *,
    system_prompt: str,
    api_key: str,
    model_name: str,
    effort: str = "none",
    notice_label: str = "Gemini",
    client_factory=None,
) -> dict[str, Any]:
    """Call Gemini REST with pooled keep-alive client, JSON mode, minimal thinking, and 429 cooldowns."""
    from google.genai import types as gtypes

    candidates = _build_gemini_ladder(model_name)
    active = [m for m in candidates if not _is_model_cooling(api_key, m)] or candidates
    client = _get_pooled_gemini_client(api_key, client_factory=client_factory)

    eff = str(effort or "none").strip().lower()
    cfg_kwargs: dict[str, Any] = {
        "system_instruction": system_prompt if system_prompt else None,
        "temperature": 0.0,
        "max_output_tokens": 512,
        "response_mime_type": "application/json",
    }
    if eff in {"none", "off"}:
        try:
            cfg_kwargs["thinking_config"] = gtypes.ThinkingConfig(thinking_budget=0)
        except Exception:
            pass
    elif eff == "low":
        try:
            cfg_kwargs["thinking_config"] = gtypes.ThinkingConfig(thinking_budget=256)
        except Exception:
            pass

    cfg = gtypes.GenerateContentConfig(**cfg_kwargs)
    last_quota = False
    last_err = ""
    t0 = time.monotonic()
    for model in active:
        try:
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=cfg,
                )
            except Exception as inner_exc:
                # Some model variants reject thinking_config; retry once without it.
                if "thinking" in str(inner_exc).casefold() and "thinking_config" in cfg_kwargs:
                    plain_kwargs = {k: v for k, v in cfg_kwargs.items() if k != "thinking_config"}
                    resp = client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=gtypes.GenerateContentConfig(**plain_kwargs),
                    )
                else:
                    raise
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            raw_text = (getattr(resp, "text", None) or "").strip()
            ok, validated_or_err = validate_model_decision(raw_text)
            if not ok:
                return {
                    "error": {
                        "code": "invalid_model_output",
                        "message": validated_or_err,
                        "retryable": False,
                    }
                }
            return {
                "raw_text": validated_or_err,
                "thoughts": "",
                "model_used": model,
                "elapsed_ms": elapsed_ms,
                "quota_exhausted": False,
            }
        except Exception as exc:
            msg = str(exc)
            last_err = type(exc).__name__
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "quota" in msg.casefold():
                _cool_model(api_key, model)
                last_quota = True
                continue
            if "API_KEY_INVALID" in msg or "401" in msg or "403" in msg:
                return {
                    "error": {
                        "code": "invalid_api_key",
                        "message": f"The {notice_label} API key was rejected.",
                        "retryable": False,
                    }
                }
    if last_quota:
        _notify_quota_notice(f"{notice_label} hit its rate limit.")
        return {
            "error": {
                "code": "quota_exhausted",
                "message": f"{notice_label} quota reached. Task paused safely.",
                "retryable": True,
                "retry_after_s": 60,
            }
        }
    return {
        "error": {
            "code": "model_error",
            "message": f"{notice_label} request failed ({last_err or 'unknown'}).",
            "retryable": False,
        }
    }


def _default_model_handler(req: dict[str, Any]) -> dict[str, Any]:
    """Call Gemini using either A.U.R.A.'s main key or the dedicated Screen-Control key."""
    from core import gemini
    import model_router
    from .config import get_settings

    settings = get_settings()
    provider_mode = str(settings.get("provider_mode") or "aura_gemini").lower()
    effort = str(req.get("effort") or settings.get("reasoning_effort") or "none").lower()
    system_prompt = str(req.get("system_prompt") or "")
    prompt = redact_confidential_text(str(req.get("prompt") or ""))
    images = req.get("images") or []
    task_id = str(req.get("task_id") or "")

    contents: list[Any] = [prompt]
    if images:
        try:
            from google.genai import types as gtypes
            for img in images:
                if not isinstance(img, dict):
                    continue
                b64 = str(img.get("base64_data") or "")
                mime = str(img.get("mime_type") or "image/jpeg")
                if not b64:
                    continue
                raw_bytes = base64.b64decode(b64)
                contents.append(gtypes.Part.from_bytes(data=raw_bytes, mime_type=mime))
        except Exception as exc:
            LOGGER.warning("Failed to attach image bytes to Gemini request: %s", type(exc).__name__)

    if provider_mode == "dedicated_gemini":
        dedicated_key = str(settings.get("dedicated_gemini_api_key") or "").strip()
        if not dedicated_key:
            return {
                "error": {
                    "code": "missing_api_key",
                    "message": "No dedicated Screen-Control Gemini API key is set in Settings.",
                    "retryable": False,
                }
            }
        return _call_fast_gemini(
            contents,
            system_prompt=system_prompt,
            api_key=dedicated_key,
            model_name=str(settings.get("dedicated_gemini_model") or "gemini-2.5-flash").strip(),
            effort=effort,
            notice_label="Dedicated Screen-Control Gemini",
        )

    # Same fast pooled REST path for A.U.R.A.'s main key (JSON mode + minimal thinking + cooldowns).
    aura_key = gemini.api_key()
    if aura_key:
        fast_rest = _call_fast_gemini(
            contents,
            system_prompt=system_prompt,
            api_key=aura_key,
            model_name=str(settings.get("dedicated_gemini_model") or "gemini-2.5-flash").strip(),
            effort=effort,
            notice_label="A.U.R.A. Gemini",
        )
        if "error" not in fast_rest:
            return fast_rest
        if fast_rest["error"].get("code") in {"invalid_api_key", "invalid_model_output"}:
            return fast_rest

    cfg = {"system_instruction": system_prompt} if system_prompt else None
    t0 = time.monotonic()
    try:
        resp = gemini.call(
            contents,
            tier=gemini.FAST,
            config=cfg,
            timeout_ms=25_000,
            task_type="computer_use",
            raise_errors=True,
        )
    except model_router.RetryLaterError as exc:
        _notify_quota_notice(str(exc))
        return {
            "error": {
                "code": "quota_exhausted",
                "message": "Gemini free-tier quota or rate limit reached. Task paused safely.",
                "retryable": True,
                "retry_after_s": 60,
            }
        }
    except model_router.InvalidApiKeyError:
        return {
            "error": {
                "code": "invalid_api_key",
                "message": "The Gemini API key was rejected. Check API settings.",
                "retryable": False,
            }
        }
    except Exception as exc:
        msg = str(exc)
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "quota" in msg.casefold():
            _notify_quota_notice("Gemini rate limit reached. Pausing computer-use task.")
            return {
                "error": {
                    "code": "quota_exhausted",
                    "message": "Gemini rate limit reached. Task paused safely.",
                    "retryable": True,
                    "retry_after_s": 60,
                }
            }
        return {
            "error": {
                "code": "model_error",
                "message": f"Gemini request failed ({type(exc).__name__}).",
                "retryable": False,
            }
        }

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    raw_text = (getattr(resp, "text", None) or "").strip() if resp is not None else ""
    model_used = str(getattr(resp, "model_used", None) or "")
    ok, validated_or_err = validate_model_decision(raw_text)
    if not ok:
        LOGGER.warning("Rejected invalid model decision for %s: %s", task_id, validated_or_err)
        return {
            "error": {
                "code": "invalid_model_output",
                "message": validated_or_err,
                "retryable": False,
            }
        }
    return {
        "raw_text": validated_or_err,
        "thoughts": "",
        "model_used": model_used,
        "elapsed_ms": elapsed_ms,
        "quota_exhausted": False,
    }


def _notify_quota_notice(message: str) -> None:
    try:
        from core.notifications.bus import notify
        notify("A.U.R.A. Engine", "Gemini quota reached", message, priority=35)
    except Exception:
        pass


def _default_confirm_handler(req: dict[str, Any]) -> bool:
    """Route Rust confirmation requests through A.U.R.A.'s ConfirmationBroker."""
    try:
        from core.confirmation import (
            ConfirmationDecision,
            ConfirmationPlan,
            RiskLevel,
            get_confirmation_broker,
        )
    except Exception:
        return False
    title = str(req.get("title") or "Confirm desktop action")[:80]
    target = redact_confidential_text(str(req.get("target") or ""))[:140]
    reason = redact_confidential_text(str(req.get("reason") or "Consequential action"))[:200]
    plan = ConfirmationPlan(
        action_id=f"aura-engine-{uuid.uuid4().hex[:12]}",
        title=f"Desktop Action: {title}",
        summary=f"{reason}\nTarget: {target}" if target else reason,
        operations=(f"{title}: {target}" if target else title,),
        risk_level=RiskLevel.HIGH,
        reversible=False,
    )
    try:
        decision = get_confirmation_broker().request(plan)
        return decision == ConfirmationDecision.APPROVE
    except Exception:
        return False


class AuraEngineError(RuntimeError):
    """Error raised when communicating with the `aura-engine` sidecar."""


class AuraEngineClient:
    """Manages one persistent `aura-engine.exe` sidecar process with safe crash recovery."""

    def __init__(
        self,
        binary_path: str | Path | None = None,
        *,
        data_dir: str | Path | None = None,
        model_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        confirm_handler: Callable[[dict[str, Any]], bool] | None = None,
        event_handler: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.binary_path = Path(binary_path) if binary_path else default_engine_binary()
        self.data_dir = Path(data_dir) if data_dir else default_engine_data_dir()
        self._model_handler = model_handler or _default_model_handler
        self._confirm_handler = confirm_handler or _default_confirm_handler
        self._event_handler = event_handler

        self._proc: subprocess.Popen[str] | None = None
        self._proc_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._reader_thread: threading.Thread | None = None
        self._ready_event = threading.Event()
        self._task_events: dict[str, threading.Event] = {}
        self._task_results: dict[str, dict[str, Any]] = {}
        self._active_task_id = ""
        self._last_error = ""
        self._restart_count = 0
        self._call_count = 0
        self._model_calls_by_task: dict[str, int] = {}
        self._cancelled_task_ids: set[str] = set()
        self._paused = False
        self._hud_callback: Callable[[dict[str, Any]], None] | None = None

    def set_hud_callback(self, cb: Callable[[dict[str, Any]], None] | None) -> None:
        self._hud_callback = cb

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def available(self) -> bool:
        return self.binary_path is not None and self.binary_path.is_file()

    @property
    def is_running(self) -> bool:
        with self._proc_lock:
            return self._proc is not None and self._proc.poll() is None

    @property
    def restart_count(self) -> int:
        return self._restart_count

    def model_calls_for_task(self, task_id: str) -> int:
        return self._model_calls_by_task.get(task_id, 0)

    def start(self, timeout_s: float = 10.0) -> dict[str, Any]:
        """Start the persistent sidecar once (or return existing health state)."""
        with self._proc_lock:
            if self._proc is not None and self._proc.poll() is None:
                return self.health(timeout_s=min(5.0, timeout_s))
            if not self.available:
                raise AuraEngineError("aura-engine binary is not bundled or built.")

            self.data_dir.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            # Never pass Gemini API keys into the Rust process.
            for secret_var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
                env.pop(secret_var, None)
            env["AURA_ENGINE_DATA_DIR"] = str(self.data_dir)

            creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
            self._ready_event.clear()
            assert self.binary_path is not None
            self._proc = subprocess.Popen(
                [str(self.binary_path), "--parent-pid", str(os.getpid())],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=creationflags,
            )
            if self._reader_thread is not None and self._reader_thread.is_alive():
                self._restart_count += 1
            self._reader_thread = threading.Thread(
                target=self._read_loop,
                args=(self._proc,),
                name="aura-engine-stdout",
                daemon=True,
            )
            self._reader_thread.start()

        if not self._ready_event.wait(timeout=timeout_s):
            self.shutdown()
            raise AuraEngineError("Timed out waiting for aura-engine ready event.")
        return self.health(timeout_s=min(5.0, timeout_s))

    def _ensure_started(self) -> None:
        if not self.is_running:
            self.start()

    def _write_json(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._proc_lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                raise AuraEngineError("aura-engine process is not running.")
            with self._write_lock:
                proc.stdin.write(line)
                proc.stdin.flush()

    def _read_loop(self, proc: subprocess.Popen[str]) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            for raw_line in stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    LOGGER.debug("Ignoring non-JSON stdout line from aura-engine")
                    continue
                self._handle_message(msg)
        except Exception as exc:
            self._last_error = f"aura-engine reader stopped: {type(exc).__name__}"
        finally:
            self._fail_all_pending("aura-engine process exited unexpectedly.")

    def _fail_all_pending(self, reason: str) -> None:
        with self._pending_lock:
            for _rid, (ev, box) in list(self._pending.items()):
                box["ok"] = False
                box["error"] = {"code": "engine_exited", "message": reason, "retryable": False}
                ev.set()
            self._pending.clear()
            for tid, ev in list(self._task_events.items()):
                if tid not in self._task_results:
                    self._task_results[tid] = {
                        "type": "error",
                        "task_id": tid,
                        "data": {"code": "engine_exited", "message": reason},
                    }
                ev.set()

    def _handle_message(self, msg: dict[str, Any]) -> None:
        msg_type = str(msg.get("type") or "")
        if msg_type == "ready":
            self._ready_event.set()
            return

        if msg_type == "response":
            rid = str(msg.get("id") or "")
            with self._pending_lock:
                entry = self._pending.pop(rid, None)
            if entry is not None:
                ev, box = entry
                box.update(msg)
                ev.set()
            return

        task_id = str(msg.get("task_id") or "")
        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}

        # Strict cancel fencing: ignore late model requests/progress from a cancelled task.
        if task_id and task_id in self._cancelled_task_ids and msg_type in {"model_request", "progress"}:
            return

        if msg_type == "model_request":
            self._model_calls_by_task[task_id] = self._model_calls_by_task.get(task_id, 0) + 1
            threading.Thread(
                target=self._dispatch_model_request,
                args=(task_id, data),
                name="aura-engine-model",
                daemon=True,
            ).start()
            return

        if msg_type == "confirmation_request":
            threading.Thread(
                target=self._dispatch_confirm_request,
                args=(task_id, data),
                name="aura-engine-confirm",
                daemon=True,
            ).start()
            return

        if msg_type in {"result", "error"}:
            if msg_type == "result" and data.get("cancelled"):
                self._cancelled_task_ids.add(task_id)
            with self._pending_lock:
                self._task_results[task_id] = msg
                ev = self._task_events.get(task_id)
                if ev is not None:
                    ev.set()

        if self._hud_callback is not None and msg_type in {"progress", "result", "error"}:
            try:
                self._hud_callback(msg)
            except Exception:
                LOGGER.debug("aura-engine HUD callback failed")

        if self._event_handler is not None:
            try:
                self._event_handler(msg)
            except Exception:
                LOGGER.exception("aura-engine event handler failed")

    def _dispatch_model_request(self, task_id: str, data: dict[str, Any]) -> None:
        req_id = str(data.get("request_id") or "")
        try:
            reply = self._model_handler(data)
        except Exception as exc:
            reply = {
                "error": {
                    "code": "bridge_exception",
                    "message": f"Model bridge error ({type(exc).__name__}).",
                    "retryable": False,
                }
            }
        try:
            if "error" in reply and isinstance(reply["error"], dict):
                err = reply["error"]
                self.request(
                    "model_error",
                    {
                        "request_id": req_id,
                        "code": str(err.get("code") or "model_error"),
                        "message": str(err.get("message") or "Model error"),
                        "retryable": bool(err.get("retryable", False)),
                        "retry_after_s": err.get("retry_after_s"),
                    },
                    task_id=task_id,
                    timeout_s=5.0,
                )
            else:
                self.request(
                    "model_response",
                    {
                        "request_id": req_id,
                        "raw_text": str(reply.get("raw_text") or ""),
                        "thoughts": str(reply.get("thoughts") or ""),
                        "model_used": str(reply.get("model_used") or ""),
                        "elapsed_ms": int(reply.get("elapsed_ms") or 0),
                        "quota_exhausted": bool(reply.get("quota_exhausted", False)),
                        "retry_after_s": reply.get("retry_after_s"),
                    },
                    task_id=task_id,
                    timeout_s=5.0,
                )
        except Exception:
            LOGGER.debug("Could not return model response to aura-engine (task likely cancelled)")

    def _dispatch_confirm_request(self, task_id: str, data: dict[str, Any]) -> None:
        req_id = str(data.get("request_id") or "")
        approved = False
        try:
            approved = bool(self._confirm_handler(data))
        except Exception:
            approved = False
        method = "approve" if approved else "deny"
        try:
            self.request(method, {"request_id": req_id}, task_id=task_id, timeout_s=5.0)
        except Exception:
            LOGGER.debug("Could not return confirmation decision to aura-engine")

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        task_id: str = "",
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Send one versioned JSON-RPC request and wait for its matching response."""
        self._ensure_started()
        req_id = f"req-{uuid.uuid4().hex[:12]}"
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._pending_lock:
            self._pending[req_id] = (ev, box)
        payload = {
            "protocol": PROTOCOL_VERSION,
            "id": req_id,
            "task_id": task_id,
            "method": method,
            "params": params or {},
        }
        try:
            self._write_json(payload)
        except Exception:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise
        if not ev.wait(timeout=timeout_s):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise AuraEngineError(f"Timed out waiting for aura-engine response to '{method}'.")
        if not box.get("ok"):
            err = box.get("error") or {}
            raise AuraEngineError(str(err.get("message") or f"Engine error for '{method}'"))
        data = box.get("data")
        return data if isinstance(data, dict) else {}

    def health(self, timeout_s: float = 5.0) -> dict[str, Any]:
        return self.request("ping", {}, timeout_s=timeout_s)

    def uia_dump(self, max_nodes: int = 60, timeout_s: float = 10.0) -> dict[str, Any]:
        return self.request("uia_dump", {"max_nodes": int(max_nodes)}, timeout_s=timeout_s)

    def list_windows(self, timeout_s: float = 5.0) -> list[dict[str, Any]]:
        data = self.request("list_windows", {}, timeout_s=timeout_s)
        wins = data.get("windows")
        return wins if isinstance(wins, list) else []

    def capture_diff(self, timeout_s: float = 5.0) -> dict[str, Any]:
        return self.request("capture_diff", {}, timeout_s=timeout_s)

    def local_route(self, text: str, timeout_s: float = 5.0) -> dict[str, Any]:
        return self.request("local_route", {"text": str(text or "")}, timeout_s=timeout_s)

    def query_state(self, timeout_s: float = 5.0) -> dict[str, Any]:
        return self.request("query_state", {}, timeout_s=timeout_s)

    def clear_history(self, timeout_s: float = 5.0) -> dict[str, Any]:
        return self.request("clear_history", {}, timeout_s=timeout_s)

    def set_theme(self, hex_color: str, timeout_s: float = 5.0) -> dict[str, Any]:
        return self.request("set_theme", {"color": str(hex_color or "")}, timeout_s=timeout_s)

    def probe_providers(self, *, check_login: bool = True, timeout_s: float = 20.0) -> list[dict[str, Any]]:
        data = self.request("probe_providers", {"check_login": bool(check_login)}, timeout_s=timeout_s)
        providers = data.get("providers")
        return providers if isinstance(providers, list) else []

    def steer(
        self,
        text: str,
        *,
        is_final: bool = True,
        source: str = "text",
        task_id: str = "",
    ) -> dict[str, Any]:
        tid = task_id or self._active_task_id
        return self.request(
            "steer",
            {"text": str(text or ""), "is_final": bool(is_final), "source": source},
            task_id=tid,
            timeout_s=5.0,
        )

    def pause(self, task_id: str = "") -> dict[str, Any]:
        self._paused = True
        return self.request("pause", {}, task_id=task_id or self._active_task_id, timeout_s=5.0)

    def resume(self, task_id: str = "") -> dict[str, Any]:
        self._paused = False
        return self.request("resume", {}, task_id=task_id or self._active_task_id, timeout_s=5.0)

    def cancel(self, reason: str = "Stopped by user.", task_id: str = "") -> None:
        """Emergency cancel sent straight to the Rust reader thread (never waits on model)."""
        tid = task_id or self._active_task_id
        if tid:
            self._cancelled_task_ids.add(tid)
        self._paused = False
        if not self.is_running:
            return
        try:
            self._write_json({
                "protocol": PROTOCOL_VERSION,
                "id": f"cancel-{uuid.uuid4().hex[:8]}",
                "task_id": tid,
                "method": "cancel",
                "params": {"reason": reason},
            })
        except Exception:
            LOGGER.debug("Failed to write cancel command to aura-engine")

    def run_task(
        self,
        goal: str,
        *,
        max_turns: int = 12,
        show_overlay: bool = True,
        pinned_hwnd: int | None = None,
        provider_mode: str = "aura_gemini",
        coding_agent: str = "antigravity",
        model: str = "",
        reasoning_effort: str = "none",
        theme_color: str = "",
        timeout_s: float = 180.0,
    ) -> dict[str, Any]:
        """Start a task in Rust and wait for its `result` or `error` event."""
        task_id = f"task-{uuid.uuid4().hex[:10]}"
        ev = threading.Event()
        with self._pending_lock:
            self._task_events[task_id] = ev
            self._task_results.pop(task_id, None)
        self._active_task_id = task_id
        self._paused = False
        try:
            params: dict[str, Any] = {
                "goal": str(goal or "").strip(),
                "max_turns": int(max_turns),
                "show_overlay": bool(show_overlay),
                "provider_mode": str(provider_mode or "aura_gemini"),
                "coding_agent": str(coding_agent or "antigravity"),
                "model": str(model or ""),
                "reasoning_effort": str(reasoning_effort or "none"),
                "theme_color": str(theme_color or get_aura_ui_color()),
            }
            if pinned_hwnd is not None:
                params["pinned_hwnd"] = int(pinned_hwnd)
            self.request("start_task", params, task_id=task_id, timeout_s=10.0)
            if not ev.wait(timeout=timeout_s):
                self.cancel("Task timed out.", task_id=task_id)
                return {
                    "type": "error",
                    "task_id": task_id,
                    "data": {
                        "code": "timeout",
                        "message": "Task timed out and was cancelled.",
                        "model_calls": self.model_calls_for_task(task_id),
                    },
                }
            with self._pending_lock:
                return self._task_results.pop(task_id, {})
        finally:
            with self._pending_lock:
                self._task_events.pop(task_id, None)
            if self._active_task_id == task_id:
                self._active_task_id = ""

    def shutdown(self, timeout_s: float = 3.0) -> None:
        with self._proc_lock:
            proc = self._proc
            if proc is None:
                return
            if proc.poll() is None:
                try:
                    self._write_json({
                        "protocol": PROTOCOL_VERSION,
                        "id": f"shutdown-{uuid.uuid4().hex[:8]}",
                        "task_id": "",
                        "method": "shutdown",
                        "params": {},
                    })
                except Exception:
                    pass
                try:
                    proc.wait(timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            self._proc = None
        self._fail_all_pending("aura-engine shut down.")


_SINGLETON_LOCK = threading.Lock()
_SHARED_CLIENT: AuraEngineClient | None = None


def get_shared_engine() -> AuraEngineClient:
    """Return the single persistent `AuraEngineClient` shared across A.U.R.A."""
    global _SHARED_CLIENT
    with _SINGLETON_LOCK:
        if _SHARED_CLIENT is None:
            _SHARED_CLIENT = AuraEngineClient()
        return _SHARED_CLIENT
