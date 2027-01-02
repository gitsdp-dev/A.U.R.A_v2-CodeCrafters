"""AT-SPI objects stay in this process for the lifetime of the Rust engine."""

import hashlib
import os
import sqlite3
import stat
import time
import subprocess
from collections import Counter, defaultdict, deque, namedtuple
import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi as A, GLib

A.init()
A.set_timeout(300, 500)
S = A.StateType
Target = namedtuple("Target", "obj hwnd owner address role name")
cache = {}
roots = {}
clients_by_id = {}
serial = 0
registry = None
roles = {
    "push button": "btn",
    "button": "btn",
    "toggle button": "btn",
    "check box": "chk",
    "radio button": "rad",
    "entry": "edit",
    "password text": "edit",
    "page tab": "tab",
    "menu item": "menu",
    "combo box": "combo",
    "list item": "item",
    "tree item": "item",
    "document web": "doc",
    "label": "text",
}


def optional(read, default=None):
    """Some toolkits expose an interface but reject individual D-Bus calls."""
    try:
        return read()
    except GLib.Error:
        return default


def children(obj):
    for i in range(min(optional(obj.get_child_count, 0), 1500)):
        try:
            child = obj.get_child_at_index(i)
            if child:
                yield child
        except GLib.Error:
            continue


def bounds(obj, hwnd=None, interfaces=None):
    if interfaces is None:
        interfaces = optional(obj.get_interfaces) or ()
    if "Component" in interfaces:
        client = clients_by_id.get(hwnd)
        at = client.get("at") if client else None
        coord = A.CoordType.WINDOW if at is not None else A.CoordType.SCREEN
        r = optional(lambda: obj.get_extents(coord))
        if r and 0 < r.width < 100000 and 0 < r.height < 100000:
            x, y = at if at is not None else (0, 0)
            x, y = x + r.x, y + r.y
            if abs(x) < 100000 and abs(y) < 100000:
                return dict(left=x, top=y, right=x + r.width, bottom=y + r.height)
    return dict(left=0, top=0, right=0, bottom=0)


def open_registry():
    # Independent screen, input and accessibility workers must agree, even
    # when one first starts after a window closed. Never store titles or text.
    uid = os.getuid()
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    directory = os.path.join(runtime, f"buadive-atspi-{uid}")
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    entry = os.stat(directory, follow_symlinks=False)
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != uid or entry.st_mode & 0o077:
        raise RuntimeError("Unsafe accessibility registry directory")
    db = sqlite3.connect(os.path.join(directory, "windows.db"), isolation_level=None, timeout=0.5)
    db.execute("""CREATE TABLE IF NOT EXISTS handles (
        pid INTEGER NOT NULL, identity BLOB NOT NULL,
        slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 65535),
        PRIMARY KEY(pid, identity), UNIQUE(pid, slot)
    )""")
    return db


def window_handle(pid, win):
    # AT-SPI object identity is the unique D-Bus owner plus object path, not
    # the child's position in an application or its (often mutable) title.
    owner = getattr(win.app, "bus_name", None)
    path = win.path
    if not owner or not owner.startswith(":") or not path or not path.startswith("/"):
        return None
    bus = os.getenv("AT_SPI_BUS_ADDRESS") or os.getenv("DBUS_SESSION_BUS_ADDRESS", "")
    identity = hashlib.sha256("\0".join((bus, owner, path)).encode()).digest()
    global registry
    if registry is None:
        registry = open_registry()
    lookup = "SELECT slot FROM handles WHERE pid=? AND identity=?"
    row = registry.execute(lookup, (pid, identity)).fetchone()
    if row is None:
        # A single atomic allocation preserves the PID << 16 layout used by
        # native input. Retain tombstones and fail closed on slot exhaustion.
        registry.execute("""INSERT OR IGNORE INTO handles
            SELECT ?, ?, COALESCE(MAX(slot), 0) + 1 FROM handles WHERE pid=?""",
            (pid, identity, pid))
        row = registry.execute(lookup, (pid, identity)).fetchone()
    return (pid << 16) | row[0] if row else None


