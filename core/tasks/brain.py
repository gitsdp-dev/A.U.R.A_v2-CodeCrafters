"""core/tasks/brain.py — priority-scheduled, free-tier-aware tool-calling model access.

The engine drives the loop; this answers one question: given the conversation
so far and the tools on offer, what does the model say or call next?

KEY IMPROVEMENTS
    1. Shared priority AI scheduler: HIGH (immediate user interaction / cancel)
       outranks NORMAL (lightweight ops) which outranks BACKGROUND (research).
       A bounded concurrency gate and inter-request pacing ensure background
       research never monopolises Gemini free-tier quota or starves conversation.
    2. Real cooldowns & error classification: 429/RESOURCE_EXHAUSTED cools that
       model immediately (no wasted retries). Invalid/404 model names are cooled
       for an hour. Invalid API keys fail permanently without retry loops.
    3. Tier-aware model selection: `fast` for planning/classification/summaries,
       `smart`/`deep` for synthesis, drafting, and quality review. Prefers
       models confirmed available by model_router when known.
    4. Bounded timeouts & cancellation: every call uses an explicit timeout and
       checks an optional cancel event before acquiring a slot or retrying.
    5. Vendor-neutral history: preserves Gemini 3 thought signatures across
       turns and transparently retries without them if a fallback rejects them.
"""
from __future__ import annotations

import base64
import heapq
import itertools
import json
import threading
import time

# Request priorities (lower number = higher priority)
PRIORITY_HIGH = 0
PRIORITY_NORMAL = 1
PRIORITY_BACKGROUND = 2

_PRIORITY_MAP = {
    "high": PRIORITY_HIGH,
    "normal": PRIORITY_NORMAL,
    "background": PRIORITY_BACKGROUND,
    PRIORITY_HIGH: PRIORITY_HIGH,
    PRIORITY_NORMAL: PRIORITY_NORMAL,
    PRIORITY_BACKGROUND: PRIORITY_BACKGROUND,
}

# Cooldown durations (seconds)
_COOLDOWN_QUOTA = 300.0        # 429 / RESOURCE_EXHAUSTED
_COOLDOWN_NOT_FOUND = 3600.0   # 404 / unknown model name
_COOLDOWN_TRANSIENT = 90.0     # 503 / timeout / network blip

# Free-tier-safe default REST fallbacks if router discovery has not run yet
_REST_FALLBACKS = {
    "fast": ("gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-flash-lite-latest"),
    "smart": ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-flash-latest"),
    "deep": ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-flash-latest"),
}


class NoModel(RuntimeError):
    """Nothing answered. `transient` means waiting is likely to help: quota,
    an overloaded model, a dropped connection — as opposed to no/invalid key."""

    def __init__(self, message: str, transient: bool, *, reason: str = ""):
        super().__init__(message)
        self.transient = transient
        self.reason = reason or ("quota_or_transient" if transient else "permanent")


_NETWORK_HINTS = (
    "connecterror", "connection", "timed out", "timeout", "getaddrinfo",
    "temporarily", "network", "unreachable", "reset by peer",
)
_QUOTA_HINTS = ("429", "resource_exhausted", "quota", "rate limit", "too many requests")
_NOT_FOUND_HINTS = ("404", "not found", "is not found", "not supported for generatecontent", "unknown model")
_AUTH_HINTS = ("api_key_invalid", "api key not valid", "invalid api key", "permission_denied", "401", "unauthenticated")
_TRANSIENT_HINTS = ("500", "502", "503", "504", "overloaded", "unavailable", "deadline_exceeded")


def _classify_error(exc: Exception) -> str:
    msg = str(exc or "").lower()
    if any(h in msg for h in _AUTH_HINTS):
        return "auth"
    if any(h in msg for h in _NOT_FOUND_HINTS):
        return "not_found"
    if any(h in msg for h in _QUOTA_HINTS):
        return "quota"
    if any(h in msg for h in _NETWORK_HINTS) or any(h in msg for h in _TRANSIENT_HINTS):
        return "transient"
    return "other"


