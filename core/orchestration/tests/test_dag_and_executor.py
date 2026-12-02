"""Unit tests for DAGScheduler ordering, timeouts, retries, and partial failures."""
from __future__ import annotations

import asyncio
import time

from core.orchestration.dag_scheduler import DAGScheduler
from core.orchestration.parallel_executor import ParallelExecutor
from core.orchestration.task_state import Plan, PlanStatus, Task, TaskStatus
from core.orchestration.tool_registry import ToolMetadata, ToolRegistry


def test_dag_parallel_fan_out_and_fan_in() -> None:
    reg = ToolRegistry()
    events: list[str] = []

    def work(params: dict) -> str:
        name = params["name"]
        events.append(f"start:{name}")
        time.sleep(0.12)
        events.append(f"end:{name}")
        return name

    reg.register_tool("w", "Worker", work, metadata=ToolMetadata("w", "Worker", parallel_safe=True))
    plan = Plan(
        "fanout",
        tasks=[
            Task(task_id="a", tool="w", parameters={"name": "a"}),
            Task(task_id="b", tool="w", parameters={"name": "b"}),
            Task(task_id="c", tool="w", parameters={"name": "c"}, dependencies=["a", "b"]),
        ],
    )
    executor = ParallelExecutor(reg, max_workers=4)
    scheduler = DAGScheduler()
    t0 = time.perf_counter()
    results = asyncio.run(
        scheduler.schedule(plan, lambda t, _: executor.execute(t, cancel_event=scheduler.cancel_event))
    )
    elapsed = time.perf_counter() - t0
    executor.shutdown(wait=True)

    assert plan.status == PlanStatus.COMPLETED
    assert all(r.success for r in results.values())
    assert elapsed < 0.40
    assert events.index("start:c") > events.index("end:a")
    assert events.index("start:c") > events.index("end:b")


def test_executor_timeout_and_retry_isolation() -> None:
    reg = ToolRegistry()
    flaky_calls = {"n": 0}

    def hang(_p: dict) -> str:
        time.sleep(0.5)
        return "late"

    def flaky(_p: dict) -> str:
        flaky_calls["n"] += 1
        if flaky_calls["n"] == 1:
            raise RuntimeError("transient")
        return "recovered"

    reg.register_tool("hang", "Hang", hang, metadata=ToolMetadata("hang", "Hang", timeout=0.05))
    reg.register_tool("flaky", "Flaky", flaky, metadata=ToolMetadata("flaky", "Flaky"))

    plan = Plan(
        "partial",
        tasks=[
            Task(task_id="t_timeout", tool="hang", timeout=0.05, max_retries=0),
            Task(task_id="t_retry", tool="flaky", max_retries=1),
            Task(task_id="t_on_fail", tool="flaky", dependencies=["t_timeout"], condition="on_failure"),
            Task(task_id="t_skipped", tool="flaky", dependencies=["t_timeout"], condition="on_success"),
        ],
    )
    executor = ParallelExecutor(reg, max_workers=3)
    scheduler = DAGScheduler()
    results = asyncio.run(
        scheduler.schedule(plan, lambda t, _: executor.execute(t, cancel_event=scheduler.cancel_event))
    )
    executor.shutdown(wait=True)

    assert results["t_timeout"].status == TaskStatus.FAILED
    assert results["t_retry"].success and results["t_retry"].output == "recovered"
    assert results["t_on_fail"].success
    assert results["t_skipped"].status == TaskStatus.SKIPPED
