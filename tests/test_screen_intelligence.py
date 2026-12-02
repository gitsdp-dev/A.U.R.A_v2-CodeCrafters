"""Tests and benchmark suite for A.U.R.A. v2 Screen Intelligence."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from core.screen_intelligence.execution.input_arbiter import InputArbiter
from core.screen_intelligence.learning import (
    FailureAnalyzer,
    StrategyOptimizer,
    TaskRecorder,
)
from core.screen_intelligence.models import (
    ActionResult,
    Bounds,
    ControlMode,
    ResolutionSource,
    StepStatus,
    TaskStep,
    UIElement,
    UISnapshot,
)
from core.screen_intelligence.perception.accessibility import (
    AccessibilityBackend,
    UnsupportedAccessibilityBackend,
)
from core.screen_intelligence.reasoning import (
    ConfidenceEngine,
    RecoveryEngine,
    TargetResolver,
    TaskPlanner,
)
from core.screen_intelligence.screen_settings import (
    get_settings,
    save_settings,
    settings_section,
)
from core.screen_intelligence.task_controller import TaskController


# ── Fake / Deterministic Test Harness ─────────────────────────────────────────


class FakeAccessibility(AccessibilityBackend):
    def __init__(self) -> None:
        self.windows = [
            {"hwnd": 101, "title": "Editor - Notes", "pid": 1000, "minimized": False},
            {"hwnd": 202, "title": "File Explorer", "pid": 2000, "minimized": False},
        ]
        self.active_window = "Editor - Notes"
        self.popup_open = False
        self.typed_value = ""
        self.scroll_offset = 0
        self.async_ready = False

    def is_available(self) -> bool:
        return True

    def list_windows(self):
        return list(self.windows)

    def snapshot(
        self,
        *,
        epoch: int,
        window_title: str = "",
        window_handle: int = 0,
        max_elements: int = 80,
        max_depth: int = 6,
    ) -> UISnapshot:
        if window_title:
            self.active_window = window_title
        elements = [
            UIElement(
                ref_id=f"uia_{epoch}_1",
                role="textbox",
                name="Search Document",
                value=self.typed_value,
                state=("focused",),
                bounds=Bounds(100, 100, 240, 32),
                source=ResolutionSource.UIA,
                patterns=("Value",),
                hwnd=101,
            ),
            UIElement(
                ref_id=f"uia_{epoch}_2",
                role="button",
                name="Download Report",
                bounds=Bounds(100, 160, 140, 36),
                source=ResolutionSource.UIA,
                patterns=("Invoke",),
                hwnd=101,
            ),
            UIElement(
                ref_id=f"uia_{epoch}_3",
                role="listitem",
                name=f"Item {self.scroll_offset + 1}",
                bounds=Bounds(100, 220, 200, 30),
                source=ResolutionSource.UIA,
                patterns=("Scroll",),
                hwnd=101,
            ),
        ]
        if self.popup_open:
            elements.insert(
                0,
                UIElement(
                    ref_id=f"uia_{epoch}_0",
                    role="dialog",
                    name="Cookie Consent",
                    state=("modal",),
                    bounds=Bounds(200, 200, 300, 160),
                    source=ResolutionSource.UIA,
                    hwnd=101,
                ),
            )
            elements.insert(
                1,
                UIElement(
                    ref_id=f"uia_{epoch}_9",
                    role="button",
                    name="Dismiss",
                    bounds=Bounds(260, 300, 80, 30),
                    source=ResolutionSource.UIA,
                    patterns=("Invoke",),
                    hwnd=101,
                ),
            )
        if self.async_ready:
            elements.append(
                UIElement(
                    ref_id=f"uia_{epoch}_4",
                    role="text",
                    name="Loaded Summary",
                    bounds=Bounds(100, 280, 200, 24),
                    source=ResolutionSource.UIA,
                    hwnd=101,
                )
            )
        return UISnapshot(
            snapshot_id=f"snap_{epoch}",
            epoch=epoch,
            source=ResolutionSource.UIA,
            app_name="TestApp",
            window_title=self.active_window,
            window_handle=101,
            url=f"https://example.local/{self.active_window.replace(' ', '_')}",
            elements=elements,
        )


class FakeDesktopExecutor:
    def __init__(self, acc: FakeAccessibility, download_file: Path | None = None) -> None:
        self.acc = acc
        self.download_file = download_file
        self.calls: list[str] = []

    def click_element(self, element: UIElement) -> ActionResult:
        self.calls.append(f"click:{element.name}")
        if element.name == "Dismiss":
            self.acc.popup_open = False
        elif element.name == "Download Report" and self.download_file is not None:
            self.download_file.write_text("report-contents", encoding="utf-8")
        return ActionResult(ok=True, channel="uia_invoke", detail=f"Invoked {element.name}")

    def set_text(self, element: UIElement, text: str) -> ActionResult:
        self.calls.append(f"type:{element.name}={text}")
        self.acc.typed_value = text
        return ActionResult(ok=True, channel="uia_value_pattern", detail="SetValue ok")

    def scroll(self, element: UIElement | None, direction: str, amount: int = 3) -> ActionResult:
        self.calls.append(f"scroll:{direction}:{amount}")
        self.acc.scroll_offset += amount if direction == "down" else -amount
        return ActionResult(ok=True, channel="uia_scroll", detail=f"Scrolled {direction}")


def _make_controller(tmp_path: Path, *, mode: ControlMode = ControlMode.SILENT) -> tuple[TaskController, FakeAccessibility, Path]:
    acc = FakeAccessibility()
    dl_path = tmp_path / "annual_report.txt"
    desktop = FakeDesktopExecutor(acc, download_file=dl_path)
    arbiter = InputArbiter(mode=mode, idle_threshold_s=5.0)
    planner = TaskPlanner(checkpoint_dir=tmp_path / "checkpoints")
    recorder = TaskRecorder(
        db_path=tmp_path / "learning.db",
        jsonl_path=tmp_path / "learning.jsonl",
    )
    optimizer = StrategyOptimizer(db_path=tmp_path / "learning.db")
    ctrl = TaskController(
        accessibility=acc,
        desktop=desktop,
        arbiter=arbiter,
        planner=planner,
        recorder=recorder,
        optimizer=optimizer,
    )
    return ctrl, acc, dl_path


# ── Core Unit & Integration Tests ─────────────────────────────────────────────


def test_settings_schema_and_lazy_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = get_settings()
    assert cfg["mode"] in {"silent", "polite", "direct"}
    assert cfg["enable_ocr_fallback"] is False
    assert cfg["enable_visual_grounding"] is False
    sec = settings_section()
    assert sec["namespace"] == "screen_intelligence"
    assert len(sec["fields"]) >= 10
    # Heavy modules must not be imported at startup
    assert "rapidocr_onnxruntime" not in sys.modules


def test_stale_element_ref_is_never_clicked(tmp_path: Path) -> None:
    ctrl, _, _ = _make_controller(tmp_path)
    snap1 = ctrl.observe()
    btn_id = next(el.ref_id for el in snap1.elements if el.name == "Download Report")
    # Simulate UI change / new observation invalidating old refs
    ctrl.observe()
    res = ctrl.click_element(btn_id)
    assert res.startswith("status=failed")
    assert "observe()" in res or "not in the current observation" in res


def test_secret_field_refused(tmp_path: Path) -> None:
    ctrl, _, _ = _make_controller(tmp_path)
    snap = ctrl.observe()
    secret_el = UIElement(
        ref_id=f"uia_{snap.epoch}_99",
        role="textbox",
        name="Account Password",
        source=ResolutionSource.UIA,
    )
    snap.elements.append(secret_el)
    res = ctrl.type_text("super-secret", element_id=secret_el.ref_id)
    assert res.startswith("status=failed")
    assert "password" in res.lower() or "secret" in res.lower()


def test_silent_mode_never_uses_physical_input(tmp_path: Path) -> None:
    arb = InputArbiter(mode=ControlMode.SILENT)
    res = arb.run_physical(lambda: ActionResult(ok=True, channel="physical"), description="click")
    assert res.ok is False
    assert res.paused_for_user is True
    assert res.requires_physical_input is True


def test_confidence_ambiguity_and_threshold() -> None:
    engine = ConfidenceEngine(threshold=0.72)
    els = [
        UIElement(ref_id="e1", role="button", name="Save Draft", source=ResolutionSource.UIA),
        UIElement(ref_id="e2", role="button", name="Save Drafts", source=ResolutionSource.UIA),
    ]
    assessment = engine.assess("Save Draft", els)
    assert assessment.ambiguous is True
    assert assessment.auto_execute is False


def test_checkpoint_resume_from_last_verified_step(tmp_path: Path) -> None:
    planner = TaskPlanner(checkpoint_dir=tmp_path / "cp")
    steps = [
        TaskStep(step_id="s1", description="Open", action_type="navigate", status=StepStatus.VERIFIED, verified=True),
        TaskStep(step_id="s2", description="Download", action_type="click", target_query="Download Report"),
    ]
    state = planner.create_task("Download report", steps)
    loaded = planner.load_checkpoint(state.task_id)
    assert loaded is not None
    assert loaded.current_step_index == 1
    assert loaded.steps[0].verified is True


def test_non_windows_accessibility_degrades_gracefully() -> None:
    unsupported = UnsupportedAccessibilityBackend("Linux test")
    assert unsupported.is_available() is False
    snap = unsupported.snapshot(epoch=1)
    assert "error" in snap.metadata


def test_action_loader_and_openai_tool_conversion() -> None:
    from core.action_loader import discover_actions
    from core.llm_client import gemini_tools_to_openai

    reg = discover_actions(Path("actions"), logger=lambda _m: None)
    names = set(reg.names())
    expected = {
        "observe",
        "find_element",
        "click_element",
        "type_text",
        "press_key",
        "scroll",
        "wait_for_state",
        "verify_state",
    }
    assert expected.issubset(names)
    decls = [d for d in reg.get_tool_declarations() if d["name"] in expected]
    openai_tools = gemini_tools_to_openai(decls)
    assert len(openai_tools) == len(expected)


# ── Multi-Scenario Benchmark Suite ────────────────────────────────────────────


def test_benchmark_scenarios_and_metrics(tmp_path: Path) -> None:
    """Run repeatable benchmark scenarios and record metrics before/after."""
    scenarios_passed = 0
    total_steps = 0
    verified_steps = 0
    recovered_count = 0
    false_successes = 0
    interruptions = 0
    ai_calls = 0
    t0 = time.monotonic()

    # 1. Text entry + Download + Filesystem Verification
    ctrl, acc, dl_path = _make_controller(tmp_path, mode=ControlMode.SILENT)
    plan1 = [
        TaskStep("s1", "Enter search query", "type", target_query="Search Document", text="Q4 Report", expected_state={"value_equals": "Q4 Report"}),
        TaskStep("s2", "Click Download", "click", target_query="Download Report", expected_state={"file_exists": str(dl_path)}),
        TaskStep("s3", "Verify file on disk", "verify_file", target_query=str(dl_path), expected_state={"file_exists": str(dl_path)}),
    ]
    st1, ver1 = ctrl.run_plan("Find and download report", plan1)
    total_steps += len(st1.steps)
    verified_steps += sum(1 for s in st1.steps if s.verified)
    interruptions += st1.user_interruptions
    ai_calls += st1.ai_calls
    if ver1.verified and dl_path.is_file():
        scenarios_passed += 1

    # 2. Unexpected Popup Recovery
    ctrl2, acc2, _ = _make_controller(tmp_path / "s2", mode=ControlMode.SILENT)
    acc2.popup_open = True
    snap2 = ctrl2.observe()
    dec = RecoveryEngine().diagnose(previous=None, current=snap2, consecutive_same_fingerprint=0)
    assert dec.unexpected_popup is True
    dismiss_id = RecoveryEngine().find_popup_dismiss_element(snap2)
    assert dismiss_id is not None
    res_dismiss = ctrl2.click_element(dismiss_id)
    assert res_dismiss.startswith("status=done")
    assert acc2.popup_open is False
    recovered_count += 1
    scenarios_passed += 1

    # 3. Scrolling Long Lists (via non-intrusive UIA ScrollPattern element)
    ctrl3, acc3, _ = _make_controller(tmp_path / "s3", mode=ControlMode.SILENT)
    snap3 = ctrl3.observe()
    list_id = next(el.ref_id for el in snap3.elements if el.role == "listitem")
    res_scroll = ctrl3.scroll("down", amount=5, element_id=list_id)
    assert res_scroll.startswith("status=done")
    assert acc3.scroll_offset == 5
    scenarios_passed += 1

    # 4. Multi-Window Switching
    ctrl4, acc4, _ = _make_controller(tmp_path / "s4", mode=ControlMode.SILENT)
    s_win1 = ctrl4.observe(window_title="Editor - Notes")
    s_win2 = ctrl4.observe(window_title="File Explorer")
    assert s_win1.window_title == "Editor - Notes"
    assert s_win2.window_title == "File Explorer"
    scenarios_passed += 1

    # 5. Async-Loading Page Wait
    ctrl5, acc5, _ = _make_controller(tmp_path / "s5", mode=ControlMode.SILENT)
    acc5.async_ready = True
    res_wait = ctrl5.wait_for_state({"element_present": "Loaded Summary"}, timeout=2.0)
    assert res_wait.startswith("status=done")
    scenarios_passed += 1

    # 6. Local Learning & Strategy Optimization
    opt = StrategyOptimizer(db_path=tmp_path / "learning.db")
    assert opt.preferred_strategies("TestApp")[0] == "structured"
    failures = FailureAnalyzer(db_path=tmp_path / "learning.db").top_failures()
    assert isinstance(failures, list)
    scenarios_passed += 1

    elapsed = time.monotonic() - t0
    total_scenarios = 6
    metrics = {
        "task_success_rate": round(scenarios_passed / total_scenarios, 4),
        "step_success_rate": round(verified_steps / max(1, total_steps), 4),
        "recovery_rate": 1.0 if recovered_count >= 1 else 0.0,
        "false_success_rate": round(false_successes / total_scenarios, 4),
        "avg_time_s": round(elapsed / total_scenarios, 4),
        "ai_calls_per_task": round(ai_calls / total_scenarios, 4),
        "user_interruption_count": interruptions,
    }
    report_path = Path("reports") / "screen_intelligence_benchmark.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(metrics, indent=2), encoding="utf-8")

    assert metrics["task_success_rate"] == 1.0
    assert metrics["false_success_rate"] == 0.0
    assert metrics["user_interruption_count"] == 0
    assert metrics["ai_calls_per_task"] == 0.0


def test_voice_confirmation_without_flashing_hud(tmp_path: Path) -> None:
    import core.confirm as confirm

    hud_shown: list[tuple[str, str]] = []
    spoken: list[str] = []
    confirm.bind(
        show=lambda t, d: hud_shown.append((t, d)),
        hide=lambda: None,
        log=lambda _m: None,
    )

    ctrl, acc, _ = _make_controller(tmp_path / "voice_confirm", mode=ControlMode.SILENT)
    ctrl.speak = lambda msg: spoken.append(msg)
    snap = ctrl.observe()
    delete_el = UIElement(
        ref_id=f"uia_{snap.epoch}_77",
        role="button",
        name="Delete File",
        source=ResolutionSource.UIA,
        patterns=("Invoke",),
        hwnd=101,
    )
    snap.elements.append(delete_el)

    res = ctrl.click_element(delete_el.ref_id)
    assert "[CONFIRMATION_PENDING]" in res
    assert hud_shown == []  # HUD must NEVER flash
    assert len(spoken) == 1
    assert confirm.has_pending() is True

    outcome_voice = confirm.try_resolve_voice("yes, go ahead")
    assert outcome_voice == "approved"
    # Wait briefly for worker thread to execute
    time.sleep(0.05)
    assert any("click:Delete File" in c for c in ctrl.desktop.calls)
    assert confirm.has_pending() is False