def windows(only_pid=None):
    roots.clear()
    clients_by_id.clear()
    result = []
    for app in children(A.get_desktop(0)):
        pid = optional(app.get_process_id)
        if not pid or pid <= 0 or pid == os.getppid():
            continue
        # A background client can time out just listing its children.
        if only_pid is not None and pid != only_pid:
            continue
        try:
            process = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
        except OSError:
            process = optional(app.get_name) or ""
        if process.lower() == "buadive":
            continue
        for win in children(app):
            try:
                state = win.get_state_set()
                title = optional(win.get_name) or ""
                if title in (
                    "BUA Dive Answer", "BUADive Cursor", "BUADive Dynamic Notch", "BUADive Dive Lens",
                    "BUADive Annotations", "BUADive Screen Annotations",
                ):
                    continue
                if state.contains(S.DEFUNCT):
                    continue
                rect = bounds(win)
                # Window managers keep tiny untitled helper windows (xfwm4 has a 5x5 one
                # off-screen). One of them must never be listed or taken as the active window.
                if not title and 0 < rect["right"] - rect["left"] <= 8 and 0 < rect["bottom"] - rect["top"] <= 8:
                    continue
                handle = window_handle(pid, win)
                if handle is None:
                    continue
                roots[handle] = win
                result.append(
                    dict(
                        hwnd=handle,
                        title=title,
                        process_name=process,
                        class_name=optional(win.get_role_name) or "",
                        rect=rect,
                        is_minimized=state.contains(S.ICONIFIED),
                        is_maximized=False,
                        is_foreground=state.contains(S.ACTIVE),
                    )
                )
            except GLib.Error:
                continue
    if os.getenv("HYPRLAND_INSTANCE_SIGNATURE"):
        merge_hypr(result)
    elif os.getenv("NIRI_SOCKET"):
        merge_niri(result)
    return result


def merge_hypr(windows):
    active = json.loads(run("hyprctl", "-j", "activewindow")).get("address")
    clients = [
        c for c in json.loads(run("hyprctl", "-j", "clients"))
        if c["mapped"] and c["pid"] != os.getppid() and c["class"].lower() != "buadive"
    ]
    by_pid = defaultdict(list)
    for win in windows:
        win["is_foreground"] = False
        by_pid[win["hwnd"] >> 16].append(win)
    pid_count = Counter(c["pid"] for c in clients)
    title_count = Counter((c["pid"], c["title"]) for c in clients)
    for c in clients:
        title = c["title"] or ""
        pid = c["pid"]
        candidates = by_pid[pid]
        exact = [w for w in candidates if title and w["title"] == title]
        win = None
        if len(exact) == 1 and title_count[pid, title] == 1:
            win = exact[0]
        elif not exact and pid_count[pid] == 1:
            # Chromium can add a browser suffix or change a tab title between
            # reads. Never guess which of several windows owns an accessible.
            frames = [w for w in candidates if w["class_name"] in ("frame", "window", "dialog")]
            if len(frames) == 1:
                win = frames[0]
        if not win:
            win = dict(
                hwnd=-int(c["address"], 16),
                title=title,
                process_name=c["class"],
                class_name=c["class"],
            )
            windows.append(win)
        clients_by_id[win["hwnd"]] = c
        x, y = c["at"]
        w, h = c["size"]
        win.update(
            title=title or win["title"],
            process_name=win["process_name"] or c["class"],
            rect=dict(left=x, top=y, right=x + w, bottom=y + h),
            is_minimized=c["workspace"]["name"] == "special:buadive",
            is_maximized=c["fullscreen"] == 1,
            is_foreground=c["address"] == active,
        )
    # Don't expose an ambiguous window again under its accessibility handle.
    # In particular, a previously pinned handle may have lost its association.
    for hwnd in list(roots):
        if hwnd >> 16 in pid_count and hwnd not in clients_by_id:
            del roots[hwnd]
    windows[:] = [w for w in windows if w["hwnd"] in clients_by_id or w["hwnd"] in roots]


