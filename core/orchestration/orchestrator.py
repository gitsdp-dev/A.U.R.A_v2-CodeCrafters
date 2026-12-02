"""Main Orchestrator entry point: route -> plan -> schedule -> execute -> aggregate -> verify."""
from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .agent_manager import AgentManager, build_aura_provider
from .concurrency_manager import ConcurrencyManager
from .dag_scheduler import DAGScheduler
from .dependency_resolver import resolve_task_parameters, serialize_target_conflicts
from .failure_recovery import FailureRecoveryManager
from .orchestration_settings import (
    get_logger,
    is_orchestration_enabled,
    load_settings,
    save_settings,
)
from .parallel_executor import ParallelExecutor
from .resource_manager import ResourceManager
from .result_aggregator import AggregatedResult, ResultAggregator
from .task_locks import (
    TaskLockManager,
    get_file_version,
    infer_lock_requests,
    make_idempotency_key,
    verify_file_version,
)
from .task_memory import TaskMemoryStore
from .task_planner import LLMProvider, TaskPlanner, is_multi_task_candidate, validate_plan_dict
from .task_state import Plan, PlanStatus, Task, TaskResult, TaskStatus
from .tool_registry import ToolRegistry
from .verification_engine import VerificationEngine

_LOG = get_logger("aura.orchestration.orchestrator")


@dataclass
class OrchestratorOutcome:
    """Result returned to main.py / callers."""

    handled: bool
    reply: str = ""
    plan: Plan | None = None
    aggregated: AggregatedResult | None = None
    fallback_reason: str = ""
    used_memory_strategy: bool = False


@dataclass
class BackgroundLaunchResult:
    """Immediate response when launching a multi-step plan in the background."""

    started: bool
    plan_id: str = ""
    plan: Plan | None = None
    acknowledgement: str = ""
    fallback_reason: str = ""


