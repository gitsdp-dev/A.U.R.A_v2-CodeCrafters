"""Dynamic tool registry wrapping existing A.U.R.A actions and plugins."""
from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from typing import Any, Callable

from .orchestration_settings import get_logger

_LOG = get_logger("aura.orchestration.tool_registry")

# Tools that mutate desktop/UI/system state or require explicit confirmation
# MUST default to parallel_safe=False.
_SERIAL_ONLY_TOOLS = {
    "computer_control",
    "computer_settings",
    "admin_settings",
    "system_controls",
    "desktop",
    "screen_agent",
    "screen_process",
    "browser_control",
    "open_app",
    "send_message",
    "shutdown_aura",
    "undo",
    "file_controller",
    "file_access",
    "game_updater",
}

_HIGH_RISK_TOOLS = {
    "admin_settings",
    "computer_settings",
    "computer_control",
    "system_controls",
    "shutdown_aura",
    "file_controller",
}

_RESOURCE_HINTS: dict[str, tuple[str, str, str]] = {
    # tool_name -> (category, resource, verification_method)
    "web_search": ("research", "network", "research_evidence"),
    "weather_report": ("research", "network", "research_evidence"),
    "flight_finder": ("research", "network", "research_evidence"),
    "youtube_video": ("research", "network", "none"),
    "file_processor": ("knowledge", "disk", "file_exists"),
    "file_access": ("knowledge", "disk", "file_exists"),
    "file_controller": ("development", "disk", "file_exists"),
    "code_helper": ("development", "cpu", "code_diff_tests"),
    "dev_agent": ("development", "cpu", "code_diff_tests"),
    "cad_design": ("development", "cpu", "file_exists"),
    "browser_control": ("computer", "browser", "browser_url"),
    "open_app": ("computer", "desktop", "process_window"),
    "computer_control": ("computer", "desktop", "none"),
    "computer_settings": ("computer", "desktop", "none"),
    "admin_settings": ("computer", "desktop", "none"),
    "system_controls": ("computer", "desktop", "none"),
    "desktop": ("computer", "desktop", "none"),
    "screen_agent": ("computer", "desktop", "none"),
    "screen_process": ("computer", "desktop", "none"),
    "system_monitor": ("knowledge", "lightweight_python", "none"),
    "system_status": ("knowledge", "lightweight_python", "none"),
    "calendar": ("knowledge", "network", "none"),
    "reminder": ("knowledge", "disk", "none"),
    "notifications": ("knowledge", "lightweight_python", "none"),
    "memory_recall": ("knowledge", "lightweight_python", "none"),
    "recall_memory": ("knowledge", "lightweight_python", "none"),
    "recall_conversation": ("knowledge", "lightweight_python", "none"),
}

_READ_ONLY_TOOLS = {
    "web_search",
    "weather_report",
    "flight_finder",
    "file_processor",
    "system_monitor",
    "system_status",
    "memory_recall",
    "memory_list",
    "recall_memory",
    "recall_conversation",
    "notifications",
}


@dataclass
class ToolMetadata:
    """Rich orchestration metadata for a single tool."""

    name: str
    description: str
    category: str = "general"
    parallel_safe: bool = True
    read_only: bool = False
    resource: str = "general"
    timeout: float = 30.0
    max_concurrency: int = 2
    required_permissions: list[str] = field(default_factory=list)
    risk_level: str = "low"
    idempotent: bool = False
    supports_cancellation: bool = False
    dependencies: list[str] = field(default_factory=list)
    verification_method: str = "none"
    requires_confirmation: bool = False

    def __post_init__(self) -> None:
        if self.requires_confirmation or self.resource in {"desktop", "browser"}:
            self.parallel_safe = False
        if self.risk_level == "high":
            self.parallel_safe = False
            self.max_concurrency = 1
        if not self.parallel_safe:
            self.max_concurrency = 1


@dataclass
class OrchestratedTool:
    """Wrapper binding ToolMetadata to an existing sync or async adapter."""

    metadata: ToolMetadata
    invoker: Callable[[dict[str, Any]], Any]
    is_async: bool = False

    async def invoke(self, parameters: dict[str, Any]) -> Any:
        """Invoke the wrapped tool without blocking the event loop."""
        params = dict(parameters or {})
        if self.is_async:
            return await self.invoker(params)
        return await asyncio.to_thread(self.invoker, params)


def _one_line(text: str, limit: int = 120) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _infer_metadata(name: str, description: str) -> ToolMetadata:
    cat, res, verif = _RESOURCE_HINTS.get(name, ("general", "general", "none"))
    lowered = f"{name} {description}".lower()
    needs_confirm = (
        name in _HIGH_RISK_TOOLS
        or "confirm" in lowered
        or "irreversible" in lowered
        or "delete" in lowered
        or "shutdown" in lowered
    )
    serial = (
        name in _SERIAL_ONLY_TOOLS
        or res in {"desktop", "browser"}
        or needs_confirm
    )
    read_only = name in _READ_ONLY_TOOLS
    risk = "high" if name in _HIGH_RISK_TOOLS else ("medium" if serial else "low")
    max_conc = 1 if serial else (3 if res == "network" else 2)
    perms: list[str] = []
    if res == "disk":
        perms.append("filesystem")
    if res == "desktop":
        perms.append("desktop_control")
    if name in {"admin_settings", "computer_settings", "system_controls"}:
        perms.append("system_settings")

    return ToolMetadata(
        name=name,
        description=_one_line(description, 160),
        category=cat,
        parallel_safe=not serial,
        read_only=read_only,
        resource=res,
        timeout=45.0 if res in {"network", "browser", "cpu"} else 30.0,
        max_concurrency=max_conc,
        required_permissions=perms,
        risk_level=risk,
        idempotent=read_only,
        supports_cancellation=False,
        dependencies=[],
        verification_method=verif,
        requires_confirmation=needs_confirm,
    )


