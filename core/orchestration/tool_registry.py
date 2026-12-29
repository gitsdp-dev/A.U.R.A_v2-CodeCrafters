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
    "manage_system_controls",
    "desktop",
    "desktop_control",
    "screen_agent",
    "vision_computer_use",
    "screen_process",
    "close_camera",
    "browser_control",
    "browser_tool",
    "open_app",
    "app_launcher_tool",
    "send_message",
    "shutdown_aura",
    "undo",
    "file_controller",
    "file_access",
    "create_folder",
    "create_file",
    "write_file",
    "copy",
    "move",
    "rename",
    "delete",
    "game_updater",
    "observe",
    "find_element",
    "click_element",
    "type_text",
    "press_key",
    "scroll",
    "wait_for_state",
    "verify_state",
    "screen_tool",
    "screen_recorder",
    "screenshot_annotate",
    "gmail",
    "outlook",
    "discord_messenger",
    "whatsapp_call",
    "telegram_remote",
    "chat_takeover",
    "calendar_create",
    "calendar_modify",
    "calendar_cancel",
    "memory_save",
    "memory_update",
    "memory_delete",
    "save_memory",
    "run_protocol",
}

_HIGH_RISK_TOOLS = {
    "admin_settings",
    "computer_settings",
    "computer_control",
    "desktop_control",
    "system_controls",
    "manage_system_controls",
    "shutdown_aura",
    "file_controller",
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
    "memory_delete",
}

_REVERSIBLE_WRITE_TOOLS = {
    "create_folder",
    "create_file",
    "write_file",
    "copy",
    "calendar_create",
    "calendar_modify",
    "calendar_cancel",
    "reminder",
    "excel_writer",
    "google_docs",
    "google_sheets",
    "google_slides",
    "memory_save",
    "memory_update",
    "save_memory",
    "manage_monitor",
    "scheduler",
}

