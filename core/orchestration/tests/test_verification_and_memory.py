"""Unit tests for VerificationEngine, ResultAggregator, FailureRecovery, and TaskMemory."""
from __future__ import annotations

import tempfile
from pathlib import Path

from core.orchestration.failure_recovery import FailureRecoveryManager
from core.orchestration.result_aggregator import ResultAggregator
from core.orchestration.task_memory import TaskMemoryStore
from core.orchestration.task_state import Plan, PlanStatus, Task, TaskResult, TaskStatus
from core.orchestration.tool_registry import ToolMetadata
from core.orchestration.verification_engine import VerificationEngine


def test_verification_checks_real_file_and_research() -> None:
    ve = VerificationEngine()
    missing = ve.verify(
        Task(task_id="t1", tool="file_controller", parameters={"path": "does_not_exist_999.txt"}),
        TaskResult("t1", "file_controller", TaskStatus.COMPLETED, True, output="Done"),
        ToolMetadata("file_controller", "fc", verification_method="file_exists"),
    )
    assert not missing.success and not missing.verified

    thin_research = ve.verify(
        Task(task_id="t2", tool="web_search", parameters={"query": "x"}),
        TaskResult("t2", "web_search", TaskStatus.COMPLETED, True, output="No results found."),
        ToolMetadata("web_search", "ws", verification_method="research_evidence"),
    )
    assert not thin_research.success and not thin_research.verified

    good_research = ve.verify(
        Task(task_id="t3", tool="web_search", parameters={"query": "python"}),
        TaskResult(
            "t3",
            "web_search",
            TaskStatus.COMPLETED,
            True,
            output="Python 3.12 release notes at https://docs.python.org/3.12/whatsnew/",
        ),
        ToolMetadata("web_search", "ws", verification_method="research_evidence"),
    )
    assert good_research.success and good_research.verified


def test_aggregator_conflict_detection() -> None:
    plan = Plan(
        "compare",
        tasks=[
            Task(task_id="a", tool="web_search", description="S1"),
            Task(task_id="b", tool="web_search", description="S2"),
        ],
    )
    agg = ResultAggregator().aggregate(
        plan,
        {
            "a": TaskResult("a", "web_search", TaskStatus.COMPLETED, True, output="The API is available.", verified=True),
            "b": TaskResult("b", "web_search", TaskStatus.COMPLETED, True, output="The API is unavailable.", verified=True),
        },
    )
    assert agg.conflicts


def test_checkpoint_recovery_and_verified_memory_promotion() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "orch.db"
        frm = FailureRecoveryManager(db_path=db)
        plan = Plan(
            "check weather and search news",
            tasks=[
                Task(task_id="t1", tool="weather_report", status=TaskStatus.COMPLETED),
                Task(task_id="t2", tool="web_search", status=TaskStatus.RUNNING),
            ],
            status=PlanStatus.RUNNING,
        )
        frm.save_checkpoint(plan, {"t1": TaskResult("t1", "weather_report", TaskStatus.COMPLETED, True, output="20C", verified=True)})
        resumed, prev = frm.load_checkpoint(plan.plan_id)
        assert resumed.tasks[1].status == TaskStatus.PENDING
        assert "t1" in prev

        tm = TaskMemoryStore(db_path=db)
        tm.record_execution(
            plan,
            {
                "t1": TaskResult("t1", "weather_report", TaskStatus.COMPLETED, True, verified=True),
                "t2": TaskResult("t2", "web_search", TaskStatus.COMPLETED, True, verified=False),
            },
            total_duration=0.8,
        )
        assert tm.find_similar_strategy("check weather and search news") is None

        tm.record_execution(
            plan,
            {
                "t1": TaskResult("t1", "weather_report", TaskStatus.COMPLETED, True, verified=True),
                "t2": TaskResult("t2", "web_search", TaskStatus.COMPLETED, True, verified=True),
            },
            total_duration=0.7,
        )
        assert tm.find_similar_strategy("check weather and search news") is not None