class ToolRegistry:
    """Dynamic registry wrapping existing A.U.R.A actions, plugins, and adapters."""

    def __init__(self) -> None:
        self._tools: dict[str, OrchestratedTool] = {}
        self._overrides: dict[str, dict[str, Any]] = {}

    def register_tool(
        self,
        name: str,
        description: str,
        invoker: Callable[[dict[str, Any]], Any],
        *,
        metadata: ToolMetadata | None = None,
        is_async: bool | None = None,
    ) -> OrchestratedTool:
        """Register or replace a tool adapter."""
        meta = metadata or _infer_metadata(name, description)
        if name in self._overrides:
            meta = self._apply_override(meta, self._overrides[name])
        async_flag = (
            inspect.iscoroutinefunction(invoker) if is_async is None else bool(is_async)
        )
        entry = OrchestratedTool(metadata=meta, invoker=invoker, is_async=async_flag)
        self._tools[name] = entry
        return entry

    def override_metadata(self, name: str, **fields: Any) -> None:
        """Apply manual metadata overrides for a tool (before or after registration)."""
        self._overrides.setdefault(name, {}).update(fields)
        if name in self._tools:
            self._tools[name].metadata = self._apply_override(
                self._tools[name].metadata, self._overrides[name]
            )

    @staticmethod
    def _apply_override(meta: ToolMetadata, updates: dict[str, Any]) -> ToolMetadata:
        data = {
            f: getattr(meta, f)
            for f in ToolMetadata.__dataclass_fields__
        }
        data.update({k: v for k, v in updates.items() if k in data})
        return ToolMetadata(**data)

    def register_from_action_registry(
        self,
        action_registry: Any,
        ctx_factory: Callable[[], dict[str, Any]] | None = None,
    ) -> int:
        """Wrap all valid actions from core.action_loader.ActionRegistry."""
        if action_registry is None:
            return 0
        count = 0
        factory = ctx_factory or (lambda: {})
        for decl in action_registry.get_tool_declarations():
            name = decl.get("name", "")
            if not name:
                continue
            desc = decl.get("description", "")

            def _make_invoker(tool_name: str) -> Callable[[dict[str, Any]], Any]:
                def _call(params: dict[str, Any]) -> Any:
                    return action_registry.run(tool_name, params, factory())
                return _call

            self.register_tool(name, desc, _make_invoker(name), is_async=False)
            count += 1
        _LOG.info("Registered %d tools from ActionRegistry", count)
        return count

    def register_from_plugin_registry(
        self,
        plugin_registry: Any,
        player: Any = None,
        session_memory: Any = None,
    ) -> int:
        """Wrap all enabled plugins from core.plugin_loader.PluginRegistry."""
        if plugin_registry is None:
            return 0
        count = 0
        for decl in plugin_registry.get_tool_declarations():
            name = decl.get("name", "")
            if not name:
                continue
            desc = decl.get("description", "")

            def _make_invoker(tool_name: str) -> Callable[[dict[str, Any]], Any]:
                def _call(params: dict[str, Any]) -> Any:
                    return plugin_registry.run(
                        tool_name, params, player=player, session_memory=session_memory
                    )
                return _call

            self.register_tool(name, desc, _make_invoker(name), is_async=False)
            count += 1
        _LOG.info("Registered %d tools from PluginRegistry", count)
        return count

    def register_async_adapter(
        self,
        name: str,
        description: str,
        async_executor: Callable[[str, dict[str, Any]], Any],
    ) -> OrchestratedTool:
        """Wrap an async dispatcher like AuraLive._local_tool_execute(name, args)."""
        async def _call(params: dict[str, Any]) -> Any:
            return await async_executor(name, params)

        return self.register_tool(name, description, _call, is_async=True)

    def get(self, name: str) -> OrchestratedTool | None:
        return self._tools.get(name)

    def has(self, name: str) -> bool:
        return name in self._tools

    def list_names(self) -> list[str]:
        return sorted(self._tools.keys())

    def all_metadata(self) -> list[ToolMetadata]:
        return [self._tools[k].metadata for k in sorted(self._tools.keys())]

    def planner_summary(self, allowed_tools: set[str] | None = None) -> str:
        """Compact one-line-per-tool summary for the LLM planner."""
        lines: list[str] = []
        for name in sorted(self._tools.keys()):
            if allowed_tools is not None and name not in allowed_tools:
                continue
            meta = self._tools[name].metadata
            flags = []
            if not meta.parallel_safe:
                flags.append("serial")
            if meta.read_only:
                flags.append("read_only")
            tag = f" [{', '.join(flags)}]" if flags else ""
            lines.append(f"- {name}{tag}: {_one_line(meta.description, 100)}")
        return "\n".join(lines)
