"""Async concurrency gate enforcing global, resource, and per-tool limits."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

from .resource_manager import ResourceManager
from .tool_registry import ToolMetadata


class ConcurrencyManager:
    """Coordinates asyncio semaphores across global, resource, and tool scopes."""

    def __init__(
        self,
        resource_manager: ResourceManager | None = None,
        *,
        max_total_workers: int = 6,
    ) -> None:
        self.resource_manager = resource_manager or ResourceManager()
        self._max_total = max(1, int(max_total_workers))
        self._global_sem = asyncio.Semaphore(self._max_total)
        self._resource_sems: dict[str, asyncio.Semaphore] = {}
        self._tool_sems: dict[str, asyncio.Semaphore] = {}
        self._active_tasks: set[str] = set()

    def _get_resource_sem(self, resource: str) -> asyncio.Semaphore:
        if resource not in self._resource_sems:
            limit = self.resource_manager.get_limit(resource)
            self._resource_sems[resource] = asyncio.Semaphore(max(1, limit))
        return self._resource_sems[resource]

    def _get_tool_sem(self, meta: ToolMetadata) -> asyncio.Semaphore:
        if meta.name not in self._tool_sems:
            limit = 1 if not meta.parallel_safe else max(1, int(meta.max_concurrency))
            self._tool_sems[meta.name] = asyncio.Semaphore(limit)
        return self._tool_sems[meta.name]

    @property
    def active_count(self) -> int:
        return len(self._active_tasks)

    @property
    def active_task_ids(self) -> list[str]:
        return sorted(self._active_tasks)

    @asynccontextmanager
    async def acquire(
        self, task_id: str, meta: ToolMetadata
    ) -> AsyncIterator[None]:
        """Acquire global, resource, and tool slots in a deterministic order."""
        res_sem = self._get_resource_sem(meta.resource)
        tool_sem = self._get_tool_sem(meta)
        async with self._global_sem:
            async with res_sem:
                async with tool_sem:
                    self._active_tasks.add(task_id)
                    try:
                        yield
                    finally:
                        self._active_tasks.discard(task_id)
