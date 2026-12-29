"""Risk classification and scoped, voice-capable permission gate for orchestration."""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable

from .orchestration_settings import get_logger
from .task_state import Task
from .tool_registry import ToolMetadata

_LOG = get_logger("aura.orchestration.permission_gate")


class DecisionCategory(str, Enum):
    SAFE = "safe"              # Category A: read-only, search, diagnostics, analysis
    REVERSIBLE = "reversible"  # Category B: creating files, editing code, preferences
    SENSITIVE = "sensitive"    # Category C: messaging, deleting, admin/system changes


# Tools whose own implementation already enforces ConfirmationBroker per-call
_SELF_GATED_READ_TOOLS = frozenset({
    "read_file",
    "list_folder",
    "search_files",
    "get_file_info",
})

_SENSITIVE_TOOLS = frozenset({
    "delete",
    "move",
    "rename",
    "send_message",
    "gmail",
    "outlook",
    "discord_messenger",
    "whatsapp_call",
    "telegram_remote",
    "chat_takeover",
    "admin_settings",
    "computer_settings",
    "computer_control",
    "desktop_control",
    "system_controls",
    "manage_system_controls",
    "shutdown_aura",
    "memory_delete",
    "file_controller",
})

_REVERSIBLE_TOOLS = frozenset({
    "create_file",
    "write_file",
    "create_folder",
    "copy",
    "code_helper",
    "dev_agent",
    "ide_agent",
    "excel_writer",
    "calendar_create",
    "calendar_modify",
    "calendar_cancel",
    "reminder",
    "save_memory",
    "memory_save",
    "memory_update",
    "manage_monitor",
    "google_docs",
    "google_sheets",
    "google_slides",
    "browser_control",
    "browser_tool",
    "open_app",
    "app_launcher_tool",
    "screen_agent",
    "vision_computer_use",
})


def classify_task_category(task: Task, meta: ToolMetadata) -> DecisionCategory:
    """Classify a task into Safe (A), Reversible (B), or Sensitive (C)."""
    tool = task.tool
    if tool in _SENSITIVE_TOOLS or meta.risk_level in {"high", "critical"}:
        return DecisionCategory.SENSITIVE
    if tool in _SELF_GATED_READ_TOOLS or meta.read_only:
        return DecisionCategory.SAFE
    if tool in _REVERSIBLE_TOOLS or meta.risk_level == "medium" or not meta.read_only:
        if meta.requires_confirmation and not meta.read_only:
            return DecisionCategory.SENSITIVE
        return DecisionCategory.REVERSIBLE
    return DecisionCategory.SAFE


@dataclass
class PermissionRequest:
    request_id: str
    plan_id: str
    task_id: str
    tool: str
    category: DecisionCategory
    scope: str
    description: str
    target: str = ""
    risk_level: str = "medium"
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + 90.0)


@dataclass
class PermissionGrant:
    grant_id: str
    plan_id: str
    scope: str
    tool: str
    target: str
    category: DecisionCategory
    source: str
    granted_at: float
    expires_at: float
    single_use: bool = True
    used: bool = False

    def matches(self, plan_id: str, task: Task, target: str) -> bool:
        now = time.time()
        if now > self.expires_at:
            return False
        if self.single_use and self.used:
            return False
        if self.plan_id != plan_id:
            return False
        if self.tool != "*" and self.tool != task.tool:
            return False
        if self.target and target and self.target.lower() != target.lower():
            return False
        return True


ApprovalHandler = Callable[[PermissionRequest], bool | Awaitable[bool]]


