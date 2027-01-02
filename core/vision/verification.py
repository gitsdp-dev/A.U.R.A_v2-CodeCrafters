"""Independent post-action and task-completion verification for A.U.R.A. Vision.

Two verification layers:
1. **Local pixel-diff verification (zero API cost):** Checks after every
   interactive mouse/keyboard action whether the visible screen actually changed.
   Catches dead clicks, unfocused fields, and stalled UI transitions immediately.
2. **Independent final visual verification:** When the agent claims ``finish``,
   performs a separate verification query against a fresh screenshot instead of
   trusting the model's own claim. If verification cannot run (cloud vision off,
   quota exhausted, error), returns ``status="unverified"`` honestly.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from core.vision.action_executor import ActionExecutionResult
from core.vision.action_validator import VisionAction
from core.vision.image_processor import ProcessedFrame, compute_frame_diff
from core.vision.task_memory import TaskMemory
from core.vision.visual_agent import GeminiVisualAgent, VisualAgentError

LOGGER = logging.getLogger(__name__)

# Actions that should normally produce a visible UI transition.
_INTERACTIVE_ACTIONS = frozenset({
    "click",
    "double_click",
    "right_click",
    "drag",
    "type",
    "keypress",
    "scroll",
    "batch",
})


@dataclass(frozen=True)
class ActionVerification:
    """Outcome of verifying a single executed action via local frame diff."""

    ok: bool
    screen_changed: bool
    change_ratio: float
    note: str
    bbox: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class CompletionVerification:
    """Outcome of independent final-result verification."""

    status: str  # "verified" | "not_completed" | "unverified"
    verified: bool
    confidence: float
    evidence: str
    reason: str
    model: str = ""


def verify_action_effect(
    before_frame: ProcessedFrame | None,
    after_frame: ProcessedFrame | None,
    action: VisionAction,
    exec_result: ActionExecutionResult,
    *,
    change_threshold: float = 0.0025,
) -> ActionVerification:
    """Verify locally whether an executed action caused a visible UI transition."""
    if not exec_result.ok:
        return ActionVerification(
            ok=False,
            screen_changed=False,
            change_ratio=0.0,
            note=exec_result.error or "Action execution failed.",
        )

    if action.action not in _INTERACTIVE_ACTIONS:
        return ActionVerification(
            ok=True,
            screen_changed=False,
            change_ratio=0.0,
            note="Non-interactive action completed.",
        )

    if before_frame is None or after_frame is None:
        return ActionVerification(
            ok=True,
            screen_changed=True,
            change_ratio=0.0,
            note="Frame comparison unavailable; proceeding with fresh observation.",
        )

    diff = compute_frame_diff(before_frame, after_frame)
    changed = diff.has_meaningful_change(threshold=change_threshold)
    note = (
        f"UI changed ({diff.change_ratio * 100:.1f}% of pixels)"
        if changed
        else f"No significant UI change ({diff.change_ratio * 100:.2f}%)"
    )
    return ActionVerification(
        ok=True,
        screen_changed=changed,
        change_ratio=diff.change_ratio,
        note=note,
        bbox=diff.bbox,
    )


def verify_task_completion(
    *,
    objective: str,
    frame: ProcessedFrame,
    memory: TaskMemory,
    visual_agent: GeminiVisualAgent,
    cancelled: bool = False,
    min_confidence: float = 0.55,
    active_window_title: str = "",
) -> CompletionVerification:
    """Independently verify that the user's objective is actually achieved."""
    if cancelled:
        return CompletionVerification(
            status="unverified",
            verified=False,
            confidence=0.0,
            evidence="",
            reason="Verification skipped because the session was cancelled.",
        )

    try:
        raw: dict[str, Any] = visual_agent.verify_completion(
            objective=objective,
            frame=frame,
            task_context=memory.to_prompt_context(max_lines=6),
            cancelled=cancelled,
            active_window_title=active_window_title,
        )
    except VisualAgentError as exc:
        LOGGER.info("Final verification could not complete (%s)", exc.code)
        return CompletionVerification(
            status="unverified",
            verified=False,
            confidence=0.0,
            evidence="",
            reason=f"Could not independently verify completion: {exc}",
        )
    except Exception as exc:
        LOGGER.warning("Unexpected verification error: %s", type(exc).__name__)
        return CompletionVerification(
            status="unverified",
            verified=False,
            confidence=0.0,
            evidence="",
            reason=f"Verification failed unexpectedly ({type(exc).__name__}).",
        )

    is_verified = bool(raw.get("verified", False))
    conf = float(raw.get("confidence", 0.0) or 0.0)
    evidence = str(raw.get("evidence") or "")
    reason = str(raw.get("reason") or "")
    model = str(raw.get("model") or "")

    if is_verified and conf >= min_confidence:
        return CompletionVerification(
            status="verified",
            verified=True,
            confidence=conf,
            evidence=evidence,
            reason=reason or "Objective confirmed visible on screen.",
            model=model,
        )
    if not is_verified:
        return CompletionVerification(
            status="not_completed",
            verified=False,
            confidence=conf,
            evidence=evidence,
            reason=reason or "Fresh screen check shows the objective is not yet complete.",
            model=model,
        )
    return CompletionVerification(
        status="unverified",
        verified=False,
        confidence=conf,
        evidence=evidence,
        reason=(
            reason
            or f"Verification confidence ({conf:.2f}) below threshold ({min_confidence:.2f})."
        ),
        model=model,
    )
