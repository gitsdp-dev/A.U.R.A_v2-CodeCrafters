"""Reorder resolution strategies per app based on local historical success."""

from __future__ import annotations

import sqlite3
from pathlib import Path


class StrategyOptimizer:
    """Prefer resolution strategies that previously succeeded per app."""

    _DEFAULT_ORDER = ("structured", "ocr", "visual")

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (Path.cwd() / "memory" / "screen_learning.db")

    def preferred_strategies(self, app_name: str) -> tuple[str, ...]:
        if not app_name or not self.db_path.is_file():
            return self._DEFAULT_ORDER
        try:
            with sqlite3.connect(self.db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT winning_strategy, COUNT(*) as wins
                    FROM task_runs
                    WHERE success = 1 AND app_name = ?
                    GROUP BY winning_strategy
                    ORDER BY wins DESC
                    """,
                    (app_name,),
                ).fetchall()
        except Exception:
            return self._DEFAULT_ORDER

        if not rows:
            return self._DEFAULT_ORDER

        # Always keep structured first unless another strategy clearly dominates,
        # and normalize strategy names.
        mapping = {"dom": "structured", "uia": "structured", "structured": "structured", "ocr": "ocr", "visual": "visual"}
        ordered: list[str] = []
        for strat, _ in rows:
            norm = mapping.get(str(strat).casefold())
            if norm and norm not in ordered:
                ordered.append(norm)
        for fallback in self._DEFAULT_ORDER:
            if fallback not in ordered:
                ordered.append(fallback)
        return tuple(ordered)
