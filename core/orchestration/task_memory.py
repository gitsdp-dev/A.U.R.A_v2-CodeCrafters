"""Local SQLite store for orchestration history and verified strategy reuse."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from .orchestration_settings import get_logger, load_settings
from .task_state import Plan, Task, TaskResult

_LOG = get_logger("aura.orchestration.task_memory")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(str(text or "").lower()))


def _jaccard_similarity(a: str, b: str) -> float:
    ta = _tokenize(a)
    tb = _tokenize(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


class TaskMemoryStore:
    """Persists plans, task outcomes, resource usage, and verified reusable strategies."""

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
                    CREATE TABLE IF NOT EXISTS plan_history (
                        plan_id TEXT PRIMARY KEY,
                        request TEXT NOT NULL,
                        status TEXT NOT NULL,
                        verified INTEGER NOT NULL,
                        total_duration REAL NOT NULL,
                        plan_json TEXT NOT NULL,
                        resource_snapshot_json TEXT NOT NULL,
                        model_calls INTEGER NOT NULL DEFAULT 0,
                        recovery_count INTEGER NOT NULL DEFAULT 0,
                        false_success_count INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS task_runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        plan_id TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        tool TEXT NOT NULL,
                        agent_role TEXT NOT NULL,
                        status TEXT NOT NULL,
                        success INTEGER NOT NULL,
                        verified INTEGER NOT NULL,
                        recovered INTEGER NOT NULL DEFAULT 0,
                        false_success INTEGER NOT NULL DEFAULT 0,
                        duration REAL NOT NULL,
                        errors_json TEXT NOT NULL,
                        created_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS verified_strategies (
                        strategy_id TEXT PRIMARY KEY,
                        request TEXT NOT NULL,
                        plan_template_json TEXT NOT NULL,
                        use_count INTEGER NOT NULL DEFAULT 1,
                        avg_duration REAL NOT NULL,
                        promoted_at REAL NOT NULL
                    )
                    """
                )
                # Safe migrations for pre-existing orchestration.db files
                for stmt in (
                    "ALTER TABLE plan_history ADD COLUMN model_calls INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE plan_history ADD COLUMN recovery_count INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE plan_history ADD COLUMN false_success_count INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE task_runs ADD COLUMN recovered INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE task_runs ADD COLUMN false_success INTEGER NOT NULL DEFAULT 0",
                ):
                    try:
                        conn.execute(stmt)
                    except sqlite3.OperationalError:
                        pass

    def record_execution(
        self,
        plan: Plan,
        results: dict[str, TaskResult],
        *,
        total_duration: float,
        resource_snapshot: dict[str, Any] | None = None,
        model_calls: int | None = None,
        recovery_count: int | None = None,
        false_success_count: int | None = None,
    ) -> bool:
        """Store plan, task runs, and promote strategy ONLY if all tasks are verified."""
        all_verified = bool(results) and all(
            r.success and r.verified for r in results.values()
        )
        m_calls = int(model_calls if model_calls is not None else plan.metadata.get("model_calls", 0))
        rec_count = int(recovery_count if recovery_count is not None else plan.metadata.get("recovery_count", 0))
        fs_count = int(false_success_count if false_success_count is not None else plan.metadata.get("false_success_count", 0))
        now = time.time()
        with self._lock, closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO plan_history
                    (plan_id, request, status, verified, total_duration, plan_json, resource_snapshot_json, model_calls, recovery_count, false_success_count, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        plan.plan_id,
                        plan.request,
                        plan.status.value,
                        1 if all_verified else 0,
                        float(total_duration),
                        json.dumps(plan.to_dict(), default=str),
                        json.dumps(resource_snapshot or {}, default=str),
                        m_calls,
                        rec_count,
                        fs_count,
                        now,
                    ),
                )
                recovered_ids = set(plan.metadata.get("recovered_tasks", []))
                false_success_ids = set(plan.metadata.get("false_success_tasks", []))
                for task in plan.tasks:
                    res = results.get(task.task_id)
                    if res is None:
                        continue
                    conn.execute(
                        """
                        INSERT INTO task_runs
                        (plan_id, task_id, tool, agent_role, status, success, verified, recovered, false_success, duration, errors_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            plan.plan_id,
                            task.task_id,
                            task.tool,
                            task.agent_role,
                            res.status.value,
                            1 if res.success else 0,
                            1 if res.verified else 0,
                            1 if task.task_id in recovered_ids else 0,
                            1 if task.task_id in false_success_ids else 0,
                            float(res.execution_time),
                            json.dumps(res.errors, default=str),
                            now,
                        ),
                    )
                if all_verified and len(plan.tasks) >= 2:
                    template = [
                        {
                            "id": t.task_id,
                            "tool": t.tool,
                            "parameters": t.parameters,
                            "description": t.description,
                            "dependencies": t.dependencies,
                            "agent_role": t.agent_role,
                            "condition": t.condition,
                            "target": t.target,
                        }
                        for t in plan.tasks
                    ]
                    conn.execute(
                        """
                        INSERT INTO verified_strategies
                        (strategy_id, request, plan_template_json, use_count, avg_duration, promoted_at)
                        VALUES (?, ?, ?, 1, ?, ?)
                        ON CONFLICT(strategy_id) DO UPDATE SET
                            use_count = use_count + 1,
                            avg_duration = (avg_duration + excluded.avg_duration) / 2.0
                        """,
                        (
                            plan.plan_id,
                            plan.request,
                            json.dumps(template, default=str),
                            float(total_duration),
                            now,
                        ),
                    )
        return all_verified

    def find_similar_strategy(
        self, request: str, *, min_similarity: float = 0.72
    ) -> list[dict[str, Any]] | None:
        """Return a verified plan template only if similarity >= min_similarity."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT request, plan_template_json FROM verified_strategies ORDER BY promoted_at DESC LIMIT 50"
            ).fetchall()
        best_score = 0.0
        best_template: list[dict[str, Any]] | None = None
        for past_req, tmpl_json in rows:
            score = _jaccard_similarity(request, str(past_req))
            if score >= min_similarity and score > best_score:
                best_score = score
                try:
                    best_template = json.loads(tmpl_json)
                except json.JSONDecodeError:
                    best_template = None
        return best_template

    def list_verified_strategies(self, limit: int = 20) -> list[dict[str, Any]]:
        """Read-only view for core/learning/ or diagnostics."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT strategy_id, request, use_count, avg_duration, promoted_at
                FROM verified_strategies
                ORDER BY promoted_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "strategy_id": r[0],
                "request": r[1],
                "use_count": r[2],
                "avg_duration": r[3],
                "promoted_at": r[4],
            }
            for r in rows
        ]

    def get_learning_summary(self, limit: int = 25) -> list[dict[str, Any]]:
        """Clean interface for core/learning/ to read verified orchestration outcomes."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT plan_id, request, status, verified, total_duration, created_at
                FROM plan_history
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "plan_id": r[0],
                "request": r[1],
                "status": r[2],
                "verified": bool(r[3]),
                "total_duration": r[4],
                "created_at": r[5],
            }
            for r in rows
        ]

    def get_metrics(self) -> dict[str, Any]:
        """Return orchestration accuracy, verification, recovery, and efficiency metrics."""
        with self._lock, closing(self._connect()) as conn:
            plan_row = conn.execute(
                """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN verified = 1 THEN 1 ELSE 0 END), 0),
                    COALESCE(AVG(total_duration), 0.0),
                    COALESCE(SUM(model_calls), 0),
                    COALESCE(SUM(recovery_count), 0),
                    COALESCE(SUM(false_success_count), 0)
                FROM plan_history
                """
            ).fetchone()
            step_row = conn.execute(
                """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN verified = 1 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN recovered = 1 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN false_success = 1 THEN 1 ELSE 0 END), 0)
                FROM task_runs
                """
            ).fetchone()

        total_plans = int(plan_row[0] or 0)
        ok_plans = int(plan_row[1] or 0)
        avg_dur = float(plan_row[2] or 0.0)
        total_model_calls = int(plan_row[3] or 0)
        total_recoveries = int(plan_row[4] or 0)
        plan_false_success = int(plan_row[5] or 0)

        total_steps = int(step_row[0] or 0)
        ok_steps = int(step_row[1] or 0)
        verified_steps = int(step_row[2] or 0)
        recovered_steps = int(step_row[3] or 0)
        false_success_steps = max(int(step_row[4] or 0), plan_false_success)

        return {
            "total_plans": total_plans,
            "verified_plans": ok_plans,
            "task_success_rate": round(ok_plans / total_plans, 4) if total_plans else 0.0,
            "total_steps": total_steps,
            "step_success_rate": round(ok_steps / total_steps, 4) if total_steps else 0.0,
            "false_success_rate": round(false_success_steps / total_steps, 4) if total_steps else 0.0,
            "recovery_rate": round(recovered_steps / max(1, total_steps - ok_steps + recovered_steps), 4)
            if (total_steps - ok_steps + recovered_steps) > 0
            else 0.0,
            "recoveries": max(total_recoveries, recovered_steps),
            "avg_execution_time": round(avg_dur, 4),
            "total_model_calls": total_model_calls,
            "verification_coverage": round(verified_steps / total_steps, 4) if total_steps else 0.0,
        }
