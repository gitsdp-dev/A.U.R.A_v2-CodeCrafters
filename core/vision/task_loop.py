"""Autonomous observation → reasoning → validation → execution → verification loop.

Upgrades integrated into this loop:
- **Deterministic app-launch fast path:** When the user asks to open a named app
  (e.g. "open Spotify and play my favourite playlist"), A.U.R.A. invokes
  ``actions.open_app`` first instead of guessing taskbar icons visually —
  eliminating wrong-app clicks (such as opening WhatsApp instead of Spotify).
- **Active-window identity & self-correction:** Tracks the foreground window
  title every frame, passes it to Gemini, and immediately detects/corrects
  when the wrong window pops up.
- **Hard sensitive-window block + visual redaction:** Refuses to capture/send
  password managers, banking/payment pages, UAC prompts, or ``.env``/key files,
  and masks detected password/secret input boxes in RAM before JPEG encoding.
- **Proactive butler narration:** Speaks short, warm, rate-limited updates via
  the injected ``speak`` callback and logs concise HUD lines (never leaking
  coordinates, JSON, passwords, or API keys).
- **Fast, smooth pipeline:** Reuses a single ``DesktopCapturer`` ``mss`` handle
  per session, uses fast JPEG encoding (keeping crisp 1280px detail), adaptive
  settle polling, and reuses the latest settled frame during final checks.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from core import outcome
from core.confirmation import (
    ConfirmationDecision,
    ConfirmationPlan,
    RiskLevel,
    get_confirmation_broker,
)
from core.vision.action_executor import ActionExecutionResult, VisionActionExecutor
from core.vision.action_validator import VisionAction
from core.vision.capture import CaptureCancelledError, DesktopCapturer
from core.vision.image_processor import ProcessedFrame, process_screenshot, wait_for_screen_stable
from core.vision.privacy_manager import (
    VisionPrivacyManager,
    find_sensitive_ui_regions,
    get_privacy_manager,
    is_sensitive_window,
    redact_sensitive_text,
    sanitize_action_for_log,
)
from core.vision.session_manager import (
    SessionConflictError,
    SessionStatus,
    VisionSession,
    VisionSessionManager,
    get_vision_session_manager,
)
from core.vision.task_memory import TaskMemory
from core.vision.verification import verify_action_effect, verify_task_completion
from core.vision.visual_agent import GeminiVisualAgent, VisualAgentError
from memory.config_manager import get_vision_config

LOGGER = logging.getLogger(__name__)

# Callable returning (PIL.Image, metadata dict with origin_x/origin_y/label/active_title/active_app)
CaptureFrameFn = Callable[..., tuple[Any, dict[str, Any]]]
ConfirmFn = Callable[[VisionAction, str], bool]
StatusCallback = Callable[[dict[str, Any]], None]
SpeakFn = Callable[[str], None]
AppLauncherFn = Callable[[str], str]
SensitiveRegionsFn = Callable[[], list[tuple[int, int, int, int]]]

_OPEN_APP_OBJECTIVE_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+)?(?:aura[,:\s]+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(?:open|launch|start|go\s+to|switch\s+to|bring\s+up|restore|maximi[sz]e)\s+"
    r"(?:the\s+|my\s+)?([A-Za-z0-9][A-Za-z0-9 .+_-]{0,38}?)"
    r"(?:\s+(?:and|then|to)\s+|\s*[,;]\s*|$)",
    re.IGNORECASE,
)

_IN_APP_OBJECTIVE_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+)?(?:aura[,:\s]+)?(?:please\s+)?"
    r"(?:in|on|using)\s+(?:the\s+)?([A-Za-z0-9][A-Za-z0-9 .+_-]{1,32}?)"
    r"(?:\s*[,;]\s+\S|\s+(?:click|open|find|search|play|send|navigate|scroll|inspect|fix|remove|edit|download|organi[sz]e|change|select|switch|check|draw|paint|sketch|write|type|create|make|delete|rename|move|save|export|upload|post|commit|push|run|build|close|press|hit|drag|rotate|resize|crop|zoom|copy|paste|undo|redo)\b)",
    re.IGNORECASE,
)

_TRAILING_IN_APP_RE = re.compile(
    r"\s+(?:in|on|using|inside)\s+(?:the\s+)?((?:ms\s+|microsoft\s+|adobe\s+|google\s+|visual\s+studio\s+)?[A-Za-z][A-Za-z0-9 ._-]{1,32}?)\s*[.!?]*$",
    re.IGNORECASE,
)

# Common app-name noise words that are websites/generic targets rather than desktop apps.
_NON_APP_WORDS = frozenset({
    "a", "an", "the", "this", "that", "it", "my", "website", "webpage", "site", "link", "url",
    "tab", "window", "page", "file", "folder", "video", "song", "playlist", "settings",
    "this website", "the website", "my screen", "screen", "canvas", "search", "background",
    "foreground", "browser", "app", "here", "there", "english", "memory", "notes",
})


def extract_target_app(objective: str) -> str:
    """Extract a named desktop application from an objective, or empty string."""
    raw = (objective or "").strip()
    match = _OPEN_APP_OBJECTIVE_RE.match(raw) or _IN_APP_OBJECTIVE_RE.match(raw)
    if not match:
        trail = _TRAILING_IN_APP_RE.search(raw)
        if trail:
            cand = trail.group(1).strip().strip("\"'.,!?")
            # Ignore trailing phrases like "by searching it"
            cand = re.split(r"\s+(?:by|for|to|and|with|from)\s+", cand, maxsplit=1)[0].strip()
            if cand and cand.lower() not in _NON_APP_WORDS and "://" not in cand and "." not in cand:
                return cand
        return ""
    candidate = match.group(1).strip().strip("\"'.,!?")
    if not candidate or candidate.lower() in _NON_APP_WORDS:
        return ""
    # Skip URLs so browser navigation stays flexible.
    if "://" in candidate or "." in candidate:
        return ""
    return candidate


def _window_matches_app(active_title: str, active_app: str, target_app: str) -> bool:
    """Loose check whether the foreground window matches the requested app."""
    target = (target_app or "").lower().strip()
    if not target:
        return True
    haystack = f"{active_title or ''} {active_app or ''}".lower()
    if not haystack.strip():
        return True  # unknown window info; don't falsely accuse
    tokens = [t for t in re.split(r"[^a-z0-9]+", target) if len(t) >= 3]
    if not tokens:
        return target in haystack
    return any(tok in haystack for tok in tokens)


class ButlerNarrator:
    """Speaks concise, warm, rate-limited butler updates during visual tasks."""

    def __init__(
        self,
        *,
        speak: SpeakFn | None = None,
        ui: Any = None,
        min_interval_s: float = 3.2,
    ) -> None:
        self._speak = speak
        self._ui = ui
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._last_spoken_at = 0.0
        self._last_text = ""

    def say(self, text: str, *, force: bool = False, speak_instruction: bool = True) -> None:
        """Log and optionally speak a short, redacted butler update."""
        safe = redact_sensitive_text(text, max_length=160).strip()
        if not safe:
            return
        if safe == self._last_text and not force:
            return
        now = time.monotonic()
        if not force and (now - self._last_spoken_at) < self._min_interval_s:
            return
        self._last_spoken_at = now
        self._last_text = safe

        if self._ui is not None:
            log_fn = getattr(self._ui, "write_log", None)
            if callable(log_fn):
                try:
                    log_fn(f"A.U.R.A.: {safe}")
                except Exception:
                    pass

        if self._speak is not None:
            try:
                if speak_instruction:
                    self._speak(
                        f'[VISION_STATUS] Say this briefly, naturally, and warmly in one sentence: "{safe}"'
                    )
                else:
                    self._speak(safe)
            except Exception as exc:
                LOGGER.debug("Butler narrator speak failed: %s", type(exc).__name__)


def _default_app_launcher(app_name: str, *, maximize: bool | None = None) -> str:
    """Restore/maximize an already-open minimized app first (or focus without resizing), else launch it."""
    try:
        from core.window_control import bring_app_to_front
        ok, msg = bring_app_to_front(app_name, maximize=maximize)
        if ok:
            return f"Opened {app_name}: {msg}"
    except Exception:
        pass
    from actions.open_app import open_app
    return str(open_app({"app_name": app_name}) or "")


@dataclass
class ComputerUseResult:
    """Final structured result of an autonomous A.U.R.A. Vision computer-use run."""

    ok: bool
    status: str  # "done" | "unverified" | "failed" | "ask" | "cancelled"
    summary: str
    steps_executed: int = 0
    elapsed_s: float = 0.0
    error: str = ""
    question: str = ""
    verified: bool = False
    completed_steps: list[str] = field(default_factory=list)
    session_id: str = ""

    def to_outcome(self) -> str:
        """Render as a machine-readable ``core.outcome`` line for tool callers."""
        if self.status == "done":
            return outcome.done(
                "vision_computer_use",
                steps=self.steps_executed,
                verified=self.verified,
                summary=self.summary,
            )
        if self.status == "ask":
            return outcome.ask(
                "vision_computer_use",
                self.question or self.summary,
                steps=self.steps_executed,
            )
        if self.status == "unverified":
            return outcome.unverified(
                "vision_computer_use",
                self.summary or self.error or "Completion could not be confirmed.",
                steps=self.steps_executed,
            )
        if self.status == "cancelled":
            return outcome.failed(
                "vision_computer_use",
                self.error or self.summary or "Stopped by user.",
                steps=self.steps_executed,
                cancelled=True,
            )
        return outcome.failed(
            "vision_computer_use",
            self.error or self.summary or "Computer-use task failed.",
            steps=self.steps_executed,
        )


def _default_confirm_action(action: VisionAction, reason: str) -> bool:
    """Prompt the user through A.U.R.A.'s existing ConfirmationBroker (deny-by-default)."""
    broker = get_confirmation_broker()
    if broker is None:
        return False
    safe_action = sanitize_action_for_log(
        {
            "action": action.action,
            "x": action.x,
            "y": action.y,
            "text": action.text,
            "keys": "+".join(action.keys) if action.keys else "",
            "step_label": action.step_label,
        }
    )
    risk = RiskLevel.HIGH if any(
        w in reason.lower() for w in ("delete", "command", "security", "password", "payment", "purchase")
    ) else RiskLevel.MEDIUM
    plan = ConfirmationPlan(
        action_id=f"vision.computer_use.{action.action}",
        title="Approve Desktop Action",
        summary=(
            f"A.U.R.A. Vision wants to execute '{action.action}' "
            f"({action.step_label or 'consequential step'}).\n"
            f"Reason: {reason}"
        ),
        operations=(
            f"Action: {action.action}",
            f"Details: {safe_action}",
            f"Why approval is needed: {reason}",
        ),
        risk_level=risk,
        reversible=False,
        read_only=False,
        details=(
            "Deny cancels this action safely.",
            "You can press Stop at any time to halt the entire task.",
        ),
    )
    decision = broker.request_confirmation(plan)
    return decision != ConfirmationDecision.DENY


