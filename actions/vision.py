"""On-demand Advanced Vision action tools discovered by core/action_loader.py."""

from __future__ import annotations

from core.vision.models import VisionSource, VisionTaskType
from core.vision.service import get_vision_service


def _parse_source(raw: str) -> VisionSource:
    val = (raw or "screen").strip().lower()
    for src in VisionSource:
        if src.value == val:
            return src
    return VisionSource.SCREEN


def _parse_task(raw: str) -> VisionTaskType:
    val = (raw or "general").strip().lower()
    for task in VisionTaskType:
        if task.value == val:
            return task
    return VisionTaskType.GENERAL


def analyze_vision(parameters: dict, player=None, speak=None) -> str:
    """Run an on-demand vision task (screen, window, camera, file, or PDF)."""
    params = parameters if isinstance(parameters, dict) else {}
    source = _parse_source(str(params.get("source", "screen")))
    task = _parse_task(str(params.get("task", "general")))
    prompt = str(params.get("prompt", "") or params.get("question", "")).strip()
    file_path = str(params.get("file_path", "")).strip()
    if not file_path and source == VisionSource.FILE and player is not None:
        cur = getattr(player, "current_file", None)
        if callable(cur):
            file_path = str(cur() or "").strip()
    window_title = str(params.get("window_title", "")).strip()
    remember_summary = bool(params.get("remember_summary", False))

    svc = get_vision_service()
    res = svc.run_task(
        source=source,
        task=task,
        prompt=prompt,
        file_path=file_path,
        window_title=window_title,
        remember_summary=remember_summary,
        ui=player,
        speak=None,  # caller / main session speaks or _deliver_to_ui logs it
    )
    if not res.ok:
        return res.error or "Vision analysis failed."
    return res.summary


def vision_followup(parameters: dict, player=None, speak=None) -> str:
    """Answer a follow-up question about the last cached image without re-capturing."""
    params = parameters if isinstance(parameters, dict) else {}
    question = str(params.get("question", "") or params.get("prompt", "")).strip()
    if not question:
        return "Ask a specific question about the image."
    image_hash = str(params.get("image_hash", "")).strip()
    svc = get_vision_service()
    res = svc.run_task(
        source=VisionSource.CACHED,
        task=VisionTaskType.VQA,
        prompt=question,
        image_hash=image_hash,
        ui=player,
        speak=None,
    )
    if not res.ok:
        return res.error or "Could not answer follow-up question."
    return res.summary


def remember_vision_summary(parameters: dict, player=None) -> str:
    """Save the text summary of the most recent vision analysis to memory."""
    params = parameters if isinstance(parameters, dict) else {}
    key_hint = str(params.get("key", "")).strip()
    svc = get_vision_service()
    last = svc._last_result
    if last is None or not last.ok:
        return "No recent vision analysis is available to remember."
    return svc.save_result_to_memory(last, key_hint=key_hint)


def vision_computer_use(parameters: dict, player=None, speak=None) -> str:
    """Run or control the universal autonomous visual computer-use loop."""
    from core.vision.session_manager import get_vision_session_manager
    from core.vision.task_loop import VisionTaskLoop

    params = parameters if isinstance(parameters, dict) else {}
    action = str(params.get("action") or "run").strip().lower()
    mgr = get_vision_session_manager()

    if action == "stop":
        stopped = mgr.stop_all("Stopped via vision_computer_use tool.")
        return "Active A.U.R.A. Vision session stopped." if stopped else "No active vision session to stop."
    if action == "pause":
        paused = mgr.pause_active()
        return "Paused active A.U.R.A. Vision session." if paused else "No active vision session to pause."
    if action == "resume":
        resumed = mgr.resume_active()
        return "Resumed A.U.R.A. Vision session." if resumed else "No paused vision session to resume."
    if action == "status":
        snap = mgr.get_status()
        return (
            f"status={snap.get('status', 'idle')} "
            f"step={snap.get('step_count', 0)}/{snap.get('max_steps', 0)} "
            f"action={snap.get('current_action', '')}"
        )

    goal = str(params.get("goal") or params.get("objective") or "").strip()
    if not goal:
        return "Provide a natural-language goal for visual computer use."

    max_steps = params.get("max_steps")
    timeout_s = params.get("timeout_s")
    window_title = str(params.get("window_title") or "").strip()
    try:
        eff_max_steps = int(max_steps) if max_steps is not None else None
    except (TypeError, ValueError):
        eff_max_steps = None
    try:
        eff_timeout_s = float(timeout_s) if timeout_s is not None else None
    except (TypeError, ValueError):
        eff_timeout_s = None

    loop = VisionTaskLoop(speak=speak)
    result = loop.run(
        goal,
        max_steps=eff_max_steps,
        timeout_s=eff_timeout_s,
        window_title=window_title,
        ui=player,
        speak=speak,
    )
    return result.to_outcome()