class _AIRequestScheduler:
    """Shared priority semaphore with pacing and per-model cooldowns.

    Guarantees that background research tasks never consume all concurrency
    slots and always yield to higher-priority user interactions.
    """

    def __init__(self, max_total: int = 3, max_background: int = 1,
                 min_background_gap_s: float = 0.8) -> None:
        self._cond = threading.Condition()
        self._max_total = max(1, int(max_total))
        self._max_background = max(1, min(self._max_total, int(max_background)))
        self._min_background_gap_s = max(0.0, float(min_background_gap_s))
        self._active_total = 0
        self._active_background = 0
        self._last_background_at = 0.0
        self._seq = itertools.count()
        self._waiters: list[tuple[int, int, threading.Event]] = []
        self._cooldowns: dict[str, tuple[float, str]] = {}
        self._stats = {
            "requests": 0,
            "completed": 0,
            "quota_hits": 0,
            "errors": 0,
            "cancelled_while_waiting": 0,
        }

    def configure(self, *, max_total: int | None = None,
                  max_background: int | None = None,
                  min_background_gap_s: float | None = None) -> None:
        with self._cond:
            if max_total is not None:
                self._max_total = max(1, int(max_total))
            if max_background is not None:
                self._max_background = max(1, min(self._max_total, int(max_background)))
            if min_background_gap_s is not None:
                self._min_background_gap_s = max(0.0, float(min_background_gap_s))
            self._cond.notify_all()

    def cool(self, model: str, seconds: float, reason: str) -> None:
        with self._cond:
            self._cooldowns[model] = (time.monotonic() + max(1.0, seconds), reason)

    def cooling_reason(self, model: str) -> str:
        with self._cond:
            entry = self._cooldowns.get(model)
            if not entry:
                return ""
            until, reason = entry
            if time.monotonic() < until:
                return reason
            self._cooldowns.pop(model, None)
            return ""

    def reset_cooldowns(self) -> None:
        with self._cond:
            self._cooldowns.clear()

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._cond:
            cooling = {
                m: {"remaining_s": round(max(0.0, until - now), 1), "reason": reason}
                for m, (until, reason) in self._cooldowns.items()
                if until > now
            }
            return {
                **self._stats,
                "active_total": self._active_total,
                "active_background": self._active_background,
                "queued": len(self._waiters),
                "max_total": self._max_total,
                "max_background": self._max_background,
                "cooling_models": cooling,
            }

    def _can_acquire(self, priority: int, ticket: int) -> bool:
        if self._active_total >= self._max_total:
            return False
        if priority >= PRIORITY_BACKGROUND and self._active_background >= self._max_background:
            return False
        # Only let the highest-priority waiter go next among eligible waiters.
        if self._waiters:
            top_prio, top_ticket, _ = self._waiters[0]
            if (priority, ticket) > (top_prio, top_ticket):
                return False
        return True

    def acquire(self, priority: int = PRIORITY_BACKGROUND, timeout: float = 30.0,
                cancel_event: threading.Event | None = None) -> bool:
        deadline = time.monotonic() + max(0.1, float(timeout))
        ticket = next(self._seq)
        ev = threading.Event()
        entry = (priority, ticket, ev)
        with self._cond:
            self._stats["requests"] += 1
            heapq.heappush(self._waiters, entry)
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        self._stats["cancelled_while_waiting"] += 1
                        return False
                    if self._can_acquire(priority, ticket):
                        if priority >= PRIORITY_BACKGROUND and self._min_background_gap_s > 0:
                            gap = self._min_background_gap_s - (time.monotonic() - self._last_background_at)
                            if gap > 0:
                                wait_s = min(gap, max(0.0, deadline - time.monotonic()))
                                if wait_s <= 0:
                                    return False
                                self._cond.wait(timeout=wait_s)
                                continue
                        # Remove our entry and grant slot.
                        try:
                            self._waiters.remove(entry)
                            heapq.heapify(self._waiters)
                        except ValueError:
                            pass
                        self._active_total += 1
                        if priority >= PRIORITY_BACKGROUND:
                            self._active_background += 1
                            self._last_background_at = time.monotonic()
                        return True
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(timeout=min(remaining, 0.25))
            finally:
                if entry in self._waiters:
                    self._waiters.remove(entry)
                    heapq.heapify(self._waiters)
                self._cond.notify_all()

    def release(self, priority: int = PRIORITY_BACKGROUND, *, ok: bool = True,
                quota_hit: bool = False) -> None:
        with self._cond:
            self._active_total = max(0, self._active_total - 1)
            if priority >= PRIORITY_BACKGROUND:
                self._active_background = max(0, self._active_background - 1)
            if ok:
                self._stats["completed"] += 1
            else:
                self._stats["errors"] += 1
            if quota_hit:
                self._stats["quota_hits"] += 1
            self._cond.notify_all()


# Shared singleton scheduler across all background tasks & routed calls.
SCHEDULER = _AIRequestScheduler()


def scheduler_snapshot() -> dict:
    """Thread-safe health/usage metrics for the shared AI scheduler."""
    return SCHEDULER.snapshot()


def to_gemini(turns: list, signatures: bool = True) -> list:
    from google.genai import types

    out = []
    for t in turns:
        if t["role"] == "user":
            out.append(types.Content(role="user", parts=[types.Part(text=t.get("text") or "")]))
        elif t["role"] == "model":
            parts = [types.Part(text=t["text"])] if t.get("text") else []
            for c in t.get("calls") or []:
                kw = {"function_call": types.FunctionCall(name=c["name"], args=c.get("args") or {})}
                if signatures and c.get("sig"):
                    kw["thought_signature"] = base64.b64decode(c["sig"])
                parts.append(types.Part(**kw))
            if parts:
                out.append(types.Content(role="model", parts=parts))
        elif t["role"] == "tool":
            out.append(types.Content(role="user", parts=[
                types.Part.from_function_response(name=r["name"], response={"result": r["result"]})
                for r in t["results"]]))
    return out