_RESOURCE_HINTS: dict[str, tuple[str, str, str]] = {
    # tool_name -> (category, resource, verification_method)
    "web_search": ("research", "network", "research_evidence"),
    "web_research_tool": ("research", "network", "research_evidence"),
    "weather_report": ("research", "network", "research_evidence"),
    "flight_finder": ("research", "network", "research_evidence"),
    "youtube_video": ("research", "network", "none"),
    "aircraft_report": ("research", "network", "research_evidence"),
    "file_processor": ("knowledge", "disk", "file_exists"),
    "file_access": ("knowledge", "disk", "file_exists"),
    "files_tool": ("knowledge", "disk", "file_exists"),
    "read_file": ("knowledge", "disk", "file_exists"),
    "list_folder": ("knowledge", "disk", "none"),
    "search_files": ("knowledge", "disk", "none"),
    "get_file_info": ("knowledge", "disk", "file_exists"),
    "create_folder": ("development", "disk", "file_exists"),
    "create_file": ("development", "disk", "file_exists"),
    "write_file": ("development", "disk", "file_exists"),
    "copy": ("development", "disk", "file_exists"),
    "move": ("development", "disk", "file_exists"),
    "rename": ("development", "disk", "file_exists"),
    "delete": ("development", "disk", "none"),
    "file_controller": ("development", "disk", "file_exists"),
    "excel_writer": ("development", "disk", "file_exists"),
    "document_review": ("knowledge", "disk", "none"),
    "code_helper": ("development", "cpu", "code_diff_tests"),
    "dev_agent": ("development", "cpu", "code_diff_tests"),
    "ide_agent": ("development", "cpu", "code_diff_tests"),
    "python_sandbox_tool": ("development", "cpu", "code_diff_tests"),
    "cad_design": ("development", "cpu", "file_exists"),
    "browser_control": ("computer", "browser", "browser_url"),
    "browser_tool": ("computer", "browser", "browser_url"),
    "open_app": ("computer", "desktop", "process_window"),
    "app_launcher_tool": ("computer", "desktop", "process_window"),
    "computer_control": ("computer", "desktop", "none"),
    "computer_settings": ("system", "desktop", "none"),
    "admin_settings": ("system", "desktop", "none"),
    "system_controls": ("system", "desktop", "none"),
    "manage_system_controls": ("system", "desktop", "none"),
    "desktop": ("computer", "desktop", "none"),
    "desktop_control": ("computer", "desktop", "none"),
    "earth_control": ("computer", "desktop", "none"),
    "screen_agent": ("computer", "desktop", "screen_state"),
    "vision_computer_use": ("computer", "desktop", "screen_state"),
    "screen_process": ("computer", "desktop", "none"),
    "screen_tool": ("computer", "desktop", "screen_state"),
    "screen_recorder": ("computer", "desktop", "none"),
    "screenshot_annotate": ("computer", "desktop", "file_exists"),
    "observe": ("computer", "desktop", "screen_state"),
    "find_element": ("computer", "desktop", "screen_state"),
    "click_element": ("computer", "desktop", "screen_state"),
    "type_text": ("computer", "desktop", "screen_state"),
    "press_key": ("computer", "desktop", "screen_state"),
    "scroll": ("computer", "desktop", "screen_state"),
    "wait_for_state": ("computer", "desktop", "screen_state"),
    "verify_state": ("verification", "desktop", "screen_state"),
    "system_monitor": ("system", "lightweight_python", "none"),
    "system_status": ("system", "lightweight_python", "none"),
    "calendar": ("knowledge", "network", "none"),
    "calendar_view": ("knowledge", "lightweight_python", "none"),
    "calendar_free_slots": ("knowledge", "lightweight_python", "none"),
    "calendar_conflicts": ("knowledge", "lightweight_python", "none"),
    "calendar_create": ("knowledge", "disk", "none"),
    "calendar_modify": ("knowledge", "disk", "none"),
    "calendar_cancel": ("knowledge", "disk", "none"),
    "google_calendar": ("knowledge", "network", "none"),
    "reminder": ("knowledge", "disk", "none"),
    "notifications": ("knowledge", "lightweight_python", "none"),
    "manage_notifications": ("knowledge", "lightweight_python", "none"),
    "notification_reader": ("knowledge", "lightweight_python", "none"),
    "memory_recall": ("knowledge", "lightweight_python", "none"),
    "memory_list": ("knowledge", "lightweight_python", "none"),
    "recall_memory": ("knowledge", "lightweight_python", "none"),
    "recall_conversation": ("knowledge", "lightweight_python", "none"),
    "save_memory": ("knowledge", "disk", "none"),
    "memory_save": ("knowledge", "disk", "none"),
    "memory_update": ("knowledge", "disk", "none"),
    "memory_delete": ("knowledge", "disk", "none"),
    "analyze_vision": ("knowledge", "model", "none"),
    "vision_followup": ("knowledge", "model", "none"),
    "remember_vision_summary": ("knowledge", "disk", "none"),
    "run_calculator": ("knowledge", "lightweight_python", "none"),
    "send_message": ("computer", "network", "none"),
    "gmail": ("computer", "network", "none"),
    "outlook": ("computer", "network", "none"),
    "discord_messenger": ("computer", "network", "none"),
    "whatsapp_call": ("computer", "network", "none"),
    "telegram_remote": ("computer", "network", "none"),
    "telegram_chats": ("knowledge", "network", "none"),
    "google_docs": ("knowledge", "network", "none"),
    "google_drive": ("knowledge", "network", "none"),
    "google_sheets": ("knowledge", "network", "none"),
    "google_slides": ("knowledge", "network", "none"),
    "onedrive": ("knowledge", "network", "none"),
    "spotify": ("computer", "network", "none"),
    "youtube_controller": ("computer", "network", "none"),
    "background_tasks": ("orchestrator", "lightweight_python", "none"),
    "manage_monitor": ("system", "lightweight_python", "none"),
    "run_protocol": ("orchestrator", "desktop", "none"),
    "undo": ("system", "disk", "none"),
}