def merge_niri(windows):
    raw_clients = json.loads(run("niri", "msg", "--json", "windows"))
    workspaces = {
        w["id"]: w for w in json.loads(run("niri", "msg", "--json", "workspaces"))
    }
    outputs = json.loads(run("niri", "msg", "--json", "outputs"))
    clients = [
        c for c in raw_clients
        if c.get("pid") and c["pid"] != os.getppid()
        and (c.get("app_id") or "").lower() != "buadive"
    ]
    by_pid = defaultdict(list)
    for win in windows:
        win["is_foreground"] = False
        by_pid[win["hwnd"] >> 16].append(win)
    pid_count = Counter(c["pid"] for c in clients)
    title_count = Counter((c["pid"], c.get("title") or "") for c in clients)
    for c in clients:
        wid = c["id"]
        title = c.get("title") or ""
        app_id = c.get("app_id") or ""
        pid = c["pid"]
        candidates = by_pid[pid]
        exact = [w for w in candidates if title and w["title"] == title]
        win = None
        if len(exact) == 1 and title_count[pid, title] == 1:
            win = exact[0]
        elif not exact and pid_count[pid] == 1:
            frames = [w for w in candidates if w["class_name"] in ("frame", "window", "dialog")]
            if len(frames) == 1:
                win = frames[0]
        if not win:
            win = dict(
                hwnd=-int(wid),
                title=title,
                process_name=app_id,
                class_name=app_id,
                rect=dict(left=0, top=0, right=0, bottom=0),
            )
            windows.append(win)
        layout = c.get("layout") or {}
        w_size = layout.get("window_size") or [0, 0]
        w, h = int(round(w_size[0])), int(round(w_size[1]))
        tile_pos = layout.get("tile_pos_in_workspace_view")
        at = None
        rect = win.get("rect") or dict(left=0, top=0, right=0, bottom=0)
        if tile_pos is not None:
            ws = workspaces.get(c.get("workspace_id"))
            out = outputs.get(ws.get("output")) if ws else None
            logical = (out or {}).get("logical") or {}
            ox, oy = int(logical.get("x", 0)), int(logical.get("y", 0))
            off = layout.get("window_offset_in_tile") or [0, 0]
            x = ox + int(round(tile_pos[0] + off[0]))
            y = oy + int(round(tile_pos[1] + off[1]))
            at = [x, y]
            rect = dict(left=x, top=y, right=x + w, bottom=y + h)
        elif w > 0 and h > 0 and rect["right"] <= rect["left"]:
            rect = dict(left=0, top=0, right=w, bottom=h)
        clients_by_id[win["hwnd"]] = dict(
            compositor="niri",
            id=wid,
            address=f"niri:{wid}",
            at=at,
        )
        win.update(
            title=title or win["title"],
            process_name=win["process_name"] or app_id,
            rect=rect,
            is_minimized=False,
            is_maximized=False,
            is_foreground=bool(c.get("is_focused")),
        )
    for hwnd in list(roots):
        if hwnd >> 16 in pid_count and hwnd not in clients_by_id:
            del roots[hwnd]
    windows[:] = [w for w in windows if w["hwnd"] in clients_by_id or w["hwnd"] in roots]


def describe(obj, key, hwnd):
    state = obj.get_state_set().contains
    kind = obj.get_role_name() or ""
    if not kind or state(S.DEFUNCT):
        return None
    protected = kind == "password text"
    role = "edit" if state(S.EDITABLE) else roles.get(kind, kind)
    actions = []
    interfaces = optional(obj.get_interfaces) or ()
    if "Action" in interfaces and optional(obj.get_n_actions):
        actions.append("invoke")
    if state(S.EDITABLE) and not protected:
        actions.append("value")
    if state(S.SELECTABLE):
        actions.append("select")
    if state(S.EXPANDABLE):
        actions.append("expand")
    if role in ("chk", "rad") or kind == "toggle button":
        actions.append("toggle")
    value = None
    if role == "doc" and "Cookie Clicker" in (optional(roots[hwnd].get_name) or ""):
        # Page text can contain a pasted URL. Use only document metadata for
        # this check, and never expose another site's address to the planner.
        if "Document" in interfaces:
            url = optional(lambda: A.Document.get_document_attribute_value(obj, "DocURL"))
            if url:
                expected = "https://orteil.dashnet.org/cookieclicker"
                value = expected if url.rstrip("/") == expected else "about:other"
    elif not protected and "Text" in interfaces:
        value = optional(lambda: A.Text.get_text(obj, 0, min(obj.get_character_count(), 1000)))
    status = next(
        (
            name
            for flag, name in [
                (S.SELECTED, "selected"),
                (S.CHECKED, "checked"),
                (S.EXPANDED, "expanded"),
            ]
            if state(flag)
        ),
        None,
    )
    return dict(
        id=key,
        name=(optional(obj.get_name) or "")[:512],
        role=role,
        value=value,
        state=status,
        is_protected=protected,
        actions=actions,
        is_enabled=state(S.ENABLED),
        has_focus=state(S.FOCUSED),
        rect=bounds(obj, hwnd, interfaces)
        if state(S.SHOWING)
        else dict.fromkeys(("left", "top", "right", "bottom"), 0),
    )


