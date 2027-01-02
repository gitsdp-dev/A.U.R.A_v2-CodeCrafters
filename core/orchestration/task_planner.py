"""DAG task planner and complexity router using a provider-agnostic LLM adapter."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable, Protocol

from .orchestration_settings import get_logger
from .task_state import Plan, Task
from .tool_registry import ToolRegistry

_LOG = get_logger("aura.orchestration.task_planner")

_MULTI_STEP_PATTERNS = re.compile(
    r"\b("
    r"and also|and then|as well as|at the same time|meanwhile|"
    r"simultaneously|in parallel|both|compare|versus|vs\.?|"
    r"first\b.*\bthen|after that|multiple|several|all of|"
    r"step by step|followed by|before sending|alongside"
    r")\b",
    re.IGNORECASE,
)

_ACTION_VERBS = re.compile(
    r"\b("
    r"search|find|check|look up|open|launch|create|write|read|summarize|"
    r"analyze|analyse|list|get|fetch|run|test|verify|remind|schedule|"
    r"weather|flight|news|monitor|file|code|prepare|draft|save|export|"
    r"build|debug|review|audit|inspect|organize|organise|send|download|"
    r"update|calculate|close|compare|check my|locate"
    r")\b",
    re.IGNORECASE,
)

_VALID_CONDITIONS = {"on_success", "on_failure", "always"}


class LLMProvider(Protocol):
    """Provider-agnostic interface for one-shot text completion."""

    async def complete(self, prompt: str, *, timeout: float = 20.0) -> str:
        ...


class CallableLLMProvider:
    """Adapter wrapping any sync or async (prompt) -> str callable."""

    def __init__(self, fn: Callable[[str], Any]) -> None:
        self._fn = fn
        self.call_count: int = 0

    async def complete(self, prompt: str, *, timeout: float = 20.0) -> str:
        self.call_count += 1
        if asyncio.iscoroutinefunction(self._fn):
            return str(await asyncio.wait_for(self._fn(prompt), timeout=timeout) or "")
        return str(
            await asyncio.wait_for(asyncio.to_thread(self._fn, prompt), timeout=timeout)
            or ""
        )


def is_multi_task_candidate(request: str) -> bool:
    """Cheap deterministic router: skip orchestration for simple/conversational turns
    and dedicated long-form research-paper requests."""
    text = str(request or "").strip()
    if len(text) < 12:
        return False
    try:
        from core.tasks.intent import is_deep_research_request
        if is_deep_research_request(text):
            return False
    except Exception:
        pass
    if _MULTI_STEP_PATTERNS.search(text):
        return True
    verbs = _ACTION_VERBS.findall(text)
    if len(verbs) >= 2 and ("," in text or " and " in text.lower() or ";" in text):
        return True
    return False


class PlanValidationError(ValueError):
    """Raised when an LLM-generated plan fails structural or DAG validation."""


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        raise PlanValidationError("Empty planner response.")
    # Strip markdown code fences if present
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PlanValidationError(f"Malformed JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise PlanValidationError("Planner JSON root must be an object.")
    return parsed


def validate_plan_dict(
    data: dict[str, Any],
    registry: ToolRegistry,
    *,
    request: str = "",
    max_tasks: int = 12,
) -> Plan:
    """Validate raw plan JSON against ToolRegistry and DAG acyclicity."""
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise PlanValidationError("Plan must contain a non-empty 'tasks' list.")
    if len(raw_tasks) > max_tasks:
        raise PlanValidationError(f"Plan exceeds max_tasks ({max_tasks}).")

    tasks: list[Task] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_tasks):
        if not isinstance(item, dict):
            raise PlanValidationError(f"Task at index {idx} must be an object.")
        tid = str(item.get("id") or item.get("task_id") or "").strip()
        if not tid:
            raise PlanValidationError(f"Task at index {idx} is missing 'id'.")
        if tid in seen_ids:
            raise PlanValidationError(f"Duplicate task id '{tid}'.")
        seen_ids.add(tid)

        tool_name = str(item.get("tool") or "").strip()
        if not tool_name or not registry.has(tool_name):
            raise PlanValidationError(f"Unknown tool '{tool_name}' in task '{tid}'.")

        params = item.get("parameters") or {}
        if not isinstance(params, dict):
            raise PlanValidationError(f"Task '{tid}' parameters must be an object.")

        deps = item.get("dependencies") or []
        if not isinstance(deps, list):
            raise PlanValidationError(f"Task '{tid}' dependencies must be a list.")
        dep_ids = [str(d).strip() for d in deps if str(d).strip()]
        if tid in dep_ids:
            raise PlanValidationError(f"Task '{tid}' cannot depend on itself.")

        cond = str(item.get("condition") or "on_success").strip().lower()
        if cond not in _VALID_CONDITIONS:
            cond = "on_success"

        fallback_tool = item.get("fallback_tool")
        if fallback_tool is not None:
            fallback_tool = str(fallback_tool).strip() or None
            if fallback_tool and not registry.has(fallback_tool):
                fallback_tool = None

        tool_meta = registry.get(tool_name).metadata  # type: ignore[union-attr]
        tasks.append(
            Task(
                task_id=tid,
                tool=tool_name,
                parameters=params,
                description=str(item.get("description") or "").strip(),
                dependencies=dep_ids,
                agent_role=str(item.get("agent_role") or tool_meta.category or "general").strip(),
                priority=int(item.get("priority", 50)),
                timeout=tool_meta.timeout,
                condition=cond,
                fallback_tool=fallback_tool,
                fallback_parameters=(
                    dict(item["fallback_parameters"])
                    if isinstance(item.get("fallback_parameters"), dict)
                    else None
                ),
                target=str(item.get("target") or "").strip(),
            )
        )

    # Check missing dependencies
    for task in tasks:
        for dep in task.dependencies:
            if dep not in seen_ids:
                raise PlanValidationError(
                    f"Task '{task.task_id}' references missing dependency '{dep}'."
                )

    # Cycle detection via Kahn's algorithm
    in_degree = {t.task_id: len(t.dependencies) for t in tasks}
    children: dict[str, list[str]] = {t.task_id: [] for t in tasks}
    for t in tasks:
        for dep in t.dependencies:
            children[dep].append(t.task_id)

    queue = [tid for tid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        cur = queue.pop(0)
        visited += 1
        for nxt in children[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if visited != len(tasks):
        raise PlanValidationError("Dependency graph contains a cycle.")

    return Plan(request=request, tasks=tasks)


def _build_planner_prompt(
    request: str,
    tool_summary: str,
    error_hint: str = "",
    learning_hints: str = "",
) -> str:
    hint = f"\nPrevious output error: {error_hint}. Fix it strictly.\n" if error_hint else ""
    learned = f"\nVerified prior context:\n{learning_hints.strip()}\n" if learning_hints.strip() else ""
    return (
        "You are A.U.R.A.'s DAG task planner. Break the user objective into a minimal DAG of tool calls.\n"
        "Return ONLY valid JSON matching:\n"
        '{"tasks": [{"id": "t1", "tool": "<tool_name>", "parameters": {}, '
        '"description": "<short>", "dependencies": [], '
        '"agent_role": "research|development|computer|knowledge|system|verification|orchestrator", '
        '"condition": "on_success|on_failure|always", "target": "<optional resource target>"}]}\n'
        "Rules:\n"
        "- Use ONLY tools listed below, and use their exact parameter names shown in parentheses.\n"
        "- Independent tasks MUST have dependencies: [] so they run in parallel.\n"
        "- Dependent tasks list prerequisite task IDs in dependencies (and can reference {{t1.output}}).\n"
        "- Desktop/browser tasks on the same UI must be ordered sequentially via dependencies.\n"
        "- If a single tool suffices, return just 1 task.\n"
        f"{hint}{learned}\n"
        f"Available tools:\n{tool_summary}\n\n"
        f"User request: {request}\n"
    )


class TaskPlanner:
    """Converts a user request into a validated DAG Plan."""

    def __init__(
        self,
        registry: ToolRegistry,
        provider: LLMProvider | None = None,
        *,
        max_tasks: int = 12,
        timeout: float = 20.0,
    ) -> None:
        self.registry = registry
        self.provider = provider
        self.max_tasks = max_tasks
        self.timeout = timeout

    async def plan(
        self,
        request: str,
        *,
        fallback_tool: str | None = None,
        learning_hints: str = "",
    ) -> Plan:
        """Plan using at most one LLM call (plus one retry on malformed output)."""
        if self.provider is None:
            return self._fallback_plan(request, fallback_tool, reason="no_provider")

        summary = self.registry.planner_summary()
        error_hint = ""
        model_calls = 0
        for attempt in range(2):
            prompt = _build_planner_prompt(
                request,
                summary,
                error_hint=error_hint,
                learning_hints=learning_hints,
            )
            try:
                model_calls += 1
                raw = await self.provider.complete(prompt, timeout=self.timeout)
                parsed = _extract_json_object(raw)
                plan = validate_plan_dict(
                    parsed,
                    self.registry,
                    request=request,
                    max_tasks=self.max_tasks,
                )
                plan.metadata["planner_attempts"] = attempt + 1
                plan.metadata["model_calls"] = model_calls
                return plan
            except Exception as exc:
                error_hint = str(exc)
                _LOG.warning("Planner attempt %d failed: %s", attempt + 1, exc)

        fallback = self._fallback_plan(request, fallback_tool, reason=error_hint or "planner_failed")
        fallback.metadata["model_calls"] = model_calls
        return fallback

    def _fallback_plan(
        self, request: str, fallback_tool: str | None, *, reason: str
    ) -> Plan:
        tool = fallback_tool if (fallback_tool and self.registry.has(fallback_tool)) else None
        if tool is None:
            names = self.registry.list_names()
            tool = names[0] if names else "unknown"
        return Plan(
            request=request,
            tasks=[
                Task(
                    task_id="t1",
                    tool=tool,
                    parameters={"query": request} if tool == "web_search" else {},
                    description="Single-step fallback task",
                    dependencies=[],
                    agent_role="orchestrator",
                )
            ],
            metadata={"fallback": True, "fallback_reason": reason},
        )