def to_openai(turns: list, system: str) -> list:
    msgs = [{"role": "system", "content": system}]
    for t in turns:
        if t["role"] == "user":
            msgs.append({"role": "user", "content": t.get("text") or ""})
        elif t["role"] == "model":
            m = {"role": "assistant", "content": t.get("text") or None}
            if t.get("calls"):
                m["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
                    "name": c["name"], "arguments": json.dumps(c.get("args") or {})}}
                    for c in t["calls"]]
            msgs.append(m)
        elif t["role"] == "tool":
            msgs += [{"role": "tool", "tool_call_id": r["id"], "name": r["name"],
                      "content": str(r["result"])} for r in t["results"]]
    return msgs


def _ask_gemini(model: str, system: str, turns: list, decls,
                timeout_ms: int = 60_000) -> dict:
    from google.genai import types

    from core import gemini

    cfg = {
        "system_instruction": system,
        "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
    }
    if decls:
        cfg["tools"] = [{"function_declarations": decls}]
    client = gemini.client(timeout_ms=max(10_000, int(timeout_ms)))
    try:
        resp = client.models.generate_content(
            model=model,
            contents=to_gemini(turns),
            config=types.GenerateContentConfig(**cfg),
        )
    except Exception as e:
        if "signature" not in str(e).lower():
            raise
        resp = client.models.generate_content(
            model=model,
            contents=to_gemini(turns, signatures=False),
            config=types.GenerateContentConfig(**cfg),
        )
    cand = (resp.candidates or [None])[0]
    text, calls = [], []
    for part in (getattr(getattr(cand, "content", None), "parts", None) or []):
        if getattr(part, "thought", False):
            continue
        fc = getattr(part, "function_call", None)
        if fc is not None and fc.name:
            sig = getattr(part, "thought_signature", None)
            calls.append({
                "id": fc.id or f"call_{len(calls)}_{int(time.time() * 1000)}",
                "name": fc.name,
                "args": dict(fc.args or {}),
                "sig": base64.b64encode(sig).decode("ascii") if sig else "",
            })
        elif getattr(part, "text", None):
            text.append(part.text)
    if not text and not calls:
        raise RuntimeError(f"empty answer ({getattr(cand, 'finish_reason', 'no candidate')})")
    return {"text": "".join(text).strip(), "calls": calls, "model": model}


