"""Async DAG scheduler with partial-failure isolation and conditional branches."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from .orchestration_settings import get_logger
from .task_state import Plan, PlanStatus, Task, TaskResult, TaskStatus

_LOG = get_logger("aura.orchestration.dag_scheduler")

TaskRunner = Callable[[Task, dict[str, TaskResult]], Awaitable[TaskResult]]
StatusCallback = Callable[[Plan, Task | None], None]


class DAGScheduler:
    """Runs every ready task in a Plan concurrently while respecting dependencies."""

    def __init__(
        self,
        *,
        on_update: StatusCallback | None = None,
    ) -> None:
        self._on_update = on_update
        self._cancel_event = asyncio.Event()
        self._pause_event = asyncio.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def pause(self) -> None:
        self._pause_event.set()

    @property
    def cancel_event(self) -> asyncio.Event:
        return self._cancel_event

    @property
    def pause_event(self) -> asyncio.Event:
        return self._pause_event

    def _notify(self, plan: Plan, task: Task | None = None) -> None:
        if self._on_update is not None:
            try:
                self._on_update(plan, task)
            except Exception:
                pass

    @staticmethod
    def _should_skip(task: Task, dep_results: list[TaskResult]) -> bool:
        if not dep_results:
            return False
        cond = (task.condition or "on_success").lower()
        all_ok = all(r.success and r.status == TaskStatus.COMPLETED for r in dep_results)
        any_failed = any(
            (not r.success) or r.status in {TaskStatus.FAILED, TaskStatus.CANCELLED}
            for r in dep_results
        )
        all_skipped = all(r.status == TaskStatus.SKIPPED for r in dep_results)
        if all_skipped and cond != "always":
            return True
        if cond == "on_success":
            return not all_ok
        if cond == "on_failure":
            return not any_failed
        return False  # "always"

    async def schedule(
        self,
        plan: Plan,
        runner: TaskRunner,
    ) -> dict[str, TaskResult]:
        """Execute the Plan DAG until all tasks reach a terminal or paused state."""
        self._cancel_event.clear()
        self._pause_event.clear()
        plan.status = PlanStatus.RUNNING
        plan.updated_at = time.time()
        self._notify(plan, None)

        task_map = plan.task_map()
        results: dict[str, TaskResult] = {}
        running: dict[asyncio.Task[TaskResult], str] = {}
        pending: set[str] = {t.task_id for t in plan.tasks}

        for t in plan.tasks:
            if t.status in {TaskStatus.COMPLETED, TaskStatus.SKIPPED}:
                pending.discard(t.task_id)
                results[t.task_id] = TaskResult(
                    task_id=t.task_id,
                    tool=t.tool,
                    status=t.status,
                    success=(t.status == TaskStatus.COMPLETED),
                )
            elif t.status == TaskStatus.PAUSED:
                t.status = TaskStatus.WAITING if t.dependencies else TaskStatus.PENDING
            elif t.dependencies:
                t.status = TaskStatus.WAITING

        def _launch_ready() -> int:
            launched = 0
            for tid in sorted(
                list(pending),
                key=lambda k: (-task_map[k].priority, k),
            ):
                if self._cancel_event.is_set() or self._pause_event.is_set():
                    break
                task = task_map[tid]
                if not all(dep in results for dep in task.dependencies):
                    continue
                dep_res = [results[dep] for dep in task.dependencies]
                if self._should_skip(task, dep_res):
                    pending.discard(tid)
                    task.status = TaskStatus.SKIPPED
                    task.finished_at = time.time()
                    results[tid] = TaskResult(
                        task_id=tid,
                        tool=task.tool,
                        status=TaskStatus.SKIPPED,
                        success=False,
                        errors=["Skipped due to dependency condition."],
                    )
                    self._notify(plan, task)
                    launched += 1
                    continue

                pending.discard(tid)
                task.status = TaskStatus.RUNNING
                self._notify(plan, task)
                coro = runner(task, dict(results))
                aio_task: asyncio.Task[TaskResult] = asyncio.create_task(coro)
                running[aio_task] = tid
                launched += 1
            return launched

        while pending or running:
            progressed = _launch_ready()
            if self._cancel_event.is_set():
                for aio_t in list(running.keys()):
                    aio_t.cancel()
                for tid in list(pending):
                    pending.discard(tid)
                    t = task_map[tid]
                    t.status = TaskStatus.CANCELLED
                    t.finished_at = time.time()
                    results[tid] = TaskResult(
                        task_id=tid,
                        tool=t.tool,
                        status=TaskStatus.CANCELLED,
                        success=False,
                        errors=["Plan cancelled."],
                    )
                    self._notify(plan, t)
                if not running:
                    break

            if self._pause_event.is_set():
                for tid in list(pending):
                    pending.discard(tid)
                    t = task_map[tid]
                    t.status = TaskStatus.PAUSED
                    self._notify(plan, t)
                if not running:
                    break

            if not running:
                if pending and progressed > 0:
                    continue
                if pending:
                    for tid in list(pending):
                        pending.discard(tid)
                        t = task_map[tid]
                        t.status = TaskStatus.SKIPPED
                        t.finished_at = time.time()
                        results[tid] = TaskResult(
                            task_id=tid,
                            tool=t.tool,
                            status=TaskStatus.SKIPPED,
                            success=False,
                            errors=["Unresolvable dependency state."],
                        )
                        self._notify(plan, t)
                break

            done_set, _ = await asyncio.wait(
                running.keys(), return_when=asyncio.FIRST_COMPLETED
            )
            for aio_t in done_set:
                tid = running.pop(aio_t)
                task = task_map[tid]
                try:
                    res = aio_t.result()
                except asyncio.CancelledError:
                    task.status = TaskStatus.CANCELLED
                    res = TaskResult(
                        task_id=tid,
                        tool=task.tool,
                        status=TaskStatus.CANCELLED,
                        success=False,
                        errors=["Cancelled."],
                    )
                except Exception as exc:
                    task.status = TaskStatus.FAILED
                    _LOG.exception("Unhandled runner error for task %s", tid)
                    res = TaskResult(
                        task_id=tid,
                        tool=task.tool,
                        status=TaskStatus.FAILED,
                        success=False,
                        errors=[str(exc)],
                    )
                results[tid] = res
                self._notify(plan, task)

        # Compute final plan status
        if self._cancel_event.is_set():
            plan.status = PlanStatus.CANCELLED
        elif self._pause_event.is_set():
            plan.status = PlanStatus.PAUSED
        else:
            completed = sum(1 for r in results.values() if r.success)
            failed = sum(1 for r in results.values() if r.status == TaskStatus.FAILED)
            if failed == 0 and completed > 0:
                plan.status = PlanStatus.COMPLETED
            elif completed > 0:
                plan.status = PlanStatus.PARTIAL
            else:
                plan.status = PlanStatus.FAILED
        plan.updated_at = time.time()
        self._notify(plan, None)
        return results
