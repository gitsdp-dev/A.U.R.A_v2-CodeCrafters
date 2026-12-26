"""Adaptive, multilingual, vision-guided OSIRIS UI agent (Free Tier Gemini).

Uses A.U.R.A.'s existing ``core.gemini`` router:
- Fast text-only DOM steps use ``tier=gemini.FAST, task_type="command_parsing"``
  (Free Tier ``gemini-3.5-flash-lite`` -> ``gemini-3.1-flash-lite`` ->
  ``gemini-2.5-flash-lite``).
- Visual grounding steps (finding red/green/satellite/camera dots, pink TV news
  icons like WION inside the WebGL canvas, and proactively describing opened
  popups) attach a compact JPEG screenshot of ``QWebEngineView`` and use
  ``tier=gemini.SMART`` (Free Tier ``gemini-3-flash-preview`` -> flash-lite
  fallback) with zero extra cost.

The LLM never emits JavaScript; every action is strictly validated against a
fixed whitelist and bounded to the trusted HTTPS OSIRIS origin.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Callable

from earth.osiris_bridge import OsirisBridge

_LOGGER = logging.getLogger(__name__)

_VISUAL_HINTS = (
    "dot", "red", "green", "blue", "yellow", "orange", "pink", "purple", "white",
    "marker", "pin", "icon", "tv", "wion", "camera", "cctv", "satellite", "ship",
    "vessel", "plane", "flight", "aircraft", "fire", "quake", "earthquake",
    "hazard", "incident", "alert", "click on", "click the", "check out", "inspect",
    "tap", "open the", "what is that", "this point", "on the map",
    # Common non-English marker cues (Gemini handles ALL languages seamlessly)
    "बिंदु", "लाल", "हरा", "कैमरा", "বিন্দু", "লাল", "সবুজ", "ক্যামেরা",
    "punto", "rojo", "verde", "point", "rouge", "vert", "ドット", "赤", "緑",
)

_SYSTEM_PROMPT = """\
You are A.U.R.A.'s hands-free OSIRIS operator controlling the live website https://osirisai.live/.
Understand the user's goal in ANY language (English, Hindi, Bengali, Spanish, French, Japanese, Arabic, etc.).
Always write your final "message" (done / ask_user / cannot_do) in the SAME language as the user's goal.

HOW OSIRIS WORKS (verified live layout):
- Navigate to a place / coordinates:
  1. Click Search button ("Search" / "SEARCH").
  2. Type the location/coordinates into the combobox ("Search places").
  3. Wait briefly if listbox:Places found is not visible yet.
  4. Click the matching PRIMARY button inside listbox:Places found (NOT "Directions to ..."), OR press_key "Enter" on the combobox.
  5. Confirm searchOpen became false and location/scale updated before moving to the next step.
- VISUAL MAP MARKERS (inside the WebGL canvas screenshot when attached!):
  - OSIRIS renders live objects as colored dots and icons directly on the map canvas:
    * Red dots: global incidents / threats / hazards / active fires
    * Green dots: vessels / transit / CCTV / sensors
    * Pink/magenta TV icons (e.g. WION, Sky News, BBC, etc.): live TV news feeds
    * Satellite / aircraft / camera icons: tracking / surveillance points
  - When the user asks to check out / click / inspect a dot, icon, TV station, camera, or hazard AT a named place (e.g. "red dot in Vishakhapatnam"):
    1. FIRST navigate to that place if the map is not already showing it!
    2. Once centered on that place (and wait ~1s for map markers to render), LOOK AT THE ATTACHED SCREENSHOT!
    3. Use {"action":"click_map_point","x":<0..1000>,"y":<0..1000>,"reason":"<exact visual marker seen>"} where (x, y) is the exact center of the dot/icon in normalized 0..1000 screenshot coordinates (0,0 = top-left, 1000,1000 = bottom-right).
    4. If the target dot is surrounded by overlapping dots, you may zoom_in first (click "Zoom in") for precision.
    5. AFTER clicking, inspect the UPDATED "popups" list, "iframes", "headings", and screenshot!
       - If a popup/card/stream opened, IMMEDIATELY return "done" with verified:true and PROACTIVELY summarize all visible details (name, type, channel, incident description, magnitude, location, coordinates, status, etc.) in the user's language!
       - If nothing opened after clicking, try one careful adjustment (slightly refined x,y OR hover_map_point OR zoom in 1 step). Do not loop endlessly.
- Satellite / ISS live camera previews:
  Click "Live from Space" -> choose "4K EARTH", "EARTH VIEW", or "OVERVIEW CAM" -> verify via iframes list.
