"""TaskController: provider-independent Observe -> Plan -> Act -> Wait -> Verify -> Recover."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from core import outcome
from core.confirm import request as request_confirmation
from core.screen_intelligence.execution import ActionExecutor, BrowserExecutor, DesktopExecutor, InputArbiter
from core.screen_intelligence.models import (
    ActionResult,
    ControlMode,
    ResolutionSource,
    StepStatus,
    TargetCandidate,
    TaskState,
    TaskStep,
    UIElement,
    UISnapshot,
    VerificationResult,
)
from core.screen_intelligence.perception import (
    AccessibilityBackend,
    DOMInspector,
    ScreenCaptureService,
    get_accessibility_backend,
)
from core.screen_intelligence.reasoning import (
    ConfidenceAssessment,
    ConfidenceEngine,
    RecoveryEngine,
    TargetResolver,
    TaskPlanner,
)
from core.screen_intelligence.screen_settings import get_settings
from core.screen_intelligence.verification import (
    ActionVerifier,
    CompletionChecker,
    StateVerifier,
)
from screen_agent.safety import (
    app_context_allowed,
    is_confidential_context,
    is_risky_command,
    is_terminal_app,
)

_SENSITIVE_ACTION_RE = re.compile(
    r"\b(delete|remove|erase|send|submit|pay|purchase|checkout|buy|transfer|reset|uninstall|format|shutdown|restart)\b",
    re.IGNORECASE,
)
_SECRET_FIELD_RE = re.compile(
    r"\b(password|passcode|pin|otp|token|secret|api[_\s-]?key|cvv|ssn)\b",
    re.IGNORECASE,
)


class TaskController:
    """Central coordinator for accurate, non-intrusive, verified screen control."""

    def __init__(
        self,
        *,
        accessibility: AccessibilityBackend | None = None,
        dom_inspector: DOMInspector | None = None,
        capture_service: ScreenCaptureService | None = None,
        browser: BrowserExecutor | None = None,
        desktop: DesktopExecutor | None = None,
        arbiter: InputArbiter | None = None,
        planner: TaskPlanner | None = None,
        recorder: Any = None,
        optimizer: Any = None,
        ui: Any = None,
        speak: Any = None,
    ) -> None:
        settings = get_settings()
        self.ui = ui
        self.speak = speak
        self.accessibility = accessibility or get_accessibility_backend()
        self.dom_inspector = dom_inspector or DOMInspector()
        self.capture = capture_service or ScreenCaptureService()
        self.browser = browser or BrowserExecutor()
        self.desktop = desktop or DesktopExecutor()
        self.arbiter = arbiter or InputArbiter(mode=ControlMode(settings["mode"]), ui=ui)
        self.executor = ActionExecutor(
            browser=self.browser,
            desktop=self.desktop,
            arbiter=self.arbiter,
        )
        self.confidence = ConfidenceEngine(threshold=settings["confidence_threshold"])
        self.planner = planner or TaskPlanner()
        self.recovery = RecoveryEngine()
        self.state_verifier = StateVerifier()
        self.action_verifier = ActionVerifier(self.state_verifier)
        self.completion_checker = CompletionChecker()
        self.recorder = recorder
        self.optimizer = optimizer

        self._lock = threading.RLock()
        self._epoch: int = 0
        self._current_snapshot: UISnapshot | None = None
        self._refs_valid: bool = False
        self._active_target_mode: str = "auto"  # browser | desktop | auto
        self._active_window_title: str = ""
        self._ocr_engine: Any = None
        self._visual_grounder: Any = None
        self._audit_path = Path.cwd() / "logs" / "screen_intelligence_audit.jsonl"

    def _get_ocr_engine(self) -> Any:
        settings = get_settings()
        if not settings.get("enable_ocr_fallback", False):
            return None
        if self._ocr_engine is None:
            from core.screen_intelligence.perception.ocr_engine import OCREngine

            self._ocr_engine = OCREngine()
        return self._ocr_engine

    def _get_visual_grounder(self) -> Any:
        settings = get_settings()
        if not settings.get("enable_visual_grounding", False):
            return None
        if self._visual_grounder is None:
            from core.screen_intelligence.perception.visual_grounding import VisualGrounder

            self._visual_grounder = VisualGrounder()
        return self._visual_grounder

    def _audit(self, event: str, payload: dict[str, Any]) -> None:
        settings = get_settings()
        if not settings.get("audit_log_enabled", True):
            return
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            entry = {"ts": time.time(), "event": event, **payload}
            with self._audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def invalidate_refs(self, reason: str = "ui_changed") -> None:
        """Invalidate all current element_id bindings so stale refs can never be clicked."""
        with self._lock:
            self._refs_valid = False
            self._audit("refs_invalidated", {"epoch": self._epoch, "reason": reason})

    def _require_fresh_element(self, element_id: str) -> tuple[UIElement | None, str]:
        with self._lock:
            if not self._refs_valid or self._current_snapshot is None:
                return None, "Element references are stale or missing; call observe() first."
            el = self._current_snapshot.get_element(element_id)
            if el is None:
                return (
                    None,
                    f"Element '{element_id}' is not in the current observation (epoch={self._epoch}); call observe() first.",
                )
            return el, ""

    @staticmethod
    def _is_sensitive_target(element: UIElement, action: str) -> bool:
        haystack = f"{action} {element.name} {element.value} {element.role}"
        return bool(_SENSITIVE_ACTION_RE.search(haystack))

    @staticmethod
    def _is_secret_field(element: UIElement) -> bool:
        if element.role.casefold() in {"password", "passwordbox", "securetext"}:
            return True
        haystack = f"{element.name} {element.automation_id} {element.selector}"
        return bool(_SECRET_FIELD_RE.search(haystack))

    # ── Structured Tools exposed to AI engines ────────────────────────────────

    def observe(
        self,
        *,
        target: str = "auto",
        window_title: str = "",
        url: str = "",
    ) -> UISnapshot:
        """Capture a fresh compact UISnapshot and bind new element_id refs."""
        with self._lock:
            self._epoch += 1
            epoch = self._epoch
            mode = (target or self._active_target_mode or "auto").strip().lower()

            if url:
                nav_res = self.browser.navigate(url)
                if not nav_res.ok:
                    snap = UISnapshot(
                        snapshot_id=f"err_{epoch}",
                        epoch=epoch,
                        source=ResolutionSource.DOM,
                        metadata={"error": nav_res.error},
                    )
                    self._current_snapshot = snap
                    self._refs_valid = True
                    return snap
                mode = "browser"

            if mode == "browser" or (mode == "auto" and self.browser.is_open and not window_title):
                snap = self.dom_inspector.inspect_page(self.browser.current_page, epoch=epoch)
                self._active_target_mode = "browser"
            else:
                if window_title:
                    self._active_window_title = window_title
                snap = self.accessibility.snapshot(
                    epoch=epoch,
                    window_title=self._active_window_title,
                )
                self._active_target_mode = "desktop"

            settings = get_settings()
            if snap.app_name or snap.window_title:
                allowed, deny_reason = app_context_allowed(
                    snap.app_name or snap.window_title,
                    snap.window_title,
                    settings.get("allow_apps", []),
                    settings.get("deny_apps", []),
                )
                if not allowed:
                    snap = UISnapshot(
                        snapshot_id=f"blocked_{epoch}",
                        epoch=epoch,
                        source=snap.source,
                        app_name=snap.app_name,
                        window_title=snap.window_title,
                        window_handle=snap.window_handle,
                        url=snap.url,
                        metadata={"error": deny_reason, "blocked": True},
                    )
            self._current_snapshot = snap
            self._refs_valid = not bool(snap.metadata.get("blocked"))
            self._audit(
                "observe",
                {
                    "epoch": epoch,
                    "source": snap.source.value,
                    "app": snap.app_name,
                    "title": snap.window_title,
                    "url": snap.url,
                    "elements": len(snap.elements),
                },
            )
            return snap

    def find_element(self, description: str, *, role_hint: str = "") -> ConfidenceAssessment:
        """Locate a UI element in the latest observation using structured-first resolution."""
        with self._lock:
            if self._current_snapshot is None or not self._refs_valid:
                snap = self.observe()
            else:
                snap = self._current_snapshot

            screenshot_png: bytes | None = None
            ocr = self._get_ocr_engine()
            vis = self._get_visual_grounder()
            if (ocr is not None or vis is not None) and snap.window_handle:
                frame = self.capture.capture_window(snap.window_handle)
                if frame is not None and frame.png_bytes:
                    screenshot_png = frame.png_bytes

            strategy_order = ("structured", "ocr", "visual")
            if self.optimizer is not None and snap.app_name:
                strategy_order = self.optimizer.preferred_strategies(snap.app_name)

            resolver = TargetResolver(
                confidence=self.confidence,
                ocr_engine=ocr,
                visual_grounder=vis,
            )
            return resolver.resolve(
                description,
                snap,
                role_hint=role_hint,
                screenshot_png=screenshot_png,
                strategy_order=strategy_order,
            )

    def click_element(self, element_id: str, *, confirmed: bool = False) -> str:
        """Click a fresh element_id after safety gating, then invalidate refs."""
        el, err = self._require_fresh_element(element_id)
        if el is None:
            return outcome.failed("click_element", err)

        if not confirmed and self._is_sensitive_target(el, "click"):
            return request_confirmation(
                f"screen_click_{el.ref_id}",
                f"Confirm click on '{el.name}'",
                f"Click {el.role} '{el.name}'",
                lambda eid=element_id: self.click_element(eid, confirmed=True),
                show_hud=False,
                speak=self.speak,
                risk_level="high",
            )

        res = self.executor.click(el)
        self._audit(
            "click_element",
            {"ref_id": element_id, "name": el.name, "ok": res.ok, "channel": res.channel},
        )
        if res.paused_for_user:
            return outcome.ask("click_element", res.error or "User is active; paused physical input.")
        if not res.ok:
            return outcome.failed("click_element", res.error or "Click failed.", channel=res.channel)

        self.invalidate_refs("after_click")
        return outcome.done("click_element", element=el.name, channel=res.channel)

    def type_text(
        self,
        text: str,
        *,
        element_id: str = "",
        clear_first: bool = True,
        confirmed: bool = False,
    ) -> str:
        """Type text into a verified, non-secret target element."""
        if not element_id:
            with self._lock:
                if not self._refs_valid or self._current_snapshot is None:
                    return outcome.failed("type_text", "No active observation; call observe() first.")
                focused = next(
                    (e for e in self._current_snapshot.elements if "focused" in e.state),
                    None,
                )
                if focused is None:
                    return outcome.failed(
                        "type_text",
                        "No verified focused control; pass an explicit element_id from observe().",
                    )
                el = focused
        else:
            el, err = self._require_fresh_element(element_id)
            if el is None:
                return outcome.failed("type_text", err)

        if self._is_secret_field(el):
            return outcome.failed(
                "type_text",
                "Refused to type into a password/secret field automatically.",
            )

        with self._lock:
            snap_app = self._current_snapshot.app_name if self._current_snapshot else ""
            snap_title = self._current_snapshot.window_title if self._current_snapshot else ""

        if not confirmed and (
            is_risky_command(text)
            or (is_terminal_app(snap_app, snap_title) and text.strip())
            or is_confidential_context(text)
        ):
            reason = (
                "Executing a risky system command"
                if is_risky_command(text)
                else "Running a terminal command"
                if is_terminal_app(snap_app, snap_title)
                else "Entering potentially confidential data"
            )
            return request_confirmation(
                f"screen_type_{el.ref_id}",
                f"Confirm: {reason}",
                f"{snap_app or snap_title} → {el.name}",
                lambda eid=el.ref_id, t=text, cf=clear_first: self.type_text(
                    t, element_id=eid, clear_first=cf, confirmed=True
                ),
                show_hud=False,
                speak=self.speak,
                risk_level="high",
            )

        res = self.executor.type_text(el, text, clear_first=clear_first)
        self._audit(
            "type_text",
            {"ref_id": el.ref_id, "name": el.name, "ok": res.ok, "channel": res.channel, "chars": len(text)},
        )
        if res.paused_for_user:
            return outcome.ask("type_text", res.error or "Paused for user idle.")
        if not res.ok:
            return outcome.failed("type_text", res.error or "Type failed.", channel=res.channel)

        self.invalidate_refs("after_type")
        return outcome.done("type_text", element=el.name, channel=res.channel)

    def press_key(self, key: str) -> str:
        """Press a key or shortcut on the active target surface."""
        with self._lock:
            source = (
                self._current_snapshot.source
                if self._current_snapshot is not None
                else ResolutionSource.UIA
            )
        res = self.executor.press_key(key, target_source=source)
        self._audit("press_key", {"key": key, "ok": res.ok, "channel": res.channel})
        if res.paused_for_user:
            return outcome.ask("press_key", res.error or "Paused for user.")
        if not res.ok:
            return outcome.failed("press_key", res.error or "Key press failed.")
        self.invalidate_refs("after_key")
        return outcome.done("press_key", key=key, channel=res.channel)

    def scroll(self, direction: str, amount: int = 3, *, element_id: str = "") -> str:
        """Scroll the active page or specified container."""
        el: UIElement | None = None
        if element_id:
            el, err = self._require_fresh_element(element_id)
            if el is None:
                return outcome.failed("scroll", err)
        with self._lock:
            source = (
                el.source
                if el is not None
                else (
                    self._current_snapshot.source
                    if self._current_snapshot is not None
                    else ResolutionSource.UIA
                )
            )
        res = self.executor.scroll(direction, amount, element=el, target_source=source)
        self._audit("scroll", {"direction": direction, "amount": amount, "ok": res.ok})
        if res.paused_for_user:
            return outcome.ask("scroll", res.error or "Paused for user.")
        if not res.ok:
            return outcome.failed("scroll", res.error or "Scroll failed.")
        self.invalidate_refs("after_scroll")
        return outcome.done("scroll", direction=direction, channel=res.channel)

    def wait_for_state(self, condition: dict[str, Any], *, timeout: float = 10.0) -> str:
        """Wait for a state-checkable condition without arbitrary sleeps."""
        deadline = time.monotonic() + max(0.2, min(60.0, float(timeout)))
        prev_fp = self._current_snapshot.fingerprint if self._current_snapshot else ""
        last_reason = "Condition not met before timeout."
        while time.monotonic() < deadline:
            snap = self.observe()
            ver = self.state_verifier.check(condition, snap, previous_fingerprint=prev_fp)
            if ver.verified:
                return outcome.done("wait_for_state", evidence=ver.evidence, reason=ver.reason)
            last_reason = ver.reason
            time.sleep(0.25)
        return outcome.failed("wait_for_state", last_reason)

    def verify_state(self, expected_state: dict[str, Any]) -> str:
        """Verify an expected state against a fresh observation or the filesystem."""
        prev_fp = self._current_snapshot.fingerprint if self._current_snapshot else ""
        snap = self.observe()
        ver = self.state_verifier.check(expected_state, snap, previous_fingerprint=prev_fp)
        if ver.verified:
            return outcome.done("verify_state", evidence=ver.evidence, reason=ver.reason)
        return outcome.failed("verify_state", ver.reason, evidence=ver.evidence)

    # ── Multi-step persistent loop ────────────────────────────────────────────

    def run_plan(self, goal: str, steps: list[TaskStep]) -> tuple[TaskState, VerificationResult]:
        """Execute a multi-step plan with checkpoints, verification, and recovery."""
        settings = get_settings()
        state = self.planner.create_task(
            goal,
            steps,
            mode=ControlMode(settings["mode"]),
            max_retries=settings["max_retries_per_step"],
        )
        self.arbiter.start_emergency_hotkey()
        same_fp_count = 0
        last_fp = ""

        try:
            while state.current_step_index < len(state.steps):
                if self.arbiter.emergency_stop.is_set():
                    state.status = "aborted"
                    state.failure_reasons.append("Emergency stop triggered.")
                    self.planner.save_checkpoint(state)
                    break

                step = state.steps[state.current_step_index]
                step.status = StepStatus.IN_PROGRESS
                before_snap = self.observe(
                    url=step.text if step.action_type == "navigate" else "",
                )
                if before_snap.fingerprint == last_fp:
                    same_fp_count += 1
                else:
                    same_fp_count = 0
                last_fp = before_snap.fingerprint

                res_str = self._execute_plan_step(step, before_snap)
                if res_str.startswith("status=ask"):
                    step.status = StepStatus.PAUSED
                    state.status = "paused"
                    state.user_interruptions += 1
                    self.planner.save_checkpoint(state)
                    break

                after_snap = self.observe()
                ver = self.action_verifier.verify_action(
                    before=before_snap,
                    after=after_snap,
                    expected_state=step.expected_state or None,
                )
                if ver.verified or (step.action_type == "navigate" and res_str.startswith("status=done")):
                    step.status = StepStatus.VERIFIED
                    step.verified = True
                    step.evidence = ver.evidence or res_str
                    state.current_step_index += 1
                    self.planner.save_checkpoint(state)
                    continue

                # Failure path: diagnose and recover without blind repetition
                step.retries += 1
                state.retry_count += 1
                step.failure_reasons.append(ver.reason)
                decision = self.recovery.diagnose(
                    previous=before_snap,
                    current=after_snap,
                    consecutive_same_fingerprint=same_fp_count,
                    last_error=ver.reason,
                    attempted_strategies=[step.strategy_used] if step.strategy_used else [],
                )
                if decision.unexpected_popup:
                    dismiss_id = self.recovery.find_popup_dismiss_element(after_snap)
                    if dismiss_id:
                        self.click_element(dismiss_id)
                elif decision.strategy == "scroll_and_reobserve":
                    self.scroll("down", 3)

                if step.retries >= state.max_retries:
                    step.status = StepStatus.FAILED
                    state.status = "failed"
                    state.failure_reasons.append(f"Step '{step.description}' failed: {ver.reason}")
                    self.planner.save_checkpoint(state)
                    break
                self.planner.save_checkpoint(state)

            final_ver = self.completion_checker.check_task(state)
            if final_ver.verified:
                state.status = "completed"
                self.planner.save_checkpoint(state)
            if self.recorder is not None and settings.get("enable_learning", True):
                self.recorder.record_task(state, final_ver)
            return state, final_ver
        finally:
            self.arbiter.stop_emergency_hotkey()

    def _execute_plan_step(self, step: TaskStep, snap: UISnapshot) -> str:
        act = step.action_type.lower()
        if act == "navigate":
            return outcome.done("navigate", url=snap.url) if snap.url else outcome.failed("navigate", "Navigation failed.")
        if act == "verify_file":
            return self.verify_state({"file_exists": step.target_query or step.text})
        if act in ("click", "type"):
            assessment = self.find_element(step.target_query)
            if not assessment.auto_execute or assessment.candidate is None:
                return outcome.failed("find_element", assessment.reason)
            eid = assessment.candidate.element.ref_id
            step.strategy_used = assessment.candidate.source.value
            if act == "click":
                return self.click_element(eid)
            return self.type_text(step.text, element_id=eid)
        if act == "key":
            return self.press_key(step.text)
        if act == "scroll":
            return self.scroll(step.target_query or "down")
        if act == "wait":
            return self.wait_for_state(step.expected_state)
        return outcome.failed("plan_step", f"Unsupported step action: {step.action_type}")
