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
from .permission_gate import PermissionGate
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
        permission_gate: PermissionGate | None = None,
        notify_status: Callable[[str, str], None] | None = None,
        on_monitor_update: Callable[[dict[str, Any]], None] | None = None,
        settings_path: Any = None,
        db_path: Any = None,
    ) -> None:
        self.registry = registry
        self._settings_path = settings_path
        self._use_global_learning = db_path is None
        cfg = load_settings(settings_path)
        self.provider = provider or build_aura_provider("auto")
        self.agent_manager = AgentManager(registry, self.provider)
        self.permission_gate = permission_gate or PermissionGate()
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
        """Return thread-safe snapshot across all active or most recent plans."""
        with self._jobs_lock:
            plans = [job["plan"] for job in self._background_jobs.values()]
        if not plans and self._active_plan is not None:
            plans = [self._active_plan]
        elif not plans and self._last_finished_plan is not None:
            plans = [self._last_finished_plan]

        tasks_view: list[dict[str, Any]] = []
        queued = 0
        running = 0
        completed = 0
        failed = 0
        active_agents: set[str] = set()
        for plan in plans:
            for t in plan.tasks:
                st = t.status.value
                if st in ("pending", "waiting", "paused", "awaiting_permission"):
                    queued += 1
                elif st == "running":
                    running += 1
                    active_agents.add(t.agent_role)
                elif st == "completed":
                    completed += 1
                elif st in ("failed", "cancelled"):
                    failed += 1
                dur = (
                    round((t.finished_at - t.started_at), 2)
                    if (t.started_at is not None and t.finished_at is not None)
                    else 0.0
                )
                tasks_view.append({
                    "plan_id": plan.plan_id,
                    "task_id": t.task_id,
                    "tool": t.tool,
                    "agent_role": t.agent_role,
                    "description": t.description or t.tool,
                    "status": st,
                    "duration": dur,
                    "retries": t.retry_count,
                })
        primary = plans[0] if plans else None
        total = len(tasks_view)
        progress_pct = int(round((completed / total) * 100)) if total else 0
        res_snap = self.resource_manager.snapshot()
        perm_snap = self.permission_gate.snapshot()
        verif_status = "idle"
        if primary is not None:
            if primary.status == PlanStatus.COMPLETED:
                verif_status = "verified"
            elif primary.status == PlanStatus.PARTIAL:
                verif_status = "partial"
            elif primary.status in (PlanStatus.FAILED, PlanStatus.CANCELLED):
                verif_status = "failed"
            elif primary.status == PlanStatus.PAUSED:
                verif_status = "paused"
            else:
                verif_status = "pending"

        return {
            "enabled": self.is_enabled(),
            "objective": primary.request if primary else "",
            "active_jobs": len(plans) if self._background_jobs else 0,
            "active_workers": max(running, self.concurrency_manager.active_count),
            "active_agents": sorted(active_agents),
            "queued_tasks": queued,
            "completed_tasks": completed,
            "failed_tasks": failed,
            "total_tasks": total,
            "progress_percent": progress_pct,
            "verification_status": verif_status,
            "plan_id": primary.plan_id if primary else "",
            "plan_status": primary.status.value if primary else "idle",
            "permissions": perm_snap,
            "resources": {
                "cpu_percent": round(res_snap.cpu_percent, 1),
                "available_ram_mb": int(res_snap.available_ram_mb),
                "total_ram_mb": int(res_snap.total_ram_mb),
                "under_pressure": res_snap.under_pressure,
            },
            "tasks": tasks_view,
        }

    def pause_active(self, plan_id: str | None = None) -> bool:
        """Pause active background or foreground plans at the next safe checkpoint."""
        paused = False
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
            sched.pause()
            paused = True
        if paused:
            self._emit_status("Task Queue", "Paused active tasks at checkpoint.")
            self._emit_monitor()
        return paused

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

    def _retrieve_learning_hints(self, request: str) -> str:
        if not self._use_global_learning:
            return ""
        try:
            from core.learning import get_learning_engine

            return get_learning_engine().retrieve_relevant_experience(request) or ""
        except Exception:
            return ""

    def _record_learning_outcome(
        self,
        plan: Plan,
        results: dict[str, TaskResult],
        aggregated: AggregatedResult,
        elapsed: float,
    ) -> None:
        if not self._use_global_learning:
            return
        try:
            from core.learning import get_learning_engine

            le = get_learning_engine()
            tools_used = list(dict.fromkeys(t.tool for t in plan.tasks))
            le.record_experience(
                task=plan.request,
                outcome=aggregated.summary[:600],
                task_type="orchestrated_plan",
                approach=f"dag:{len(plan.tasks)}_tasks",
                tools_used=tools_used,
                duration_ms=int(elapsed * 1000),
                success=bool(aggregated.success),
                error_text=(
                    "; ".join(
                        e for r in results.values() for e in r.errors
                    )[:400]
                    if not aggregated.success
                    else None
                ),
            )
            for t in plan.tasks:
                res = results.get(t.task_id)
                if res is not None and res.success and res.verified:
                    le.record_strategy_outcome(
                        t.tool,
                        f"role:{t.agent_role}",
                        True,
                        int(res.execution_time * 1000),
                    )
                elif res is not None and not res.success:
                    le.record_strategy_outcome(
                        t.tool,
                        f"role:{t.agent_role}",
                        False,
                        int(res.execution_time * 1000),
                    )
        except Exception:
            pass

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
        hints = await asyncio.to_thread(self._retrieve_learning_hints, request)
        plan = await self.planner.plan(request, learning_hints=hints)
        return plan, False

    async def start_background(
        self,
        request: str,
        *,
        on_complete: Callable[[OrchestratorOutcome], Any] | None = None,
        force: bool = False,
    ) -> BackgroundLaunchResult:
        """Launch a multi-step plan in the background and return immediately.

        Allows A.U.R.A. to ask for another task right away and execute multiple
        background plans simultaneously under shared locks and concurrency caps.
        """
        if not force and not self.should_handle(request):
            return BackgroundLaunchResult(started=False, fallback_reason="router_skipped")
        if not self.is_enabled():
            return BackgroundLaunchResult(started=False, fallback_reason="router_skipped")

        cfg = load_settings(self._settings_path)
        started_at = time.perf_counter()
        try:
            plan, used_memory = await self._build_plan(request, cfg)
            if len(plan.tasks) < 2 and not force:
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
                    await asyncio.to_thread(
                        self._record_learning_outcome, plan, results, aggregated, elapsed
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

    async def handle_request(
        self, request: str, *, force: bool = False
    ) -> OrchestratorOutcome:
        """Route, plan, execute, verify, and aggregate a request with safe fallback."""
        if not force and not self.should_handle(request):
            return OrchestratorOutcome(handled=False, fallback_reason="router_skipped")
        if not self.is_enabled():
            return OrchestratorOutcome(handled=False, fallback_reason="router_skipped")

        cfg = load_settings(self._settings_path)
        started = time.perf_counter()
        try:
            plan, used_memory = await self._build_plan(request, cfg)

            # Single-step plans stay on the existing legacy path unless forced
            if len(plan.tasks) < 2 and not force:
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
            await asyncio.to_thread(
                self._record_learning_outcome, plan, results, aggregated, elapsed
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
        interrupted_set = set(plan.metadata.get("interrupted_tasks") or [])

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
            if not self.agent_manager.is_tool_allowed(task.agent_role, task.tool):
                task.agent_role = meta.category if self.agent_manager.is_tool_allowed(meta.category, task.tool) else "orchestrator"

            resolved_params = resolve_task_parameters(task, prior_results)

            # Never repeat a potentially consequential interrupted task blindly
            if (
                task.task_id in interrupted_set
                and not meta.idempotent
                and not meta.read_only
                and not plan.metadata.get("allow_interrupted_rerun", False)
            ):
                task.status = TaskStatus.AWAITING_PERMISSION
                self._emit_monitor()
                granted, reason = await self.permission_gate.authorize_task(
                    plan.plan_id,
                    task,
                    self.registry._apply_override(meta, {"requires_confirmation": True, "risk_level": "high"}),
                    resolved_params,
                )
                if not granted:
                    task.status = TaskStatus.CANCELLED
                    task.finished_at = time.time()
                    return TaskResult(
                        task_id=task.task_id,
                        tool=task.tool,
                        status=TaskStatus.CANCELLED,
                        success=False,
                        errors=[f"Interrupted non-idempotent task not re-run: {reason}"],
                    )
                task.status = TaskStatus.RUNNING
                self._emit_monitor()

            # Permission gate for Category B/C operations
            prev_status = task.status
            task.status = TaskStatus.AWAITING_PERMISSION
            self._emit_monitor()
            allowed, perm_reason = await self.permission_gate.authorize_task(
                plan.plan_id, task, meta, resolved_params
            )
            if not allowed:
                task.status = TaskStatus.CANCELLED
                task.finished_at = time.time()
                return TaskResult(
                    task_id=task.task_id,
                    tool=task.tool,
                    status=TaskStatus.CANCELLED,
                    success=False,
                    errors=[perm_reason],
                )
            task.status = prev_status
            self._emit_monitor()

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

            recovered = task.retry_count > 0 and res.success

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
                        alt_allowed, _ = await self.permission_gate.authorize_task(
                            plan.plan_id, alt_task, alt_entry.metadata, alt_task.parameters
                        )
                        if alt_allowed:
                            async with self.concurrency_manager.acquire(alt_task.task_id, alt_entry.metadata):
                                alt_res = await self.executor.execute(
                                    alt_task, cancel_event=scheduler.cancel_event
                                )
                            if alt_res.success:
                                res = alt_res
                                recovered = True

            raw_success = bool(res.success)
            if verify:
                res = self.verifier.verify(task, res, meta)
            if raw_success and not res.success:
                plan.metadata["false_success_count"] = int(plan.metadata.get("false_success_count", 0)) + 1
                plan.metadata.setdefault("false_success_tasks", []).append(task.task_id)
            if recovered and res.success:
                plan.metadata["recovery_count"] = int(plan.metadata.get("recovery_count", 0)) + 1
                plan.metadata.setdefault("recovered_tasks", []).append(task.task_id)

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

    def list_resumable_plans(self) -> list[str]:
        """List plan IDs that are paused or interrupted and can be resumed."""
        return self.recovery.list_resumable_plans()

    async def resume_plan(
        self, plan_id: str, *, allow_non_idempotent_rerun: bool = False
    ) -> OrchestratorOutcome | None:
        """Resume a paused or interrupted plan from SQLite checkpoint."""
        loaded = self.recovery.load_checkpoint(plan_id)
        if loaded is None:
            return None
        plan, _prev = loaded
        if allow_non_idempotent_rerun:
            plan.metadata["allow_interrupted_rerun"] = True
        results = await self.execute_plan(plan)
        aggregated = self.aggregator.aggregate(plan, results)
        return OrchestratorOutcome(
            handled=True,
            reply=aggregated.summary,
            plan=plan,
            aggregated=aggregated,
        )

    async def retry_plan(self, plan_id: str) -> OrchestratorOutcome | None:
        """Retry failed/skipped tasks of a previously executed plan."""
        loaded = self.recovery.prepare_retry_plan(plan_id)
        if loaded is None:
            return None
        plan, _kept = loaded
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
