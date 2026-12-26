"""Session-isolated conversational and navigation context for OSIRIS.

Stores only lightweight in-memory navigation state for the active session
(never unnecessary persistent browsing history) and integrates safely with
A.U.R.A.'s optional session_memory without replacing it.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class NavigationEntry:
    """A single verified destination visited during the current session."""

    query: str
    resolved_name: str
    latitude: float | None = None
    longitude: float | None = None
    admin1: str = ""
    country: str = ""
    verified_at: float = 0.0
    verification_method: str = ""
    scale_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "resolved_name": self.resolved_name,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "admin1": self.admin1,
            "country": self.country,
            "verification_method": self.verification_method,
            "scale_text": self.scale_text,
        }


@dataclass(frozen=True)
class PendingClarification:
    """Ambiguous navigation candidates awaiting a short user clarification."""

    original_query: str
    candidates: tuple[dict[str, Any], ...]
    created_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class PendingConfirmation:
    """Pending destination awaiting a short spoken yes/no confirmation."""

    destination: str
    resolved_label: str
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class _SessionState:
    current_destination: NavigationEntry | None = None
    previous_destination: NavigationEntry | None = None
    history: deque[NavigationEntry] = field(default_factory=lambda: deque(maxlen=25))
    last_command: str = ""
    last_result: str = ""
    last_error: str = ""
    last_mode: str = ""
    last_projection: str = ""
    last_tool: str = ""
    active_layers: set[str] = field(default_factory=set)
    active_operation: str = ""
    pending_clarification: PendingClarification | None = None
    pending_confirmation: PendingConfirmation | None = None
    updated_at: float = field(default_factory=time.monotonic)


class OsirisContextManager:
    """Thread-safe, session-isolated context tracker for God's Eye / OSIRIS."""

    def __init__(self, retention_seconds: float = 3600.0):
        self._lock = threading.RLock()
        self._retention_seconds = max(60.0, float(retention_seconds))
        self._sessions: dict[str, _SessionState] = {}

    def set_retention_seconds(self, seconds: float) -> None:
        with self._lock:
            self._retention_seconds = max(60.0, min(86400.0, float(seconds)))

    @staticmethod
    def _norm_session(session_id: str | None) -> str:
        sid = str(session_id or "default").strip()
        return sid[:64] if sid else "default"

    def _get_state(self, session_id: str | None = None) -> _SessionState:
        sid = self._norm_session(session_id)
        now = time.monotonic()
        state = self._sessions.get(sid)
        if state is None:
            state = _SessionState(updated_at=now)
            self._sessions[sid] = state
            return state
        if (now - state.updated_at) > self._retention_seconds:
            state = _SessionState(updated_at=now)
            self._sessions[sid] = state
        return state

    def record_navigation(
        self,
        entry: NavigationEntry,
        *,
        session_id: str | None = None,
        session_memory: Any = None,
    ) -> None:
        """Update current/previous verified destination after successful verification."""
        with self._lock:
            state = self._get_state(session_id)
            if state.current_destination is not None:
                if state.current_destination.resolved_name != entry.resolved_name:
                    state.previous_destination = state.current_destination
            state.current_destination = entry
            state.history.append(entry)
            state.pending_clarification = None
            state.updated_at = time.monotonic()

        self._notify_session_memory(
            session_memory,
            f"OSIRIS map showing {entry.resolved_name}",
        )

    def set_pending_clarification(
        self,
        original_query: str,
        candidates: list[dict[str, Any]],
        *,
        session_id: str | None = None,
    ) -> None:
        with self._lock:
            state = self._get_state(session_id)
            state.pending_clarification = PendingClarification(
                original_query=original_query,
                candidates=tuple(dict(c) for c in candidates[:6]),
            )
            state.updated_at = time.monotonic()

    def get_pending_clarification(
        self,
        session_id: str | None = None,
    ) -> PendingClarification | None:
        with self._lock:
            state = self._get_state(session_id)
            clar = state.pending_clarification
            if clar is None:
                return None
            if (time.monotonic() - clar.created_at) > min(self._retention_seconds, 300.0):
                state.pending_clarification = None
                return None
            return clar

    def clear_pending_clarification(self, session_id: str | None = None) -> None:
        with self._lock:
            state = self._get_state(session_id)
            state.pending_clarification = None

    def set_pending_confirmation(
        self,
        destination: str,
        resolved_label: str = "",
        *,
        session_id: str | None = None,
    ) -> None:
        with self._lock:
            state = self._get_state(session_id)
            state.pending_confirmation = PendingConfirmation(
                destination=str(destination or "").strip(),
                resolved_label=str(resolved_label or destination or "").strip(),
            )
            state.updated_at = time.monotonic()

    def get_pending_confirmation(
        self,
        session_id: str | None = None,
    ) -> PendingConfirmation | None:
        with self._lock:
            state = self._get_state(session_id)
            conf = state.pending_confirmation
            if conf is None:
                return None
            if (time.monotonic() - conf.created_at) > min(self._retention_seconds, 180.0):
                state.pending_confirmation = None
                return None
            return conf

    def clear_pending_confirmation(self, session_id: str | None = None) -> None:
        with self._lock:
            state = self._get_state(session_id)
            state.pending_confirmation = None

    def record_ui_state(
        self,
        *,
        mode: str = "",
        projection: str = "",
        tool: str = "",
        layer: str = "",
        layer_enabled: bool | None = None,
        session_id: str | None = None,
    ) -> None:
        with self._lock:
            state = self._get_state(session_id)
            if mode:
                state.last_mode = str(mode).strip().lower()
            if projection:
                state.last_projection = str(projection).strip().lower()
            if tool:
                state.last_tool = str(tool).strip()
            if layer:
                lname = str(layer).strip().lower()
                if layer_enabled is True:
                    state.active_layers.add(lname)
                elif layer_enabled is False:
                    state.active_layers.discard(lname)
            state.updated_at = time.monotonic()

    def record_error(self, error_text: str, session_id: str | None = None) -> None:
        with self._lock:
            state = self._get_state(session_id)
            state.last_error = str(error_text or "")[:240]
            state.updated_at = time.monotonic()

    def set_active_operation(self, operation: str, session_id: str | None = None) -> None:
        with self._lock:
            state = self._get_state(session_id)
            state.active_operation = str(operation or "")[:64]
            state.updated_at = time.monotonic()

    def set_last_command(
        self,
        command: str,
        result: str = "",
        *,
        session_id: str | None = None,
    ) -> None:
        with self._lock:
            state = self._get_state(session_id)
            state.last_command = str(command or "")[:160]
            state.last_result = str(result or "")[:320]
            state.updated_at = time.monotonic()

    def get_current_destination(self, session_id: str | None = None) -> NavigationEntry | None:
        with self._lock:
            return self._get_state(session_id).current_destination

    def get_previous_destination(self, session_id: str | None = None) -> NavigationEntry | None:
        with self._lock:
            state = self._get_state(session_id)
            if state.previous_destination is not None:
                return state.previous_destination
            if len(state.history) >= 2:
                return state.history[-2]
            return None

    def get_history(self, session_id: str | None = None, limit: int = 10) -> list[NavigationEntry]:
        with self._lock:
            state = self._get_state(session_id)
            items = list(state.history)
            if limit > 0:
                items = items[-limit:]
            return list(reversed(items))

    def clear_session(self, session_id: str | None = None) -> None:
        with self._lock:
            sid = self._norm_session(session_id)
            self._sessions.pop(sid, None)

    def to_summary_dict(self, session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            state = self._get_state(session_id)
            return {
                "current_destination": (
                    state.current_destination.to_dict()
                    if state.current_destination
                    else None
                ),
                "previous_destination": (
                    state.previous_destination.to_dict()
                    if state.previous_destination
                    else None
                ),
                "history_count": len(state.history),
                "last_command": state.last_command,
                "last_result": state.last_result,
                "last_error": state.last_error,
                "last_mode": state.last_mode,
                "last_projection": state.last_projection,
                "last_tool": state.last_tool,
                "active_layers": sorted(state.active_layers),
                "active_operation": state.active_operation,
                "awaiting_clarification": state.pending_clarification is not None,
                "awaiting_confirmation": state.pending_confirmation is not None,
            }

    @staticmethod
    def _notify_session_memory(session_memory: Any, summary: str) -> None:
        if session_memory is None:
            return
        try:
            setter = getattr(session_memory, "set_last_search", None)
            if callable(setter):
                setter(query="osiris", response=summary)
        except Exception:
            pass
