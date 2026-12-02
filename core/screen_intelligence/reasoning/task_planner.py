"""Persistent task state and checkpoint management independent of chat history."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from core.screen_intelligence.models import (
    ControlMode,
    StepStatus,
    TaskState,
    TaskStep,
)


class TaskPlanner:
    """Creates, checkpoints, and resumes persistent TaskState objects."""

    def __init__(self, checkpoint_dir: Path | None = None) -> None:
        self.checkpoint_dir = checkpoint_dir or (Path.cwd() / "memory" / "screen_tasks")
        self.checkpoint_dir.mkdir(parents=True, exist_ok=True)

    def create_task(
        self,
        goal: str,
        steps: list[TaskStep] | None = None,
        *,
        mode: ControlMode = ControlMode.POLITE,
        max_retries: int = 3,
    ) -> TaskState:
        state = TaskState(
            task_id=uuid.uuid4().hex[:12],
            goal=goal,
            mode=mode,
            steps=list(steps or []),
            max_retries=max_retries,
        )
        self.save_checkpoint(state)
        return state

    def save_checkpoint(self, state: TaskState) -> Path:
        state.updated_at = time.time()
        path = self.checkpoint_dir / f"{state.task_id}.json"
        payload = {
            "task_id": state.task_id,
            "goal": state.goal,
            "mode": state.mode.value,
            "current_step_index": state.current_step_index,
            "retry_count": state.retry_count,
            "max_retries": state.max_retries,
            "status": state.status,
            "failure_reasons": state.failure_reasons,
            "ai_calls": state.ai_calls,
            "user_interruptions": state.user_interruptions,
            "created_at": state.created_at,
            "updated_at": state.updated_at,
            "steps": [
                {
                    "step_id": s.step_id,
                    "description": s.description,
                    "action_type": s.action_type,
                    "target_query": s.target_query,
                    "text": s.text,
                    "expected_state": s.expected_state,
                    "status": s.status.value,
                    "verified": s.verified,
                    "retries": s.retries,
                    "failure_reasons": s.failure_reasons,
                    "strategy_used": s.strategy_used,
                    "evidence": s.evidence,
                }
                for s in state.steps
            ],
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
        return path

    def load_checkpoint(self, task_id: str) -> TaskState | None:
        path = self.checkpoint_dir / f"{task_id}.json"
        if not path.is_file():
            return None
        raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        steps = [
            TaskStep(
                step_id=s["step_id"],
                description=s["description"],
                action_type=s["action_type"],
                target_query=s.get("target_query", ""),
                text=s.get("text", ""),
                expected_state=s.get("expected_state", {}),
                status=StepStatus(s.get("status", "pending")),
                verified=bool(s.get("verified", False)),
                retries=int(s.get("retries", 0)),
                failure_reasons=list(s.get("failure_reasons", [])),
                strategy_used=s.get("strategy_used", ""),
                evidence=s.get("evidence", ""),
            )
            for s in raw.get("steps", [])
        ]
        # Resume from the first non-verified step
        resume_idx = len(steps)
        for idx, st in enumerate(steps):
            if not st.verified:
                resume_idx = idx
                break
        return TaskState(
            task_id=raw["task_id"],
            goal=raw["goal"],
            mode=ControlMode(raw.get("mode", "polite")),
            steps=steps,
            current_step_index=resume_idx,
            retry_count=int(raw.get("retry_count", 0)),
            max_retries=int(raw.get("max_retries", 3)),
            status=raw.get("status", "running"),
            failure_reasons=list(raw.get("failure_reasons", [])),
            ai_calls=int(raw.get("ai_calls", 0)),
            user_interruptions=int(raw.get("user_interruptions", 0)),
            created_at=float(raw.get("created_at", time.time())),
            updated_at=float(raw.get("updated_at", time.time())),
        )
