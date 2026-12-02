"""Action-level post-condition verifier."""

from __future__ import annotations

from typing import Any

from core.screen_intelligence.models import UISnapshot, VerificationResult
from core.screen_intelligence.verification.state_verifier import StateVerifier


class ActionVerifier:
    """Verify that an executed action produced its expected state change."""

    def __init__(self, state_verifier: StateVerifier | None = None) -> None:
        self.state_verifier = state_verifier or StateVerifier()

    def verify_action(
        self,
        *,
        before: UISnapshot,
        after: UISnapshot,
        expected_state: dict[str, Any] | None = None,
    ) -> VerificationResult:
        changed = before.fingerprint != after.fingerprint or before.url != after.url
        if expected_state:
            res = self.state_verifier.check(
                expected_state,
                after,
                previous_fingerprint=before.fingerprint,
            )
            return VerificationResult(
                verified=res.verified,
                reason=res.reason,
                evidence=res.evidence,
                changed=changed or res.changed,
            )
        return VerificationResult(
            verified=changed,
            reason="UI state changed after action." if changed else "No observable UI state change.",
            evidence=f"before={before.fingerprint[:8]} after={after.fingerprint[:8]}",
            changed=changed,
        )
