"""Multi-tier target resolution: (1) DOM/UIA -> (2) OCR -> (3) Visual -> (4) Ask user."""

from __future__ import annotations

from typing import Any

from core.screen_intelligence.models import UISnapshot
from core.screen_intelligence.reasoning.confidence_engine import (
    ConfidenceAssessment,
    ConfidenceEngine,
)


class TargetResolver:
    """Resolve a target description using structured sources first, pixels last."""

    def __init__(
        self,
        confidence: ConfidenceEngine | None = None,
        ocr_engine: Any = None,
        visual_grounder: Any = None,
    ) -> None:
        self.confidence = confidence or ConfidenceEngine()
        self.ocr_engine = ocr_engine
        self.visual_grounder = visual_grounder

    def resolve(
        self,
        query: str,
        snapshot: UISnapshot,
        *,
        role_hint: str = "",
        screenshot_png: bytes | None = None,
        strategy_order: tuple[str, ...] = ("structured", "ocr", "visual"),
    ) -> ConfidenceAssessment:
        """Resolve a target in priority order without guessing."""
        last_assessment = ConfidenceAssessment(
            candidate=None,
            auto_execute=False,
            ambiguous=False,
            reason=f"No target matched '{query}'.",
        )

        for strategy in strategy_order:
            if strategy == "structured" and snapshot.elements:
                assessment = self.confidence.assess(query, snapshot.elements, role_hint=role_hint)
                if assessment.auto_execute or assessment.ambiguous:
                    return assessment
                if assessment.candidate is not None:
                    last_assessment = assessment

            elif strategy == "ocr" and self.ocr_engine is not None and screenshot_png:
                ocr_elements = self.ocr_engine.extract_elements(
                    screenshot_png,
                    epoch=snapshot.epoch,
                    nearby_elements=snapshot.elements,
                )
                if ocr_elements:
                    assessment = self.confidence.assess(query, ocr_elements, role_hint=role_hint)
                    if assessment.auto_execute or assessment.ambiguous:
                        return assessment
                    if assessment.candidate is not None and (
                        last_assessment.candidate is None
                        or assessment.candidate.confidence > last_assessment.candidate.confidence
                    ):
                        last_assessment = assessment

            elif strategy == "visual" and self.visual_grounder is not None and screenshot_png:
                vis_elements = self.visual_grounder.locate(
                    query,
                    screenshot_png,
                    epoch=snapshot.epoch,
                )
                if vis_elements:
                    assessment = self.confidence.assess(query, vis_elements, role_hint=role_hint)
                    if assessment.auto_execute or assessment.ambiguous:
                        return assessment
                    if assessment.candidate is not None and (
                        last_assessment.candidate is None
                        or assessment.candidate.confidence > last_assessment.candidate.confidence
                    ):
                        last_assessment = assessment

        return last_assessment