class VisionTaskLoop:
    """Orchestrates the full universal visual computer-use task loop."""

    def __init__(
        self,
        *,
        visual_agent: GeminiVisualAgent | None = None,
        executor: VisionActionExecutor | None = None,
        privacy_manager: VisionPrivacyManager | None = None,
        session_manager: VisionSessionManager | None = None,
        capture_fn: CaptureFrameFn | None = None,
        confirm_fn: ConfirmFn | None = None,
        speak: SpeakFn | None = None,
        app_launcher: AppLauncherFn | None = None,
        sensitive_regions_fn: SensitiveRegionsFn | None = None,
        config_loader: Callable[[], dict[str, Any]] = get_vision_config,
        settle_timeout_s: float = 0.9,
        poll_interval_s: float = 0.14,
        post_action_delay_s: float = 0.10,
        narration_interval_s: float = 3.2,
    ) -> None:
        self._privacy = privacy_manager or get_privacy_manager()
        self._agent = visual_agent or GeminiVisualAgent(
            privacy_manager=self._privacy,
            config_loader=config_loader,
        )
        self._executor = executor or VisionActionExecutor()
        self._sessions = session_manager or get_vision_session_manager()
        self._custom_capture_fn = capture_fn
        self._confirm_fn: ConfirmFn = confirm_fn or _default_confirm_action
        self._speak = speak
        self._app_launcher: AppLauncherFn = app_launcher or _default_app_launcher
        self._sensitive_regions_fn: SensitiveRegionsFn | None = sensitive_regions_fn
        self._config_loader = config_loader
        self._settle_timeout_s = max(0.0, float(settle_timeout_s))
        self._poll_interval_s = max(0.05, float(poll_interval_s))
        self._post_action_delay_s = max(0.0, float(post_action_delay_s))
        self._narration_interval_s = max(0.0, float(narration_interval_s))

    def _capture_processed(
        self,
        *,
        session: VisionSession,
        capturer: DesktopCapturer | None,
        monitor_index: int = 1,
        window_title: str = "",
        crop_box: tuple[int, int, int, int] | None = None,
        for_cloud: bool = True,
    ) -> tuple[ProcessedFrame, str, str]:
        """Capture, privacy-check, visually redact, and encode one frame in RAM.

        When ``for_cloud=False`` (intermediate UI settle checks), skips the
        costly Win32 UIA control scan because the frame is only diffed locally
        and never uploaded.
        """
        cfg = self._config_loader()
        max_long_side = int(cfg.get("computer_use_max_long_side", 1280))
        jpeg_quality = int(cfg.get("computer_use_jpeg_quality", 78))

        if self._custom_capture_fn is not None:
            raw_img, meta = self._custom_capture_fn(
                monitor_index=monitor_index,
                window_title=window_title,
                cancel_event=session.cancel_event,
            )
        else:
            assert capturer is not None
            raw_img, meta = capturer.grab(
                monitor_index=monitor_index,
                window_title=window_title,
                cancel_event=session.cancel_event,
            )

        meta_dict = meta if isinstance(meta, dict) else {}
        active_title = str(meta_dict.get("active_title") or "").strip()
        active_app = str(meta_dict.get("active_app") or "").strip()

        # Hard privacy barrier BEFORE encoding or sending any frame to Gemini.
        sensitive_reason = is_sensitive_window(active_title, active_app)
        if sensitive_reason is not None:
            close_fn = getattr(raw_img, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            raise PermissionError(sensitive_reason)

        try:
            origin_x = int(meta_dict.get("origin_x", 0))
            origin_y = int(meta_dict.get("origin_y", 0))
            label = str(meta_dict.get("label", "desktop"))

            redaction_boxes: list[tuple[int, int, int, int]] = []
            if for_cloud and cfg.get("redact_sensitive_fields", True):
                if self._sensitive_regions_fn is not None:
                    redaction_boxes = list(self._sensitive_regions_fn() or [])
                elif self._custom_capture_fn is None:
                    redaction_boxes = find_sensitive_ui_regions()

            frame = process_screenshot(
                raw_img,
                max_long_side=max_long_side,
                jpeg_quality=jpeg_quality,
                max_bytes=240_000,
                crop_box=crop_box,
                origin_x=origin_x,
                origin_y=origin_y,
                source_label=label,
                keep_thumb=True,
                fast_encode=True,
                redaction_boxes=redaction_boxes,
            )
            return frame, active_title, active_app
        finally:
            close_fn = getattr(raw_img, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _emit_status(
        self,
        session: VisionSession,
        ui: Any,
        on_status: StatusCallback | None,
        **updates: Any,
    ) -> None:
        snap = session.update(**updates)
        self._sessions.notify_update(session)
        if on_status is not None:
            try:
                on_status(snap)
            except Exception:
                pass
        if ui is not None:
            upd = getattr(ui, "update_vision_session", None)
            if callable(upd):
                try:
                    upd(snap)
                except Exception:
                    pass

    def run(
        self,
        objective: str,
        *,
        max_steps: int | None = None,
        timeout_s: float | None = None,
        monitor_index: int = 1,
        window_title: str = "",
        ui: Any = None,
        speak: SpeakFn | None = None,
        on_status: StatusCallback | None = None,
        require_final_verification: bool = True,
    ) -> ComputerUseResult:
        """Execute an autonomous visual computer-use task until done/stopped/blocked."""
        clean_objective = (objective or "").strip()
        if not clean_objective:
            return ComputerUseResult(
                ok=False,
                status="failed",
                summary="",
                error="No task objective was provided.",
            )

        narrator = ButlerNarrator(
            speak=speak if speak is not None else self._speak,
            ui=ui,
            min_interval_s=self._narration_interval_s,
        )

        cfg = self._config_loader()
        if not cfg.get("computer_use_enabled", True):
            return ComputerUseResult(
                ok=False,
                status="failed",
                summary="",
                error="A.U.R.A. Vision computer use is disabled in settings.",
            )
        if not cfg.get("screen_enabled", True):
            return ComputerUseResult(
                ok=False,
                status="failed",
                summary="",
                error="Screen capture is disabled in Vision Permissions.",
            )
        if not self._privacy.is_cloud_vision_enabled():
            msg = (
                "Cloud vision is disabled in Vision Permissions. "
                "Enable Cloud Vision to use Gemini visual computer interaction; "
                "no screenshots were transmitted."
            )
            narrator.say("Cloud Vision is switched off, sir, so I won't send your screen to Gemini.", force=True)
            return ComputerUseResult(ok=False, status="failed", summary="", error=msg)

        eff_max_steps = max(1, min(60, int(max_steps if max_steps is not None else cfg.get("computer_use_max_steps", 20))))
        eff_timeout_s = max(10.0, min(900.0, float(timeout_s if timeout_s is not None else cfg.get("computer_use_timeout_s", 180.0))))

        try:
            session = self._sessions.create_session(
                clean_objective,
                max_steps=eff_max_steps,
                timeout_s=eff_timeout_s,
            )
        except SessionConflictError as exc:
            narrator.say("I'm already working on another screen task, sir — pause or stop it first.", force=True)
            return ComputerUseResult(ok=False, status="failed", summary="", error=str(exc))

        memory = TaskMemory(clean_objective)
        current_frame: ProcessedFrame | None = None
        active_title = ""
        active_app = ""
        capturer: DesktopCapturer | None = DesktopCapturer() if self._custom_capture_fn is None else None
        extra_feedback = ""
        invalid_streak = 0
        finish_rejections = 0
        wrong_app_warned = False
        target_app = extract_target_app(clean_objective)

        indicator_fn = getattr(ui, "show_vision_indicator", None) if ui is not None else None
        if callable(indicator_fn):
            try:
                indicator_fn("VISION CONTROL", True)
            except Exception:
                pass

        try:
            # Speak warmly right away so A.U.R.A. feels alive and proactive.
            if target_app:
                narrator.say(f"On it, sir — opening {target_app} and taking care of your request.", force=True)
                self._emit_status(
                    session, ui, on_status,
                    status=SessionStatus.ACTING,
                    current_action=f"Opening {target_app}",
                )
                try:
                    launch_msg = self._app_launcher(target_app)
                    if launch_msg and "opened" in launch_msg.lower():
                        memory.record_step(
                            action="open_app",
                            signature=f"open_app:{target_app.lower()}",
                            summary=f"Launched {target_app} via OS registry",
                            result=launch_msg,
                            ok=True,
                            screen_changed=True,
                            completed_label=f"Opened {target_app}",
                        )
                        extra_feedback = (
                            f"Already attempted opening '{target_app}' deterministically ({launch_msg}). "
                            "Verify the ACTIVE WINDOW header matches it before interacting inside it."
                        )
                        # Actively wait for the launched app window to appear & gain focus
                        # (up to 4.5s on real desktops) so Step 1 captures the target app
                        # instead of A.U.R.A. or the empty desktop.
                        if self._custom_capture_fn is None:
                            from core.vision.capture import get_active_window_info
                            from core.window_control import bring_app_to_front

                            wait_deadline = time.monotonic() + 4.5
                            while time.monotonic() < wait_deadline and not session.is_cancelled:
                                info = get_active_window_info()
                                if _window_matches_app(info["title"], info["app"], target_app) and info["title"]:
                                    bring_app_to_front(target_app, maximize=None)
                                    session.cancel_event.wait(0.25)
                                    break
                                ok_fg, _ = bring_app_to_front(target_app, maximize=None)
                                if ok_fg:
                                    session.cancel_event.wait(0.25)
                                    break
                                session.cancel_event.wait(0.2)
                        else:
                            session.cancel_event.wait(0.1)
                    else:
                        extra_feedback = (
                            f"Deterministic launch of '{target_app}' returned: {launch_msg}. "
                            "If it is not focused, press 'win' and type the exact app name."
                        )
                except Exception as exc:
                    LOGGER.debug("Deterministic app launch skipped: %s", type(exc).__name__)
            else:
                narrator.say("Right away, sir — let me take a look at your screen.", force=True)

            # Initial observation
            self._emit_status(
                session, ui, on_status,
                status=SessionStatus.OBSERVING,
                observing=True,
                reasoning=False,
                current_action="Observing desktop",
            )
            current_frame, active_title, active_app = self._capture_processed(
                session=session,
                capturer=capturer,
                monitor_index=monitor_index,
                window_title=window_title,
            )
            self._emit_status(session, ui, on_status, observing=False)

            while True:
                if session.is_cancelled:
                    narrator.say("Stopped, sir — hands off your screen.", force=True)
                    self._sessions.finish_session(session, SessionStatus.CANCELLED, "Stopped by user.")
                    return ComputerUseResult(
                        ok=False, status="cancelled", summary="Task stopped by user.",
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        error="Stopped by user.", completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )

                if not session.wait_if_paused():
                    if session.is_timed_out():
                        msg = f"Task timed out after {eff_timeout_s:.0f}s."
                        narrator.say("I ran out of time on that task, sir — stopping cleanly.", force=True)
                        self._sessions.finish_session(session, SessionStatus.FAILED, msg)
                        return ComputerUseResult(
                            ok=False, status="failed", summary="",
                            steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                            error=msg, completed_steps=memory.completed_steps,
                            session_id=session.session_id,
                        )
                    narrator.say("Stopped, sir — hands off your screen.", force=True)
                    self._sessions.finish_session(session, SessionStatus.CANCELLED, "Stopped by user.")
                    return ComputerUseResult(
                        ok=False, status="cancelled", summary="Task stopped by user.",
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        error="Stopped by user.", completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )

                if session.is_timed_out():
                    msg = f"Task timed out after {eff_timeout_s:.0f}s."
                    narrator.say("I ran out of time on that task, sir — stopping cleanly.", force=True)
                    self._sessions.finish_session(session, SessionStatus.FAILED, msg)
                    return ComputerUseResult(
                        ok=False, status="failed", summary="",
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        error=msg, completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )

                if memory.step_count >= eff_max_steps:
                    msg = f"Reached maximum step limit ({eff_max_steps}) without completing the task."
                    narrator.say("I hit the step limit before confirming everything was done, sir.", force=True)
                    self._sessions.finish_session(session, SessionStatus.UNVERIFIED, msg)
                    return ComputerUseResult(
                        ok=False, status="unverified", summary=msg,
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        error=msg, completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )

                # Ask Gemini for the next action based on the current RAM frame.
                self._emit_status(
                    session, ui, on_status,
                    status=SessionStatus.REASONING,
                    observing=False,
                    reasoning=True,
                    step_count=memory.step_count + 1,
                    current_action="Analyzing screen",
                )
                try:
                    decision = self._agent.decide_next_action(
                        objective=clean_objective,
                        frame=current_frame,
                        task_context=memory.to_prompt_context(),
                        step_number=memory.step_count + 1,
                        max_steps=eff_max_steps,
                        cancelled=session.is_cancelled,
                        extra_feedback=extra_feedback,
                        active_window_title=active_title or active_app,
                        target_app=target_app,
                    )
                    extra_feedback = ""
                    invalid_streak = 0
                except VisualAgentError as exc:
                    if exc.code == "INVALID_ACTION" and invalid_streak < 2:
                        invalid_streak += 1
                        extra_feedback = str(exc)
                        LOGGER.info("Retrying after invalid model action (%d/2).", invalid_streak)
                        continue
                    final_st = SessionStatus.CANCELLED if exc.code == "CANCELLED" else SessionStatus.FAILED
                    narrator.say(f"I hit a snag, sir: {exc}", force=True)
                    self._sessions.finish_session(session, final_st, str(exc))
                    return ComputerUseResult(
                        ok=False,
                        status="cancelled" if exc.code == "CANCELLED" else "failed",
                        summary="",
                        steps_executed=memory.step_count,
                        elapsed_s=round(session.elapsed_s, 2),
                        error=str(exc),
                        completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )
                finally:
                    self._emit_status(session, ui, on_status, reasoning=False)

                action = decision.action

                # Handle ask_user cleanly.
                if action.action == "ask_user":
                    question = redact_sensitive_text(action.question, max_length=360)
                    narrator.say(question, force=True)
                    self._sessions.finish_session(session, SessionStatus.AWAITING_USER, question)
                    return ComputerUseResult(
                        ok=True, status="ask", summary=question, question=question,
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        completed_steps=memory.completed_steps, session_id=session.session_id,
                    )

                # Handle finish claim with independent visual verification reusing the current frame.
                if action.action == "finish":
                    claimed_summary = redact_sensitive_text(
                        action.final_summary or action.reason or "Task completed.",
                        max_length=400,
                    )
                    if not require_final_verification:
                        narrator.say(claimed_summary, force=True)
                        self._sessions.finish_session(session, SessionStatus.UNVERIFIED, claimed_summary)
                        return ComputerUseResult(
                            ok=True, status="unverified", summary=claimed_summary,
                            steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                            verified=False, completed_steps=memory.completed_steps,
                            session_id=session.session_id,
                        )

                    self._emit_status(
                        session, ui, on_status,
                        status=SessionStatus.VERIFYING,
                        observing=False,
                        current_action="Verifying completion",
                    )
                    ver = verify_task_completion(
                        objective=clean_objective,
                        frame=current_frame,
                        memory=memory,
                        visual_agent=self._agent,
                        cancelled=session.is_cancelled,
                        active_window_title=active_title or active_app,
                    )

                    if ver.verified:
                        final_msg = ver.evidence or claimed_summary
                        narrator.say(f"All sorted, sir — {final_msg}", force=True)
                        self._sessions.finish_session(session, SessionStatus.COMPLETED, final_msg)
                        return ComputerUseResult(
                            ok=True, status="done", summary=final_msg,
                            steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                            verified=True, completed_steps=memory.completed_steps,
                            session_id=session.session_id,
                        )

                    if ver.status == "not_completed" and finish_rejections < 2 and memory.step_count < eff_max_steps:
                        finish_rejections += 1
                        extra_feedback = (
                            f"Independent check says the task is NOT yet complete: {ver.reason}. "
                            "Inspect the current screen and continue."
                        )
                        narrator.say("Hold on, sir — double-checking the screen, it doesn't look quite finished yet.")
                        memory.record_step(
                            action="finish",
                            signature=f"finish_rejected:{finish_rejections}",
                            summary="Completion check rejected",
                            result=ver.reason,
                            ok=False,
                            screen_changed=True,
                            screen_hash=current_frame.sha256,
                        )
                        continue

                    narrator.say(
                        f"I couldn't confirm the task finished cleanly, sir — {ver.reason}",
                        force=True,
                    )
                    self._sessions.finish_session(session, SessionStatus.UNVERIFIED, ver.reason)
                    return ComputerUseResult(
                        ok=False, status="unverified", summary=ver.reason or claimed_summary,
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        error=ver.reason, verified=False, completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )

                # Confirmation gate for consequential / irreversible actions.
                if action.requires_confirmation:
                    narrator.say(
                        f"Before I proceed with {action.step_label or action.action}, I'll need your go-ahead, sir.",
                        force=True,
                    )
                    self._emit_status(
                        session, ui, on_status,
                        status=SessionStatus.AWAITING_APPROVAL,
                        awaiting_approval=True,
                        current_action=f"Awaiting approval: {action.step_label or action.action}",
                    )
                    approved = self._confirm_fn(
                        action,
                        action.confirmation_reason or "Consequential desktop action.",
                    )
                    self._emit_status(session, ui, on_status, awaiting_approval=False)
                    if not approved or session.is_cancelled:
                        msg = (
                            "Stopped by user."
                            if session.is_cancelled
                            else f"User denied confirmation for '{action.action}' ({action.confirmation_reason})."
                        )
                        st = SessionStatus.CANCELLED if session.is_cancelled else SessionStatus.AWAITING_USER
                        narrator.say("Understood, sir — I won't touch that." if st == SessionStatus.AWAITING_USER else "Stopped, sir.", force=True)
                        self._sessions.finish_session(session, st, msg)
                        return ComputerUseResult(
                            ok=False,
                            status="cancelled" if session.is_cancelled else "ask",
                            summary=msg,
                            question=msg if st == SessionStatus.AWAITING_USER else "",
                            error=msg,
                            steps_executed=memory.step_count,
                            elapsed_s=round(session.elapsed_s, 2),
                            completed_steps=memory.completed_steps,
                            session_id=session.session_id,
                        )

                if session.is_cancelled:
                    narrator.say("Stopped, sir — hands off your screen.", force=True)
                    self._sessions.finish_session(session, SessionStatus.CANCELLED, "Stopped by user.")
                    return ComputerUseResult(
                        ok=False, status="cancelled", summary="Task stopped by user.",
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        error="Stopped by user.", completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )

                # Pure re-observation without touching mouse/keyboard.
                if action.action == "screenshot":
                    next_frame, active_title, active_app = self._capture_processed(
                        session=session,
                        capturer=capturer,
                        monitor_index=monitor_index,
                        window_title=window_title,
                    )
                    if current_frame is not None:
                        current_frame.release()
                    current_frame = next_frame
                    memory.record_step(
                        action="screenshot",
                        signature="screenshot",
                        summary="Refreshed screen",
                        result="ok",
                        ok=True,
                        screen_changed=False,
                        screen_hash=current_frame.sha256,
                    )
                    continue

                # Speak a short proactive butler update when available (throttled).
                label = action.step_label or action.action
                spoken_line = action.say or (
                    f"{label}, sir." if action.step_label else ""
                )
                if spoken_line and action.action not in {"wait"}:
                    narrator.say(spoken_line)

                # Execute the action locally.
                self._emit_status(
                    session, ui, on_status,
                    status=SessionStatus.ACTING,
                    current_action=label,
                )
                exec_res: ActionExecutionResult = self._executor.execute(
                    action, cancel_event=session.cancel_event
                )

                if exec_res.cancelled:
                    msg = exec_res.error or "Stopped by user."
                    narrator.say("Stopped immediately, sir.", force=True)
                    self._sessions.finish_session(session, SessionStatus.CANCELLED, msg)
                    return ComputerUseResult(
                        ok=False, status="cancelled", summary=msg,
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        error=msg, completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )

                if self._post_action_delay_s > 0 and exec_res.ok:
                    session.cancel_event.wait(self._post_action_delay_s)

                self._emit_status(
                    session, ui, on_status,
                    status=SessionStatus.OBSERVING,
                    observing=True,
                    current_action="Observing UI change",
                )
                latest_meta = {"title": active_title, "app": active_app}

                def _cap_step(_meta: dict[str, str] = latest_meta) -> ProcessedFrame:
                    fr, t, a = self._capture_processed(
                        session=session,
                        capturer=capturer,
                        monitor_index=monitor_index,
                        window_title=window_title,
                        for_cloud=False,
                    )
                    _meta["title"] = t
                    _meta["app"] = a
                    return fr

                if self._settle_timeout_s > 0 and exec_res.ok and action.action not in {"wait", "move"}:
                    settled = wait_for_screen_stable(
                        _cap_step,
                        timeout_s=self._settle_timeout_s,
                        poll_interval_s=self._poll_interval_s,
                        cancel_event=session.cancel_event,
                    )
                    # Re-apply cloud redaction once on the settled frame only when real
                    # UIA scanning is enabled.
                    if self._custom_capture_fn is None and cfg.get("redact_sensitive_fields", True):
                        settled.release()
                        next_frame, active_title, active_app = self._capture_processed(
                            session=session,
                            capturer=capturer,
                            monitor_index=monitor_index,
                            window_title=window_title,
                            for_cloud=True,
                        )
                    else:
                        next_frame = settled
                        active_title = latest_meta["title"]
                        active_app = latest_meta["app"]
                else:
                    next_frame, active_title, active_app = self._capture_processed(
                        session=session,
                        capturer=capturer,
                        monitor_index=monitor_index,
                        window_title=window_title,
                        for_cloud=True,
                    )

                act_ver = verify_action_effect(current_frame, next_frame, action, exec_res)
                if current_frame is not None:
                    current_frame.release()
                current_frame = next_frame
                self._emit_status(session, ui, on_status, observing=False)

                # Detect wrong-app launch (e.g. WhatsApp opened instead of Spotify).
                if (
                    target_app
                    and active_title
                    and not _window_matches_app(active_title, active_app, target_app)
                    and "search" not in active_title.lower()
                    and action.action in {"click", "double_click", "keypress"}
                ):
                    if self._custom_capture_fn is None:
                        try:
                            from core.window_control import bring_app_to_front
                            ok_refocus, _ = bring_app_to_front(target_app, maximize=None)
                            if ok_refocus:
                                session.cancel_event.wait(0.2)
                        except Exception:
                            pass
                    extra_feedback = (
                        f"WRONG APP DETECTED: The active window is '{active_title}', not '{target_app}'. "
                        f"Do NOT interact inside '{active_title}'. Press 'win', type '{target_app}', "
                        "check the Start menu highlight, and press 'enter' to switch to the right app."
                    )
                    if not wrong_app_warned:
                        wrong_app_warned = True
                        narrator.say(
                            f"Excuse me, sir — {active_title[:32]} opened instead of {target_app}. Let me switch to the right app.",
                            force=True,
                        )
                else:
                    wrong_app_warned = False

                memory.record_step(
                    action=action.action,
                    signature=action.target_signature(),
                    summary=exec_res.summary or label,
                    result=act_ver.note if exec_res.ok else exec_res.error,
                    ok=exec_res.ok,
                    screen_changed=act_ver.screen_changed,
                    change_ratio=act_ver.change_ratio,
                    screen_hash=current_frame.sha256,
                    completed_label=action.step_label if (exec_res.ok and act_ver.screen_changed) else "",
                )

                stall = memory.stall_reason()
                if stall:
                    narrator.say(f"I paused myself because I wasn't making progress, sir — {stall}", force=True)
                    self._sessions.finish_session(session, SessionStatus.FAILED, stall)
                    return ComputerUseResult(
                        ok=False, status="failed", summary="",
                        steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                        error=stall, completed_steps=memory.completed_steps,
                        session_id=session.session_id,
                    )

        except PermissionError as exc:
            # Raised by hard sensitive-window blocking (password manager, bank, .env, UAC).
            msg = str(exc)
            narrator.say(
                "I've paused here for your privacy, sir — there's a sensitive window open, so I won't send your screen to Gemini. Please take it from here.",
                force=True,
            )
            self._sessions.finish_session(session, SessionStatus.AWAITING_USER, msg)
            return ComputerUseResult(
                ok=True, status="ask", summary=msg, question=msg,
                steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                completed_steps=memory.completed_steps, session_id=session.session_id,
            )
        except CaptureCancelledError as exc:
            narrator.say("Stopped, sir.", force=True)
            self._sessions.finish_session(session, SessionStatus.CANCELLED, str(exc))
            return ComputerUseResult(
                ok=False, status="cancelled", summary="Task cancelled.",
                steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                error=str(exc), completed_steps=memory.completed_steps,
                session_id=session.session_id,
            )
        except Exception as exc:
            LOGGER.exception("VisionTaskLoop failed unexpectedly: %s", type(exc).__name__)
            msg = f"Visual computer use failed ({type(exc).__name__}): {exc}"
            narrator.say("Something went wrong on my end, sir — I've stopped cleanly.", force=True)
            self._sessions.finish_session(session, SessionStatus.FAILED, msg)
            return ComputerUseResult(
                ok=False, status="failed", summary="",
                steps_executed=memory.step_count, elapsed_s=round(session.elapsed_s, 2),
                error=msg, completed_steps=memory.completed_steps,
                session_id=session.session_id,
            )
        finally:
            if current_frame is not None:
                current_frame.release()
                current_frame = None
            if capturer is not None:
                capturer.close()
            memory.clear()
            if callable(indicator_fn):
                try:
                    indicator_fn("VISION CONTROL", False)
                except Exception:
                    pass