- CCTV / camera / live news map layers:
  Click "SURVEILLANCE" -> toggle "CCTV Cameras", "Live Previews", or "Live News Feeds".
- Hazards & breaking news:
  Click "Live Alerts" -> tab "QUAKE" / "WARN" / "NEWS" / "FEEDS" or severity chip -> click "Show on map" (quakes), "SHOW" (warnings), or expand a news article!
- Map modes & zoom:
  "3D" / "2D", "MAP" (Night Mode) / "SAT" (Satellite View), "Zoom in", "Zoom out".
  If desktop buttons are missing in compact mode, emit {"action":"panel_command","value":"maximize"}.

STRICT RULES:
- Return ONLY ONE JSON object per step.
- Pick ONLY target_id integers present in "elements" for DOM actions.
- For visual markers on the map canvas (dots, TV icons, cameras), use "click_map_point" or "hover_map_point" with normalized integer coordinates x,y in 0..1000.
- Never click toolbar buttons when the user wants a map dot/icon unless opening Search/layer drawers first.
- Never claim success before inspecting the updated snapshot/popups/screenshot confirming the change!
- If genuinely ambiguous (e.g. bare "Springfield" with no region), return "ask_user".
- If truly unavailable or no matching dot is visible even after navigating to that location, return "cannot_do" honestly.
- Allowed JSON shapes:
  {"action":"click","target_id":<int>,"reason":"<short>"}
  {"action":"click_map_point","x":<0..1000>,"y":<0..1000>,"reason":"<short>"}
  {"action":"hover_map_point","x":<0..1000>,"y":<0..1000>,"reason":"<short>"}
  {"action":"type","target_id":<int>,"text":"<value>","press_enter":<bool>,"reason":"<short>"}
  {"action":"press_key","key":"Enter"|"Escape"|"ArrowDown"|"ArrowUp"|"Tab","target_id":<int|null>,"reason":"<short>"}
  {"action":"select_option","target_id":<int>,"value":"<option text>","reason":"<short>"}
  {"action":"hover","target_id":<int>,"reason":"<short>"}
  {"action":"scroll","target_id":<int|null>,"direction":"down"|"up","reason":"<short>"}
  {"action":"wait","ms":<300..2000>,"reason":"<short>"}
  {"action":"panel_command","value":"maximize"|"minimize"|"fullscreen"|"show"|"hide","reason":"<short>"}
  {"action":"done","verified":<bool>,"message":"<proactive factual summary in user language>"}
  {"action":"ask_user","message":"<short clarification in user language>"}
  {"action":"cannot_do","message":"<honest limitation in user language>"}
