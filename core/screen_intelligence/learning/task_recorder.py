"""Local SQLite + JSONL task outcome recorder (no sensitive screen content stored)."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from core.screen_intelligence.models import TaskState, VerificationResult


class TaskRecorder:
    """Record task outcomes, failure reasons, and winning strategies locally."""

    def __init__(
        self,
        db_path: Path | None = None,
        jsonl_path: Path | None = None,
    ) -> None:
        base = Path.cwd() / "memory"
        self.db_path = db_path or (base / "screen_learning.db")
        self.jsonl_path = jsonl_path or (base / "screen_learning.jsonl")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_runs (
                    task_id TEXT PRIMARY KEY,
                    goal_summary TEXT NOT NULL,
                    app_name TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    step_count INTEGER NOT NULL,
                    verified_steps INTEGER NOT NULL,
                    retries INTEGER NOT NULL,
                    ai_calls INTEGER NOT NULL,
                    user_interruptions INTEGER NOT NULL,
                    winning_strategy TEXT NOT NULL,
                    failure_reason TEXT NOT NULL,
                    duration_s REAL NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def record_task(
        self,
        state: TaskState,
        verification: VerificationResult,
        *,
        app_name: str = "general",
    ) -> None:
        verified_steps = sum(1 for s in state.steps if s.verified)
        strategies = [s.strategy_used for s in state.steps if s.verified and s.strategy_used]
        winning = strategies[-1] if strategies else "structured"
        failure = "; ".join(state.failure_reasons[:3])[:300]
        duration = max(0.0, time.time() - state.created_at)
        goal_summary = " ".join(state.goal.split())[:120]

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO task_runs (
                    task_id, goal_summary, app_name, mode, success, step_count,
                    verified_steps, retries, ai_calls, user_interruptions,
                    winning_strategy, failure_reason, duration_s, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state.task_id,
                    goal_summary,
                    app_name,
                    state.mode.value,
                    1 if verification.verified else 0,
                    len(state.steps),
                    verified_steps,
                    state.retry_count,
                    state.ai_calls,
                    state.user_interruptions,
                    winning,
                    failure,
                    duration,
                    state.created_at,
                ),
            )
            conn.commit()

        try:
            row = {
                "task_id": state.task_id,
                "app_name": app_name,
                "mode": state.mode.value,
                "success": verification.verified,
                "step_count": len(state.steps),
                "verified_steps": verified_steps,
                "winning_strategy": winning,
                "failure_reason": failure,
                "duration_s": round(duration, 3),
                "ts": time.time(),
            }
            with self.jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass
