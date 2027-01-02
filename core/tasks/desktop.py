"""core/tasks/desktop.py — the single shared desktop TaskEngine bridge.

Where tasks and reports live on this computer, and how a task reaches the user:
    - activity log updates for meaningful milestones (never spammy)
    - live task-monitor updates on AuraUI
    - natural spoken butler updates via player.request_say
    - clean pause/resume/cancel/progress helpers shared by main.py and tools

main.py calls attach(ui) once the interface exists, resuming anything a restart
interrupted. actions/background_tasks.py reuses ensure(player) so there is ONE
engine across the entire desktop app instead of duplicate competing schedulers.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

_BASE = Path(__file__).resolve().parent.parent.parent
_lock = threading.Lock()
_engine = None
_player = None
_last_voice_progress: dict[str, float] = {}
_VOICE_PROGRESS_INTERVAL_S = 45.0


def tasks_dir() -> Path:
    return _BASE / "memory" / "tasks"


def reports_dir() -> Path:
    return _BASE / "reports"


def agents_dir() -> Path:
    return _BASE / "agents"


def _max_parallel() -> int:
    try:
        from memory.config_manager import load_api_keys
        return max(1, min(4, int(load_api_keys().get("tasks_max_parallel") or 2)))
    except Exception:
        return 2


def ensure(player=None):
    global _engine, _player
    with _lock:
        if player is not None:
            _player = player
        if _engine is None:
            from core.tasks.engine import TaskEngine
            _engine = TaskEngine(
                tasks_dir(),
                reports_dir(),
                [agents_dir()],
                notify=_notify,
                max_parallel=_max_parallel(),
            )
        return _engine


def attach(player):
    return ensure(player)


def engine():
    return _engine


def monitor_snapshot() -> dict:
    eng = _engine
    if eng is None:
        return {"active_workers": 0, "queued_tasks": 0, "completed_tasks": 0,
                "failed_tasks": 0, "active_count": 0, "tasks": [], "primary": None}
    return eng.monitor_snapshot()


def active_research() -> dict | None:
    """Return the most recent active (running/queued/paused/waiting) research task."""
    eng = _engine
    if eng is None:
        return None
    from core.tasks.engine import ACTIVE
    for t in eng.list(25):
        if t.get("agent") == "researcher" and t.get("status") in ACTIVE:
            return t
    for t in eng.list(25):
        if t.get("status") in ACTIVE:
            return t
    return None


def _call(method: str, *args) -> None:
    fn = getattr(_player, method, None)
    if callable(fn):
        try:
            fn(*args)
        except Exception as e:
            print(f"[Tasks] {method} failed: {e}")


def _push_monitor() -> None:
    eng = _engine
    if eng is None or _player is None:
        return
    if hasattr(_player, "update_background_tasks"):
        _call("update_background_tasks", eng.monitor_snapshot())


def _notify(event: str, task: dict | None, text: str) -> None:
    if not task:
        return
    tid = task.get("id") or ""
    title = task.get("title") or ""
    deliver = task.get("deliver") or "voice"
    _push_monitor()

    if event == "started":
        _call("write_log", f"SYS: Background task started — {title}")
    elif event == "progress":
        msg = " ".join(str(text or "").split())[:220]
        if msg:
            _call("write_log", f"SYS: {title[:42]} — {msg}")
            if deliver == "voice":
                now = time.monotonic()
                last = _last_voice_progress.get(tid, 0.0)
                if now - last >= _VOICE_PROGRESS_INTERVAL_S:
                    _last_voice_progress[tid] = now
                    _call(
                        "request_say",
                        f"[BACKGROUND TASK PROGRESS] Your background task '{title[:90]}' reached a milestone: "
                        f"{msg}. Give a brief, natural one-sentence butler update in the user's language. "
                        "Do not call any tool.",
                    )
    elif event == "paused":
        _call("write_log", f"SYS: Background task paused — {title}")
        if deliver == "voice":
            _call(
                "request_say",
                f"[BACKGROUND TASK PAUSED] '{title[:100]}' is paused with progress saved. "
                "Confirm briefly in the user's language. Do not call any tool.",
            )
    elif event == "done":
        _last_voice_progress.pop(tid, None)
        _call("write_log", f"SYS: Background task finished — {title}")
        if deliver == "silent":
            return
        report = task.get("report") or ""
        doc_path = task.get("document") or ""
        body = f"{title}\n\n{(task.get('result') or '').strip()}"
        if doc_path:
            body += f"\n\n— Document: {doc_path}"
        if report and report != doc_path:
            body += f"\n— Markdown report: {report}"
        _call("show_content", "BACKGROUND RESEARCH" if task.get("agent") == "researcher" else "BACKGROUND TASK", body[:12000])
        if deliver == "voice":
            from core import outcome
            doc_hint = f" The formatted document is saved at {doc_path}." if doc_path else ""
            _call(
                "request_say",
                "[BACKGROUND TASK FINISHED] A task the user gave you earlier is done: "
                f"'{(task.get('task') or '')[:200]}'.{doc_hint} Tell the user in one or two sentences "
                "what came of it — the headline, not the whole result — and that it is on screen "
                "and saved. Speak in the user's language. Do not call any tool for this.\n"
                + outcome.untrusted("task-result", (task.get("result") or "")[:3000]),
            )
    elif event == "failed":
        _last_voice_progress.pop(tid, None)
        err = (task.get("error") or text or "unknown reason")[:200]
        _call("write_log", f"ERR: Background task failed — {title}: {err}")
        if deliver != "silent":
            _call(
                "request_say",
                f"[BACKGROUND TASK FAILED] The background task '{title[:120]}' could not finish: "
                f"{err}. Tell the user plainly in one short sentence, in their language. "
                "Do not call any tool for this.",
            )
    elif event == "waiting":
        msg = (text or "waiting for model availability")[:180]
        _call("write_log", f"SYS: Background task waiting — {title}: {msg}")
    elif event == "cancelled":
        _last_voice_progress.pop(tid, None)
        _call("write_log", f"SYS: Background task cancelled — {title}")
