"""Unit tests for TaskLockManager, ResourceManager, and ConcurrencyManager."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from core.orchestration.concurrency_manager import ConcurrencyManager
from core.orchestration.resource_manager import ResourceManager
from core.orchestration.task_locks import (
    FileConflictError,
    LockRequest,
    LockTimeoutError,
    TaskLockManager,
    get_file_version,
    infer_lock_requests,
    make_idempotency_key,
    verify_file_version,
)
from core.orchestration.task_state import Task
from core.orchestration.tool_registry import ToolMetadata


def test_shared_and_exclusive_lock_semantics() -> None:
    lm = TaskLockManager(default_timeout=0.15)

    async def _run() -> None:
        active_readers = 0
        peak_readers = 0

        async def reader() -> None:
            nonlocal active_readers, peak_readers
            async with lm.acquire([LockRequest("file", "notes.txt", "shared")]):
                active_readers += 1
                peak_readers = max(peak_readers, active_readers)
                await asyncio.sleep(0.05)
                active_readers -= 1

        await asyncio.gather(reader(), reader())
        assert peak_readers == 2

        async with lm.acquire([LockRequest("file", "main.py", "exclusive")]):
            with pytest.raises(LockTimeoutError):
                async with lm.acquire(
                    [LockRequest("file", "main.py", "shared")], timeout=0.05
                ):
                    pass

    asyncio.run(_run())


def test_file_version_conflict_detection() -> None:
    with tempfile.NamedTemporaryFile("w", delete=False) as tf:
        tf.write("v1")
        path = tf.name
    try:
        v1 = get_file_version(path)
        Path(path).write_text("v2-changed", encoding="utf-8")
        with pytest.raises(FileConflictError):
            verify_file_version(path, v1)
    finally:
        Path(path).unlink(missing_ok=True)


def test_resource_limits_and_idempotency() -> None:
    rm = ResourceManager()
    assert rm.get_limit("browser") == 1
    assert rm.get_limit("desktop") == 1
    assert rm.get_limit("model") == 1
    assert 1 <= rm.get_limit("network") <= 3

    k1 = make_idempotency_key("web_search", {"q": "aura", "n": 3})
    k2 = make_idempotency_key("web_search", {"n": 3, "q": "aura"})
    assert k1 == k2

    reqs = infer_lock_requests(
        Task(tool="file_controller", parameters={"path": "main.py"}),
        ToolMetadata("file_controller", "edit", resource="disk", read_only=False),
    )
    assert reqs and reqs[0].mode == "exclusive"

    cm = ConcurrencyManager(rm, max_total_workers=3)
    assert cm.active_count == 0