class PermissionGate:
    """Action-specific, time-bounded, non-permanent permission broker for plans."""

    def __init__(
        self,
        *,
        approval_handler: ApprovalHandler | None = None,
        speak: Callable[[str], None] | None = None,
        default_ttl: float = 90.0,
        require_reversible_approval: bool = False,
    ) -> None:
        self._approval_handler = approval_handler
        self._speak = speak
        self._default_ttl = float(default_ttl)
        self._require_reversible_approval = bool(require_reversible_approval)
        self._lock = threading.Lock()
        self._grants: list[PermissionGrant] = []
        self._active_requests: dict[str, PermissionRequest] = {}
        self._history: list[dict[str, Any]] = []

    def set_approval_handler(self, handler: ApprovalHandler | None) -> None:
        self._approval_handler = handler

    def set_speaker(self, speak: Callable[[str], None] | None) -> None:
        self._speak = speak

    def _record(
        self,
        req: PermissionRequest,
        decision: str,
        *,
        source: str = "policy",
    ) -> None:
        with self._lock:
            self._history.append({
                "ts": time.time(),
                "request_id": req.request_id,
                "plan_id": req.plan_id,
                "task_id": req.task_id,
                "tool": req.tool,
                "category": req.category.value,
                "scope": req.scope,
                "target": req.target,
                "decision": decision,
                "source": source,
            })
            if len(self._history) > 200:
                self._history = self._history[-200:]

    def grant_scoped(
        self,
        plan_id: str,
        tool: str,
        *,
        target: str = "",
        category: DecisionCategory = DecisionCategory.REVERSIBLE,
        source: str = "user_voice",
        ttl_seconds: float | None = None,
        single_use: bool = True,
    ) -> PermissionGrant:
        """Issue an explicit, time-limited, action-scoped grant (never permanent)."""
        ttl = self._default_ttl if ttl_seconds is None else max(5.0, float(ttl_seconds))
        now = time.time()
        grant = PermissionGrant(
            grant_id=f"perm_{uuid.uuid4().hex[:10]}",
            plan_id=plan_id,
            scope=f"{plan_id}:{tool}:{target or '*'}",
            tool=tool,
            target=target,
            category=category,
            source=source,
            granted_at=now,
            expires_at=now + ttl,
            single_use=single_use if category == DecisionCategory.SENSITIVE else False,
        )
        with self._lock:
            self._grants = [g for g in self._grants if g.expires_at >= now]
            self._grants.append(grant)
        return grant

    def _consume_grant(self, plan_id: str, task: Task, target: str) -> PermissionGrant | None:
        now = time.time()
        with self._lock:
            self._grants = [g for g in self._grants if g.expires_at >= now]
            for grant in self._grants:
                if grant.matches(plan_id, task, target):
                    if grant.single_use:
                        grant.used = True
                    return grant
        return None

    async def authorize_task(
        self,
        plan_id: str,
        task: Task,
        meta: ToolMetadata,
        resolved_params: dict[str, Any],
    ) -> tuple[bool, str]:
        """Verify whether `task` is authorized to execute right now."""
        category = classify_task_category(task, meta)
        target = str(
            task.target
            or resolved_params.get("path")
            or resolved_params.get("file_path")
            or resolved_params.get("recipient")
            or resolved_params.get("to")
            or resolved_params.get("url")
            or ""
        ).strip()

        if category == DecisionCategory.SAFE:
            return True, "safe_operation"

        if category == DecisionCategory.REVERSIBLE and not self._require_reversible_approval:
            # Reversible writes without explicit gate enabled execute under user's
            # configured permissions while remaining tracked in history/undo.
            req = PermissionRequest(
                request_id=f"req_{uuid.uuid4().hex[:8]}",
                plan_id=plan_id,
                task_id=task.task_id,
                tool=task.tool,
                category=category,
                scope=f"{plan_id}:{task.task_id}",
                description=task.description or task.tool,
                target=target,
                risk_level=meta.risk_level,
            )
            self._record(req, "auto_allowed_reversible", source="policy")
            return True, "reversible_operation"

        # Sensitive (or explicitly gated reversible): check exact scoped grant first.
        if category != DecisionCategory.SENSITIVE:
            grant = self._consume_grant(plan_id, task, target)
            if grant is not None:
                return True, f"scoped_grant:{grant.grant_id}"
        else:
            # Sensitive actions ALWAYS require an unused grant created specifically for
            # this plan/task/tool immediately before execution.
            grant = self._consume_grant(plan_id, task, target)
            if grant is not None:
                return True, f"explicit_grant:{grant.grant_id}"

        req = PermissionRequest(
            request_id=f"req_{uuid.uuid4().hex[:8]}",
            plan_id=plan_id,
            task_id=task.task_id,
            tool=task.tool,
            category=category,
            scope=f"{plan_id}:{task.task_id}",
            description=task.description or f"Run {task.tool}",
            target=target,
            risk_level="high" if category == DecisionCategory.SENSITIVE else "medium",
            expires_at=time.time() + self._default_ttl,
        )
        with self._lock:
            self._active_requests[req.request_id] = req

        try:
            approved = await self._request_approval(req)
        finally:
            with self._lock:
                self._active_requests.pop(req.request_id, None)

        if approved:
            self._record(req, "approved", source="user_confirmation")
            return True, f"confirmed:{req.request_id}"

        self._record(req, "denied", source="user_confirmation")
        return False, f"Permission denied or timed out for {task.tool} ({req.description})."

    async def _request_approval(self, req: PermissionRequest) -> bool:
        if self._approval_handler is not None:
            res = self._approval_handler(req)
            if asyncio.iscoroutine(res):
                return bool(await res)
            return bool(res)

        # Bridge to core/confirm.py so HUD button OR trusted voice confirmation works
        try:
            from core import confirm as confirm_gate
        except Exception as exc:
            _LOG.warning("Confirmation module unavailable; denying %s: %s", req.tool, exc)
            return False

        loop = asyncio.get_running_loop()
        done_evt = asyncio.Event()
        decision_box = {"approved": False}

        def _on_done(accepted: bool) -> None:
            decision_box["approved"] = bool(accepted)
            loop.call_soon_threadsafe(done_evt.set)

        title = f"{req.tool}: {req.description[:60]}"
        detail = f"Scope: {req.scope}" + (f"\nTarget: {req.target}" if req.target else "")
        msg = confirm_gate.request(
            key=f"orch-{req.request_id}",
            title=title,
            detail=detail,
            run=lambda: "Permission recorded.",
            show_hud=True,
            speak=self._speak,
            risk_level=req.risk_level,
            scope=req.scope,
            on_done=_on_done,
        )
        if msg.startswith("I cannot confirm") or msg.startswith("Could not ask"):
            return False

        timeout = max(5.0, req.expires_at - time.time())
        try:
            await asyncio.wait_for(done_evt.wait(), timeout=timeout)
            return decision_box["approved"]
        except asyncio.TimeoutError:
            return False

    def snapshot(self) -> dict[str, Any]:
        """Thread-safe permission state for HUD monitor and diagnostics."""
        now = time.time()
        with self._lock:
            pending = [
                {
                    "request_id": r.request_id,
                    "tool": r.tool,
                    "category": r.category.value,
                    "description": r.description,
                    "target": r.target,
                }
                for r in self._active_requests.values()
            ]
            grants = [
                {
                    "tool": g.tool,
                    "target": g.target,
                    "category": g.category.value,
                    "expires_in_s": max(0, int(g.expires_at - now)),
                }
                for g in self._grants
                if g.expires_at >= now and not (g.single_use and g.used)
            ]
            recent = list(self._history[-10:])
        return {
            "pending": pending,
            "active_grants": grants,
            "recent": recent,
        }

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(reversed(self._history[-max(1, int(limit)):]))
