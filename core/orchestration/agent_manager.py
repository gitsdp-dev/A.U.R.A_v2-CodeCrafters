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
        allowed_tools=frozenset({"web_search", "weather_report", "flight_finder", "youtube_video"}),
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
        allowed_tools=frozenset({"code_helper", "dev_agent", "cad_design", "file_controller"}),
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
            "open_app",
            "computer_control",
            "computer_settings",
            "admin_settings",
            "system_controls",
            "desktop",
            "screen_agent",
            "screen_process",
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
            "memory_recall",
            "memory_list",
            "recall_memory",
            "recall_conversation",
            "calendar",
            "reminder",
            "notifications",
            "system_monitor",
            "system_status",
        }),
        prompt_template=(
            "Retrieve local files, memory, calendar, and system diagnostics accurately."
        ),
        max_concurrent_tasks=2,
    ),
    "verification": AgentRole(
        name="verification",
        title="Verification Agent",
        allowed_categories=("general", "knowledge", "development", "research"),
        prompt_template=(
            "Independently verify claimed outcomes using concrete evidence; never rubber-stamp."
        ),
        max_concurrent_tasks=2,
    ),
}


def build_aura_provider(mode: str = "auto") -> LLMProvider:
    """Create a provider-agnostic LLMProvider backed by A.U.R.A's configured engine.

    Imports core.gemini / core.llm_client lazily so orchestration core has zero
    hard dependency on any provider SDK.
    """

    def _call(prompt: str) -> str:
        selected = mode
        if selected == "auto":
            try:
                from memory.config_manager import get_gemini_key
                selected = "gemini" if get_gemini_key() else "local"
            except Exception:
                selected = "local"

        if selected == "gemini":
            try:
                from core import gemini
                res = gemini.text(prompt, tier=gemini.FAST)
                if res:
                    return str(res)
            except Exception as exc:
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
