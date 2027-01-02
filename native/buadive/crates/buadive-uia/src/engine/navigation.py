"""Allowlisted desktop operations. No arbitrary dispatcher or shell input."""

import json
import os
import re
import subprocess


def run(*argv):
    return subprocess.check_output(argv, text=True, timeout=3).strip()


def hypr(lua, *legacy):
    try:
        result = run("hyprctl", "dispatch", "hl.dsp." + lua)
    except subprocess.CalledProcessError as error:
        result = error.output or "invalid dispatcher"
    if result == "ok":
        return
    if legacy and (
        "unknown dispatcher" in result.lower()
        or "invalid dispatcher" in result.lower()
        or "does not exist" in result.lower()
    ):
        result = run("hyprctl", "dispatch", *legacy)
        if result == "ok":
            return
    raise RuntimeError(result or "Hyprland refused operation")


def hypr_window(client, action):
    address = client["address"]
    if not re.fullmatch("0x[0-9a-fA-F]+", address):
        raise ValueError("Invalid Hyprland address")
    target = "address:" + address
    selector = f'window="{target}"'
    if action == "Focus":
        hypr(f"focus({{{selector}}})", "focuswindow", target)
    elif action == "Close":
        hypr(f"window.close({{{selector}}})", "closewindow", target)
    elif action == "Minimize":
        # Hyprland has no minimized state. Park the window off the visible workspace.
        hypr(
            f'window.move({{{selector},workspace="special:buadive",follow=false}})',
            "movetoworkspacesilent",
            "special:buadive," + target,
        )
    elif action == "Restore" and client["workspace"]["name"] == "special:buadive":
        current = int(json.loads(run("hyprctl", "-j", "activeworkspace"))["id"])
        hypr(
            f"window.move({{{selector},workspace={current}}})",
            "movetoworkspace",
            f"{current},{target}",
        )
    else:
        state = "set" if action == "Maximize" else "unset"
        if action == "Restore" and not client["fullscreen"]:
            return
        mode = "fullscreen" if action == "Restore" and client["fullscreen"] == 2 else "maximized"
        hypr(f'window.fullscreen({{{selector},mode="{mode}",action="{state}"}})')


def niri_window(client, action):
    wid = client.get("id")
    if type(wid) is not int or wid <= 0:
        raise ValueError("Invalid Niri window id")
    if action == "Focus":
        run("niri", "msg", "action", "focus-window", "--id", str(wid))
    elif action == "Close":
        run("niri", "msg", "action", "close-window", "--id", str(wid))
    elif action in ("Maximize", "Restore"):
        run("niri", "msg", "action", "focus-window", "--id", str(wid))
        run("niri", "msg", "action", "maximize-column")
    else:
        raise RuntimeError(f"Niri does not expose {action} for windows")


def launch_menu():
    import shutil

    for cmd in (
        ["fuzzel"],
        ["wofi", "--show", "drun"],
        ["rofi", "-show", "drun"],
        ["tofi-drun", "--drun-launch=true"],
        ["walker"],
        ["anyrun"],
        ["xfce4-appfinder"],
        ["mate-panel", "--run-dialog"],
    ):
        if shutil.which(cmd[0]):
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            return
    raise RuntimeError("No supported app launcher installed")


