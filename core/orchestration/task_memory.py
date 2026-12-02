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

    def record_execution(
        self,
        plan: Plan,
        results: dict[str, TaskResult],
        *,
        total_duration: float,
        resource_snapshot: dict[str, Any] | None = None,
    ) -> bool:
        """Store plan, task runs, and promote strategy ONLY if all tasks are verified."""
        all_verified = bool(results) and all(
            r.success and r.verified for r in results.values()
        )
        now = time.time()
        with self._lock, closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO plan_history
                    (plan_id, request, status, verified, total_duration, plan_json, resource_snapshot_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        plan.plan_id,
                        plan.request,
                        plan.status.value,
                        1 if all_verified else 0,
                        float(total_duration),
                        json.dumps(plan.to_dict(), default=str),
                        json.dumps(resource_snapshot or {}, default=str),
                        now,
                    ),
                )
                for task in plan.tasks:
                    res = results.get(task.task_id)
                    if res is None:
                        continue
                    conn.execute(
                        """
                        INSERT INTO task_runs
                        (plan_id, task_id, tool, agent_role, status, success, verified, duration, errors_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            plan.plan_id,
                            task.task_id,
                            task.tool,
                            task.agent_role,
                            res.status.value,
                            1 if res.success else 0,
                            1 if res.verified else 0,
                            float(res.execution_time),
                            json.dumps(res.errors, default=str),
                            now,
                        ),
                    )
                if all_verified and plan.has_parallelism():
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