def matches(n, mode, arg):
    if mode == "focus":
        return n["has_focus"]
    if mode == "controls":
        wanted, hint = arg
        return (not wanted or n["role"] in wanted) and (hint or "").casefold() in n[
            "name"
        ].casefold()
    if mode == "region":
        r = n["rect"]
        return (
            r["left"] < r["right"]
            and r["top"] < r["bottom"]
            and r["left"] <= arg["right"]
            and r["right"] >= arg["left"]
            and r["top"] <= arg["bottom"]
            and r["bottom"] >= arg["top"]
        )
    return True


def foreground(wins):
    return next((w["hwnd"] for w in wins if w["is_foreground"]), None)


def live_target(key):
    target = cache.get(key)
    if not target:
        raise RuntimeError("Stale AT-SPI target")
    # Recheck both the accessible identity and the compositor binding.
    windows()
    if (
        target.owner != roots.get(target.hwnd)
        or target.address != clients_by_id.get(target.hwnd, {}).get("address")
    ):
        del cache[key]
        raise RuntimeError("Stale AT-SPI window")
    target.obj.clear_cache()
    node = describe(target.obj, key, target.hwnd)
    if not node or node["role"] != target.role or node["name"] != target.name:
        del cache[key]
        raise RuntimeError("Stale AT-SPI control")
    return target, node


def nodes(hwnd, limit, mode, arg, *, wins=None, read_only=False):
    global serial
    observe = read_only or (mode == "observe" and arg)
    if mode == "subtree":
        target, _ = live_target(arg)
        root, hwnd = target.obj, target.hwnd
    else:
        # Reuse only the window list fetched within this same worker request.
        if wins is None:
            wins = windows()
        if hwnd is None or (hwnd == 0 and mode != "observe"):
            hwnd = foreground(wins)
        if hwnd not in roots:
            return []
        root = roots[hwnd]
    # A post-action snapshot must not invalidate the other controls in a batch.
    # Cache IDs are monotonic, the FIFO below is bounded, and dispatch rechecks
    # each accessible before use. Drop references to windows that have closed.
    if mode == "observe" and not observe:
        for key, target in list(cache.items()):
            if target.owner != roots.get(target.hwnd):
                del cache[key]
    queue = deque([root])
    deadline = time.monotonic() + (0.7 if mode == "focus" else 1.5)
    result = []
    for _ in range(2500):
        if not queue or len(result) >= limit or time.monotonic() > deadline:
            break
        obj = queue.popleft()
        try:
            if len(queue) < 2500:
                queue.extend(children(obj))
            if obj == root:
                continue
            state = obj.get_state_set()
            if not state.contains(S.SHOWING) or (
                mode == "focus" and not state.contains(S.FOCUSED)
            ):
                continue
            n = describe(obj, "", hwnd)
            if not n or not matches(n, mode, arg) or not (
                n["name"] or n["value"] or n["actions"] or n["has_focus"]
            ):
                continue
            if observe:
                n["id"] = f"e{len(result) + 1}"
            else:
                serial += 1
                n["id"] = f"e{serial}"
                if len(cache) >= 5000:
                    cache.pop(next(iter(cache)))
                cache[n["id"]] = Target(
                    obj, hwnd, roots[hwnd], clients_by_id.get(hwnd, {}).get("address"),
                    n["role"], n["name"],
                )
            result.append(n)
        except GLib.Error:
            continue
    return result


