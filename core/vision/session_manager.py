"""Session lifecycle manager for autonomous A.U.R.A. Vision computer-use tasks.

Manages:
- Single active desktop-control session at a time (prevents cursor/key fights).
- Global Stop / Cancel taking immediate priority over the task loop.
- Pause and Resume events.
- Live status snapshots for the HUD (zero image data or private reasoning).
- Automatic cleanup and timeout tracking.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)


class SessionStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    OBSERVING = "observing"
    REASONING = "reasoning"
    ACTING = "acting"
    VERIFYING = "verifying"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_USER = "awaiting_user"
    PAUSED = "paused"
    COMPLETED = "completed"
    UNVERIFIED = "unverified"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass
class VisionSession:
    """Thread-safe control handle and redacted state for one computer-use session."""

    session_id: str
    objective: str
    max_steps: int = 20
    timeout_s: float = 180.0
    status: SessionStatus = SessionStatus.RUNNING
    current_action: str = ""
    step_count: int = 0
    observing: bool = False
    reasoning: bool = False
    awaiting_approval: bool = False
    message: str = ""
    created_at: float = field(default_factory=time.monotonic)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    resume_event: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        # Set = running (not paused); cleared = paused.
        self.resume_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    @property
    def is_paused(self) -> bool:
        return not self.resume_event.is_set()

    @property
    def elapsed_s(self) -> float:
        return time.monotonic() - self.created_at

    def is_timed_out(self) -> bool:
        return self.timeout_s > 0 and self.elapsed_s >= self.timeout_s

    def pause(self) -> None:
        with self._lock:
            if not self.cancel_event.is_set():
                self.resume_event.clear()
                self.status = SessionStatus.PAUSED
                self.observing = False
                self.reasoning = False

    def resume(self) -> None:
        with self._lock:
            if not self.cancel_event.is_set():
                self.resume_event.set()
                if self.status == SessionStatus.PAUSED:
                    self.status = SessionStatus.RUNNING

    def cancel(self, reason: str = "Stopped by user.") -> None:
        with self._lock:
            self.cancel_event.set()
            # Unblock any thread currently waiting on pause.
            self.resume_event.set()
            self.status = SessionStatus.CANCELLED
            self.observing = False
            self.reasoning = False
            self.awaiting_approval = False
            self.message = reason

    def wait_if_paused(self, *, poll_s: float = 0.15) -> bool:
        """Block while paused. Returns False if cancelled/timed out while waiting."""
        while not self.resume_event.is_set():
            if self.cancel_event.is_set() or self.is_timed_out():
                return False
            self.resume_event.wait(timeout=poll_s)
        return not self.cancel_event.is_set() and not self.is_timed_out()

    def update(
        self,
        *,
        status: SessionStatus | None = None,
        current_action: str | None = None,
        step_count: int | None = None,
        observing: bool | None = None,
        reasoning: bool | None = None,
        awaiting_approval: bool | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if status is not None and not (
                self.cancel_event.is_set() and status not in {SessionStatus.CANCELLED, SessionStatus.FAILED}
            ):
                self.status = status
            if current_action is not None:
                self.current_action = str(current_action)[:160]
            if step_count is not None:
                self.step_count = int(step_count)
            if observing is not None:
                self.observing = bool(observing)
            if reasoning is not None:
                self.reasoning = bool(reasoning)
            if awaiting_approval is not None:
                self.awaiting_approval = bool(awaiting_approval)
            if message is not None:
                self.message = str(message)[:240]
            return self._snapshot_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "objective": self.objective[:180],
            "status": self.status.value,
            "current_action": self.current_action,
            "step_count": self.step_count,
            "max_steps": self.max_steps,
            "observing": self.observing,
            "reasoning": self.reasoning,
            "awaiting_approval": self.awaiting_approval,
            "paused": not self.resume_event.is_set(),
            "cancelled": self.cancel_event.is_set(),
            "elapsed_s": round(time.monotonic() - self.created_at, 1),
            "message": self.message,
        }


class SessionConflictError(RuntimeError):
    """Raised when starting a session while another desktop-control session runs."""


class VisionSessionManager:
    """Global coordinator for autonomous computer-use sessions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: VisionSession | None = None
        self._last_snapshot: dict[str, Any] = {"status": SessionStatus.IDLE.value}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    def add_listener(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb is not callback]

    def _emit(self, snapshot: dict[str, Any]) -> None:
        with self._lock:
            self._last_snapshot = dict(snapshot)
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(dict(snapshot))
            except Exception as exc:
                LOGGER.debug("Vision session listener failed: %s", type(exc).__name__)

    def create_session(
        self,
        objective: str,
        *,
        max_steps: int = 20,
        timeout_s: float = 180.0,
    ) -> VisionSession:
        with self._lock:
            if self._active is not None and not self._active.is_cancelled and self._active.status not in {
                SessionStatus.COMPLETED,
                SessionStatus.UNVERIFIED,
                SessionStatus.CANCELLED,
                SessionStatus.FAILED,
                SessionStatus.AWAITING_USER,
            }:
                raise SessionConflictError(
                    "Another A.U.R.A. Vision computer-use session is already active. "
                    "Stop or pause it first."
                )
            session = VisionSession(
                session_id=uuid.uuid4().hex[:12],
                objective=objective[:300],
                max_steps=max(1, min(60, int(max_steps))),
                timeout_s=max(10.0, min(900.0, float(timeout_s))),
            )
            self._active = session
            snap = session.snapshot()
        self._emit(snap)
        return session

    def finish_session(self, session: VisionSession, status: SessionStatus, message: str = "") -> dict[str, Any]:
        snap = session.update(
            status=status,
            observing=False,
            reasoning=False,
            awaiting_approval=False,
            message=message,
        )
        with self._lock:
            if self._active is session:
                self._active = None
        self._emit(snap)
        return snap

    def notify_update(self, session: VisionSession) -> None:
        self._emit(session.snapshot())

    def active_session(self) -> VisionSession | None:
        with self._lock:
            return self._active

    def is_active(self) -> bool:
        with self._lock:
            return self._active is not None and not self._active.is_cancelled

    def pause_active(self) -> bool:
        with self._lock:
            sess = self._active
        if sess is None or sess.is_cancelled:
            return False
        sess.pause()
        self._emit(sess.snapshot())
        return True

    def resume_active(self) -> bool:
        with self._lock:
            sess = self._active
        if sess is None or sess.is_cancelled:
            return False
        sess.resume()
        self._emit(sess.snapshot())
        return True

    def stop_all(self, reason: str = "Stopped by user.") -> bool:
        """Immediate Global Stop for any running visual computer-use session."""
        with self._lock:
            sess = self._active
        if sess is None:
            return False
        sess.cancel(reason=reason)
        self._emit(sess.snapshot())
        return True

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            if self._active is not None:
                return self._active.snapshot()
            return dict(self._last_snapshot)


_manager: VisionSessionManager | None = None
_manager_lock = threading.Lock()


def get_vision_session_manager() -> VisionSessionManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = VisionSessionManager()
        return _manager
