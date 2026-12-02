"""Unit tests for TaskPlanner validation, cycle detection, and routing."""
from __future__ import annotations

import asyncio
import json

import pytest

from core.orchestration.task_planner import (
    CallableLLMProvider,
    PlanValidationError,
    TaskPlanner,
    is_multi_task_candidate,
    validate_plan_dict,
)
from core.orchestration.tool_registry import ToolRegistry


def _make_registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register_tool("web_search", "Search the web", lambda p: "result")
    reg.register_tool("weather_report", "Get weather", lambda p: "sunny")
    reg.register_tool("file_processor", "Read a file", lambda p: "content")
    return reg


def test_router_skips_simple_requests() -> None:
    assert not is_multi_task_candidate("hi")
    assert not is_multi_task_candidate("what is the weather in London")
    assert is_multi_task_candidate("Check the weather in London and also search for flights to Paris")


def test_validate_rejects_cycles() -> None:
    reg = _make_registry()
    with pytest.raises(PlanValidationError, match="cycle"):
        validate_plan_dict(
            {
                "tasks": [
                    {"id": "t1", "tool": "web_search", "dependencies": ["t2"]},
                    {"id": "t2", "tool": "weather_report", "dependencies": ["t1"]},
                ]
            },
            reg,
        )


def test_validate_rejects_unknown_tool_and_missing_dep() -> None:
    reg = _make_registry()
    with pytest.raises(PlanValidationError, match="Unknown tool"):
        validate_plan_dict({"tasks": [{"id": "t1", "tool": "nope"}]}, reg)

    with pytest.raises(PlanValidationError, match="missing dependency"):
        validate_plan_dict(
            {"tasks": [{"id": "t1", "tool": "web_search", "dependencies": ["missing"]}]},
            reg,
        )


def test_planner_retries_once_on_malformed_json() -> None:
    reg = _make_registry()
    attempts = {"count": 0}

    def flaky_llm(_prompt: str) -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return "not valid json"
        return json.dumps(
            {
                "tasks": [
                    {"id": "t1", "tool": "web_search", "dependencies": []},
                    {"id": "t2", "tool": "weather_report", "dependencies": []},
                ]
            }
        )

    plan = asyncio.run(TaskPlanner(reg, CallableLLMProvider(flaky_llm)).plan("search and weather"))
    assert attempts["count"] == 2
    assert plan.has_parallelism()
    assert len(plan.tasks) == 2


def test_planner_falls_back_when_llm_always_fails() -> None:
    reg = _make_registry()
    plan = asyncio.run(
        TaskPlanner(reg, CallableLLMProvider(lambda _: "bad")).plan("search and weather")
    )
    assert len(plan.tasks) == 1
    assert plan.metadata.get("fallback") is True
