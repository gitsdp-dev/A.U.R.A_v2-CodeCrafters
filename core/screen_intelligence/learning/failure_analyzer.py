"""Local failure analyzer over SQLite task_runs."""

from __future__ import annotations

import sqlite3
from pathlib import Path


class FailureAnalyzer:
    """Summarize recurring failure reasons per app."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (Path.cwd() / "memory" / "screen_learning.db")

    def top_failures(self, app_name: str = "", limit: int = 5) -> list[tuple[str, int]]:
        if not self.db_path.is_file():
            return []
        with sqlite3.connect(self.db_path) as conn:
            if app_name:
                rows = conn.execute(
                    """
                    SELECT failure_reason, COUNT(*) as cnt
                    FROM task_runs
                    WHERE success = 0 AND app_name = ? AND failure_reason != ''
                    GROUP BY failure_reason
                    ORDER BY cnt DESC
                    LIMIT ?
                    """,
                    (app_name, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT failure_reason, COUNT(*) as cnt
                    FROM task_runs
                    WHERE success = 0 AND failure_reason != ''
                    GROUP BY failure_reason
                    ORDER BY cnt DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [(str(r[0]), int(r[1])) for r in rows]
