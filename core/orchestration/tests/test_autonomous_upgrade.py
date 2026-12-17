"""Comprehensive integration tests for A.U.R.A.'s autonomous multi-agent upgrade."""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path

from core import confirm as confirm_gate
from core.orchestration.agent_manager import AgentManager, build_aura_provider
from core.orchestration.orchestration_settings import save_settings
from core.orchestration.orchestrator import Orchestrator
from core.orchestration.permission_gate import (
    DecisionCategory,
    PermissionGate,
    classify_task_category,
)
from core.orchestration.task_planner import CallableLLMProvider, is_multi_task_candidate
from core.orchestration.task_state import Plan, PlanStatus, Task, TaskResult, TaskStatus
from core.orchestration.tool_registry import ToolMetadata, ToolRegistry


def test_three_simultaneous_mixed_sync_async_commands() -> None:
    """Verify >=3 independent sync + async tools run concurrently without blocking."""
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        save_settings({"orchestration_enabled": True, "max_total_workers": 6}, cfg_path)

        reg = ToolRegistry()
        events: list[str] = []

        def sync_search(params: dict) -> str:
            events.append("start:search")
            time.sleep(0.18)
            events.append("end:search")
            return f"Python 3.13 notes at https://docs.python.org/3.13/ ({params.get('query', '')})"

        def sync_sys(_params: dict) -> str:
            events.append("start:sys")
            time.sleep(0.18)
            events.append("end:sys")
            return "CPU 24%, RAM 52% free"

        async def async_docs(_params: dict) -> str:
            events.append("start:docs")
            await asyncio.sleep(0.18)
            events.append("end:docs")
            return "Found README.md and docs/INTEGRATIONS.md"

        reg.register_tool(
            "web_search",
            "Search the web",
            sync_search,
            metadata=ToolMetadata(
                "web_search",
                "Search web",
                category="research",
                resource="network",
                parallel_safe=True,
                read_only=True,
                max_concurrency=3,
                verification_method="research_evidence",
            ),
        )
        reg.register_tool(
            "system_status",
            "Check system status",
            sync_sys,
            metadata=ToolMetadata(
                "system_status",
                "Check status",
                category="system",
                resource="lightweight_python",
                parallel_safe=True,
                read_only=True,
                max_concurrency=4,
            ),
        )
        reg.register_tool(
            "list_folder",
            "List docs",
            async_docs,
            is_async=True,
            metadata=ToolMetadata(
                "list_folder",
                "List docs",
                category="knowledge",
                resource="lightweight_python",
                parallel_safe=True,
                read_only=True,
                max_concurrency=4,
            ),
        )

        plan_json = json.dumps({
            "tasks": [
                {"id": "t1", "tool": "web_search", "parameters": {"query": "python"}, "dependencies": [], "agent_role": "research"},
                {"id": "t2", "tool": "system_status", "parameters": {}, "dependencies": [], "agent_role": "system"},
                {"id": "t3", "tool": "list_folder", "parameters": {}, "dependencies": [], "agent_role": "knowledge"},
            ]
        })

        orch = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: plan_json),
            settings_path=cfg_path,
            db_path=db_path,
        )
        t0 = time.perf_counter()
        out = asyncio.run(
            orch.handle_request("Search Python developments, check system performance, and find project docs")
        )
        elapsed = time.perf_counter() - t0
        metrics = orch.memory.get_metrics()
        orch.shutdown()

        assert out.handled is True
        assert out.aggregated is not None and out.aggregated.success
        assert out.aggregated.verified_count == 3
        # Sequential would be >= 0.54s; parallel must finish well under 0.45s
        assert elapsed < 0.45
        assert metrics["total_plans"] == 1
        assert metrics["task_success_rate"] == 1.0
        assert metrics["verification_coverage"] == 1.0


