"""Core data models for A.U.R.A. v2 Screen Intelligence."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ControlMode(str, Enum):
    """User-selectable intrusiveness mode for desktop/browser control."""

    SILENT = "silent"
    POLITE = "polite"
    DIRECT = "direct"


class ResolutionSource(str, Enum):
    """How a UI target was located (ordered from structured to pixel-based)."""

    DOM = "dom"
    UIA = "uia"
    OCR = "ocr"
    VISUAL = "visual"
    USER = "user"


class StepStatus(str, Enum):
    """Lifecycle status of a single step in a persistent task plan."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    VERIFIED = "verified"
    FAILED = "failed"
    PAUSED = "paused"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class Bounds:
    """Screen or viewport bounding box in pixels."""

    x: int
    y: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + max(0, self.width) // 2, self.y + max(0, self.height) // 2)

    @property
    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


@dataclass(frozen=True)
class UIElement:
    """One normalized, actionable element from DOM, UIA, OCR, or visual grounding."""

    ref_id: str
    role: str
    name: str
    state: tuple[str, ...] = ()
    bounds: Bounds | None = None
    value: str = ""
    source: ResolutionSource = ResolutionSource.UIA
    patterns: tuple[str, ...] = ()
    selector: str = ""
    automation_id: str = ""
    control_type: str = ""
    hwnd: int = 0
    confidence: float = 1.0

    def is_enabled(self) -> bool:
        return "disabled" not in self.state

    def is_visible(self) -> bool:
        return not ({"hidden", "invisible", "offscreen"} & set(self.state))

    def to_compact_line(self) -> str:
        """Compact representation for AI reasoning without raw screenshots."""
        parts = [f"[{self.ref_id}]", self.role, f'"{self.name[:80]}"']
        if self.value:
            parts.append(f'val="{self.value[:60]}"')
        if self.state:
            parts.append(f"({','.join(self.state[:4])})")
        if self.bounds is not None:
            parts.append(f"@{self.bounds.x},{self.bounds.y},{self.bounds.width}x{self.bounds.height}")
        return " ".join(parts)


@dataclass
class UISnapshot:
    """A single point-in-time observation of a window, browser page, or screen."""

    snapshot_id: str
    epoch: int
    source: ResolutionSource
    app_name: str = ""
    window_title: str = ""
    window_handle: int = 0
    url: str = ""
    elements: list[UIElement] = field(default_factory=list)
    fingerprint: str = ""
    captured_at: float = field(default_factory=time.time)
    is_minimized: bool = False
    is_occluded: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.fingerprint:
            self.fingerprint = self.compute_fingerprint()

    def compute_fingerprint(self) -> str:
        rows = [
            (
                el.role,
                el.name,
                el.value,
                el.state,
                el.bounds.to_dict() if el.bounds else None,
            )
            for el in self.elements[:120]
        ]
        payload = json.dumps(
            {
                "app": self.app_name,
                "title": self.window_title,
                "url": self.url,
                "rows": rows,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get_element(self, ref_id: str) -> UIElement | None:
        for el in self.elements:
            if el.ref_id == ref_id:
                return el
        return None

    def to_compact_text(self, max_elements: int = 40) -> str:
        header = (
            f"OBS epoch={self.epoch} source={self.source.value} "
            f"app={self.app_name!r} title={self.window_title!r}"
        )
        if self.url:
            header += f" url={self.url!r}"
        lines = [header]
        for el in self.elements[:max_elements]:
            lines.append(el.to_compact_line())
        if len(self.elements) > max_elements:
            lines.append(f"... (+{len(self.elements) - max_elements} more elements)")
        return "\n".join(lines)


@dataclass(frozen=True)
class TargetCandidate:
    """Resolved target with confidence score and provenance."""

    element: UIElement
    confidence: float
    source: ResolutionSource
    reason: str = ""


@dataclass(frozen=True)
class ActionResult:
    """Result of executing one low-level or high-level action."""

    ok: bool
    channel: str
    detail: str = ""
    error: str = ""
    requires_physical_input: bool = False
    paused_for_user: bool = False
    aborted_by_user: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VerificationResult:
    """Evidence-backed verification outcome."""

    verified: bool
    reason: str
    evidence: str = ""
    changed: bool = False
    unexpected_ui: str = ""


@dataclass
class TaskStep:
    """One step in a persistent, checkpointed task plan."""

    step_id: str
    description: str
    action_type: str
    target_query: str = ""
    text: str = ""
    expected_state: dict[str, Any] = field(default_factory=dict)
    status: StepStatus = StepStatus.PENDING
    verified: bool = False
    retries: int = 0
    failure_reasons: list[str] = field(default_factory=list)
    strategy_used: str = ""
    evidence: str = ""


@dataclass
class TaskState:
    """Persistent task state independent of LLM chat history."""

    task_id: str
    goal: str
    mode: ControlMode = ControlMode.POLITE
    steps: list[TaskStep] = field(default_factory=list)
    current_step_index: int = 0
    retry_count: int = 0
    max_retries: int = 3
    status: str = "running"
    failure_reasons: list[str] = field(default_factory=list)
    ai_calls: int = 0
    user_interruptions: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
