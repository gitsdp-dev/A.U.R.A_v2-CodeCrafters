"""Calibrated confidence scoring and ambiguity detection for UI target resolution."""

from __future__ import annotations

import re
from dataclasses import dataclass

from core.screen_intelligence.models import (
    ResolutionSource,
    TargetCandidate,
    UIElement,
)
from core.screen_intelligence.screen_settings import get_settings

_WORD_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)

_SOURCE_PRIOR = {
    ResolutionSource.DOM: 1.0,
    ResolutionSource.UIA: 0.98,
    ResolutionSource.OCR: 0.80,
    ResolutionSource.VISUAL: 0.72,
    ResolutionSource.USER: 1.0,
}


@dataclass(frozen=True)
class ConfidenceAssessment:
    """Decision on whether a resolved target is safe to act on automatically."""

    candidate: TargetCandidate | None
    auto_execute: bool
    ambiguous: bool
    reason: str
    alternatives: tuple[TargetCandidate, ...] = ()


class ConfidenceEngine:
    """Score UI elements against a natural-language query using calibrated heuristics."""

    def __init__(self, threshold: float | None = None, ambiguity_margin: float = 0.08) -> None:
        settings = get_settings()
        self.threshold = (
            float(threshold) if threshold is not None else float(settings["confidence_threshold"])
        )
        self.ambiguity_margin = float(ambiguity_margin)

    def score_element(self, query: str, element: UIElement, *, role_hint: str = "") -> float:
        q = " ".join(query.casefold().split())
        name = " ".join(element.name.casefold().split())
        auto_id = element.automation_id.casefold()
        if not q:
            return 0.0

        base = 0.0
        if name == q or (auto_id and auto_id == q):
            base = 0.96
        elif q in name and len(q) >= 3:
            ratio = len(q) / max(len(name), 1)
            base = 0.76 + 0.16 * min(1.0, ratio)
        else:
            q_words = set(_WORD_RE.findall(q))
            n_words = set(_WORD_RE.findall(f"{name} {auto_id} {element.value.casefold()}"))
            if q_words and n_words:
                overlap = len(q_words & n_words) / len(q_words)
                base = 0.78 * overlap

        if role_hint and element.role.casefold() == role_hint.casefold():
            base = min(1.0, base + 0.05)
        if not element.is_enabled():
            base *= 0.60
        if not element.is_visible():
            base *= 0.40

        prior = _SOURCE_PRIOR.get(element.source, 0.75)
        return round(min(1.0, base * prior * element.confidence), 4)

    def assess(
        self,
        query: str,
        elements: list[UIElement],
        *,
        role_hint: str = "",
    ) -> ConfidenceAssessment:
        scored: list[TargetCandidate] = []
        for el in elements:
            score = self.score_element(query, el, role_hint=role_hint)
            if score > 0.15:
                scored.append(
                    TargetCandidate(
                        element=el,
                        confidence=score,
                        source=el.source,
                        reason=f"matched '{el.name}' ({el.role}) via {el.source.value}",
                    )
                )
        scored.sort(key=lambda c: c.confidence, reverse=True)
        if not scored:
            return ConfidenceAssessment(
                candidate=None,
                auto_execute=False,
                ambiguous=False,
                reason=f"No matching element found for '{query}'.",
            )

        best = scored[0]
        if len(scored) > 1:
            second = scored[1]
            if (best.confidence - second.confidence) < self.ambiguity_margin and second.confidence >= self.threshold * 0.85:
                return ConfidenceAssessment(
                    candidate=best,
                    auto_execute=False,
                    ambiguous=True,
                    reason=(
                        f"Ambiguous target for '{query}': '{best.element.name}' ({best.confidence:.2f}) "
                        f"vs '{second.element.name}' ({second.confidence:.2f})."
                    ),
                    alternatives=tuple(scored[:3]),
                )

        if best.confidence < self.threshold:
            return ConfidenceAssessment(
                candidate=best,
                auto_execute=False,
                ambiguous=False,
                reason=f"Confidence {best.confidence:.2f} below threshold {self.threshold:.2f}.",
                alternatives=tuple(scored[:3]),
            )

        return ConfidenceAssessment(
            candidate=best,
            auto_execute=True,
            ambiguous=False,
            reason=best.reason,
            alternatives=tuple(scored[:3]),
        )