class Orchestrator:
    """Coordinates parallel, verified tool execution for multi-part requests."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        provider: LLMProvider | None = None,
        notify_status: Callable[[str, str], None] | None = None,
        on_monitor_update: Callable[[dict[str, Any]], None] | None = None,
        settings_path: Any = None,
        db_path: Any = None,
    ) -> None:
        self.registry = registry
        self._settings_path = settings_path
        cfg = load_settings(settings_path)
        self.provider = provider or build_aura_provider("auto")
        self.agent_manager = AgentManager(registry, self.provider)
        self.planner = TaskPlanner(
            registry,
            self.provider,
            max_tasks=int(cfg.get("max_plan_tasks", 12)),
            timeout=float(cfg.get("planner_timeout", 20.0)),
        )
        self.resource_manager = ResourceManager(cfg.get("resource_limits"))
        self.concurrency_manager = ConcurrencyManager(
            self.resource_manager,
            max_total_workers=int(cfg.get("max_total_workers", 6)),
        )
        self.lock_manager = TaskLockManager()
        self.executor = ParallelExecutor(
            registry,
            max_workers=int(cfg.get("max_total_workers", 6)),
            default_timeout=float(cfg.get("default_task_timeout", 45.0)),
        )
        self.recovery = FailureRecoveryManager(db_path=db_path)
        self.memory = TaskMemoryStore(db_path=db_path)
        self.verifier = VerificationEngine()
        self.aggregator = ResultAggregator()
        self._notify_status = notify_status
        self._on_monitor_update = on_monitor_update
        self._active_plan: Plan | None = None
        self._active_scheduler: DAGScheduler | None = None
        self._jobs_lock = threading.Lock()
        self._background_jobs: dict[str, dict[str, Any]] = {}
        self._last_finished_plan: Plan | None = None

    def is_enabled(self) -> bool:
        return is_orchestration_enabled(self._settings_path)

    def should_handle(self, request: str) -> bool:
        """Fast router: only multi-task candidates enter orchestration."""
        if not self.is_enabled():
            return False
        return is_multi_task_candidate(request)

    def _emit_status(self, title: str, body: str) -> None:
        if self._notify_status is not None:
            try:
                self._notify_status(title, body)
            except Exception:
                pass

    def _emit_monitor(self) -> None:
        if self._on_monitor_update is not None:
            try:
                self._on_monitor_update(self.get_monitor_snapshot())
            except Exception:
                pass

    def active_job_count(self) -> int:
        with self._jobs_lock:
            return len(self._background_jobs)

    def get_monitor_snapshot(self) -> dict[str, Any]:
        """Return thread-safe snapshot across all active background plans."""
        with self._jobs_lock:
            plans = [job["plan"] for job in self._background_jobs.values()]
        if not plans and self._active_plan is not None:
            plans = [self._active_plan]
        elif not plans and self._last_finished_plan is not None:
            plans = [self._last_finished_plan]

        tasks_view: list[dict[str, str]] = []
        queued = 0
        running = 0
        for plan in plans:
            for t in plan.tasks:
                st = t.status.value
                if st in ("pending", "waiting"):
                    queued += 1
                elif st == "running":
                    running += 1
                tasks_view.append({
                    "plan_id": plan.plan_id,
                    "task_id": t.task_id,
                    "tool": t.tool,
                    "description": t.description or t.tool,
                    "status": st,
                })
        primary = plans[0] if plans else None
        return {
            "enabled": self.is_enabled(),
            "active_jobs": len(plans) if self._background_jobs else 0,
            "active_workers": max(running, self.concurrency_manager.active_count),
            "queued_tasks": queued,
            "plan_id": primary.plan_id if primary else "",
            "plan_status": primary.status.value if primary else "idle",
            "tasks": tasks_view,
        }

    def cancel_active(self, plan_id: str | None = None) -> bool:
        """Cancel a specific background plan or all active plans."""
        cancelled = False
        with self._jobs_lock:
            targets = (
                [self._background_jobs[plan_id]]
                if (plan_id and plan_id in self._background_jobs)
                else list(self._background_jobs.values())
            )
            schedulers = [job["scheduler"] for job in targets]
        if self._active_scheduler is not None and plan_id is None:
            schedulers.append(self._active_scheduler)
        for sched in schedulers:
            sched.cancel()
            cancelled = True
        if cancelled:
            self._emit_status("Task Queue", "Cancelled active background tasks.")
            self._emit_monitor()
        return cancelled

    def trigger_kill_switch(self, active: bool = True) -> None:
        save_settings({"kill_switch_triggered": bool(active)}, self._settings_path)

    async def _build_plan(self, request: str, cfg: dict[str, Any]) -> tuple[Plan, bool]:
        """Resolve a Plan from verified memory or the single-call LLM planner."""
        if cfg.get("memory_reuse_enabled", True):
            tmpl = self.memory.find_similar_strategy(
                request,
                min_similarity=float(cfg.get("memory_similarity_threshold", 0.72)),
            )
            if tmpl:
                try:
                    plan = validate_plan_dict(
                        {"tasks": tmpl},
                        self.registry,
                        request=request,
                        max_tasks=int(cfg.get("max_plan_tasks", 12)),
                    )
                    return plan, True
                except Exception:
                    pass
        plan = await self.planner.plan(request)
        return plan, False

    async def start_background(
        self,
        request: str,
        *,
        on_complete: Callable[[OrchestratorOutcome], Any] | None = None,
    ) -> BackgroundLaunchResult:
        """Launch a multi-step plan in the background and return immediately.

        Allows A.U.R.A. to ask for another task right away and execute multiple
        background plans simultaneously under shared locks and concurrency caps.
        """
        if not self.should_handle(request):
            return BackgroundLaunchResult(started=False, fallback_reason="router_skipped")

        cfg = load_settings(self._settings_path)
        started_at = time.perf_counter()
        try:
            plan, used_memory = await self._build_plan(request, cfg)
            if not plan.has_parallelism():
                return BackgroundLaunchResult(
                    started=False,
                    plan=plan,
                    fallback_reason="single_or_serial_plan",
                )

            plan = serialize_target_conflicts(plan)
            scheduler = DAGScheduler(
                on_update=lambda p, _t: (
                    self.recovery.save_checkpoint(p, {}),
                    self._emit_monitor(),
                )
            )
            verify_flag = bool(cfg.get("verification_enabled", True))

            async def _run_bg() -> None:
                try:
                    results = await self._execute_plan_with_scheduler(
                        plan, scheduler, verify=verify_flag
                    )
                    aggregated = self.aggregator.aggregate(plan, results)
                    elapsed = time.perf_counter() - started_at
                    self.memory.record_execution(
                        plan,
                        results,
                        total_duration=elapsed,
                        resource_snapshot=self.resource_manager.all_limits(),
                    )
                    self._emit_status(
                        "Task Queue",
                        f"Completed {aggregated.verified_count}/{len(plan.tasks)} tasks.",
                    )
                    outcome = OrchestratorOutcome(
                        handled=True,
                        reply=aggregated.summary,
                        plan=plan,
                        aggregated=aggregated,
                        used_memory_strategy=used_memory,
                    )
                except Exception as exc:
                    _LOG.exception("Background orchestration failed: %s", exc)
                    outcome = OrchestratorOutcome(
                        handled=False,
                        plan=plan,
                        fallback_reason=f"background_error: {exc}",
                    )
                finally:
                    with self._jobs_lock:
                        self._background_jobs.pop(plan.plan_id, None)
                        self._last_finished_plan = plan
                    self._emit_monitor()

                if on_complete is not None:
                    try:
                        maybe = on_complete(outcome)
                        if asyncio.iscoroutine(maybe):
                            await maybe
                    except Exception as cb_exc:
                        _LOG.warning("Background completion callback failed: %s", cb_exc)

            aio_task = asyncio.create_task(_run_bg())
            with self._jobs_lock:
                prior_count = len(self._background_jobs)
                self._background_jobs[plan.plan_id] = {
                    "plan": plan,
                    "scheduler": scheduler,
                    "task": aio_task,
                }
            self._emit_status(
                "Task Queue",
                f"Started {len(plan.tasks)} background tasks.",
            )
            self._emit_monitor()

            if prior_count > 0:
                ack = (
                    "Very well, sir — I have set that in motion alongside your "
                    "existing background tasks. Would there be anything else?"
                )
            else:
                ack = (
                    "Certainly, sir — I have started that in the background for you. "
                    "Is there anything else I may attend to while that runs?"
                )
            return BackgroundLaunchResult(
                started=True,
                plan_id=plan.plan_id,
                plan=plan,
                acknowledgement=ack,
            )
        except Exception as exc:
            _LOG.exception("Failed to launch background plan: %s", exc)
            return BackgroundLaunchResult(
                started=False,
                fallback_reason=f"orchestrator_error: {exc}",
            )

    async def wait_all_background(self, timeout: float | None = None) -> None:
        """Await all currently running background orchestration jobs."""
        with self._jobs_lock:
            tasks = [job["task"] for job in self._background_jobs.values()]
        if not tasks:
            return
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=timeout,
        )

    async def handle_request(self, request: str) -> OrchestratorOutcome:
        """Route, plan, execute, verify, and aggregate a request with safe fallback."""
        if not self.should_handle(request):
            return OrchestratorOutcome(handled=False, fallback_reason="router_skipped")

        cfg = load_settings(self._settings_path)
        started = time.perf_counter()
        try:
            plan, used_memory = await self._build_plan(request, cfg)

            # Single-tool or sequential-only plans stay on the existing legacy path
            if not plan.has_parallelism():
                return OrchestratorOutcome(
                    handled=False,
                    plan=plan,
                    fallback_reason="single_or_serial_plan",
                )

            plan = serialize_target_conflicts(plan)
            results = await self.execute_plan(plan, verify=bool(cfg.get("verification_enabled", True)))
            aggregated = self.aggregator.aggregate(plan, results)
            elapsed = time.perf_counter() - started
            self.memory.record_execution(
                plan,
                results,
                total_duration=elapsed,
                resource_snapshot=self.resource_manager.all_limits(),
            )
            self._emit_status(
                "Task Queue",
                f"Completed {aggregated.verified_count}/{len(plan.tasks)} tasks.",
            )
            return OrchestratorOutcome(
                handled=True,
                reply=aggregated.summary,
                plan=plan,
                aggregated=aggregated,
                used_memory_strategy=used_memory,
            )
        except Exception as exc:
            _LOG.exception("Orchestrator failed; falling back to legacy path: %s", exc)
            return OrchestratorOutcome(
                handled=False,
                fallback_reason=f"orchestrator_error: {exc}",
            )

    async def execute_plan(
        self, plan: Plan, *, verify: bool = True
    ) -> dict[str, TaskResult]:
        """Execute a validated Plan DAG with locks, concurrency limits, and recovery."""
        scheduler = DAGScheduler(
            on_update=lambda p, _t: (
                self.recovery.save_checkpoint(p, {}),
                self._emit_monitor(),
            )
        )
        self._active_plan = plan
        self._active_scheduler = scheduler
        self._emit_status("Task Queue", f"Running {len(plan.tasks)} tasks...")
        self._emit_monitor()
        try:
            return await self._execute_plan_with_scheduler(plan, scheduler, verify=verify)
        finally:
            self._active_scheduler = None
            self._last_finished_plan = plan
            self._emit_monitor()

    async def _execute_plan_with_scheduler(
        self,
        plan: Plan,
        scheduler: DAGScheduler,
        *,
        verify: bool = True,
    ) -> dict[str, TaskResult]:

        async def _run_task(task: Task, prior_results: dict[str, TaskResult]) -> TaskResult:
            entry = self.registry.get(task.tool)
            if entry is None:
                return TaskResult(
                    task_id=task.task_id,
                    tool=task.tool,
                    status=TaskStatus.FAILED,
                    success=False,
                    errors=[f"Unknown tool: {task.tool}"],
                )
            meta = entry.metadata
            resolved_params = resolve_task_parameters(task, prior_results)
            idem_key = make_idempotency_key(task.tool, resolved_params)
            if meta.idempotent:
                hit, cached = self.lock_manager.get_cached_idempotent(idem_key)
                if hit and isinstance(cached, TaskResult):
                    return cached

            lock_reqs = infer_lock_requests(task, meta)
            target_path = (
                task.target
                or str(
                    resolved_params.get("path")
                    or resolved_params.get("file_path")
                    or ""
                ).strip()
            )
            pre_version = (
                get_file_version(target_path)
                if (target_path and not meta.read_only and meta.resource == "disk")
                else None
            )

            async with self.concurrency_manager.acquire(task.task_id, meta):
                async with self.lock_manager.acquire(lock_reqs):
                    if pre_version is not None:
                        verify_file_version(target_path, pre_version)
                    res = await self.executor.execute(
                        task,
                        cancel_event=scheduler.cancel_event,
                        resolve_params=lambda _t: resolved_params,
                    )

            # Alternative tool recovery if primary failed and not cancelled
            if (
                not res.success
                and res.status == TaskStatus.FAILED
                and not scheduler.cancel_event.is_set()
            ):
                alt_task = self.recovery.build_fallback_task(task, self.registry)
                if alt_task is not None:
                    alt_entry = self.registry.get(alt_task.tool)
                    if alt_entry is not None:
                        async with self.concurrency_manager.acquire(alt_task.task_id, alt_entry.metadata):
                            alt_res = await self.executor.execute(
                                alt_task, cancel_event=scheduler.cancel_event
                            )
                        if alt_res.success:
                            res = alt_res

            if verify:
                res = self.verifier.verify(task, res, meta)
            if meta.idempotent and res.success:
                self.lock_manager.store_idempotent(idem_key, res)
            return res

        try:
            results = await scheduler.schedule(plan, _run_task)
            self.recovery.save_checkpoint(plan, results)
            return results
        finally:
            self._active_scheduler = None
            self._emit_monitor()

    async def resume_plan(self, plan_id: str) -> OrchestratorOutcome | None:
        """Resume an interrupted plan from SQLite checkpoint."""
        loaded = self.recovery.load_checkpoint(plan_id)
        if loaded is None:
            return None
        plan, _prev = loaded
        results = await self.execute_plan(plan)
        aggregated = self.aggregator.aggregate(plan, results)
        return OrchestratorOutcome(
            handled=True,
            reply=aggregated.summary,
            plan=plan,
            aggregated=aggregated,
        )

    def shutdown(self) -> None:
        self.cancel_active()
        self.executor.shutdown(wait=False)
