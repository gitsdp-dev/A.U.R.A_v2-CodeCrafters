"""Task, TaskResult, Plan, and status definitions for orchestration."""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class TaskStatus(str, Enum):
    PENDING = "pending"
    WAITING = "waiting"
    RUNNING = "running"
    PAUSED = "paused"
    AWAITING_PERMISSION = "awaiting_permission"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


class PlanStatus(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class Task:
    """A single node in an orchestration DAG."""

    tool: str
    parameters: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    task_id: str = field(default_factory=lambda: f"task_{uuid.uuid4().hex[:8]}")
    dependencies: list[str] = field(default_factory=list)
    agent_role: str = "orchestrator"
    priority: int = 50
    timeout: float | None = None
    max_retries: int = 1
    condition: str = "on_success"  # "on_success" | "on_failure" | "always"
    fallback_tool: str | None = None
    fallback_parameters: dict[str, Any] | None = None
    target: str = ""
    status: TaskStatus = TaskStatus.PENDING
    retry_count: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        raw = dict(data)
        if "status" in raw and not isinstance(raw["status"], TaskStatus):
            raw["status"] = TaskStatus(str(raw["status"]))
        allowed = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in raw.items() if k in allowed})


@dataclass
class TaskResult:
    """Structured outcome returned by every orchestrated task."""

    task_id: str
    tool: str
    status: TaskStatus
    success: bool
    output: Any = None
    evidence: list[str] = field(default_factory=list)
    confidence: float = 0.0
    errors: list[str] = field(default_factory=list)
    execution_time: float = 0.0
    verified: bool = False
    verification_notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskResult":
        raw = dict(data)
        if "status" in raw and not isinstance(raw["status"], TaskStatus):
            raw["status"] = TaskStatus(str(raw["status"]))
        allowed = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in raw.items() if k in allowed})


@dataclass
class Plan:
    """A validated DAG of Tasks for a user request."""

    request: str
    tasks: list[Task] = field(default_factory=list)
    plan_id: str = field(default_factory=lambda: f"plan_{uuid.uuid4().hex[:10]}")
    status: PlanStatus = PlanStatus.CREATED
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)

    def task_map(self) -> dict[str, Task]:
        return {t.task_id: t for t in self.tasks}

    def independent_task_count(self) -> int:
        """Count tasks that can start with zero dependencies or form parallel waves."""
        if len(self.tasks) < 2:
            return len(self.tasks)
        # Count distinct tasks in the widest topological wave
        deps = {t.task_id: set(t.dependencies) for t in self.tasks}
        done: set[str] = set()
        max_wave = 0
        while len(done) < len(deps):
            wave = [tid for tid, d in deps.items() if tid not in done and d.issubset(done)]
            if not wave:
                break
            max_wave = max(max_wave, len(wave))
            done.update(wave)
        return max_wave

    def has_parallelism(self) -> bool:
        """True only if at least 2 tasks can run concurrently in some wave."""
        return len(self.tasks) >= 2 and self.independent_task_count() >= 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "request": self.request,
            "tasks": [t.to_dict() for t in self.tasks],
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Plan":
        tasks = [Task.from_dict(item) for item in data.get("tasks", [])]
        status_raw = data.get("status", PlanStatus.CREATED.value)
        status = (
            status_raw
            if isinstance(status_raw, PlanStatus)
            else PlanStatus(str(status_raw))
        )
        return cls(
            plan_id=str(data.get("plan_id") or f"plan_{uuid.uuid4().hex[:10]}"),
            request=str(data.get("request") or ""),
            tasks=tasks,
            status=status,
            created_at=float(data.get("created_at") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
            metadata=dict(data.get("metadata") or {}),
        )
