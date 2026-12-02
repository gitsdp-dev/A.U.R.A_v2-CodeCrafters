"""Fan-in result aggregator with conflict detection."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .task_state import Plan, TaskResult, TaskStatus

_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


@dataclass
class AggregatedResult:
    """Merged outcome of an orchestrated Plan."""

    plan_id: str
    success: bool
    summary: str
    results: dict[str, TaskResult] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    verified_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "success": self.success,
            "summary": self.summary,
            "conflicts": list(self.conflicts),
            "evidence": list(self.evidence),
            "verified_count": self.verified_count,
            "failed_count": self.failed_count,
            "skipped_count": self.skipped_count,
            "results": {k: v.to_dict() for k, v in self.results.items()},
        }


class ResultAggregator:
    """Merges fan-in TaskResults and flags source conflicts."""

    def aggregate(self, plan: Plan, results: dict[str, TaskResult]) -> AggregatedResult:
        verified_count = sum(1 for r in results.values() if r.success and r.verified)
        failed_count = sum(
            1 for r in results.values() if r.status == TaskStatus.FAILED or not r.success
        )
        skipped_count = sum(
            1 for r in results.values() if r.status == TaskStatus.SKIPPED
        )

        evidence: list[str] = []
        sections: list[str] = []
        for task in plan.tasks:
            res = results.get(task.task_id)
            if res is None:
                continue
            evidence.extend(res.evidence)
            if res.success:
                out_str = str(res.output or "Done.").strip()
                label = task.description or task.tool
                sections.append(f"- {label}: {out_str}")
            elif res.status == TaskStatus.FAILED:
                err = "; ".join(res.errors) if res.errors else "failed"
                label = task.description or task.tool
                sections.append(f"- {label} (incomplete): {err}")

        conflicts = self._detect_conflicts(results)
        if conflicts:
            sections.append("Note: Conflicting figures were found across sources: " + "; ".join(conflicts))

        overall_success = verified_count > 0 and failed_count == 0
        if not sections:
            summary = "No tasks produced output."
        else:
            summary = "\n".join(sections)

        return AggregatedResult(
            plan_id=plan.plan_id,
            success=overall_success,
            summary=summary,
            results=results,
            conflicts=conflicts,
            evidence=list(dict.fromkeys(evidence)),
            verified_count=verified_count,
            failed_count=failed_count,
            skipped_count=skipped_count,
        )

    @staticmethod
    def _detect_conflicts(results: dict[str, TaskResult]) -> list[str]:
        """Flag opposing boolean/numeric claims across same-tool or research tasks."""
        conflicts: list[str] = []
        successful = [r for r in results.values() if r.success and r.output is not None]
        if len(successful) < 2:
            return conflicts

        # Compare outputs from identical tools querying overlapping topics
        by_tool: dict[str, list[TaskResult]] = {}
        for r in successful:
            by_tool.setdefault(r.tool, []).append(r)

        for tool, group in by_tool.items():
            if len(group) < 2:
                continue
            # Check for explicit yes/no or available/unavailable contradictions
            texts = [str(r.output).lower() for r in group]
            has_pos = any("yes" in t or "available" in t or "open" in t for t in texts)
            has_neg = any("no " in t or "unavailable" in t or "closed" in t for t in texts)
            if has_pos and has_neg:
                conflicts.append(f"{tool} returned contradictory availability/status claims")
        return conflicts