def test_sequential_plus_parallel_and_browser_desktop_serialization() -> None:
    """Browser & desktop operations never overlap concurrently, while research runs in parallel."""
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        save_settings({"orchestration_enabled": True}, cfg_path)

        reg = ToolRegistry()
        active_ui = {"count": 0, "max_overlap": 0}

        def ui_op(name: str):
            def _run(_params: dict) -> str:
                active_ui["count"] += 1
                active_ui["max_overlap"] = max(active_ui["max_overlap"], active_ui["count"])
                time.sleep(0.1)
                active_ui["count"] -= 1
                return f"https://example.com/{name}"
            return _run

        reg.register_tool(
            "browser_control",
            "Browser action",
            ui_op("browser"),
            metadata=ToolMetadata(
                "browser_control", "Browser", category="computer", resource="browser",
                parallel_safe=False, verification_method="browser_url",
            ),
        )
        reg.register_tool(
            "desktop_control",
            "Desktop action",
            ui_op("desktop"),
            metadata=ToolMetadata(
                "desktop_control", "Desktop", category="computer", resource="desktop",
                parallel_safe=False,
            ),
        )
        reg.register_tool(
            "web_search",
            "Web search",
            lambda p: "Result from https://python.org/downloads/ release summary",
            metadata=ToolMetadata(
                "web_search", "Search", category="research", resource="network",
                parallel_safe=True, read_only=True, verification_method="research_evidence",
            ),
        )

        # Even if planner leaves browser & desktop with dependencies=[], ResourceManager+TaskLocks serialize same resource
        # and explicit sequential dependency works in the same workflow.
        plan = Plan(
            request="Open Chrome, search Python, and adjust desktop",
            tasks=[
                Task(task_id="b1", tool="browser_control", parameters={"url": "https://example.com/browser"}, agent_role="computer"),
                Task(task_id="b2", tool="browser_control", parameters={"url": "https://example.com/browser"}, agent_role="computer"),
                Task(task_id="s1", tool="web_search", parameters={"query": "python"}, agent_role="research"),
                Task(task_id="d1", tool="desktop_control", dependencies=["b1"], agent_role="computer"),
            ],
        )

        orch = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: "{}"),
            permission_gate=PermissionGate(approval_handler=lambda _req: True),
            settings_path=cfg_path,
            db_path=db_path,
        )
        results = asyncio.run(orch.execute_plan(plan))
        orch.shutdown()

        assert all(r.success for r in results.values())
        assert active_ui["max_overlap"] == 1


def test_permission_denial_blocks_sensitive_action_and_scoped_grants_do_not_leak() -> None:
    """Sensitive tools stop when denied; scoped grants never carry over to unrelated actions."""
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        save_settings({"orchestration_enabled": True}, cfg_path)

        reg = ToolRegistry()
        executed: list[str] = []

        def send_msg(params: dict) -> str:
            executed.append(f"send:{params.get('to')}")
            return "Sent"

        reg.register_tool(
            "send_message",
            "Send external message",
            send_msg,
            metadata=ToolMetadata(
                "send_message", "Send message", category="computer", resource="network",
                risk_level="high", requires_confirmation=True, parallel_safe=False,
            ),
        )
        assert classify_task_category(Task(tool="send_message"), reg.get("send_message").metadata) == DecisionCategory.SENSITIVE

        # 1) Denied permission -> tool never executes
        gate_deny = PermissionGate(approval_handler=lambda _req: False)
        orch = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: "{}"),
            permission_gate=gate_deny,
            settings_path=cfg_path,
            db_path=db_path,
        )
        plan1 = Plan("Send message", tasks=[Task(task_id="t1", tool="send_message", parameters={"to": "Alice"})])
        res1 = asyncio.run(orch.execute_plan(plan1))
        assert res1["t1"].status == TaskStatus.CANCELLED
        assert not res1["t1"].success
        assert executed == []

        # 2) Scoped single-use grant for planA/Alice does NOT authorize planB or Bob
        gate_scoped = PermissionGate(approval_handler=lambda _req: False)
        gate_scoped.grant_scoped(
            plan1.plan_id, "send_message", target="Alice", category=DecisionCategory.SENSITIVE, single_use=True
        )
        orch2 = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: "{}"),
            permission_gate=gate_scoped,
            settings_path=cfg_path,
            db_path=db_path,
        )
        # Unrelated target Bob on same plan is denied
        plan_bob = Plan("Send Bob", plan_id=plan1.plan_id, tasks=[Task(task_id="tb", tool="send_message", parameters={"to": "Bob"})])
        res_bob = asyncio.run(orch2.execute_plan(plan_bob))
        assert res_bob["tb"].status == TaskStatus.CANCELLED

        # Exact target Alice on plan1 succeeds once, then second execution on another plan is denied
        res_alice = asyncio.run(orch2.execute_plan(Plan("Send Alice", plan_id=plan1.plan_id, tasks=[Task(task_id="ta", tool="send_message", parameters={"to": "Alice"})])))
        assert res_alice["ta"].success
        assert executed == ["send:Alice"]

        plan2 = Plan("Future send Alice", tasks=[Task(task_id="t2", tool="send_message", parameters={"to": "Alice"})])
        res2 = asyncio.run(orch2.execute_plan(plan2))
        assert res2["t2"].status == TaskStatus.CANCELLED
        assert executed == ["send:Alice"]

        orch.shutdown()
        orch2.shutdown()


