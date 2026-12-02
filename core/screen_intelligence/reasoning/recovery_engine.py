"""Recovery engine: detects dialogs/popups/stuck states and switches strategy."""

from __future__ import annotations

from dataclasses import dataclass

from core.screen_intelligence.models import UISnapshot


@dataclass(frozen=True)
class RecoveryDecision:
    """Actionable recovery diagnosis without blind retries."""

    strategy: str
    reason: str
    unexpected_popup: bool = False
    stuck: bool = False


class RecoveryEngine:
    """Diagnose UI failures and choose a different strategy on repeated failure."""

    _DIALOG_ROLES = {"dialog", "alert", "alertdialog"}
    _DISMISS_LABELS = ("ok", "close", "cancel", "dismiss", "accept", "continue", "allow")

    def diagnose(
        self,
        *,
        previous: UISnapshot | None,
        current: UISnapshot,
        consecutive_same_fingerprint: int,
        last_error: str = "",
        attempted_strategies: list[str] | None = None,
    ) -> RecoveryDecision:
        attempted = set(attempted_strategies or [])

        # 1. Detect unexpected dialog / modal popup
        for el in current.elements:
            if el.role.casefold() in self._DIALOG_ROLES or "modal" in el.state:
                return RecoveryDecision(
                    strategy="handle_popup",
                    reason=f"Unexpected dialog detected: '{el.name}'.",
                    unexpected_popup=True,
                )

        # 2. Detect stuck state (UI did not change across repeated attempts)
        if consecutive_same_fingerprint >= 2:
            if "scroll" not in attempted:
                return RecoveryDecision(
                    strategy="scroll_and_reobserve",
                    reason="UI unchanged after repeated action; scrolling to reveal target.",
                    stuck=True,
                )
            if "ocr" not in attempted:
                return RecoveryDecision(
                    strategy="switch_to_ocr",
                    reason="Structured UI unchanged; switching to OCR fallback.",
                    stuck=True,
                )
            if "visual" not in attempted:
                return RecoveryDecision(
                    strategy="switch_to_visual",
                    reason="Switching to visual grounding fallback.",
                    stuck=True,
                )
            return RecoveryDecision(
                strategy="ask_user",
                reason="Multiple strategies failed without UI state change.",
                stuck=True,
            )

        # 3. Unexpected navigation / window switch
        if previous is not None and previous.url and current.url and previous.url != current.url:
            return RecoveryDecision(
                strategy="reobserve",
                reason=f"Page navigated from {previous.url} to {current.url}; refreshing refs.",
            )

        if "stale" in last_error.casefold() or "epoch" in last_error.casefold():
            return RecoveryDecision(
                strategy="reobserve",
                reason="Element reference became stale; capturing fresh observation.",
            )

        return RecoveryDecision(
            strategy="reobserve" if "reobserve" not in attempted else "ask_user",
            reason=last_error or "Action did not achieve expected state.",
        )

    def find_popup_dismiss_element(self, snapshot: UISnapshot) -> str | None:
        """Return ref_id of a safe dismiss/accept button if a popup is blocking."""
        for el in snapshot.elements:
            if el.role.casefold() == "button" and any(
                lbl in el.name.casefold() for lbl in self._DISMISS_LABELS
            ):
                return el.ref_id
        return None