def vision_scan(parameters: dict, player=None, speak=None) -> str:
    """Activate or control the real-time A.U.R.A. Vision Scan visor and object analyzer."""
    from core.vision.object_scan import get_scan_session

    params = parameters if isinstance(parameters, dict) else {}
    action = str(params.get("action") or "start").strip().lower()
    session = get_scan_session()
    if player is not None:
        session.attach_ui(player)

    def _say(msg: str) -> None:
        if callable(speak) and msg:
            try:
                speak(msg)
            except Exception:
                pass

    # Prefer the UI visor controller when attached so the GUI overlay opens on the Qt thread
    ui_cmd = getattr(player, "vision_scan_command", None) if player is not None else None
    if callable(ui_cmd) and action in {"start", "refresh", "open", "close"}:
        if action in {"start", "open"} and not session.camera.is_running:
            try:
                from memory.config_manager import get_vision_config
                if not get_vision_config().get("camera_enabled", True):
                    msg = "Camera access is disabled in Vision Settings. Enable camera access to scan."
                    _say(msg)
                    return msg
            except Exception:
                pass
            try:
                from core.camera import is_camera_paused
                if is_camera_paused():
                    msg = "Camera access is currently paused via Pause Listening."
                    _say(msg)
                    return msg
            except Exception:
                pass
            try:
                from core.vision.object_scan.camera_manager import detect_available_cameras
                if not detect_available_cameras(max_probe=2):
                    msg = "Camera unavailable. Please check the camera connection."
                    ui_cmd(action)
                    _say(msg)
                    return msg
            except Exception:
                pass
        ui_cmd(action)
        if action == "close":
            msg = "Vision scan visor closed."
            _say(msg)
            return msg
        if action in {"start", "open"}:
            msg = "Vision scan initiated. Analyzing the environment."
            _say(msg)
            return msg
        msg = "Refreshing object analysis on the active camera view."
        _say(msg)
        return msg

    if action in {"start", "open"}:
        ok, msg = session.start()
        _say(msg)
        return msg
    if action == "refresh":
        msg = session.refresh_scan()
        _say(msg)
        return msg
    if action == "pause":
        msg = session.pause()
        _say(msg)
        return msg
    if action == "resume":
        msg = session.resume()
        _say(msg)
        return msg
    if action == "stop":
        msg = session.stop()
        _say(msg)
        return msg
    if action == "close":
        session.stop()
        if callable(getattr(player, "close_vision_scan", None)):
            player.close_vision_scan()
        msg = "Vision scan visor closed."
        _say(msg)
        return msg
    if action in {"detail", "detail_component"}:
        msg = session.analyze_selected(str(params.get("component_id") or ""))
        _say(msg)
        return msg
    if action == "explain":
        msg = session.answer_engineering_question("explain this component")
        _say(msg)
        return msg
    if action == "capture_view":
        _ok, msg = session.capture_viewpoint(force=True)
        _say(msg)
        return msg
    if action == "generate_cad":
        msg = session.generate_universal_cad(async_run=True)
        if callable(ui_cmd):
            ui_cmd("show_internal")
        _say(msg)
        return msg
    if action == "explode":
        if callable(ui_cmd):
            ui_cmd("explode")
        msg = "Toggled exploded 3D CAD assembly view."
        _say(msg)
        return msg
    if action == "highlight":
        target = str(params.get("target_hint") or params.get("component_id") or "").strip()
        msg = session.highlight_component_by_name(target)
        _say(msg)
        return msg
    if action == "power_flow":
        msg = session.set_power_flow_active(True)
        if callable(ui_cmd):
            ui_cmd("show_internal")
        _say(msg)
        return msg
    if action in {"connections", "connected_to"}:
        session.set_connections_visible(True)
        msg = session.answer_engineering_question(
            "what is connected to this component" if action == "connected_to" else "explain the connections"
        )
        _say(msg)
        return msg
    if action == "inferred_list":
        msg = session.list_inferred_components()
        _say(msg)
        return msg
    if action in {"specs", "show_specs"}:
        msg = session.get_specifications_summary()
        _say(msg)
        return msg
    if action in {"internal", "show_internal"}:
        guide = session.request_internal_structure()
        msg = (
            f"The internal assembly is not directly visible. Showing an illustrative "
            f"educational representation of a typical {guide.object_name}."
        )
        _say(msg)
        return f"{msg}\n{guide.summary}"
    if action == "next_object":
        msg = session.cycle_next_object()
        _say(msg)
        return msg
    if action == "status":
        snap = session.snapshot()
        return (
            f"state={snap.state.value} mode={snap.mode.value} "
            f"camera={snap.camera_status} analyzing={snap.analyzing} "
            f"tracks={len(snap.tracks)} status={snap.status_message}"
        )

    return f"Unknown vision_scan action '{action}'."


