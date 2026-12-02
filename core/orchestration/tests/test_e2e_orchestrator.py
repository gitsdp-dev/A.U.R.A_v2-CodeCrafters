"""End-to-end Orchestrator smoke tests with fake tools and fallback verification."""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path

from core.orchestration.orchestration_settings import save_settings
from core.orchestration.orchestrator import Orchestrator
from core.orchestration.task_planner import CallableLLMProvider
from core.orchestration.tool_registry import ToolMetadata, ToolRegistry


def test_e2e_parallel_fan_out_and_dependent_task() -> None:
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        save_settings({"orchestration_enabled": True}, cfg_path)

        timeline: list[tuple[str, float]] = []
        reg = ToolRegistry()

        def fetch_a(params: dict) -> str:
            timeline.append(("start:a", time.perf_counter()))
            time.sleep(0.15)
            timeline.append(("end:a", time.perf_counter()))
            return f"A({params.get('topic', 'x')})"

        def fetch_b(params: dict) -> str:
            timeline.append(("start:b", time.perf_counter()))
            time.sleep(0.15)
            timeline.append(("end:b", time.perf_counter()))
            return f"B({params.get('topic', 'y')})"

        def merge_ab(params: dict) -> str:
            timeline.append(("start:c", time.perf_counter()))
            return f"Merged: {params.get('data', '')}"

        reg.register_tool("fetch_a", "Fetch A", fetch_a, metadata=ToolMetadata("fetch_a", "Fetch A", parallel_safe=True))
        reg.register_tool("fetch_b", "Fetch B", fetch_b, metadata=ToolMetadata("fetch_b", "Fetch B", parallel_safe=True))
        reg.register_tool("merge_ab", "Merge", merge_ab, metadata=ToolMetadata("merge_ab", "Merge", parallel_safe=True))

        plan_json = json.dumps(
            {
                "tasks": [
                    {"id": "t1", "tool": "fetch_a", "parameters": {"topic": "alpha"}, "dependencies": []},
                    {"id": "t2", "tool": "fetch_b", "parameters": {"topic": "beta"}, "dependencies": []},
                    {
                        "id": "t3",
                        "tool": "merge_ab",
                        "parameters": {"data": "{{t1.output}} + {{t2.output}}"},
                        "dependencies": ["t1", "t2"],
                    },
                ]
            }
        )

        statuses: list[tuple[str, str]] = []
        orch = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: plan_json),
            notify_status=lambda title, body: statuses.append((title, body)),
            settings_path=cfg_path,
            db_path=db_path,
        )
        t0 = time.perf_counter()
        out = asyncio.run(orch.handle_request("Fetch alpha and beta in parallel and then merge them"))
        elapsed = time.perf_counter() - t0
        orch.shutdown()

        assert out.handled is True
        assert out.aggregated is not None and out.aggregated.success
        assert "Merged: A(alpha) + B(beta)" in out.reply
        assert elapsed < 0.45
        assert statuses

        starts = {k: ts for k, ts in timeline if k.startswith("start:")}
        ends = {k: ts for k, ts in timeline if k.startswith("end:")}
        assert starts["start:c"] >= ends["end:a"]
        assert starts["start:c"] >= ends["end:b"]


def test_fallback_when_disabled_or_failing() -> None:
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        reg = ToolRegistry()
        reg.register_tool("web_search", "Search", lambda p: "ok")

        # Disabled via orchestration_enabled=False
        save_settings({"orchestration_enabled": False}, cfg_path)
        orch = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: "{}"),
            settings_path=cfg_path,
            db_path=db_path,
        )
        out_disabled = asyncio.run(orch.handle_request("Search A and also search B"))
        assert out_disabled.handled is False
        assert out_disabled.fallback_reason == "router_skipped"

        # Enabled, but planner fails -> single-step fallback returns handled=False so legacy path runs
        save_settings({"orchestration_enabled": True}, cfg_path)
        orch2 = Orchestrator(
            reg,
            provider=CallableLLMProvider(lambda _p: (_ for _ in ()).throw(RuntimeError("LLM down"))),
            settings_path=cfg_path,
            db_path=db_path,
        )
        out_fail = asyncio.run(orch2.handle_request("Search A and also search B"))
        assert out_fail.handled is False
        assert out_fail.fallback_reason == "single_or_serial_plan"
        orch.shutdown()
        orch2.shutdown()


def test_simultaneous_background_tasks_and_butler_proactive() -> None:
    from actions.proactive import ProactiveEngine

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "settings.json"
        db_path = Path(td) / "orch.db"
        save_settings({"orchestration_enabled": True}, cfg_path)

        reg = ToolRegistry()
        active_log: list[str] = []

        def slow_job(params: dict) -> str:
            label = params.get("label", "job")
            active_log.append(f"start:{label}")
            time.sleep(0.18)
            active_log.append(f"end:{label}")
            return f"done:{label}"

        reg.register_tool(
            "slow_job",
            "Slow background job",
            slow_job,
            metadata=ToolMetadata("slow_job", "Slow job", parallel_safe=True, max_concurrency=4),
        )

        plans = [
            json.dumps(
                {
                    "tasks": [
                        {"id": "a1", "tool": "slow_job", "parameters": {"label": "A1"}, "dependencies": []},
                        {"id": "a2", "tool": "slow_job", "parameters": {"label": "A2"}, "dependencies": []},
                    ]
                }
            ),
            json.dumps(
                {
                    "tasks": [
                        {"id": "b1", "tool": "slow_job", "parameters": {"label": "B1"}, "dependencies": []},
                        {"id": "b2", "tool": "slow_job", "parameters": {"label": "B2"}, "dependencies": []},
                    ]
                }
            ),
        ]
        idx = {"i": 0}

        def next_plan(_p: str) -> str:
            out = plans[min(idx["i"], len(plans) - 1)]
            idx["i"] += 1
            return out

        completed: list[str] = []

        async def _run() -> float:
            orch = Orchestrator(
                reg,
                provider=CallableLLMProvider(next_plan),
                settings_path=cfg_path,
                db_path=db_path,
            )
            t0 = time.perf_counter()
            launch1 = await orch.start_background(
                "Run A1 and also A2",
                on_complete=lambda o: completed.append(o.reply),
            )
            assert launch1.started is True
            assert "else" in launch1.acknowledgement.lower()
            assert orch.active_job_count() == 1

            # Immediately launch a second multi-task instruction while the first is still running
            launch2 = await orch.start_background(
                "Run B1 and also B2",
                on_complete=lambda o: completed.append(o.reply),
            )
            assert launch2.started is True
            assert "alongside" in launch2.acknowledgement.lower()
            assert orch.active_job_count() == 2

            await orch.wait_all_background(timeout=5.0)
            elapsed = time.perf_counter() - t0
            orch.shutdown()
            return elapsed

        elapsed = asyncio.run(_run())
        assert len(completed) == 2
        assert elapsed < 0.45, f"Expected simultaneous execution, took {elapsed:.2f}s"

    pe = ProactiveEngine()
    p = pe.build_prompt({}, monitors=["AI news"], active_tasks=["Research A"], user_name="Alex")
    assert "butler" in p.lower()
    assert "Alex" in p
    assert "Research A" in p