_READ_ONLY_TOOLS = {
    "web_search",
    "web_research_tool",
    "weather_report",
    "flight_finder",
    "aircraft_report",
    "file_processor",
    "read_file",
    "list_folder",
    "search_files",
    "get_file_info",
    "document_review",
    "system_monitor",
    "system_status",
    "memory_recall",
    "memory_list",
    "recall_memory",
    "recall_conversation",
    "notifications",
    "manage_notifications",
    "notification_reader",
    "calendar_view",
    "calendar_free_slots",
    "calendar_conflicts",
    "observe",
    "find_element",
    "wait_for_state",
    "verify_state",
    "run_calculator",
    "analyze_vision",
    "vision_followup",
    "telegram_chats",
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
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.requires_confirmation or self.resource in {"desktop", "browser"}:
            self.parallel_safe = False
        if self.risk_level in {"high", "critical"}:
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


def _compact_param_hint(input_schema: dict[str, Any] | None) -> str:
    """Format a compact parameter signature for the LLM planner."""
    if not isinstance(input_schema, dict):
        return ""
    props = input_schema.get("properties")
    if not isinstance(props, dict) or not props:
        return ""
    required = set(input_schema.get("required") or [])
    parts: list[str] = []
    for key, spec in list(props.items())[:8]:
        ptype = str((spec or {}).get("type", "string")).lower() if isinstance(spec, dict) else "any"
        star = "*" if key in required else ""
        parts.append(f"{key}{star}:{ptype}")
    if len(props) > 8:
        parts.append("...")
    return f" ({', '.join(parts)})"


def _infer_metadata(
    name: str,
    description: str,
    input_schema: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
) -> ToolMetadata:
    cat, res, verif = _RESOURCE_HINTS.get(name, ("general", "general", "none"))
    lowered = f"{name} {description}".lower()
    read_only = name in _READ_ONLY_TOOLS
    needs_confirm = (
        name in _HIGH_RISK_TOOLS
        or "irreversible" in lowered
        or "delete" in lowered
        or "shutdown" in lowered
        or (not read_only and "confirm" in lowered)
    )
    serial = (
        name in _SERIAL_ONLY_TOOLS
        or res in {"desktop", "browser"}
        or needs_confirm
    )
    if name in _HIGH_RISK_TOOLS:
        risk = "high"
    elif name in _REVERSIBLE_WRITE_TOOLS or (serial and not read_only):
        risk = "medium"
    else:
        risk = "low"
    max_conc = 1 if serial else (3 if res == "network" else 2)
    perms: list[str] = []
    if res == "disk":
        perms.append("filesystem")
    if res == "desktop":
        perms.append("desktop_control")
    if res == "browser":
        perms.append("browser")
    if name in {"admin_settings", "computer_settings", "system_controls", "manage_system_controls"}:
        perms.append("system_settings")
    if name in {"send_message", "gmail", "outlook", "discord_messenger", "whatsapp_call", "telegram_remote", "chat_takeover"}:
        perms.append("messaging")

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
        input_schema=dict(input_schema or {}),
        output_schema=dict(output_schema or {}),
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
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> OrchestratedTool:
        """Register or replace a tool adapter."""
        meta = metadata or _infer_metadata(
            name,
            description,
            input_schema=input_schema,
            output_schema=output_schema,
        )
        if input_schema and not meta.input_schema:
            meta.input_schema = dict(input_schema)
        if output_schema and not meta.output_schema:
            meta.output_schema = dict(output_schema)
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
            schema = decl.get("parameters") or {}

            def _make_invoker(tool_name: str) -> Callable[[dict[str, Any]], Any]:
                def _call(params: dict[str, Any]) -> Any:
                    return action_registry.run(tool_name, params, factory())
                return _call

            self.register_tool(
                name,
                desc,
                _make_invoker(name),
                is_async=False,
                input_schema=schema if isinstance(schema, dict) else {},
            )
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
            schema = decl.get("parameters") or {}

            def _make_invoker(tool_name: str) -> Callable[[dict[str, Any]], Any]:
                def _call(params: dict[str, Any]) -> Any:
                    return plugin_registry.run(
                        tool_name, params, player=player, session_memory=session_memory
                    )
                return _call

            self.register_tool(
                name,
                desc,
                _make_invoker(name),
                is_async=False,
                input_schema=schema if isinstance(schema, dict) else {},
            )
            count += 1
        _LOG.info("Registered %d tools from PluginRegistry", count)
        return count

    def register_from_declarations(
        self,
        declarations: list[dict[str, Any]],
        async_executor: Callable[[str, dict[str, Any]], Any],
        *,
        exclude: set[str] | None = None,
    ) -> int:
        """Wrap inline tool declarations (e.g. main.py TOOL_DECLARATIONS) via async adapter."""
        skip = set(exclude or ())
        count = 0
        for decl in declarations:
            if not isinstance(decl, dict):
                continue
            name = str(decl.get("name") or "").strip()
            if not name or name in skip or self.has(name):
                continue
            desc = str(decl.get("description") or "")
            schema = decl.get("parameters") or {}
            self.register_async_adapter(
                name,
                desc,
                async_executor,
                input_schema=schema if isinstance(schema, dict) else {},
            )
            count += 1
        _LOG.info("Registered %d inline tools from declarations", count)
        return count

    def register_async_adapter(
        self,
        name: str,
        description: str,
        async_executor: Callable[[str, dict[str, Any]], Any],
        *,
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> OrchestratedTool:
        """Wrap an async dispatcher like AuraLive._local_tool_execute(name, args)."""
        async def _call(params: dict[str, Any]) -> Any:
            return await async_executor(name, params)

        return self.register_tool(
            name,
            description,
            _call,
            is_async=True,
            input_schema=input_schema,
            output_schema=output_schema,
        )

    def get(self, name: str) -> OrchestratedTool | None:
        return self._tools.get(name)

    def has(self, name: str) -> bool:
        return name in self._tools

    def list_names(self) -> list[str]:
        return sorted(self._tools.keys())

    def all_metadata(self) -> list[ToolMetadata]:
        return [self._tools[k].metadata for k in sorted(self._tools.keys())]

    def planner_summary(self, allowed_tools: set[str] | None = None) -> str:
        """Compact one-line-per-tool summary (with parameter hints) for the LLM planner."""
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
            if meta.risk_level in {"high", "critical"}:
                flags.append(f"risk={meta.risk_level}")
            tag = f" [{', '.join(flags)}]" if flags else ""
            param_hint = _compact_param_hint(meta.input_schema)
            lines.append(f"- {name}{param_hint}{tag}: {_one_line(meta.description, 100)}")
        return "\n".join(lines)