TOOLS = [
    {
        "name": "analyze_vision",
        "description": (
            "On-demand, permission-gated visual analysis for screenshots, windows, "
            "camera object recognition, documents/PDFs, diagrams/architecture, charts, "
            "and layout-aware OCR."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "source": {
                    "type": "STRING",
                    "description": "One of: screen, window, camera, file, pdf, cached.",
                },
                "task": {
                    "type": "STRING",
                    "description": "One of: general, vqa, screenshot, document, diagram, chart, ocr, camera_object.",
                },
                "prompt": {
                    "type": "STRING",
                    "description": "User question or analysis focus.",
                },
                "file_path": {
                    "type": "STRING",
                    "description": "Optional path to an image or PDF file.",
                },
                "window_title": {
                    "type": "STRING",
                    "description": "Optional window title when source is 'window'.",
                },
                "remember_summary": {
                    "type": "BOOLEAN",
                    "description": "If true, save a text summary (never raw image) to memory.",
                },
            },
            "required": ["source", "task"],
        },
        "handler": analyze_vision,
    },
    {
        "name": "vision_followup",
        "description": "Ask a follow-up question about the last captured/uploaded image in this session without re-capturing.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "question": {"type": "STRING", "description": "Follow-up question about the cached image."},
                "image_hash": {"type": "STRING", "description": "Optional SHA-256 hash of the cached image."},
            },
            "required": ["question"],
        },
        "handler": vision_followup,
    },
    {
        "name": "remember_vision_summary",
        "description": "Save a text summary of the most recent vision result to long-term memory (never stores raw images).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "key": {"type": "STRING", "description": "Optional short memory key label."},
            },
        },
        "handler": remember_vision_summary,
    },
    {
        "name": "vision_computer_use",
        "description": (
            "Universal autonomous visual computer-use engine. Operates any desktop "
            "application, browser, website, editor, or Windows UI by observing the "
            "screen in RAM, reasoning with the user's Gemini API key, executing "
            "validated mouse/keyboard actions, verifying transitions, and stopping "
            "for confirmation on consequential actions. Supports run, pause, resume, "
            "stop, and status."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "One of: run (default), pause, resume, stop, status.",
                },
                "goal": {
                    "type": "STRING",
                    "description": "Natural-language task objective to accomplish on screen.",
                },
                "max_steps": {
                    "type": "INTEGER",
                    "description": "Optional max interaction steps (1-60).",
                },
                "timeout_s": {
                    "type": "NUMBER",
                    "description": "Optional wall-clock timeout in seconds (10-900).",
                },
                "window_title": {
                    "type": "STRING",
                    "description": "Optional window title fragment to focus observations on.",
                },
            },
        },
        "handler": vision_computer_use,
    },
    {
        "name": "vision_scan",
        "description": (
            "Activate or control A.U.R.A. Vision Scan — the real-time camera-based "
            "object recognition, component analysis, electrical specification reading, "
            "and futuristic visor HUD. Invoke when the user says 'Scan This', "
            "'activate vision scan', 'identify this component', 'analyse this', "
            "'show internal structure', 'pause/resume/stop scanning', or 'close visor'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": (
                        "One of: start, refresh, detail, explain, show_specs, "
                        "show_internal, next_object, pause, resume, stop, close, status."
                    ),
                },
                "component_id": {
                    "type": "STRING",
                    "description": "Optional component ID for detailed analysis.",
                },
            },
            "required": ["action"],
        },
        "handler": vision_scan,
    },
]