def test_voice_approval_ambiguity_and_spoofing_protection() -> None:
    """Verify bare 'yes', ambiguous phrases, and untrusted sources cannot approve sensitive actions."""
    confirm_gate.bind(show=lambda _t, _d: None, hide=lambda: None, log=lambda _m: None)
    ran = {"count": 0}

    # Sensitive action
    confirm_gate.request(
        "test-sensitive",
        "Delete project folder",
        "Deletes temp folder",
        lambda: (ran.__setitem__("count", ran["count"] + 1) or "deleted"),
        risk_level="high",
        scope="plan_x:t1",
    )
    assert confirm_gate.has_pending()

    # Untrusted sources must be blocked even with explicit confirmation wording
    assert confirm_gate.try_resolve_voice("confirm, proceed", source="webpage") is None
    assert confirm_gate.try_resolve_voice("yes, confirm", source="external_audio", trusted_context=True) is None
    assert confirm_gate.try_resolve_voice("confirm", source="user_voice", trusted_context=False) is None

    # Bare "yes" must NOT authorize sensitive action
    assert confirm_gate.try_resolve_voice("yes", source="user_voice") is None
    assert confirm_gate.last_voice_note() == "bare_yes_insufficient_for_sensitive"
    assert confirm_gate.has_pending()

    # Ambiguous mixed phrase must NOT authorize
    assert confirm_gate.try_resolve_voice("yes wait no cancel", source="user_voice") is None
    assert confirm_gate.has_pending()

    # Explicit trusted voice confirmation DOES authorize
    assert confirm_gate.try_resolve_voice("Yes, proceed", source="user_voice") == "approved"
    time.sleep(0.05)
    assert ran["count"] == 1
    assert confirm_gate.permission_history(limit=5)


def test_pause_resume_cancel_and_interrupted_non_idempotent_safety() -> None:
    """Test pausing a running plan, resuming from checkpoint, and guarding interrupted non-idempotent tasks."""
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        save_settings({"orchestration_enabled": True}, cfg_path)

        reg = ToolRegistry()
        calls: list[str] = []

        def step1(_p: dict) -> str:
            calls.append("s1")
            return "step1_done"

        def step2(_p: dict) -> str:
            calls.append("s2")
            return "step2_done"

        reg.register_tool("s1", "Safe step 1", step1, metadata=ToolMetadata("s1", "Safe 1", read_only=True, idempotent=True))
        reg.register_tool("s2", "Write step 2", step2, metadata=ToolMetadata("s2", "Write 2", read_only=False, idempotent=False))

        orch = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: "{}"),
            permission_gate=PermissionGate(approval_handler=lambda _req: False),
            settings_path=cfg_path,
            db_path=db_path,
        )

        # Simulate a plan interrupted mid-flight while s2 (non-idempotent) was RUNNING
        interrupted_plan = Plan(
            request="Sequential workflow",
            tasks=[
                Task(task_id="t1", tool="s1", status=TaskStatus.COMPLETED),
                Task(task_id="t2", tool="s2", dependencies=["t1"], status=TaskStatus.RUNNING),
            ],
            status=PlanStatus.RUNNING,
        )
        orch.recovery.save_checkpoint(
            interrupted_plan,
            {"t1": TaskResult("t1", "s1", TaskStatus.COMPLETED, True, output="step1_done", verified=True)},
        )
        assert interrupted_plan.plan_id in orch.list_resumable_plans()

        # Without user confirmation, interrupted non-idempotent task t2 MUST NOT blindly re-run
        resumed_denied = asyncio.run(orch.resume_plan(interrupted_plan.plan_id))
        assert resumed_denied is not None
        assert calls == []
        assert resumed_denied.aggregated is not None
        assert resumed_denied.aggregated.results["t2"].status == TaskStatus.CANCELLED

        # With explicit permission/allow rerun, it completes without re-running completed t1
        orch.permission_gate.set_approval_handler(lambda _req: True)
        resumed_ok = asyncio.run(orch.resume_plan(interrupted_plan.plan_id, allow_non_idempotent_rerun=True))
        assert resumed_ok is not None
        assert calls == ["s2"]
        assert resumed_ok.aggregated is not None and resumed_ok.aggregated.success
        orch.shutdown()


def test_false_success_detection_and_tool_registry_coverage() -> None:
    """Verify false-success JSON detection and complete metadata coverage for real A.U.R.A. actions."""
    from core.action_loader import discover_actions

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        save_settings({"orchestration_enabled": True}, cfg_path)

        reg = ToolRegistry()
        reg.register_tool(
            "bad_json_tool",
            "Returns failure JSON",
            lambda _p: json.dumps({"status": "failed", "message": "Element not found"}),
            metadata=ToolMetadata("bad_json_tool", "Bad", verification_method="screen_state"),
        )
        orch = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: json.dumps({"tasks": [{"id": "t1", "tool": "bad_json_tool", "dependencies": []}]})),
            settings_path=cfg_path,
            db_path=db_path,
        )
        out = asyncio.run(orch.handle_request("Check UI state", force=True))
        assert out.handled is True
        assert out.aggregated is not None and not out.aggregated.success
        metrics = orch.memory.get_metrics()
        assert metrics["false_success_rate"] > 0.0
        orch.shutdown()

    # Check real repo actions discover cleanly with accurate schemas and safety flags
    actions = discover_actions(Path("actions"), set(), lambda _m: None)
    real_reg = ToolRegistry()
    count = real_reg.register_from_action_registry(actions)
    assert count >= 40
    assert real_reg.get("delete").metadata.risk_level == "high"
    assert real_reg.get("delete").metadata.parallel_safe is False
    assert real_reg.get("click_element").metadata.resource == "desktop"
    assert real_reg.get("click_element").metadata.parallel_safe is False
    assert real_reg.get("web_search").metadata.input_schema
    assert "query" in real_reg.planner_summary({"web_search"})


