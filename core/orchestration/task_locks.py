"""Deadlock-safe shared/exclusive resource locks, idempotency, and file version checks."""
from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from .task_state import Task
from .tool_registry import ToolMetadata


class LockTimeoutError(TimeoutError):
    """Raised when a resource lock cannot be acquired within timeout."""


class FileConflictError(RuntimeError):
    """Raised when a file changed unexpectedly between check and write."""


@dataclass(frozen=True)
class LockRequest:
    resource: str
    target: str
    mode: str  # "shared" | "exclusive"

    @property
    def key(self) -> str:
        norm_target = _normalize_target(self.target)
        return f"{self.resource}:{norm_target}"


def _normalize_target(target: str) -> str:
    raw = str(target or "").strip()
    if not raw:
        return "global"
    if "/" in raw or "\\" in raw or "." in raw:
        try:
            return str(Path(raw).resolve()).lower()
        except OSError:
            return raw.lower()
    return raw.lower()


class _AsyncRWLock:
    """Async readers-writer lock (shared readers, exclusive writer)."""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._readers = 0
        self._writer = False

    async def acquire_shared(self) -> None:
        async with self._cond:
            while self._writer:
                await self._cond.wait()
            self._readers += 1

    async def release_shared(self) -> None:
        async with self._cond:
            self._readers = max(0, self._readers - 1)
            if self._readers == 0:
                self._cond.notify_all()

    async def acquire_exclusive(self) -> None:
        async with self._cond:
            while self._writer or self._readers > 0:
                await self._cond.wait()
            self._writer = True

    async def release_exclusive(self) -> None:
        async with self._cond:
            self._writer = False
            self._cond.notify_all()


def infer_lock_requests(task: Task, meta: ToolMetadata) -> list[LockRequest]:
    """Derive exact lock requests from tool metadata and invocation parameters."""
    reqs: list[LockRequest] = []
    target = task.target or str(
        task.parameters.get("path")
        or task.parameters.get("file_path")
        or task.parameters.get("target")
        or task.parameters.get("url")
        or ""
    ).strip()

    if meta.resource in {"browser", "desktop"}:
        reqs.append(LockRequest(resource=meta.resource, target="session", mode="exclusive"))
        reqs.append(LockRequest(resource="ui_session", target="desktop", mode="exclusive"))
    if meta.resource == "db" or "db" in task.tool.lower() or "memory_" in task.tool.lower():
        mode = "shared" if meta.read_only else "exclusive"
        reqs.append(LockRequest(resource="db", target=target or "sqlite", mode=mode))

    if target and (meta.resource in {"disk", "cpu"} or "file" in task.tool.lower() or "code" in task.tool.lower()):
        mode = "shared" if meta.read_only else "exclusive"
        reqs.append(LockRequest(resource="file", target=target, mode=mode))
    elif not meta.parallel_safe and not reqs:
        reqs.append(LockRequest(resource=meta.resource, target=target or task.tool, mode="exclusive"))

    # Deduplicate keeping strictest mode (exclusive > shared)
    merged: dict[str, LockRequest] = {}
    for req in reqs:
        existing = merged.get(req.key)
        if existing is None or (existing.mode == "shared" and req.mode == "exclusive"):
            merged[req.key] = req
    return sorted(merged.values(), key=lambda r: r.key)


def make_idempotency_key(tool: str, parameters: dict[str, Any]) -> str:
    payload = json.dumps({"tool": tool, "parameters": parameters}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def get_file_version(path_str: str) -> tuple[int, int] | None:
    """Return (mtime_ns, size) if file exists, else None."""
    if not path_str:
        return None
    p = Path(path_str)
    if not p.exists():
        return None
    st = p.stat()
    return (st.st_mtime_ns, st.st_size)


def verify_file_version(path_str: str, expected: tuple[int, int] | None) -> None:
    """Raise FileConflictError if file version changed since expected snapshot."""
    current = get_file_version(path_str)
    if current != expected:
        raise FileConflictError(
            f"File '{path_str}' was modified concurrently (expected {expected}, got {current})."
        )


class TaskLockManager:
    """Manages deadlock-safe ordered acquisition of shared/exclusive locks."""

    def __init__(self, default_timeout: float = 15.0) -> None:
        self._locks: dict[str, _AsyncRWLock] = {}
        self._default_timeout = float(default_timeout)
        self._idempotency_cache: dict[str, Any] = {}

    def _get_lock(self, key: str) -> _AsyncRWLock:
        if key not in self._locks:
            self._locks[key] = _AsyncRWLock()
        return self._locks[key]

    def get_cached_idempotent(self, key: str) -> tuple[bool, Any]:
        if key in self._idempotency_cache:
            return True, self._idempotency_cache[key]
        return False, None

    def store_idempotent(self, key: str, result: Any) -> None:
        self._idempotency_cache[key] = result

    @asynccontextmanager
    async def acquire(
        self,
        requests: list[LockRequest],
        *,
        timeout: float | None = None,
    ) -> AsyncIterator[None]:
        """Acquire all requested locks in sorted key order with timeout."""
        ordered = sorted(requests, key=lambda r: r.key)
        effective_timeout = self._default_timeout if timeout is None else float(timeout)
        acquired: list[tuple[_AsyncRWLock, str]] = []
        try:
            for req in ordered:
                rw = self._get_lock(req.key)
                coro = (
                    rw.acquire_exclusive()
                    if req.mode == "exclusive"
                    else rw.acquire_shared()
                )
                try:
                    await asyncio.wait_for(coro, timeout=effective_timeout)
                except asyncio.TimeoutError as exc:
                    raise LockTimeoutError(
                        f"Timed out waiting for {req.mode} lock on {req.key}"
                    ) from exc
                acquired.append((rw, req.mode))
            yield
        finally:
            for rw, mode in reversed(acquired):
                if mode == "exclusive":
                    await rw.release_exclusive()
                else:
                    await rw.release_shared()
