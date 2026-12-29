"""Temporary, RAM-only task memory for autonomous visual computer-use sessions.

Guarantees:
- Never stores raw screenshots or image bytes.
- Redacts sensitive text before storing step summaries or results.
- Uses a bounded rolling context window to keep Gemini payloads compact.
- Detects loops (repeated actions), consecutive failures, and no-progress streaks.
- Cleared completely when a task ends, fails, or is cancelled.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from core.vision.privacy_manager import redact_sensitive_text


@dataclass(frozen=True)
class TaskStepRecord:
    """Compact, non-image record of a single executed step."""

    step: int
    action: str
    signature: str
    summary: str
    result: str
    ok: bool
    screen_changed: bool
    change_ratio: float
    screen_hash: str
    timestamp: float = field(default_factory=time.monotonic)

    def to_compact_line(self) -> str:
        status = "ok" if self.ok else "fail"
        chg = "changed" if self.screen_changed else "no_change"
        return (
            f"Step {self.step}: {self.action} ({self.summary}) -> "
            f"{status}, {chg} ({self.result})"
        )


class TaskMemory:
    """Bounded, ephemeral state for one autonomous computer-use task."""

    def __init__(
        self,
        objective: str,
        *,
        max_history: int = 10,
        max_repeated_actions: int = 3,
        max_consecutive_failures: int = 3,
        max_no_change_steps: int = 4,
    ) -> None:
        self.objective = redact_sensitive_text(objective, max_length=500)
        self.current_step: str = "Observing screen"
        self.status: str = "running"
        self.step_count: int = 0
        self.last_action: str = ""
        self.last_result: str = ""
        self._max_history = max(1, int(max_history))
        self._max_repeated_actions = max(2, int(max_repeated_actions))
        self._max_consecutive_failures = max(1, int(max_consecutive_failures))
        self._max_no_change_steps = max(2, int(max_no_change_steps))
        self._history: deque[TaskStepRecord] = deque(maxlen=self._max_history)
        self._recent_signatures: deque[str] = deque(maxlen=12)
        self._completed_steps: list[str] = []
        self._consecutive_failures: int = 0
        self._consecutive_no_change: int = 0
        self._created_at: float = time.monotonic()

    def record_step(
        self,
        *,
        action: str,
        signature: str,
        summary: str,
        result: str,
        ok: bool,
        screen_changed: bool = True,
        change_ratio: float = 0.0,
        screen_hash: str = "",
        completed_label: str = "",
    ) -> TaskStepRecord:
        self.step_count += 1
        safe_summary = redact_sensitive_text(summary, max_length=120)
        safe_result = redact_sensitive_text(result, max_length=140)
        rec = TaskStepRecord(
            step=self.step_count,
            action=action,
            signature=signature,
            summary=safe_summary,
            result=safe_result,
            ok=ok,
            screen_changed=screen_changed,
            change_ratio=float(change_ratio),
            screen_hash=screen_hash[:16] if screen_hash else "",
        )
        self._history.append(rec)
        self._recent_signatures.append(signature)
        self.last_action = f"{action}: {safe_summary}" if safe_summary else action
        self.last_result = "success" if ok else f"failed ({safe_result})"

        if ok:
            self._consecutive_failures = 0
            if completed_label:
                self._completed_steps.append(redact_sensitive_text(completed_label, max_length=100))
                if len(self._completed_steps) > 15:
                    self._completed_steps = self._completed_steps[-15:]
        else:
            self._consecutive_failures += 1

        if action in {"wait", "screenshot", "finish", "ask_user"}:
            # Passive actions are not penalized as UI no-ops.
            pass
        elif screen_changed:
            self._consecutive_no_change = 0
        else:
            self._consecutive_no_change += 1

        return rec

    @property
    def history(self) -> list[TaskStepRecord]:
        return list(self._history)

    @property
    def completed_steps(self) -> list[str]:
        return list(self._completed_steps)

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def consecutive_no_change(self) -> int:
        return self._consecutive_no_change

    def is_repeating_action(self, signature: str | None = None) -> bool:
        """True if the latest action signature has repeated consecutively too often."""
        if not self._recent_signatures:
            return False
        target = signature if signature is not None else self._recent_signatures[-1]
        if target in {"wait", "screenshot"}:
            return False
        streak = 0
        for sig in reversed(self._recent_signatures):
            if sig == target:
                streak += 1
            else:
                break
        return streak >= self._max_repeated_actions

    def has_excessive_failures(self) -> bool:
        return self._consecutive_failures >= self._max_consecutive_failures

    def is_stalled(self) -> bool:
        return self._consecutive_no_change >= self._max_no_change_steps

    def stall_reason(self) -> str:
        if self.has_excessive_failures():
            return (
                f"Stopped after {self._consecutive_failures} consecutive failed actions."
            )
        if self.is_repeating_action():
            return (
                f"Detected repeated action loop ('{self._recent_signatures[-1]}' "
                f"repeated {self._max_repeated_actions}+ times)."
            )
        if self.is_stalled():
            return (
                f"Screen did not change meaningfully across {self._consecutive_no_change} "
                "consecutive interactive actions."
            )
        return ""

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "current_step": self.current_step,
            "completed_steps": list(self._completed_steps),
            "last_action": self.last_action,
            "last_result": self.last_result,
            "step_count": self.step_count,
            "status": self.status,
            "elapsed_s": round(time.monotonic() - self._created_at, 2),
        }

    def to_prompt_context(self, *, max_lines: int = 8) -> str:
        lines = [
            f"Steps executed: {self.step_count}",
        ]
        if self._completed_steps:
            lines.append("Completed milestones: " + "; ".join(self._completed_steps[-5:]))
        recent = list(self._history)[-max(1, max_lines):]
        if recent:
            lines.append("Recent actions:")
            for rec in recent:
                lines.append(f"  - {rec.to_compact_line()}")
        else:
            lines.append("Recent actions: none yet.")
        if self._consecutive_no_change >= 2:
            lines.append(
                f"Note: last {self._consecutive_no_change} actions caused no visible screen change. "
                "Try a different approach, scroll, focus the window, or ask_user if blocked."
            )
        return "\n".join(lines)

    def clear(self) -> None:
        """Drop all task-specific state from RAM."""
        self._history.clear()
        self._recent_signatures.clear()
        self._completed_steps.clear()
        self.current_step = ""
        self.last_action = ""
        self.last_result = ""
        self.objective = ""
        self._consecutive_failures = 0
        self._consecutive_no_change = 0
        self.status = "cleared"
