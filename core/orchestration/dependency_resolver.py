"""Dependency resolution, topological ordering, and parameter binding."""
from __future__ import annotations

import re
from typing import Any

from .task_state import Plan, Task, TaskResult

_REF_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_\-]+)\.output\s*\}\}")


def topological_order(tasks: list[Task]) -> list[Task]:
    """Return tasks in a deterministic topological order; raises ValueError on cycle."""
    by_id = {t.task_id: t for t in tasks}
    in_degree = {t.task_id: len(t.dependencies) for t in tasks}
    children: dict[str, list[str]] = {t.task_id: [] for t in tasks}
    for t in tasks:
        for dep in t.dependencies:
            if dep not in by_id:
                raise ValueError(f"Missing dependency '{dep}' for task '{t.task_id}'")
            children[dep].append(t.task_id)

    ready = sorted([tid for tid, deg in in_degree.items() if deg == 0])
    ordered: list[Task] = []
    while ready:
        cur = ready.pop(0)
        ordered.append(by_id[cur])
        for nxt in children[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
        ready.sort()

    if len(ordered) != len(tasks):
        raise ValueError("Cycle detected in task dependencies.")
    return ordered


def resolve_task_parameters(
    task: Task, completed_results: dict[str, TaskResult]
) -> dict[str, Any]:
    """Substitute {{task_id.output}} placeholders using upstream TaskResults."""

    def _resolve_value(val: Any) -> Any:
        if isinstance(val, str):
            def _repl(match: re.Match[str]) -> str:
                ref_id = match.group(1)
                res = completed_results.get(ref_id)
                if res is None:
                    return match.group(0)
                return str(res.output if res.output is not None else "")
            return _REF_RE.sub(_repl, val)
        if isinstance(val, list):
            return [_resolve_value(item) for item in val]
        if isinstance(val, dict):
            return {k: _resolve_value(v) for k, v in val.items()}
        return val

    return _resolve_value(dict(task.parameters))


def serialize_target_conflicts(plan: Plan) -> Plan:
    """Add implicit dependency edges if two unrelated tasks mutate the same target."""
    last_writer: dict[str, str] = {}
    for task in topological_order(plan.tasks):
        target = (
            task.target
            or str(
                task.parameters.get("path")
                or task.parameters.get("file_path")
                or ""
            ).strip()
        ).lower()
        if not target:
            continue
        prev = last_writer.get(target)
        if prev and prev != task.task_id and prev not in task.dependencies:
            task.dependencies.append(prev)
        last_writer[target] = task.task_id
    return plan
