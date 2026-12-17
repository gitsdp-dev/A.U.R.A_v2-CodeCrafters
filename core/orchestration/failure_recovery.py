"""SQLite-backed plan checkpointing, fallback strategy, and crash recovery."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .orchestration_settings import get_logger, load_settings
from .task_state import Plan, PlanStatus, Task, TaskResult, TaskStatus
from .tool_registry import ToolRegistry

_LOG = get_logger("aura.orchestration.failure_recovery")

_DEFAULT_ALTERNATIVES: dict[str, str] = {
    "web_search": "browser_control",
    "file_processor": "file_access",
}


class FailureRecoveryManager:
    """Persists resumable plan checkpoints and suggests alternative tools."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        cfg = load_settings()
        self.db_path = Path(db_path or cfg["db_path"])
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS plan_checkpoints (
                        plan_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        plan_json TEXT NOT NULL,
                        results_json TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )

    def save_checkpoint(self, plan: Plan, results: dict[str, TaskResult]) -> None:
        """Persist current Plan and TaskResults to SQLite."""
        plan_json = json.dumps(plan.to_dict(), default=str)
        results_json = json.dumps(
            {k: v.to_dict() for k, v in results.items()}, default=str
        )
        now = time.time()
        with self._lock, closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO plan_checkpoints (plan_id, status, plan_json, results_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(plan_id) DO UPDATE SET
                        status = excluded.status,
                        plan_json = excluded.plan_json,
                        results_json = excluded.results_json,
                        updated_at = excluded.updated_at
                    """,
                    (plan.plan_id, plan.status.value, plan_json, results_json, now),
                )

    def load_checkpoint(
        self, plan_id: str
    ) -> tuple[Plan, dict[str, TaskResult]] | None:
        """Load a persisted Plan and its completed TaskResults."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT plan_json, results_json FROM plan_checkpoints WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
        if not row:
            return None
        plan = Plan.from_dict(json.loads(row[0]))
        raw_results = json.loads(row[1])
        results = {k: TaskResult.from_dict(v) for k, v in raw_results.items()}
        # Reset any tasks that were mid-flight during a crash back to PENDING,
        # marking interrupted non-completed tasks so callers avoid blind side-effect retries.
        for task in plan.tasks:
            if task.status == TaskStatus.RUNNING:
                task.status = TaskStatus.PENDING
                plan.metadata.setdefault("interrupted_tasks", [])
                if task.task_id not in plan.metadata["interrupted_tasks"]:
                    plan.metadata["interrupted_tasks"].append(task.task_id)
        return plan, results

    def list_resumable_plans(self) -> list[str]:
        """Return plan_ids that were interrupted while running or paused."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT plan_id FROM plan_checkpoints WHERE status IN (?, ?, ?) ORDER BY updated_at DESC",
                (PlanStatus.CREATED.value, PlanStatus.RUNNING.value, PlanStatus.PAUSED.value),
            ).fetchall()
        return [str(r[0]) for r in rows]

    def prepare_retry_plan(self, plan_id: str) -> tuple[Plan, dict[str, TaskResult]] | None:
        """Load a checkpoint and reset failed/skipped/cancelled tasks for retry."""
        loaded = self.load_checkpoint(plan_id)
        if loaded is None:
            return None
        plan, prev_results = loaded
        kept_results: dict[str, TaskResult] = {}
        for task in plan.tasks:
            prev = prev_results.get(task.task_id)
            if task.status == TaskStatus.COMPLETED and prev and prev.success:
                kept_results[task.task_id] = prev
            else:
                task.status = TaskStatus.WAITING if task.dependencies else TaskStatus.PENDING
                task.retry_count = 0
                task.finished_at = None
        plan.status = PlanStatus.CREATED
        return plan, kept_results

    @staticmethod
    def build_fallback_task(
        failed_task: Task, registry: ToolRegistry
    ) -> Task | None:
        """Return an alternative Task if a fallback tool is available."""
        alt_tool = failed_task.fallback_tool or _DEFAULT_ALTERNATIVES.get(failed_task.tool)
        if not alt_tool or alt_tool == failed_task.tool or not registry.has(alt_tool):
            return None
        params = dict(
            failed_task.fallback_parameters
            if failed_task.fallback_parameters is not None
            else failed_task.parameters
        )
        return Task(
            task_id=failed_task.task_id,
            tool=alt_tool,
            parameters=params,
            description=failed_task.description or f"Fallback via {alt_tool}",
            dependencies=list(failed_task.dependencies),
            agent_role=failed_task.agent_role,
            priority=failed_task.priority,
            timeout=failed_task.timeout,
            max_retries=0,
            target=failed_task.target,
        )
