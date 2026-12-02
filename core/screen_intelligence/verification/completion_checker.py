"""Task-level completion checker: never claims success without verified steps."""

from __future__ import annotations

from core.screen_intelligence.models import StepStatus, TaskState, VerificationResult


class CompletionChecker:
    """Verify that all steps in a TaskState are completed and verified."""

    def check_task(self, state: TaskState) -> VerificationResult:
        if not state.steps:
            return VerificationResult(
                verified=False,
                reason="Task has no recorded steps.",
            )
        unverified = [
            s.description
            for s in state.steps
            if s.status != StepStatus.VERIFIED or not s.verified
        ]
        if unverified:
            return VerificationResult(
                verified=False,
                reason=f"{len(unverified)} step(s) remain unverified: {unverified[0]}",
                evidence=f"verified={len(state.steps) - len(unverified)}/{len(state.steps)}",
            )
        return VerificationResult(
            verified=True,
            reason=f"All {len(state.steps)} step(s) verified.",
            evidence="; ".join(s.evidence or s.description for s in state.steps[-3:]),
            changed=True,
        )
