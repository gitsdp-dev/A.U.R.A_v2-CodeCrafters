"""Deterministic state verification without AI calls."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.screen_intelligence.models import UISnapshot, VerificationResult


class StateVerifier:
    """Evaluate state-checkable conditions against UISnapshot and the filesystem."""

    def check(
        self,
        condition: dict[str, Any],
        snapshot: UISnapshot,
        *,
        previous_fingerprint: str = "",
    ) -> VerificationResult:
        if not condition:
            changed = bool(previous_fingerprint and snapshot.fingerprint != previous_fingerprint)
            return VerificationResult(
                verified=changed,
                reason="UI state changed." if changed else "UI state did not change.",
                evidence=f"fingerprint={snapshot.fingerprint[:12]}",
                changed=changed,
            )

        if "file_exists" in condition:
            target = Path(str(condition["file_exists"])).expanduser()
            exists = target.is_file() and target.stat().st_size > 0
            return VerificationResult(
                verified=exists,
                reason=(
                    f"Verified file exists ({target.stat().st_size} bytes)."
                    if exists
                    else f"File missing or empty: {target}"
                ),
                evidence=str(target),
                changed=exists,
            )

        if "url_contains" in condition:
            needle = str(condition["url_contains"]).casefold()
            ok = needle in (snapshot.url or "").casefold()
            return VerificationResult(
                verified=ok,
                reason=f"URL {'matches' if ok else 'does not match'} '{needle}'.",
                evidence=snapshot.url,
                changed=ok,
            )

        if "title_contains" in condition:
            needle = str(condition["title_contains"]).casefold()
            ok = needle in (snapshot.window_title or "").casefold()
            return VerificationResult(
                verified=ok,
                reason=f"Window title {'matches' if ok else 'does not match'} '{needle}'.",
                evidence=snapshot.window_title,
                changed=ok,
            )

        if "element_present" in condition:
            needle = str(condition["element_present"]).casefold()
            match = next((el for el in snapshot.elements if needle in el.name.casefold()), None)
            ok = match is not None
            return VerificationResult(
                verified=ok,
                reason=f"Element '{needle}' {'found' if ok else 'not found'}.",
                evidence=match.ref_id if match else "",
                changed=ok,
            )

        if "element_absent" in condition:
            needle = str(condition["element_absent"]).casefold()
            match = next((el for el in snapshot.elements if needle in el.name.casefold()), None)
            ok = match is None
            return VerificationResult(
                verified=ok,
                reason=f"Element '{needle}' {'absent' if ok else 'still present'}.",
                evidence=match.ref_id if match else "",
                changed=ok,
            )

        if "value_equals" in condition:
            expected = str(condition["value_equals"])
            match = next((el for el in snapshot.elements if expected in el.value), None)
            ok = match is not None
            return VerificationResult(
                verified=ok,
                reason=f"Expected value '{expected}' {'observed' if ok else 'not observed'}.",
                evidence=match.value if match else "",
                changed=ok,
            )

        return VerificationResult(
            verified=False,
            reason=f"Unsupported verification condition: {list(condition.keys())}",
        )
