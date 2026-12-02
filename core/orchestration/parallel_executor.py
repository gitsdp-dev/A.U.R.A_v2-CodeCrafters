"""Parallel task executor using ThreadPoolExecutor and optional ProcessPoolExecutor."""
from __future__ import annotations

import asyncio
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from typing import Any, Callable

from .orchestration_settings import get_logger
from .task_state import Task, TaskResult, TaskStatus
from .tool_registry import OrchestratedTool, ToolRegistry

_LOG = get_logger("aura.orchestration.parallel_executor")


def _can_use_process_pool(tool: OrchestratedTool) -> bool:
    """ProcessPoolExecutor is only safe for pure top-level picklable functions."""
    if tool.is_async or tool.metadata.resource != "cpu":
        return False
    fn = tool.invoker
    return getattr(fn, "__module__", "__main__") != "__main__" and "<locals>" not in getattr(
        fn, "__qualname__", "<locals>"
    )


class ParallelExecutor:
    """Executes individual tasks with timeouts, bounded retries, and pool isolation."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        max_workers: int = 6,
        max_process_workers: int = 2,
        default_timeout: float = 45.0,
    ) -> None:
        self.registry = registry
        self.default_timeout = float(default_timeout)
        self._thread_pool = ThreadPoolExecutor(
            max_workers=max(2, int(max_workers)),
            thread_name_prefix="aura-orch",
        )
        self._max_process_workers = max(1, int(max_process_workers))
        self._process_pool: ProcessPoolExecutor | None = None

    def _get_process_pool(self) -> ProcessPoolExecutor:
        if self._process_pool is None:
            self._process_pool = ProcessPoolExecutor(
                max_workers=self._max_process_workers
            )
        return self._process_pool

    async def execute(
        self,
        task: Task,
        *,
        cancel_event: asyncio.Event | None = None,
        resolve_params: Callable[[Task], dict[str, Any]] | None = None,
    ) -> TaskResult:
        """Execute a task with bounded retries, backoff, and per-task timeout."""
        tool = self.registry.get(task.tool)
        if tool is None:
            return TaskResult(
                task_id=task.task_id,
                tool=task.tool,
                status=TaskStatus.FAILED,
                success=False,
                errors=[f"Tool '{task.tool}' is not registered."],
            )

        timeout = float(task.timeout or tool.metadata.timeout or self.default_timeout)
        max_attempts = max(1, int(task.max_retries) + 1)
        errors: list[str] = []
        started = time.perf_counter()
        task.started_at = time.time()

        for attempt in range(max_attempts):
            if cancel_event is not None and cancel_event.is_set():
                task.status = TaskStatus.CANCELLED
                task.finished_at = time.time()
                return TaskResult(
                    task_id=task.task_id,
                    tool=task.tool,
                    status=TaskStatus.CANCELLED,
                    success=False,
                    errors=["Task cancelled before execution."],
                    execution_time=time.perf_counter() - started,
                )

            params = resolve_params(task) if resolve_params else dict(task.parameters)
            try:
                output = await asyncio.wait_for(
                    self._run_once(tool, params), timeout=timeout
                )
                elapsed = time.perf_counter() - started
                task.status = TaskStatus.COMPLETED
                task.finished_at = time.time()
                return TaskResult(
                    task_id=task.task_id,
                    tool=task.tool,
                    status=TaskStatus.COMPLETED,
                    success=True,
                    output=output,
                    confidence=0.85,
                    errors=errors,
                    execution_time=elapsed,
                )
            except asyncio.CancelledError:
                task.status = TaskStatus.CANCELLED
                task.finished_at = time.time()
                return TaskResult(
                    task_id=task.task_id,
                    tool=task.tool,
                    status=TaskStatus.CANCELLED,
                    success=False,
                    errors=[*errors, "Task cancelled."],
                    execution_time=time.perf_counter() - started,
                )
            except asyncio.TimeoutError:
                msg = f"Attempt {attempt + 1}/{max_attempts} timed out after {timeout:.1f}s"
                errors.append(msg)
                _LOG.warning("Task %s (%s): %s", task.task_id, task.tool, msg)
            except Exception as exc:
                msg = f"Attempt {attempt + 1}/{max_attempts} failed: {exc}"
                errors.append(msg)
                _LOG.warning("Task %s (%s): %s", task.task_id, task.tool, msg)

            task.retry_count = attempt + 1
            if attempt + 1 < max_attempts:
                await asyncio.sleep(min(2.0, 0.25 * (2**attempt)))

        elapsed = time.perf_counter() - started
        task.status = TaskStatus.FAILED
        task.finished_at = time.time()
        return TaskResult(
            task_id=task.task_id,
            tool=task.tool,
            status=TaskStatus.FAILED,
            success=False,
            errors=errors,
            execution_time=elapsed,
        )

    async def _run_once(self, tool: OrchestratedTool, params: dict[str, Any]) -> Any:
        if tool.is_async:
            return await tool.invoker(params)
        loop = asyncio.get_running_loop()
        if _can_use_process_pool(tool):
            try:
                return await loop.run_in_executor(
                    self._get_process_pool(), tool.invoker, params
                )
            except Exception as exc:
                _LOG.info(
                    "ProcessPool fallback to ThreadPool for %s: %s",
                    tool.metadata.name,
                    exc,
                )
        return await loop.run_in_executor(self._thread_pool, tool.invoker, params)

    def shutdown(self, wait: bool = False) -> None:
        self._thread_pool.shutdown(wait=wait)
        if self._process_pool is not None:
            self._process_pool.shutdown(wait=wait)
            self._process_pool = None