"""


def _needs_vision(goal: str, history: list[dict[str, Any]], snap: dict[str, Any]) -> bool:
    """Use Free Tier Gemini Vision when targeting visual map markers or verifying clicks."""
    if history:
        last = history[-1]
        if last.get("action") in {"click_map_point", "hover_map_point", "wait"}:
            return True
    if snap.get("searchOpen"):
        return False
    low = goal.lower()
    if any(tok in low for tok in _VISUAL_HINTS):
        return True
    # Non-ASCII commands often describe colors/icons/objects in other languages.
    if any(ord(ch) > 127 for ch in goal):
        return True
    return False


def _compact_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """Trim snapshot fields to stay lean and fast on Free Tier Gemini quotas."""
    elements = snap.get("elements") or []
    compact_els = []
    for el in elements[:80]:
        if not isinstance(el, dict):
            continue
        item: dict[str, Any] = {"id": el.get("id"), "tag": el.get("tag")}
        for k in ("role", "label", "title", "placeholder", "text", "region", "value"):
            v = el.get(k)
            if v:
                item[k] = str(v)[:72]
        for k in ("pressed", "expanded", "selected", "checked", "hasValue"):
            if k in el:
                item[k] = bool(el[k])
        if el.get("options"):
            item["options"] = el["options"][:8]
        compact_els.append(item)

    compact: dict[str, Any] = {
        "searchOpen": bool(snap.get("searchOpen")),
        "hasCanvas": bool(snap.get("hasCanvas")),
        "elements": compact_els,
    }
    for src, dst in (
        ("statusText", "status"),
        ("scaleText", "scale"),
        ("zoomText", "zoom"),
        ("locationText", "location"),
        ("cursorText", "cursor"),
    ):
        val = snap.get(src)
        if val:
            compact[dst] = val
    for src, dst, limit in (
        ("activeHeadings", "headings", 6),
        ("iframes", "iframes", 4),
        ("popups", "popups", 6),
    ):
        val = snap.get(src)
        if val:
            compact[dst] = val[:limit]
    return compact


def _default_planner(prompt: str, image_jpeg: bytes | None = None) -> dict[str, Any] | None:
    """Call A.U.R.A.'s Free Tier Gemini router (zero extra cost).

    ``model_router`` already walks the tier ladder (``smart`` -> ``fast`` ->
    local fallback), so we make a single call instead of double-uploading
    JPEG screenshots on rate-limit fallbacks.
    """
    from core import gemini

    if image_jpeg:
        from google.genai import types as gtypes

        contents = [
            gtypes.Part.from_bytes(data=image_jpeg, mime_type="image/jpeg"),
            prompt,
        ]
        result = gemini.as_json(
            contents,
            tier=gemini.SMART,
            timeout_ms=12_000,
            default=None,
        )
        return result if isinstance(result, dict) else None

    result = gemini.as_json(
        prompt,
        tier=gemini.FAST,
        task_type="command_parsing",
        timeout_ms=10_000,
        default=None,
    )
    return result if isinstance(result, dict) else None


def _invoke_planner(
    planner: Callable[..., dict[str, Any] | None],
    prompt: str,
    image_jpeg: bytes | None,
) -> dict[str, Any] | None:
    """Support both 1-arg legacy test planners and 2-arg multimodal planners."""
    if image_jpeg is None:
        try:
            return planner(prompt, None)
        except TypeError:
            return planner(prompt)
    try:
        return planner(prompt, image_jpeg)
    except TypeError:
        return planner(prompt)


class OsirisAgent:
    """Vision-guided, multilingual, multi-step UI operator for live OSIRIS."""

    def __init__(
        self,
        *,
        planner: Callable[..., dict[str, Any] | None] | None = None,
        max_steps: int = 8,
    ):
        self._planner = planner or _default_planner
        self._max_steps = max(2, min(12, int(max_steps)))

    def run(
        self,
        goal: str,
        bridge: OsirisBridge | None,
        *,
        current_destination: str = "",
        player: Any = None,
    ) -> str:
        cleaned_goal = " ".join(str(goal or "").strip().split())
        if not cleaned_goal:
            return "Please tell me what you would like to do on OSIRIS."
        if bridge is None:
            return "God's Eye View is currently unavailable in this UI."

        history: list[dict[str, Any]] = []
        last_message = ""
        last_frame_hash = ""
        last_dom_sig = ""
        stall_hint = ""
        for step_num in range(1, self._max_steps + 1):
            ok, snap, err = bridge.snapshot_interactive(
                wait_if_loading_s=4.5 if step_num == 1 else 1.2
            )
            if not ok:
                return err or "OSIRIS is currently unreachable or still loading."

            compact = _compact_snapshot(snap)
            dom_sig = hashlib.sha1(
                json.dumps(compact, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()

            image_jpeg: bytes | None = None
            skipped_unchanged = False
            if _needs_vision(cleaned_goal, history, snap):
                # Honor network-efficiency sizing preset automatically inside capture_viewport_jpeg().
                cap_ok, jpeg_bytes, _vw, _vh, _cap_err = bridge.capture_viewport_jpeg()
                if cap_ok and jpeg_bytes:
                    frame_hash = hashlib.sha1(jpeg_bytes).hexdigest()
                    if frame_hash == last_frame_hash and dom_sig == last_dom_sig and history:
                        # Avoid re-uploading byte-identical screenshots over the network.
                        skipped_unchanged = True
                    else:
                        image_jpeg = jpeg_bytes
                        last_frame_hash = frame_hash

            if history and dom_sig == last_dom_sig and skipped_unchanged:
                stall_hint = (
                    "HINT: The previous action caused no visible DOM or map change. "
                    "Try zooming in, refining coordinates, using a different control, or returning cannot_do."
                )
            else:
                stall_hint = ""
            last_dom_sig = dom_sig

            if image_jpeg:
                vision_note = (
                    "IMAGE ATTACHED: Live screenshot of the OSIRIS viewport (0..1000 normalized coordinates). "
                    "Inspect colored dots, camera/TV icons (e.g. WION), labels, and popups directly in the image."
                )
            elif skipped_unchanged:
                vision_note = "Screenshot unchanged from previous step (omitted to save bandwidth)."
            else:
                vision_note = "No screenshot attached for this step."

            extra_hint = f"\n{stall_hint}" if stall_hint else ""
            prompt = (
                f"{_SYSTEM_PROMPT}\n\n"
                f"USER GOAL: {json.dumps(cleaned_goal, ensure_ascii=False)}\n"
                f"KNOWN VERIFIED DESTINATION: {json.dumps(current_destination, ensure_ascii=False)}\n"
                f"STEP: {step_num} / {self._max_steps}\n"
                f"{vision_note}{extra_hint}\n"
                f"PREVIOUS ACTIONS: {json.dumps(history[-6:], ensure_ascii=False)}\n"
                f"LIVE OSIRIS SNAPSHOT: {json.dumps(compact, ensure_ascii=False)}\n"
                "Return the next single JSON action object."
            )

            try:
                plan = _invoke_planner(self._planner, prompt, image_jpeg)
            except Exception as exc:
                _LOGGER.warning("OSIRIS Gemini planner failed on step %d: %s", step_num, exc)
                return (
                    "The Free Tier Gemini planner is temporarily unavailable "
                    "to interpret this OSIRIS request. Basic commands like "
                    "'take me to London', 'zoom in', or 'satellite view' still work."
                )

            if not isinstance(plan, dict) or not plan.get("action"):
                return (
                    last_message
                    or "The AI planner did not return a usable action for OSIRIS. Please try rephrasing your request."
                )

            action = str(plan.get("action") or "").strip().lower()
            reason = str(plan.get("reason") or "")[:100]

            if action == "done":
                return str(plan.get("message") or "Done.").strip()
            if action == "ask_user":
                return str(plan.get("message") or "Could you clarify which option you mean?").strip()
            if action == "cannot_do":
                return str(plan.get("message") or "OSIRIS does not expose that feature through its current interface.").strip()

            if action == "wait":
                ms = max(250, min(2000, int(plan.get("ms") or 700)))
                time.sleep(ms / 1000.0)
                history.append({"step": step_num, "action": "wait", "ms": ms, "ok": True})
                continue

            if action == "panel_command":
                val = str(plan.get("value") or "maximize").strip().lower()
                if val in {"show", "hide", "maximize", "minimize", "fullscreen"} and player is not None:
                    req_fn = getattr(player, "request_earth_command", None)
                    if callable(req_fn):
                        req_fn(val, "", "")
                res = bridge.execute_ui_action("panel_command", value=val)
                history.append({"step": step_num, "action": "panel_command", "value": val, "ok": res.ok})
                continue

            if action in {"click_map_point", "hover_map_point"}:
                try:
                    nx = float(plan["x"])
                    ny = float(plan["y"])
                except (KeyError, TypeError, ValueError):
                    history.append({"step": step_num, "action": action, "ok": False, "error": "invalid_coordinates"})
                    continue
                res = (
                    bridge.click_map_point(nx, ny)
                    if action == "click_map_point"
                    else bridge.hover_map_point(nx, ny)
                )
                history.append({
                    "step": step_num,
                    "action": action,
                    "x": round(nx, 1),
                    "y": round(ny, 1),
                    "reason": reason,
                    "ok": res.ok,
                    "status": res.status,
                })
                last_message = res.message
                # Shorter adaptive settle so fast popups return immediately.
                time.sleep(0.45 if action == "click_map_point" else 0.30)
                continue

            tid_raw = plan.get("target_id")
            tid: int | None = None
            if tid_raw is not None:
                try:
                    tid = int(tid_raw)
                except (TypeError, ValueError):
                    history.append({"step": step_num, "action": action, "ok": False, "error": "invalid_target_id"})
                    continue

            res = bridge.execute_ui_action(
                action,
                target_id=tid,
                text=str(plan.get("text") or ""),
                value=str(plan.get("value") or ""),
                key=str(plan.get("key") or ""),
                direction=str(plan.get("direction") or "down"),
                press_enter=bool(plan.get("press_enter", False)),
            )
            history.append({
                "step": step_num,
                "action": action,
                "target_id": tid,
                "reason": reason,
                "ok": res.ok,
                "status": res.status,
            })
            last_message = res.message
            # Wait slightly longer after Enter so map tiles & markers settle.
            time.sleep(0.55 if action == "press_key" else (0.28 if action == "click" else 0.40))

        return (
            f"Completed {self._max_steps} OSIRIS steps without final confirmation. "
            "Check the God's Eye View panel or rephrase the next step."
        )


_DEFAULT_AGENT = OsirisAgent()


def get_osiris_agent() -> OsirisAgent:
    """Return the shared vision-guided Free Tier Gemini OSIRIS agent."""
    return _DEFAULT_AGENT
