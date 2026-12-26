"""Gemini tool for A.U.R.A.'s in-app OSIRIS global intelligence control."""

import requests

from earth.osiris_agent import get_osiris_agent
from earth.osiris_commands import (
    ParsedMapCommand,
    _parse_zoom_steps,
    get_osiris_command_manager,
    get_osiris_context,
    parse_natural_commands,
)

TOOL = {
    "name": "earth_control",
    "description": (
        "Control A.U.R.A.'s in-app God's Eye / OSIRIS (https://osirisai.live/) "
        "global intelligence map hands-free from voice OR text commands in ANY "
        "language. Use command='agent' with query=<user's exact request> for: "
        "clicking/inspecting visual dots or icons on the map canvas (e.g. 'check "
        "out the red dot in Vishakhapatnam', 'click the green dot', 'satellite dot', "
        "'camera dot', 'open the WION TV news icon'), opening live CCTV/camera "
        "previews, Live from Space ISS satellite cameras, jumping to earthquakes, "
        "hazards, or weather warnings via Live Alerts, opening/expanding news, "
        "Terrain/Lidar, OSINT Recon, multi-step tasks, or non-English commands. "
        "The agent uses Free Tier Gemini Vision to locate exact map markers, click "
        "them, and proactively describe opened popups. Use command='navigate' with "
        "destination for direct place search & auto-selection, zoom_in/zoom_out, "
        "set_mode (satellite, standard, night), set_projection (3d, 2d), "
        "toggle_layer, open_tool, history_back/repeat/list, or panel controls "
        "(show, hide, toggle, maximize, minimize, fullscreen, route)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "command": {
                "type": "STRING",
                "enum": [
                    "agent", "show", "hide", "toggle", "maximize", "minimize",
                    "fullscreen", "route", "navigate", "zoom_in", "zoom_out",
                    "set_mode", "set_projection", "toggle_layer", "open_tool",
                    "clear_search", "history_back", "history_repeat",
                    "history_list", "natural",
                ],
                "description": (
                    "Prefer 'agent' with query=<user request> for camera/CCTV "
                    "previews, Live from Space, hazards/earthquakes/warnings, "
                    "news alerts, Terrain/Lidar, Recon, multi-step tasks, or "
                    "non-English instructions. Use 'navigate' for direct place "
                    "search & auto-selection, or panel/zoom/mode commands."
                ),
            },
            "origin": {
                "type": "STRING",
                "description": "Starting place for a route request.",
            },
            "destination": {
                "type": "STRING",
                "description": "Destination place name or 'lat, lon' coordinates.",
            },
            "disambiguation_choice": {
                "type": "STRING",
                "description": "Clarification choice (region, country, or number) for an ambiguous place.",
            },
            "amount": {
                "type": "STRING",
                "description": "Zoom amount: slightly, normal, significantly, or a step count 1-5.",
            },
            "steps": {
                "type": "INTEGER",
                "description": "Optional integer zoom step count from 1 to 5.",
            },
            "mode": {
                "type": "STRING",
                "description": "Map style mode: satellite, standard, night, or map.",
            },
            "projection": {
                "type": "STRING",
                "description": "Projection mode: 3d or 2d.",
            },
            "layer": {
                "type": "STRING",
                "description": "OSIRIS layer category name to toggle (e.g. weather, aviation, maritime, surveillance, natural hazards).",
            },
            "tool": {
                "type": "STRING",
                "description": "OSIRIS right-dock tool name to open (e.g. terrain, directions, markets, live alerts, live from space, osint recon).",
            },
            "query": {
                "type": "STRING",
                "description": "Full user voice/text goal (in any language) for command='agent' or command='natural'.",
            },
            "confirmed": {
                "type": "BOOLEAN",
                "description": "Set true when the user confirmed navigation in confirm-required mode.",
            },
        },
        "required": ["command"],
    },
    "handler": None,
}

_PANEL_COMMANDS = {"show", "hide", "toggle", "maximize", "minimize", "fullscreen", "route"}
_BRIDGE_COMMANDS = {
    "navigate", "zoom_in", "zoom_out", "set_mode", "set_projection",
    "toggle_layer", "open_tool", "clear_search", "history_back",
    "history_repeat", "history_list", "natural",
}


def _get_bridge(player):
    getter = getattr(player, "get_osiris_bridge", None)
    if callable(getter):
        try:
            return getter()
        except Exception:
            return None
    return None