def _ask_provider(model: str, system: str, turns: list, decls,
                  timeout_ms: int = 60_000) -> dict:
    from core import gemini
    from memory.config_manager import get_provider_config
    from providers import registry, schema

    pid = model[len(gemini.PROVIDER_PREFIX):]
    llm = registry.build(pid, get_provider_config(pid))
    timeout_s = max(10, int(timeout_ms // 1000))
    text, calls = llm.complete(
        to_openai(turns, system),
        tools=schema.to_openai(decls) if decls else None,
        timeout=timeout_s,
    )
    return {
        "text": (text or "").strip(),
        "calls": [
            {"id": c.id or f"call_{i}", "name": c.name, "args": dict(c.args or {}), "sig": ""}
            for i, c in enumerate(calls or [])
        ],
        "model": model,
    }


def _candidate_models(tier: str = "smart") -> list[str]:
    """Build an ordered, deduplicated REST model list for `tier`.

    Combines core.gemini's configured ladder with model_router's discovered
    models (when available) and proven public Gemini REST fallbacks, excluding
    the Live audio-only rung and models currently in cooldown.
    """
    from core import gemini

    tier_key = str(tier or "smart").strip().lower()
    if tier_key not in ("fast", "smart", "deep"):
        tier_key = "smart"

    live_model = getattr(gemini, "LIVE", "live")
    ordered: list[str] = []

    def _add(name: str) -> None:
        m = str(name or "").strip().removeprefix("models/")
        if not m or m == live_model or m in ordered:
            return
        ordered.append(m)

    # 1. Check model_router tier candidates (filtered to discovered models if cached).
    available: set[str] | None = None
    try:
        import model_router
        router = getattr(model_router, "router", None)
        if router is not None:
            with getattr(router, "_lock", threading.RLock()):
                if getattr(router, "_models", None) is not None:
                    available = set(router._models)
        router_tiers = getattr(model_router, "TIERS", {})
        for m in router_tiers.get(tier_key, ()):
            if available is None or m in available:
                _add(m)
    except Exception:
        pass

    # 2. Add core.gemini ladder entries.
    ladders = getattr(gemini, "_LADDERS", {})
    gemini_tier = getattr(gemini, tier_key.upper(), getattr(gemini, "SMART", "smart"))
    for m in ladders.get(gemini_tier, ()):
        if available is None or m in available or m.startswith(getattr(gemini, "PROVIDER_PREFIX", "__provider__:")):
            _add(m)

    # 3. Always include proven REST free-tier fallbacks (if not filtered out by discovery).
    for m in _REST_FALLBACKS.get(tier_key, ()):
        if available is None or m in available:
            _add(m)

    # 4. If discovery was stale/empty and filtered everything out, fall back to static list.
    if not ordered:
        for m in _REST_FALLBACKS.get(tier_key, _REST_FALLBACKS["smart"]):
            _add(m)

    # Filter cooling models (both local scheduler and core.gemini).
    gemini_cooling = getattr(gemini, "_cooling", lambda _m: False)
    active = [
        m for m in ordered
        if not SCHEDULER.cooling_reason(m) and not gemini_cooling(m)
    ]
    return active


def ask(system: str, turns: list, decls: list | None, *,
        tier: str = "smart",
        priority: str | int = PRIORITY_BACKGROUND,
        timeout_ms: int = 60_000,
        cancel_event: threading.Event | None = None,
        slot_wait_s: float = 45.0) -> dict:
    """Ask A.U.R.A.'s configured REST models for one tool-calling turn.

    Uses the shared priority AI scheduler, honors per-model cooldowns, stops
    immediately on permanent auth errors or cancellation, and never loops
    indefinitely on quota exhaustion.
    """
    from core import gemini

    if cancel_event is not None and cancel_event.is_set():
        raise NoModel("request cancelled", transient=True, reason="cancelled")

    if not gemini.api_key():
        raise NoModel("no Gemini API key configured", transient=False, reason="no_key")

    prio = _PRIORITY_MAP.get(priority, PRIORITY_BACKGROUND)
    if not SCHEDULER.acquire(priority=prio, timeout=slot_wait_s, cancel_event=cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            raise NoModel("request cancelled", transient=True, reason="cancelled")
        raise NoModel("AI request scheduler is busy — try again shortly", transient=True, reason="scheduler_busy")

    ok = False
    quota_hit = False
    try:
        models = _candidate_models(tier=tier)
        if not models:
            raise NoModel("all configured Gemini models are cooling down after quota/errors",
                          transient=True, reason="all_cooling")

        errors: list[str] = []
        provider_prefix = getattr(gemini, "PROVIDER_PREFIX", "__provider__:")
        cool_gemini = getattr(gemini, "_cool", None)

        for model in models:
            if cancel_event is not None and cancel_event.is_set():
                raise NoModel("request cancelled", transient=True, reason="cancelled")

            try:
                if model.startswith(provider_prefix):
                    reply = _ask_provider(model, system, turns, decls, timeout_ms=timeout_ms)
                else:
                    reply = _ask_gemini(model, system, turns, decls, timeout_ms=timeout_ms)
                ok = True
                return reply
            except Exception as exc:
                kind = _classify_error(exc)
                # Keep logs safe: model + class + brief sanitized hint.
                short = type(exc).__name__
                if kind == "auth":
                    raise NoModel("Gemini API key was rejected — check API settings",
                                  transient=False, reason="invalid_key") from None
                if kind == "quota":
                    quota_hit = True
                    SCHEDULER.cool(model, _COOLDOWN_QUOTA, "quota")
                    if callable(cool_gemini):
                        cool_gemini(model)
                    errors.append(f"{model}: quota exhausted (429)")
                    print(f"[Tasks] {model} hit quota (429) — cooling {int(_COOLDOWN_QUOTA)}s")
                elif kind == "not_found":
                    SCHEDULER.cool(model, _COOLDOWN_NOT_FOUND, "not_found")
                    errors.append(f"{model}: unavailable/not found")
                    print(f"[Tasks] {model} not available — cooling {int(_COOLDOWN_NOT_FOUND)}s")
                elif kind == "transient":
                    SCHEDULER.cool(model, _COOLDOWN_TRANSIENT, "transient")
                    errors.append(f"{model}: transient ({short})")
                    print(f"[Tasks] {model} transient error ({short}) — cooling {int(_COOLDOWN_TRANSIENT)}s")
                else:
                    SCHEDULER.cool(model, _COOLDOWN_TRANSIENT, "error")
                    errors.append(f"{model}: {short}")
                    print(f"[Tasks] {model} failed ({short})")

        reason = "quota" if quota_hit else "transient"
        raise NoModel("no Gemini model answered — " + "; ".join(errors[-3:]),
                      transient=True, reason=reason)
    finally:
        SCHEDULER.release(priority=prio, ok=ok, quota_hit=quota_hit)