def desktop_action(args):
    op = args["action"]
    workspace = args.get("workspace")
    direction = args.get("direction")
    dx, dy = args.get("dx", 0), args.get("dy", 0)
    if op in ("workspace", "move_to_workspace"):
        if type(workspace) is not int or not 1 <= workspace <= 999:
            raise ValueError("Workspace must be a number from 1 to 999")
    elif op in ("move_tile", "focus_direction", "swap_tile", "move_monitor", "focus_monitor"):
        if direction not in ("left", "right", "up", "down"):
            raise ValueError("Expected left, right, up or down")
    elif op in ("resize", "move"):
        if any(type(n) is not int or abs(n) > 8192 for n in (dx, dy)) or (dx == dy == 0):
            raise ValueError("Expected nonzero movement up to 8192 pixels")
    elif op not in (
        "launcher",
        "fullscreen",
        "toggle_float",
        "next_workspace",
        "previous_workspace",
    ):
        raise ValueError("Unknown desktop operation")
    if args.get("title"):
        raise ValueError("Focus the window by title before changing its layout")
    de = os.getenv("XDG_CURRENT_DESKTOP", "").lower()
    hyprland = bool(os.getenv("HYPRLAND_INSTANCE_SIGNATURE"))
    niri = bool(os.getenv("NIRI_SOCKET"))
    sway = bool(os.getenv("SWAYSOCK"))
    if op == "launcher":
        if "gnome" in de:
            return "super+a"
        if "kde" in de:
            return "alt+f1"
        return launch_menu()
    if hyprland:
        if op in ("workspace", "previous_workspace", "next_workspace"):
            ws = {"previous_workspace": "e-1", "next_workspace": "e+1"}.get(op, workspace)
            hypr(f"focus({{workspace={json.dumps(ws)}}})", "workspace", str(ws))
            if op == "workspace":
                # The command is synchronous. Two empty workspaces can look
                # identical, so verify the compositor's active ID directly.
                active = json.loads(run("hyprctl", "-j", "activeworkspace"))["id"]
                if active != workspace:
                    raise RuntimeError(f"Expected workspace {workspace}, active workspace is {active}")
            return
        if op == "move_to_workspace":
            return hypr(
                f"window.move({{workspace={workspace},follow=false}})",
                "movetoworkspacesilent",
                str(workspace),
            )
        if op in ("resize", "move"):
            return hypr(
                f"window.{op}({{x={dx},y={dy},relative=true}})", op + "active", f"{dx} {dy}"
            )
        if op == "fullscreen":
            return hypr('window.fullscreen({mode="fullscreen"})', "fullscreen", "0")
        if op == "toggle_float":
            return hypr("window.float({})", "togglefloating")
        func, legacy = {
            "focus_direction": ("focus", "movefocus"),
            "move_tile": ("window.move", "movewindow"),
            "swap_tile": ("window.swap", "swapwindow"),
            "move_monitor": ("window.move", "movewindow"),
            "focus_monitor": ("focus", "focusmonitor"),
        }[op]
        field = "monitor" if op.endswith("monitor") else "direction"
        short = direction[0]
        return hypr(
            f'{func}({{{field}="{direction}"}})',
            legacy,
            "mon:" + short if op == "move_monitor" else short,
        )
    if niri:
        if op == "workspace":
            run("niri", "msg", "action", "focus-workspace", str(workspace))
            workspaces = json.loads(run("niri", "msg", "--json", "workspaces"))
            focused = next((w for w in workspaces if w.get("is_focused")), None)
            active = focused.get("idx") if focused else None
            if active != workspace:
                raise RuntimeError(f"Expected workspace {workspace}, active workspace is {active}")
            return
        if op == "next_workspace":
            run("niri", "msg", "action", "focus-workspace-down")
            return
        if op == "previous_workspace":
            run("niri", "msg", "action", "focus-workspace-up")
            return
        if op == "move_to_workspace":
            run("niri", "msg", "action", "move-window-to-workspace", "--focus", "false", str(workspace))
            return
        if op == "resize":
            if dx:
                run("niri", "msg", "action", "set-window-width", "--", f"{dx:+d}")
            if dy:
                run("niri", "msg", "action", "set-window-height", "--", f"{dy:+d}")
            return
        if op == "move":
            run("niri", "msg", "action", "move-floating-window", f"--x={dx:+d}", f"--y={dy:+d}")
            return
        if op == "fullscreen":
            run("niri", "msg", "action", "fullscreen-window")
            return
        if op == "toggle_float":
            run("niri", "msg", "action", "toggle-window-floating")
            return
        cmd = {
            "focus_direction": {
                "left": "focus-column-left",
                "right": "focus-column-right",
                "up": "focus-window-up",
                "down": "focus-window-down",
            },
            "move_tile": {
                "left": "move-column-left",
                "right": "move-column-right",
                "up": "move-window-up",
                "down": "move-window-down",
            },
            "swap_tile": {
                "left": "swap-window-left",
                "right": "swap-window-right",
                "up": "move-window-up",
                "down": "move-window-down",
            },
            "focus_monitor": {
                "left": "focus-monitor-left",
                "right": "focus-monitor-right",
                "up": "focus-monitor-up",
                "down": "focus-monitor-down",
            },
            "move_monitor": {
                "left": "move-window-to-monitor-left",
                "right": "move-window-to-monitor-right",
                "up": "move-window-to-monitor-up",
                "down": "move-window-to-monitor-down",
            },
        }[op][direction]
        run("niri", "msg", "action", cmd)
        return
    if sway or os.getenv("I3SOCK"):
        if op == "resize":
            commands = [
                f"resize {'grow' if d > 0 else 'shrink'} {dim} {abs(d)} px"
                for dim, d in (("width", dx), ("height", dy))
                if d
            ]
        elif op == "move":
            commands = [
                f"move {pos if d > 0 else neg} {abs(d)} px"
                for pos, neg, d in (("right", "left", dx), ("down", "up", dy))
                if d
            ]
        else:
            commands = [
                {
                    "workspace": f"workspace number {workspace}",
                    "next_workspace": "workspace next",
                    "previous_workspace": "workspace prev",
                    "move_to_workspace": f"move container to workspace number {workspace}",
                    "move_tile": f"move {direction}",
                    "focus_direction": f"focus {direction}",
                    "move_monitor": f"move container to output {direction}",
                    "focus_monitor": f"focus output {direction}",
                    "fullscreen": "fullscreen toggle",
                    "toggle_float": "floating toggle",
                }.get(op)
            ]
        for cmd in commands:
            if not cmd:
                raise RuntimeError("Unsupported i3/Sway operation")
            reply = json.loads(run("swaymsg" if sway else "i3-msg", "-r", cmd))
            if not reply or not all(item["success"] for item in reply):
                raise RuntimeError(str(reply))
        return
    if "kde" in de:
        action = {
            "workspace": f"Switch to Desktop {workspace}",
            "move_to_workspace": f"Window to Desktop {workspace}",
            "next_workspace": "Switch to Next Desktop",
            "previous_workspace": "Switch to Previous Desktop",
            "fullscreen": "Window Fullscreen",
            "move_tile": f"Window Quick Tile {str(direction).title()}",
            "focus_direction": f"Switch Window { {'up': 'Above', 'down': 'Below', 'left': 'Left', 'right': 'Right'}.get(direction) }",
        }.get(op)
        if action:
            kwin_action(action)
            return
    if not os.getenv("WAYLAND_DISPLAY"):
        if op in ("next_workspace", "previous_workspace"):
            rows = run("wmctrl", "-d").splitlines()
            current = next(i for i, row in enumerate(rows) if row.split()[1] == "*")
            workspace = 1 + (current + (1 if op == "next_workspace" else -1)) % len(rows)
            op = "workspace"
        if op == "workspace":
            run("wmctrl", "-s", str(workspace - 1))
            return
        if op == "move_to_workspace":
            run("wmctrl", "-r", ":ACTIVE:", "-t", str(workspace - 1))
            return
        if op in ("resize", "move", "move_tile"):
            xid = int(run("xprop", "-root", "_NET_ACTIVE_WINDOW").split()[-1], 16)
            win = next(
                row.split()
                for row in run("wmctrl", "-lG").splitlines()
                if int(row.split()[0], 16) == xid
            )
            x, y, w, h = map(int, win[2:6])
            if op == "resize":
                geometry = (-1, -1, max(1, w + dx), max(1, h + dy))
            elif op == "move":
                geometry = (x + dx, y + dy, -1, -1)
            else:
                row = next(r for r in run("wmctrl", "-d").splitlines() if "*" in r.split())
                pos, size = row.split("WA:")[1].split()[:2]
                x, y = map(int, pos.split(","))
                w, h = map(int, size.split("x"))
                if direction in ("left", "right"):
                    w //= 2
                    x += w if direction == "right" else 0
                else:
                    h //= 2
                    y += h if direction == "down" else 0
                geometry = x, y, w, h
            run("wmctrl", "-ir", hex(xid), "-e", "0," + ",".join(map(str, geometry)))
            return
        if op == "fullscreen":
            run("wmctrl", "-r", ":ACTIVE:", "-b", "toggle,fullscreen")
            return
    if "gnome" in de:
        if op == "move_tile":
            return "super+" + direction
        if op in ("next_workspace", "previous_workspace"):
            return "super+" + ("pagedown" if op == "next_workspace" else "pageup")
        if op in ("workspace", "move_to_workspace"):
            from gi.repository import Gio

            prefix = "switch-to" if op == "workspace" else "move-to"
            settings = Gio.Settings.new("org.gnome.desktop.wm.keybindings")
            binding = f"{prefix}-workspace-{workspace}"
            if binding in settings.props.settings_schema.list_keys():
                keys = settings.get_strv(binding)
                if keys and re.fullmatch(
                    r"(<(Super|Shift|Alt|Control|Primary)>)+[a-zA-Z0-9_]+", keys[0]
                ):
                    return keys[0].replace("<", "").replace(">", "+").replace("Primary", "ctrl")
    raise RuntimeError(f"Desktop does not expose {op}. Check window manager bindings.")


def kwin_action(action):
    import dbus

    kwin = dbus.Interface(
        dbus.SessionBus().get_object("org.kde.kglobalaccel", "/component/kwin"),
        "org.kde.kglobalaccel.Component",
    )
    if action not in kwin.shortcutNames():
        raise RuntimeError(f"KWin shortcut unavailable: {action}")
    kwin.invokeShortcut(action)