def perform(obj, op, arg):
    if op == "focus":
        return obj.grab_focus()
    if op == "value":
        return "EditableText" in obj.get_interfaces() and obj.set_text_contents(arg)
    if op == "select" and "Selection" in obj.get_parent().get_interfaces():
        return obj.get_parent().select_child(obj.get_index_in_parent())
    if op in ("expand", "collapse") and obj.get_state_set().contains(S.EXPANDED) == (
        op == "expand"
    ):
        return True
    if op == "scroll":
        if "Value" not in obj.get_interfaces():
            return False
        step = max(
            obj.get_minimum_increment(), (obj.get_maximum_value() - obj.get_minimum_value()) / 10
        )
        return obj.set_current_value(
            obj.get_current_value() + (-step if arg in ("left", "up") else step)
        )
    if "Action" in obj.get_interfaces():
        for i in range(obj.get_n_actions()):
            if obj.get_action_name(i).lower() in (op, "press", "activate", "click", "toggle"):
                return obj.do_action(i)
    return False


def manage(hwnd, action):
    visible = windows()
    win = next((w for w in visible if w["hwnd"] == hwnd), None)
    if win is None:
        raise RuntimeError("Stale AT-SPI window")
    if action == "Focus" and win["is_foreground"]:
        return
    if hwnd in clients_by_id:
        client = clients_by_id[hwnd]
        if client.get("compositor") == "niri":
            return niri_window(client, action)
        return hypr_window(client, action)
    if not os.getenv("WAYLAND_DISPLAY"):
        pid = hwnd >> 16
        if sum(w["hwnd"] >> 16 == pid and w["title"] == win["title"] for w in visible) != 1:
            raise RuntimeError("Ambiguous X11 window")
        matches = []
        for line in subprocess.check_output(["wmctrl", "-lp"], text=True).splitlines():
            parts = line.split(None, 4)
            if len(parts) == 5 and parts[2] == str(pid) and parts[4] == win["title"]:
                matches.append(parts[0])
        if len(matches) > 1:
            raise RuntimeError("Ambiguous X11 window")
        if matches:
            xid = matches[0]
            args = {
                "Focus": ["-a", xid],
                "Close": ["-c", xid],
                "Minimize": ["-r", xid, "-b", "add,hidden"],
                "Maximize": ["-r", xid, "-b", "add,maximized_vert,maximized_horz"],
                "Restore": ["-r", xid, "-b", "remove,maximized_vert,maximized_horz"],
            }
            subprocess.run(["wmctrl", "-i", *args[action]], check=True)
            return
    if win["is_foreground"] and os.getenv("WAYLAND_DISPLAY"):
        desktop = os.getenv("XDG_CURRENT_DESKTOP", "").lower()
        if "kde" in desktop:
            kwin_action(
                {
                    "Close": "Window Close",
                    "Maximize": "Window Maximize",
                    "Minimize": "Window Minimize",
                    "Restore": "Window Maximize",
                }[action]
            )
            return
        if "gnome" in desktop:
            return {
                "Close": "alt+f4",
                "Maximize": "super+up",
                "Minimize": "super+h",
                "Restore": "super+down",
            }[action]
    if action == "Focus" and roots[hwnd].grab_focus():
        return
    raise RuntimeError(f"Desktop does not expose {action} for this window")


def dispatch(op, *args):
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)
    if op == "windows":
        return windows(*args)
    if op == "snapshot":
        hwnd, limit, observe = args
        wins = windows()
        return wins, nodes(hwnd, limit, "observe", observe, wins=wins)
    if op == "watch":
        wins = windows()
        hwnd = foreground(wins)
        focused = nodes(hwnd, 1, "focus", None, wins=wins, read_only=True)
        return hwnd, focused[0] if focused else None
    if op == "manage":
        return manage(*args)
    if op == "nodes":
        return nodes(*args)
    target, node = live_target(args[0])
    obj = target.obj
    if op == "live":
        return node
    if node["is_protected"]:
        raise RuntimeError("Protected field")
    if op == "rows":
        if "Text" in obj.get_interfaces():
            return A.Text.get_text(obj, 0, min(obj.get_character_count(), 16000)).splitlines()[:200]
        result = []
        queue = deque([obj])
        for _ in range(500):
            if not queue or len(result) >= 200:
                break
            child = queue.popleft()
            if child.get_role_name() == "password text":
                continue
            if child.get_name():
                result.append(child.get_name()[:512])
            queue.extend(children(child))
        return result
    if op == "act" and node["is_enabled"] and obj.get_state_set().contains(S.SHOWING):
        if perform(obj, *args[1:]):
            return node
    raise RuntimeError("AT-SPI action unavailable")
