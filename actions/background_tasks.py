from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from core import outcome
from core.tasks import desktop as _desktop
from core.tasks.engine import ACTIVE


def _engine(player=None):
    """Reuse the single shared desktop TaskEngine (no duplicate scheduler)."""
    return _desktop.ensure(player)


def _when(value: str) -> float:
    text = str(value or "").strip()
    now = datetime.now()

    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue

    try:
        parsed = datetime.strptime(text, "%H:%M")
    except ValueError:
        raise ValueError("at must be YYYY-MM-DD HH:MM or HH:MM") from None

    result = now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
    if result <= now:
        result += timedelta(days=1)
    return result.timestamp()


def _minutes(task: dict) -> str:
    used = float(task.get("used", {}).get("seconds", 0))
    budget = task.get("budget", {}).get("minutes", 0)
    return f"{used / 60:.1f}/{budget} min"


def _format_progress(summary: dict) -> str:
    parts = [f"stage={summary['stage']}", f"status={summary['status']}"]
    if summary.get("subtopics_total"):
        parts.append(f"subtopics={summary['subtopics_done']}/{summary['subtopics_total']}")
    if summary.get("sources_total"):
        parts.append(f"sources={summary['sources_read']}/{summary['sources_total']}read ({summary['unique_domains']} domains)")
    parts.append(f"elapsed={summary['elapsed_seconds'] / 60:.1f}/{summary['budget_minutes']}min")
    if summary.get("stale"):
        parts.append("stale=true")
    if summary.get("document"):
        parts.append(f"document={summary['document']}")
    if summary.get("last_update"):
        parts.append(f'latest="{summary["last_update"][:160]}"')
    return " ".join(parts)


def background_tasks(parameters: dict, player=None) -> str:
    args = dict(parameters or {})
    action = str(args.get("action") or "list").strip().lower()
    engine = _engine(player)

    if action == "agents":
        profiles = engine.agents(reload=True)
        return "\n".join(
            f"{profile.name}: {profile.description}"
            for profile in profiles.values()
        )

    if action == "start":
        task_text = str(args.get("task") or "").strip()
        if not task_text:
            return outcome.failed("background_tasks", "start requires a task description")

        start_at = 0.0
        if args.get("at"):
            try:
                start_at = _when(args["at"])
            except ValueError as exc:
                return outcome.failed("background_tasks", str(exc))

        research_options = {}
        for key in ("depth", "citation_style", "editor", "output_format", "open_editor", "output_dir"):
            if args.get(key) is not None and str(args.get(key)).strip() != "":
                research_options[key] = args[key]

        extra = {"research_options": research_options} if research_options else None
        try:
            task = engine.start(
                task=task_text,
                agent=str(args.get("agent") or "general"),
                minutes=args.get("minutes"),
                deliver=str(args.get("deliver") or "voice"),
                not_before=start_at,
                priority=str(args.get("priority") or "background"),
                extra=extra,
            )
        except (TypeError, ValueError, OSError) as exc:
            return outcome.failed("background_tasks", str(exc))

        return outcome.started(
            "background_tasks",
            task_id=task["id"],
            agent=task["agent"],
            minutes=task["budget"]["minutes"],
            stage=task.get("stage", "CREATED"),
            note="Running in the background; conversation and other tasks remain available.",
        )

    tasks = engine.list(50)
    task_id = str(args.get("task_id") or "").strip()

    if task_id:
        task = engine.get(task_id)
    else:
        running = [item for item in tasks if item["status"] in ACTIVE]
        task = running[0] if running else (tasks[0] if tasks else None)

    if action == "list":
        if not tasks:
            return "No background tasks."
        lines = []
        for item in tasks[:10]:
            stage = item.get("stage") or item["status"]
            lines.append(
                f"{item['id']} [{item['status']}/{stage}] "
                f"{item['agent']} — {item['title']} — {_minutes(item)}"
            )
        return "\n".join(lines)

    if task is None:
        return outcome.failed("background_tasks", "no background task was found")

    if action == "status" or action == "progress":
        summary = engine.progress_summary(task["id"])
        return outcome.done(
            "background_tasks",
            task_id=task["id"],
            title=task["title"],
            progress=_format_progress(summary) if summary else task["status"],
        )

    if action == "result":
        if task["status"] != "done":
            summary = engine.progress_summary(task["id"])
            return outcome.done(
                "background_tasks",
                task_id=task["id"],
                status=task["status"],
                stage=summary["stage"] if summary else task.get("stage", ""),
                note="The task is not finished yet.",
            )
        return outcome.done(
            "background_tasks",
            task_id=task["id"],
            document=task.get("document") or "",
            report=task.get("report") or "",
            result=task.get("result") or "",
        )

    if action == "open_document":
        doc_path = str(task.get("document") or task.get("report") or "").strip()
        if not doc_path or not Path(doc_path).is_file():
            return outcome.failed("background_tasks", "no completed document file is available for this task")
        from core.tasks.document import open_in_editor
        res = open_in_editor(Path(doc_path), str(args.get("editor") or "default"))
        if res.get("opened"):
            return outcome.done("background_tasks", task_id=task["id"], opened=doc_path, editor=res.get("editor", "default"))
        return outcome.failed("background_tasks", res.get("error") or "could not open document")

    if action == "pause":
        return (
            outcome.done("background_tasks", task_id=task["id"], paused=True)
            if engine.pause(task["id"])
            else outcome.failed("background_tasks", "task cannot be paused in its current state")
        )

    if action == "resume":
        return (
            outcome.done("background_tasks", task_id=task["id"], resumed=True)
            if engine.resume(task["id"])
            else outcome.failed("background_tasks", "task is not paused or waiting")
        )

    if action == "finish":
        return (
            outcome.started(
                "background_tasks",
                task_id=task["id"],
                note="The task is stopping and writing its current result.",
            )
            if engine.cancel(task["id"], finish=True)
            else outcome.failed("background_tasks", "task is not running")
        )

    if action == "cancel":
        return (
            outcome.done("background_tasks", task_id=task["id"], cancelled=True)
            if engine.cancel(task["id"])
            else outcome.failed("background_tasks", "task is not running")
        )

    if action == "steer":
        note = str(args.get("note") or "").strip()
        return (
            outcome.done("background_tasks", task_id=task["id"], note_added=True)
            if note and engine.steer(task["id"], note)
            else outcome.failed("background_tasks", "a running task and a note are required")
        )

    return outcome.failed("background_tasks", f"unknown action: {action}")