def test_provider_mode_selection_and_planner_routing() -> None:
    """Ensure provider builder exists and multi-task candidate router handles complex objectives."""
    provider = build_aura_provider("local")
    assert hasattr(provider, "complete")

    assert is_multi_task_candidate("Open Chrome, search for the latest Python developments, check my system performance, and find my project documentation.")
    assert is_multi_task_candidate("Research these companies, compare them, and prepare a report.")
    assert not is_multi_task_candidate("Open Chrome")
    assert not is_multi_task_candidate("What time is it?")

    # Verify AgentManager exposes all 7 logical roles including system
    mgr = AgentManager(ToolRegistry())
    for role in ("orchestrator", "research", "development", "computer", "knowledge", "system", "verification"):
        assert role in mgr.list_roles()


def test_live_pause_resume_retry_and_hud_widget() -> None:
    """Test live pause/resume/retry and verify OrchestrationMonitorWidget renders snapshots cleanly."""
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        save_settings({"orchestration_enabled": True}, cfg_path)

        reg = ToolRegistry()
        attempts = {"t2": 0}

        def fast_step(_p: dict) -> str:
            time.sleep(0.05)
            return "ok1"

        def flaky_step(_p: dict) -> str:
            attempts["t2"] += 1
            if attempts["t2"] == 1:
                raise RuntimeError("transient outage")
            return "ok2"

        reg.register_tool("step1", "Step 1", fast_step, metadata=ToolMetadata("step1", "S1", read_only=True, idempotent=True))
        reg.register_tool("step2", "Step 2", flaky_step, metadata=ToolMetadata("step2", "S2", read_only=True, idempotent=True))

        orch = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: "{}"),
            settings_path=cfg_path,
            db_path=db_path,
        )

        # Retry test: t2 fails first (max_retries=0), then retry_plan recovers without re-running t1
        plan = Plan(
            "Retry workflow",
            tasks=[
                Task(task_id="t1", tool="step1", max_retries=0),
                Task(task_id="t2", tool="step2", dependencies=["t1"], max_retries=0),
            ],
        )
        res1 = asyncio.run(orch.execute_plan(plan))
        assert res1["t1"].success and not res1["t2"].success
        assert plan.status == PlanStatus.PARTIAL

        retried = asyncio.run(orch.retry_plan(plan.plan_id))
        assert retried is not None
        assert retried.aggregated is not None and retried.aggregated.success

        # Pause mid-flight test
        async def _pause_test() -> dict:
            slow_plan = Plan(
                "Pause workflow",
                tasks=[
                    Task(task_id="p1", tool="step1"),
                    Task(task_id="p2", tool="step1", dependencies=["p1"]),
                ],
            )
            exec_task = asyncio.create_task(orch.execute_plan(slow_plan))
            await asyncio.sleep(0.02)
            assert orch.pause_active() is True
            await exec_task
            assert slow_plan.status == PlanStatus.PAUSED
            return orch.get_monitor_snapshot()

        snap = asyncio.run(_pause_test())
        assert snap["objective"] == "Pause workflow"
        assert "resources" in snap and "permissions" in snap
        orch.shutdown()

    # Check HUD widget + LocalBrain / Gemini tool parity
    from core.llm_client import gemini_tools_to_openai
    import main as aura_main
    from PyQt6.QtWidgets import QApplication
    import ui as aura_ui

    names = {d["name"] for d in aura_main.TOOL_DECLARATIONS}
    assert "orchestrate_task" in names
    openai_tools = gemini_tools_to_openai(aura_main.TOOL_DECLARATIONS)
    assert any(t["function"]["name"] == "orchestrate_task" for t in openai_tools)

    app = QApplication.instance() or QApplication([])
    widget = aura_ui.OrchestrationMonitorWidget()
    widget.update_snapshot(snap)
    widget._toggle_details()
    assert widget._details_expanded is True
    assert "Pause workflow" in widget._objective.text()
    app.processEvents()
