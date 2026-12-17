"""Isolated Parallel Agent Orchestration Engine for A.U.R.A v2."""
from __future__ import annotations

from .agent_manager import AgentManager, AgentRole, build_aura_provider
from .concurrency_manager import ConcurrencyManager
from .dag_scheduler import DAGScheduler
from .dependency_resolver import (
    resolve_task_parameters,
    serialize_target_conflicts,
    topological_order,
)
from .failure_recovery import FailureRecoveryManager
from .orchestration_settings import (
    DEFAULT_RESOURCE_LIMITS,
    DEFAULT_SETTINGS,
    get_logger,
    is_orchestration_enabled,
    load_settings,
    save_settings,
)
from .orchestrator import BackgroundLaunchResult, Orchestrator, OrchestratorOutcome
from .parallel_executor import ParallelExecutor
from .permission_gate import (
    ApprovalHandler,
    DecisionCategory,
    PermissionGate,
    PermissionGrant,
    PermissionRequest,
    classify_task_category,
)
from .resource_manager import ResourceManager
from .result_aggregator import AggregatedResult, ResultAggregator
from .task_locks import LockRequest, LockTimeoutError, TaskLockManager
from .task_memory import TaskMemoryStore
from .task_planner import (
    CallableLLMProvider,
    LLMProvider,
    PlanValidationError,
    TaskPlanner,
    is_multi_task_candidate,
    validate_plan_dict,
)
from .task_state import Plan, PlanStatus, Task, TaskResult, TaskStatus
from .tool_registry import OrchestratedTool, ToolMetadata, ToolRegistry
from .verification_engine import VerificationEngine

__all__ = [
    "AgentManager",
    "AgentRole",
    "AggregatedResult",
    "BackgroundLaunchResult",
    "CallableLLMProvider",
    "ConcurrencyManager",
    "DAGScheduler",
    "DEFAULT_RESOURCE_LIMITS",
    "DEFAULT_SETTINGS",
    "FailureRecoveryManager",
    "LLMProvider",
    "LockRequest",
    "LockTimeoutError",
    "ApprovalHandler",
    "DecisionCategory",
    "OrchestratedTool",
    "Orchestrator",
    "OrchestratorOutcome",
    "ParallelExecutor",
    "PermissionGate",
    "PermissionGrant",
    "PermissionRequest",
    "Plan",
    "PlanStatus",
    "PlanValidationError",
    "ResourceManager",
    "ResultAggregator",
    "Task",
    "TaskLockManager",
    "TaskMemoryStore",
    "TaskPlanner",
    "TaskResult",
    "TaskStatus",
    "ToolMetadata",
    "ToolRegistry",
    "VerificationEngine",
    "build_aura_provider",
    "classify_task_category",
    "get_logger",
    "is_multi_task_candidate",
    "is_orchestration_enabled",
    "load_settings",
    "resolve_task_parameters",
    "save_settings",
    "serialize_target_conflicts",
    "topological_order",
    "validate_plan_dict",
]