TOOL = {
    "name": "background_tasks",
    "description": (
        "Run deep multi-source research, structured research papers, drafting, or "
        "long file-processing work in the background while staying available for "
        "normal conversation and other computer tasks. Use agent='researcher' for "
        "research papers/reports (supports depth, citation_style, editor, "
        "output_format, open_editor). Actions: start, agents, list, status, "
        "progress, result, open_document, pause, resume, finish, cancel, steer."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": [
                    "start", "agents", "list", "status", "progress",
                    "result", "open_document", "pause", "resume",
                    "finish", "cancel", "steer",
                ],
            },
            "task": {"type": "STRING"},
            "agent": {"type": "STRING"},
            "minutes": {"type": "INTEGER"},
            "deliver": {"type": "STRING", "enum": ["voice", "panel", "silent"]},
            "priority": {"type": "STRING", "enum": ["high", "normal", "background"]},
            "depth": {
                "type": "STRING",
                "enum": [
                    "brief_report", "executive_report", "detailed_report",
                    "comparative_study", "comprehensive_research",
                    "literature_review", "technical_paper", "academic_paper",
                ],
            },
            "citation_style": {
                "type": "STRING",
                "enum": ["apa", "ieee", "mla", "chicago", "numbered"],
            },
            "editor": {"type": "STRING"},
            "output_format": {"type": "STRING", "enum": ["docx", "odt", "txt", "md"]},
            "open_editor": {"type": "BOOLEAN"},
            "output_dir": {"type": "STRING"},
            "at": {"type": "STRING"},
            "task_id": {"type": "STRING"},
            "note": {"type": "STRING"},
        },
        "required": ["action"],
    },
    "handler": background_tasks,
}