def _log(player, message: str) -> None:
    if player is not None and hasattr(player, "write_log"):
        try:
            player.write_log(f"OSIRIS: {message}")
        except Exception:
            pass


def earth_control(parameters: dict, player=None, session_memory=None, **_ctx):
    """Dispatch panel, direct verified controls, and the Gemini OSIRIS UI agent."""
    params = parameters or {}
    command = str(params.get("command", "show")).strip().lower()

    if command != "agent" and command not in _PANEL_COMMANDS and command not in _BRIDGE_COMMANDS:
        return (
            "Earth command not recognized. Use agent, show, hide, toggle, maximize, "
            "minimize, fullscreen, route, navigate, zoom_in, zoom_out, set_mode, "
            "set_projection, toggle_layer, open_tool, clear_search, history_back, "
            "history_repeat, history_list, or natural."
        )

    origin = str(params.get("origin", "")).strip()
    destination = str(params.get("destination", "")).strip()
    query_text = str(params.get("query") or destination or "").strip()
    request = getattr(player, "request_earth_command", None)

    if command in _PANEL_COMMANDS:
        if command == "route" and (not origin or not destination):
            return "A route needs both an origin and a destination."
        if not callable(request):
            return "The Earth widget is unavailable in the current UI."
        request(command, origin, destination)
        if command == "route":
            from earth.earth_services import route_summary

            try:
                return (
                    f"{route_summary(origin, destination)} "
                    "The OSIRIS panel is open; use Live OSIRIS Directions if you "
                    "want to plot roads directly inside the map."
                )
            except (requests.RequestException, ValueError) as exc:
                return (
                    f"The OSIRIS panel opened, but a route summary for {origin} "
                    f"to {destination} is currently unavailable: "
                    f"{exc}"
                )
        return f"Earth widget command sent: {command}."

    # Fast-path zero-LLM dispatch for direct/compound commands sent via 'agent' or 'natural'.
    if command in {"agent", "natural"}:
        if not query_text:
            return "Please tell me what you would like to do on OSIRIS."
        parsed_list = parse_natural_commands(query_text)
        if not parsed_list:
            if callable(request):
                request("show", "", "")
            bridge = _get_bridge(player)
            curr = get_osiris_context().get_current_destination()
            result = get_osiris_agent().run(
                query_text,
                bridge,
                current_destination=curr.resolved_name if curr else "",
                player=player,
            )
            _log(player, result)
            return result

        # Execute panel actions (show/hide/toggle/maximize/minimize/fullscreen) immediately.
        panel_cmds = [c for c in parsed_list if c.command in _PANEL_COMMANDS]
        bridge_cmds = [c for c in parsed_list if c.command not in _PANEL_COMMANDS]
        responses: list[str] = []
        for pc in panel_cmds:
            if not callable(request):
                return "The Earth widget is unavailable in the current UI."
            request(pc.command, "", "")
            responses.append(f"Earth widget command sent: {pc.command}.")

        if bridge_cmds:
            if callable(request) and any(c.command != "history_list" for c in bridge_cmds):
                request("show", "", "")
            bridge = _get_bridge(player)
            manager = get_osiris_command_manager()
            result = manager.execute_batch(
                bridge_cmds,
                bridge,
                session_memory=session_memory,
                confirmed=bool(params.get("confirmed", False)),
            )
            responses.append(result)
        final_msg = " ".join(r for r in responses if r)
        _log(player, final_msg)
        return final_msg

    steps_val = params.get("steps")
    if steps_val is None:
        steps_val = params.get("amount")
    parsed = ParsedMapCommand(
        command=command,
        destination=destination,
        origin=origin,
        mode=str(params.get("mode", "")).strip(),
        projection=str(params.get("projection", "")).strip(),
        layer=str(params.get("layer", "")).strip(),
        tool=str(params.get("tool", "")).strip(),
        steps=_parse_zoom_steps(steps_val, default=1),
        disambiguation_choice=str(params.get("disambiguation_choice", "")).strip(),
    )

    if callable(request) and parsed.command != "history_list":
        request("show", "", "")

    bridge = _get_bridge(player)
    manager = get_osiris_command_manager()
    result = manager.execute(
        parsed,
        bridge,
        session_memory=session_memory,
        confirmed=bool(params.get("confirmed", False)),
    )
    _log(player, result)
    return result


TOOL["handler"] = earth_control
