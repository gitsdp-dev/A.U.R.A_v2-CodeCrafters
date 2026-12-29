"""Logical agent role definitions (no always-on background LLM instances)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .orchestration_settings import get_logger
from .task_planner import CallableLLMProvider, LLMProvider
from .tool_registry import ToolRegistry

_LOG = get_logger("aura.orchestration.agent_manager")


@dataclass(frozen=True)
class AgentRole:
    """Logical worker role with tool scope, prompt template, and limits."""

    name: str
    title: str
    allowed_categories: tuple[str, ...]
    allowed_tools: frozenset[str] = field(default_factory=frozenset)
    prompt_template: str = ""
    max_concurrent_tasks: int = 2
    serial_only: bool = False


DEFAULT_ROLES: dict[str, AgentRole] = {
    "orchestrator": AgentRole(
        name="orchestrator",
        title="Master Orchestrator",
        allowed_categories=("general", "research", "development", "computer", "knowledge"),
        prompt_template=(
            "Coordinate multi-step tasks cleanly, minimize LLM calls, and synthesize "
            "verified results concisely without exposing internal orchestration."
        ),
        max_concurrent_tasks=4,
    ),
    "research": AgentRole(
        name="research",
        title="Research Agent",
        allowed_categories=("research",),
        allowed_tools=frozenset({
            "web_search",
            "web_research_tool",
            "weather_report",
            "flight_finder",
            "youtube_video",
            "aircraft_report",
        }),
        prompt_template=(
            "Gather factual information from available tools, cite concrete sources, "
            "and flag conflicting evidence."
        ),
        max_concurrent_tasks=3,
    ),
    "development": AgentRole(
        name="development",
        title="Development Agent",
        allowed_categories=("development",),
        allowed_tools=frozenset({
            "code_helper",
            "dev_agent",
            "ide_agent",
            "python_sandbox_tool",
            "cad_design",
            "file_controller",
            "create_file",
            "write_file",
            "create_folder",
            "copy",
            "move",
            "rename",
            "delete",
            "excel_writer",
        }),
        prompt_template=(
            "Perform code, build, or file modifications carefully and provide verifiable "
            "diffs or test outcomes."
        ),
        max_concurrent_tasks=2,
    ),
    "computer": AgentRole(
        name="computer",
        title="Computer Agent",
        allowed_categories=("computer",),
        allowed_tools=frozenset({
            "browser_control",
            "browser_tool",
            "open_app",
            "app_launcher_tool",
            "computer_control",
            "computer_settings",
            "admin_settings",
            "system_controls",
            "manage_system_controls",
            "desktop",
            "desktop_control",
            "earth_control",
            "screen_agent",
            "vision_computer_use",
            "screen_process",
            "close_camera",
            "screen_tool",
            "screen_recorder",
            "screenshot_annotate",
            "observe",
            "find_element",
            "click_element",
            "type_text",
            "press_key",
            "scroll",
            "wait_for_state",
            "verify_state",
            "send_message",
            "gmail",
            "outlook",
            "discord_messenger",
            "whatsapp_call",
            "telegram_remote",
            "spotify",
            "youtube_controller",
        }),
        prompt_template=(
            "Execute desktop, browser, or OS control actions one at a time, respecting "
            "all confirmation gates."
        ),
        max_concurrent_tasks=1,
        serial_only=True,
    ),
    "knowledge": AgentRole(
        name="knowledge",
        title="Knowledge Agent",
        allowed_categories=("knowledge",),
        allowed_tools=frozenset({
            "file_processor",
            "file_access",
            "read_file",
            "list_folder",
            "search_files",
            "get_file_info",
            "document_review",
            "memory_recall",
            "memory_list",
            "recall_memory",
            "recall_conversation",
            "calendar",
            "calendar_view",
            "calendar_free_slots",
            "calendar_conflicts",
            "calendar_create",
            "calendar_modify",
            "calendar_cancel",
            "google_calendar",
            "google_docs",
            "google_drive",
            "google_sheets",
            "google_slides",
            "onedrive",
            "reminder",
            "run_calculator",
            "telegram_chats",
        }),
        prompt_template=(
            "Retrieve local files, memory, calendar, and knowledge accurately."
        ),
        max_concurrent_tasks=2,
    ),
    "system": AgentRole(
        name="system",
        title="System Agent",
        allowed_categories=("system",),
        allowed_tools=frozenset({
            "system_monitor",
            "system_status",
            "manage_monitor",
            "notifications",
            "manage_notifications",
            "notification_reader",
            "system_controls",
            "manage_system_controls",
            "computer_settings",
            "admin_settings",
            "undo",
        }),
        prompt_template=(
            "Inspect system diagnostics and perform authorized OS operations safely."
        ),
        max_concurrent_tasks=2,
    ),
    "verification": AgentRole(
        name="verification",
        title="Verification Agent",
        allowed_categories=("general", "knowledge", "development", "research", "verification"),
        allowed_tools=frozenset({"verify_state", "wait_for_state", "observe", "get_file_info"}),
        prompt_template=(
            "Independently verify claimed outcomes using concrete evidence; never rubber-stamp."
        ),
        max_concurrent_tasks=2,
    ),
}


def build_aura_provider(mode: str = "auto") -> LLMProvider:
    """Create a provider-agnostic LLMProvider backed by A.U.R.A's configured engine.

    Respects the user's configured local_llm.mode ('gemini', 'local', 'fallback')
    and imports core.gemini / core.llm_client lazily so orchestration core has zero
    hard dependency on any provider SDK.
    """

    def _resolve_mode() -> str:
        if mode in {"gemini", "local"}:
            return mode
        try:
            from memory.config_manager import get_gemini_key, get_local_llm_config

            local_cfg = get_local_llm_config()
            cfg_mode = str(local_cfg.get("mode", "gemini")).strip().lower()
            if cfg_mode == "local":
                return "local"
            if cfg_mode == "fallback":
                return "fallback" if get_gemini_key() else "local"
            return "gemini" if get_gemini_key() else "local"
        except Exception:
            return "local"

    def _call(prompt: str) -> str:
        selected = _resolve_mode()
        if selected in {"gemini", "fallback"}:
            try:
                from core import gemini

                res = gemini.text(prompt, tier=gemini.FAST)
                if res:
                    return str(res)
            except Exception as exc:
                if selected == "gemini":
                    _LOG.warning("Gemini provider call failed: %s", exc)
                    raise
                _LOG.warning("Gemini provider call failed, trying local fallback: %s", exc)

        from core.llm_client import call_llm_text

        res = call_llm_text([{"role": "user", "content": prompt}], max_tokens=512)
        return str(res or "")

    return CallableLLMProvider(_call)


class AgentManager:
    """Registry of the six logical agent roles and on-demand provider access."""

    def __init__(
        self,
        registry: ToolRegistry,
        provider: LLMProvider | None = None,
        roles: dict[str, AgentRole] | None = None,
    ) -> None:
        self.registry = registry
        self.provider = provider
        self.roles: dict[str, AgentRole] = dict(roles or DEFAULT_ROLES)

    def get_role(self, role_name: str) -> AgentRole:
        key = str(role_name or "orchestrator").strip().lower()
        return self.roles.get(key, self.roles["orchestrator"])

    def is_tool_allowed(self, role_name: str, tool_name: str) -> bool:
        role = self.get_role(role_name)
        if role.name == "orchestrator":
            return self.registry.has(tool_name)
        if tool_name in role.allowed_tools:
            return True
        tool = self.registry.get(tool_name)
        if tool is None:
            return False
        return tool.metadata.category in role.allowed_categories

    async def ask_role(
        self,
        role_name: str,
        prompt: str,
        *,
        timeout: float = 20.0,
    ) -> str:
        """Invoke the configured provider on demand with the role's template."""
        if self.provider is None:
            return ""
        role = self.get_role(role_name)
        full_prompt = f"[{role.title}]\n{role.prompt_template}\n\n{prompt}"
        return await self.provider.complete(full_prompt, timeout=timeout)

    def list_roles(self) -> list[str]:
        return list(self.roles.keys())
