"""Native Windows UI Automation + Win32 desktop backend for Screen Agent.

Implements the same JSON-envelope contract as ``AgentDesktopClient`` using
Python packages already shipped with A.U.R.A. (``pywinauto``, ``pywin32``,
``psutil``, ``pyperclip``, and optional ``pyautogui`` when ``headed=True``),
so desktop and browser-window control works with zero external npm installs.
"""

from __future__ import annotations

import contextlib
import difflib
import os
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

from .client import AgentDesktopClient, AgentDesktopError, CommandResult
from .safety import app_context_allowed, is_confidential_context

_IS_WINDOWS = os.name == "nt"

_ROLE_MAP = {
    "Button": "button",
    "CheckBox": "checkbox",
    "ComboBox": "combobox",
    "Edit": "textbox",
    "Document": "textbox",
    "Hyperlink": "link",
    "ListItem": "listitem",
    "MenuItem": "menuitem",
    "MenuBar": "menubar",
    "RadioButton": "radio",
    "Slider": "slider",
    "TabItem": "tab",
    "TreeItem": "treeitem",
    "Window": "window",
    "Dialog": "dialog",
    "Text": "text",
    "ScrollBar": "scrollbar",
    "DataItem": "listitem",
    "SplitButton": "button",
    "Toolbar": "toolbar",
    "Group": "group",
    "Pane": "pane",
}

_SKIP_NOISE_ROLES = frozenset({
    "separator", "thumb", "titlebar", "statusbar", "tooltip", "image",
})
_CONTAINER_ROLES = frozenset({"pane", "group", "custom", "region", "header", "footer"})
_PASSWORD_CONTROL_NAMES = re.compile(
    r"\b(?:password|passcode|passphrase|pin\s+code|security\s+code|one.time\s+code|otp)\b",
    re.IGNORECASE,
)

# Normalize human / LLM key strings to pyautogui key names & Win32 VK codes.
_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "ctl": "ctrl",
    "cmd": "win",
    "command": "win",
    "super": "win",
    "windows": "win",
    "return": "enter",
    "esc": "escape",
    "del": "delete",
    "bs": "backspace",
    "pgup": "pageup",
    "page_up": "pageup",
    "pgdn": "pagedown",
    "page_down": "pagedown",
    "spacebar": "space",
    "up_arrow": "up",
    "down_arrow": "down",
    "left_arrow": "left",
    "right_arrow": "right",
}

_WIN32_VK: dict[str, int] = {
    "enter": 0x0D,
    "tab": 0x09,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
}


@contextlib.contextmanager
def _com_scope():
    """Initialize COM on worker threads for reliable pywinauto UIA calls."""
    if not _IS_WINDOWS:
        yield
        return
    initialized = False
    try:
        import pythoncom

        pythoncom.CoInitialize()
        initialized = True
    except Exception:
        initialized = False
    try:
        yield
    finally:
        if initialized:
            try:
                import pythoncom

                pythoncom.CoUninitialize()
            except Exception:
                pass


def _normalize_key_parts(raw: str) -> list[str]:
    parts: list[str] = []
    for piece in re.split(r"[\s+\-]+", str(raw or "").strip()):
        token = piece.strip().casefold()
        if not token:
            continue
        parts.append(_KEY_ALIASES.get(token, token))
    return parts


def _parse_flag(args: tuple[str, ...], flag: str, default: str = "") -> str:
    try:
        idx = args.index(flag)
    except ValueError:
        return default
    if idx + 1 < len(args):
        return str(args[idx + 1])
    return default


def _positional_args(args: tuple[str, ...], value_flags: set[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(args):
        tok = str(args[i])
        if tok in value_flags:
            i += 2
            continue
        if tok.startswith("--"):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _win_hide_kwargs() -> dict[str, Any]:
    if _IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


@dataclass(frozen=True)
class _CachedRef:
    ref_id: str
    hwnd: int
    role: str
    raw_type: str
    name: str
    automation_id: str
    value: str
    bounds: tuple[int, int, int, int] | None
    states: tuple[str, ...]
    available_actions: tuple[str, ...]
    is_password: bool = False


class NativeDesktopClient:
    """In-process Windows UIA / Win32 client matching ``AgentDesktopClient``."""

    COMMANDS = AgentDesktopClient.COMMANDS

    def __init__(
        self,
        cancel_event: threading.Event | None = None,
        *,
        headed: bool = False,
        timeout: float = 15.0,
        max_nodes: int = 120,
        max_depth: int = 10,
    ):
        self.cancel_event = cancel_event or threading.Event()
        self.headed = bool(headed)
        self.timeout = max(0.5, float(timeout))
        self.max_nodes = max(20, min(300, int(max_nodes)))
        self.max_depth = max(3, min(18, int(max_depth)))
        self._lock = threading.RLock()
        self._refs: dict[str, _CachedRef] = {}
        self._last_snapshot_id: str = ""
        self._last_hwnd: int = 0
        self._last_app: str = ""
        self._last_title: str = ""

    @property
    def available(self) -> bool:
        if not _IS_WINDOWS:
            return False
        try:
            import pywinauto  # noqa: F401
            import win32gui  # noqa: F401

            return True
        except ImportError:
            return False

    def _check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise AgentDesktopError("Screen Agent was stopped.", code="CANCELLED")

    def _ok(self, command: str, data: dict[str, Any] | list[Any]) -> CommandResult:
        envelope: dict[str, Any] = {
            "version": "native-uia-1.0",
            "ok": True,
            "command": command,
            "data": data if isinstance(data, dict) else {"items": data},
        }
        return CommandResult(data=envelope["data"], envelope=envelope)

    def run(self, command: str, *args: str, timeout: float | None = None) -> CommandResult:
        if command not in self.COMMANDS:
            raise AgentDesktopError("Unsupported desktop command.", code="INVALID_COMMAND")
        self._check_cancelled()
        if not self.available:
            raise AgentDesktopError(
                "Native Windows accessibility control requires pywinauto and pywin32.",
                code="NOT_INSTALLED",
            )
        deadline = time.monotonic() + max(0.5, float(timeout or self.timeout))
        with self._lock, _com_scope():
            return self._dispatch(command, args, deadline)

    def _dispatch(self, command: str, args: tuple[str, ...], deadline: float) -> CommandResult:
        if command == "list-windows":
            return self._ok(command, {"windows": self._list_windows()})
        if command == "list-apps":
            wins = self._list_windows()
            seen: dict[str, dict[str, Any]] = {}
            for w in wins:
                key = str(w.get("app") or w.get("title") or "").strip()
                if key and key.casefold() not in seen:
                    seen[key.casefold()] = {"name": key, "title": w["title"], "pid": w["pid"]}
            return self._ok(command, {"apps": list(seen.values())})
        if command == "snapshot":
            return self._snapshot(args, deadline)
        if command == "find":
            return self._find(args, deadline)
        if command == "click":
            return self._click(args)
        if command in ("type", "set-value"):
            return self._type_text(args)
        if command == "press":
            return self._press(args)
        if command == "scroll":
            return self._scroll(args)
        if command == "launch":
            return self._launch(args)
        if command == "focus-window":
            return self._focus_window(args)
        if command == "close-app":
            return self._close_app(args)
        if command in ("maximize", "minimize", "restore"):
            return self._window_state(command, args)
        if command == "move-window":
            return self._move_window(args)
        if command == "resize-window":
            return self._resize_window(args)
        if command == "clipboard-get":
            return self._clipboard_get()
        if command == "clipboard-set":
            return self._clipboard_set(args)
        if command == "clipboard-clear":
            return self._clipboard_set(("",))
        if command == "wait":
            pos = _positional_args(args, set())
            delay = 0.5
            if pos:
                try:
                    delay = min(10.0, max(0.0, float(pos[0])))
                except ValueError:
                    delay = 0.5
            if self.cancel_event.wait(delay):
                raise AgentDesktopError("Screen Agent was stopped.", code="CANCELLED")
            return self._ok(command, {"waited": delay})
        raise AgentDesktopError(f"Command '{command}' is not implemented natively.", code="UNSUPPORTED")

    # ── Window discovery & focus helpers ─────────────────────────────────────

    def _list_windows(self) -> list[dict[str, Any]]:
        import win32gui
        import win32process

        windows: list[dict[str, Any]] = []

        def _proc_name(pid: int) -> str:
            try:
                import psutil

                return psutil.Process(pid).name()
            except Exception:
                return ""

        def _enum(hwnd: int, _extra: Any) -> bool:
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                if not title:
                    return True
                rect = win32gui.GetWindowRect(hwnd)
                if rect[2] - rect[0] < 40 or rect[3] - rect[1] < 30:
                    return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                app_name = _proc_name(pid) or title
                windows.append({
                    "id": str(hwnd),
                    "hwnd": hwnd,
                    "app": app_name,
                    "name": app_name,
                    "title": title,
                    "pid": pid,
                    "minimized": bool(win32gui.IsIconic(hwnd)),
                })
            except Exception:
                pass
            return True

        win32gui.EnumWindows(_enum, None)
        return windows

    def _resolve_hwnd(self, *, window_id: str = "", app: str = "") -> int:
        import win32gui

        if window_id:
            try:
                candidate = int(window_id)
                if win32gui.IsWindow(candidate):
                    return candidate
            except (TypeError, ValueError):
                pass
        if app:
            needle = app.strip().casefold().removesuffix(".exe")
            windows = self._list_windows()
            # Prefer exact process name match, then title substring.
            for win in windows:
                proc = str(win["app"]).casefold().removesuffix(".exe")
                if proc == needle:
                    return int(win["hwnd"])
            for win in windows:
                proc = str(win["app"]).casefold().removesuffix(".exe")
                if needle in proc or needle in str(win["title"]).casefold():
                    return int(win["hwnd"])
            raise AgentDesktopError(
                f"No open window matched '{app}'.",
                code="APP_NOT_FOUND",
                suggestion="Open or launch the application first.",
                retry="safe",
            )
        fg = int(win32gui.GetForegroundWindow() or 0)
        if fg and win32gui.IsWindow(fg):
            return fg
        if self._last_hwnd and win32gui.IsWindow(self._last_hwnd):
            return self._last_hwnd
        wins = self._list_windows()
        if wins:
            return int(wins[0]["hwnd"])
        raise AgentDesktopError("No active desktop window found.", code="APP_NOT_FOUND", retry="safe")

    def _window_meta(self, hwnd: int) -> tuple[str, str]:
        import win32gui
        import win32process

        title = (win32gui.GetWindowText(hwnd) or "").strip()
        app_name = title
        try:
            import psutil

            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            app_name = psutil.Process(pid).name() or title
        except Exception:
            pass
        return app_name, title

    def _bring_to_front(self, hwnd: int) -> None:
        """Restore if minimized and focus a window reliably on Windows."""
        import ctypes
        import win32con
        import win32gui
        import win32process

        if not hwnd or not win32gui.IsWindow(hwnd):
            return
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            # Windows restricts SetForegroundWindow from background threads; attach briefly.
            try:
                fg = win32gui.GetForegroundWindow()
                cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
                fg_tid = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
                tgt_tid = win32process.GetWindowThreadProcessId(hwnd)[0]
                attached_fg = False
                attached_tgt = False
                try:
                    if fg_tid and fg_tid != cur_tid:
                        attached_fg = bool(ctypes.windll.user32.AttachThreadInput(cur_tid, fg_tid, True))
                    if tgt_tid and tgt_tid != cur_tid:
                        attached_tgt = bool(ctypes.windll.user32.AttachThreadInput(cur_tid, tgt_tid, True))
                    win32gui.BringWindowToTop(hwnd)
                    win32gui.SetForegroundWindow(hwnd)
                finally:
                    if attached_tgt:
                        ctypes.windll.user32.AttachThreadInput(cur_tid, tgt_tid, False)
                    if attached_fg:
                        ctypes.windll.user32.AttachThreadInput(cur_tid, fg_tid, False)
            except Exception:
                pass

    # ── UIA tree snapshotting ────────────────────────────────────────────────

    def _inspect_control(self, ctrl: Any) -> dict[str, Any] | None:
        try:
            info = ctrl.element_info
            raw_type = str(getattr(info, "control_type", "") or "")
            role = _ROLE_MAP.get(raw_type, raw_type.casefold() or "node")
            if role in _SKIP_NOISE_ROLES:
                return None
            name = " ".join(str(getattr(info, "name", "") or "").split())
            auto_id = str(getattr(info, "automation_id", "") or "")
            rect = getattr(info, "rectangle", None)
            bounds = None
            if rect is not None:
                w = int(rect.right - rect.left)
                h = int(rect.bottom - rect.top)
                if w <= 0 or h <= 0:
                    return None
                bounds = (int(rect.left), int(rect.top), w, h)
        except Exception:
            return None

        states: list[str] = []
        try:
            if not ctrl.is_enabled():
                states.append("disabled")
        except Exception:
            pass
        try:
            if not ctrl.is_visible():
                states.append("hidden")
        except Exception:
            pass
        try:
            if ctrl.has_keyboard_focus():
                states.append("focused")
        except Exception:
            pass

        is_password = False
        try:
            is_password = bool(getattr(ctrl.element_info, "is_password", False))
        except Exception:
            pass
        if not is_password and _PASSWORD_CONTROL_NAMES.search(f"{name} {auto_id}"):
            is_password = True
        if is_password:
            role = "password"

        actions: list[str] = []
        value = ""
        try:
            iface_val = getattr(ctrl, "iface_value", None)
            if iface_val is not None:
                actions.append("SetValue")
                if not is_password:
                    value = " ".join(str(iface_val.CurrentValue or "").split())[:120]
        except Exception:
            pass
        for attr, label in (
            ("iface_invoke", "Click"),
            ("iface_toggle", "Toggle"),
            ("iface_selection_item", "Select"),
            ("iface_expand_collapse", "Expand"),
            ("iface_scroll", "Scroll"),
        ):
            try:
                if getattr(ctrl, attr, None) is not None:
                    actions.append(label)
            except Exception:
                pass
        if role in {"button", "checkbox", "combobox", "link", "menuitem", "radio", "tab", "textbox", "listitem", "treeitem"} and not actions:
            try:
                if getattr(ctrl, "iface_legacy_iaccessible", None) is not None:
                    actions.append("DefaultAction")
            except Exception:
                pass

        return {
            "role": role,
            "raw_type": raw_type,
            "name": name,
            "automation_id": auto_id,
            "value": value,
            "bounds": bounds,
            "states": tuple(states),
            "actions": tuple(actions),
            "is_password": is_password,
        }

    def _snapshot(self, args: tuple[str, ...], deadline: float) -> CommandResult:
        from pywinauto import Desktop

        window_id = _parse_flag(args, "--window-id")
        app_flag = _parse_flag(args, "--app")
        skeleton = "--skeleton" in args
        hwnd = self._resolve_hwnd(window_id=window_id, app=app_flag)
        app_name, title = self._window_meta(hwnd)
        snap_id = f"nat_{uuid.uuid4().hex[:8]}"

        max_depth = 4 if skeleton else self.max_depth
        max_nodes = 40 if skeleton else self.max_nodes
        new_refs: dict[str, _CachedRef] = {}
        children_nodes: list[dict[str, Any]] = []

        try:
            root_wrapper = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
        except Exception as exc:
            raise AgentDesktopError(
                f"Could not inspect window '{title or app_name}' ({type(exc).__name__}).",
                code="SNAPSHOT_FAILED",
                retry="safe",
            ) from exc

        queue: deque[tuple[Any, int]] = deque([(root_wrapper, 0)])
        visited = 0
        seq = 0
        while queue and seq < max_nodes and visited < 600:
            self._check_cancelled()
            if time.monotonic() >= deadline:
                break
            ctrl, depth = queue.popleft()
            visited += 1
            if depth > 0:
                meta = self._inspect_control(ctrl)
                if meta is not None and "hidden" not in meta["states"]:
                    role = meta["role"]
                    is_actionable = bool(meta["actions"]) or role in {
                        "button", "checkbox", "combobox", "link", "menuitem", "radio",
                        "slider", "tab", "textbox", "treeitem", "listitem", "password",
                    }
                    is_useful_container = skeleton and role in _CONTAINER_ROLES and meta["name"]
                    if (meta["name"] or meta["automation_id"] or "focused" in meta["states"]) and (
                        is_actionable or is_useful_container
                    ):
                        seq += 1
                        ref_id = f"@{snap_id}:e{seq}"
                        display_name = meta["name"] or meta["automation_id"] or role
                        cached = _CachedRef(
                            ref_id=ref_id,
                            hwnd=hwnd,
                            role=role,
                            raw_type=meta["raw_type"],
                            name=display_name,
                            automation_id=meta["automation_id"],
                            value=meta["value"],
                            bounds=meta["bounds"],
                            states=meta["states"],
                            available_actions=meta["actions"],
                            is_password=meta["is_password"],
                        )
                        new_refs[ref_id] = cached
                        children_nodes.append({
                            "role": role,
                            "name": display_name,
                            "value": meta["value"],
                            "ref_id": ref_id,
                            "available_actions": list(meta["actions"]),
                            "states": list(meta["states"]),
                            "visible": True,
                            "focused": "focused" in meta["states"],
                        })
            if depth < max_depth:
                try:
                    for child in ctrl.children():
                        queue.append((child, depth + 1))
                except Exception:
                    continue

        self._refs = new_refs
        self._last_snapshot_id = snap_id
        self._last_hwnd = hwnd
        self._last_app = app_name
        self._last_title = title

        return self._ok("snapshot", {
            "app": app_name,
            "window_id": str(hwnd),
            "window": {"id": str(hwnd), "title": title, "app": app_name},
            "snapshot_id": snap_id,
            "complete": time.monotonic() < deadline,
            "tree": {"role": "window", "name": title or app_name, "children": children_nodes},
        })

    # ── Element resolution ───────────────────────────────────────────────────

    def _get_ref(self, ref_id: str) -> _CachedRef:
        cached = self._refs.get(ref_id)
        if cached is None:
            raise AgentDesktopError(
                "Target reference is no longer valid in the latest snapshot.",
                code="STALE_REF",
                suggestion="Take a fresh snapshot and retry.",
                retry="safe",
            )
        return cached

    def _find_wrapper(self, ref: _CachedRef) -> Any | None:
        import win32gui
        from pywinauto import Desktop

        if not ref.hwnd or not win32gui.IsWindow(ref.hwnd):
            raise AgentDesktopError(
                "Target window is no longer open.",
                code="STALE_REF",
                retry="safe",
            )
        win = Desktop(backend="uia").window(handle=ref.hwnd)
        candidates: list[Any] = []
        if ref.automation_id:
            try:
                candidates = list(win.descendants(auto_id=ref.automation_id))
            except Exception:
                candidates = []
        if not candidates and ref.name and ref.raw_type:
            try:
                candidates = list(win.descendants(title=ref.name, control_type=ref.raw_type))
            except Exception:
                candidates = []
        if not candidates and ref.name:
            try:
                candidates = list(win.descendants(title=ref.name))
            except Exception:
                candidates = []
        if not candidates:
            return None
        if len(candidates) == 1 or ref.bounds is None:
            return candidates[0]
        tx = ref.bounds[0] + ref.bounds[2] // 2
        ty = ref.bounds[1] + ref.bounds[3] // 2

        def _dist(ctrl: Any) -> int:
            try:
                r = ctrl.element_info.rectangle
                cx = int((r.left + r.right) // 2)
                cy = int((r.top + r.bottom) // 2)
                return abs(cx - tx) + abs(cy - ty)
            except Exception:
                return 10**9

        candidates.sort(key=_dist)
        return candidates[0]

    def _find(self, args: tuple[str, ...], deadline: float) -> CommandResult:
        name_query = _parse_flag(args, "--name").strip()
        exact = "--exact" in args
        first_only = "--first" in args
        try:
            limit = max(1, min(50, int(_parse_flag(args, "--limit", "20"))))
        except ValueError:
            limit = 20

        if not self._refs:
            self._snapshot(args, deadline)

        folded = name_query.casefold()
        scored: list[tuple[float, _CachedRef]] = []
        for item in self._refs.values():
            cand = item.name.casefold()
            if exact:
                if cand == folded:
                    scored.append((1.0, item))
                continue
            if folded and folded in cand:
                ratio = 0.85 + 0.15 * (len(folded) / max(1, len(cand)))
                scored.append((ratio, item))
            elif folded:
                ratio = difflib.SequenceMatcher(None, folded, cand).ratio()
                if ratio >= 0.55:
                    scored.append((ratio, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)

        def _to_dict(ref: _CachedRef) -> dict[str, Any]:
            return {
                "ref_id": ref.ref_id,
                "role": ref.role,
                "name": ref.name,
                "value": ref.value,
                "states": list(ref.states),
                "available_actions": list(ref.available_actions),
            }

        if first_only:
            return self._ok("find", {"match": _to_dict(scored[0][1]) if scored else None})
        return self._ok("find", {"matches": [_to_dict(ref) for _, ref in scored[:limit]]})

    # ── Actions (non-intrusive UIA first, safe fallback when headed) ─────────

    def _click(self, args: tuple[str, ...]) -> CommandResult:
        pos = _positional_args(args, set())
        if not pos:
            raise AgentDesktopError("Missing element ref for click.", code="INVALID_ARGS")
        ref = self._get_ref(pos[0])
        wrapper = self._find_wrapper(ref)
        if wrapper is not None:
            for attr, method, channel in (
                ("iface_invoke", "Invoke", "uia_invoke"),
                ("iface_toggle", "Toggle", "uia_toggle"),
                ("iface_selection_item", "Select", "uia_select"),
                ("iface_expand_collapse", "Expand", "uia_expand"),
                ("iface_legacy_iaccessible", "DoDefaultAction", "uia_legacy_default"),
            ):
                try:
                    iface = getattr(wrapper, attr, None)
                    if iface is not None:
                        getattr(iface, method)()
                        return self._ok("click", {
                            "action": "click",
                            "channel": channel,
                            "disposition": {"delivery": "delivered_verified"},
                        })
                except Exception:
                    continue

        # Classic Win32 PostMessage fallback for non-modern controls.
        if ref.hwnd and ref.bounds is not None and self._post_click(ref.hwnd, ref.bounds):
            return self._ok("click", {"action": "click", "channel": "win32_postmessage"})

        # Physical fallback ONLY when user enabled headed input.
        if self.headed and ref.bounds is not None:
            import pyautogui

            pyautogui.FAILSAFE = True
            self._bring_to_front(ref.hwnd)
            cx = ref.bounds[0] + ref.bounds[2] // 2
            cy = ref.bounds[1] + ref.bounds[3] // 2
            pyautogui.click(cx, cy)
            return self._ok("click", {"action": "click", "channel": "physical_mouse"})

        raise AgentDesktopError(
            f"Could not click '{ref.name}' without physical input.",
            code="ACTION_NOT_SUPPORTED",
            suggestion="Enable 'Allow physical mouse/keyboard input' in Screen Agent settings for custom-drawn controls.",
            retry="none",
        )

    @staticmethod
    def _post_click(hwnd: int, bounds: tuple[int, int, int, int]) -> bool:
        try:
            import win32api
            import win32con
            import win32gui

            cls = (win32gui.GetClassName(hwnd) or "").lower()
            if any(m in cls for m in ("chrome", "edge", "mozilla", "applicationframe", "qt")):
                return False
            pt = (bounds[0] + bounds[2] // 2, bounds[1] + bounds[3] // 2)
            cx, cy = win32gui.ScreenToClient(hwnd, pt)
            lparam = win32api.MAKELONG(cx, cy)
            win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
            win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
            return True
        except Exception:
            return False

    def _type_text(self, args: tuple[str, ...]) -> CommandResult:
        pos = _positional_args(args, set())
        if len(pos) < 2:
            raise AgentDesktopError("Missing element ref or text to type.", code="INVALID_ARGS")
        ref = self._get_ref(pos[0])
        text = pos[1]
        if ref.is_password:
            raise AgentDesktopError(
                "Refused to type automatically into a password field.",
                code="CONFIDENTIAL_BLOCKED",
                retry="none",
            )
        wrapper = self._find_wrapper(ref)
        if wrapper is not None:
            for attr, channel in (
                ("iface_value", "uia_value"),
                ("iface_legacy_iaccessible", "uia_legacy_value"),
            ):
                try:
                    iface = getattr(wrapper, attr, None)
                    if iface is not None:
                        if attr == "iface_value":
                            iface.SetValue(str(text))
                        else:
                            iface.put_accValue(0, str(text))
                        return self._ok("type", {
                            "action": "type",
                            "channel": channel,
                            "disposition": {"delivery": "delivered_verified"},
                        })
                except Exception:
                    continue

        if self.headed:
            self._bring_to_front(ref.hwnd)
            if wrapper is not None:
                try:
                    wrapper.set_focus()
                except Exception:
                    pass
            elif ref.bounds is not None:
                import pyautogui

                pyautogui.FAILSAFE = True
                pyautogui.click(ref.bounds[0] + ref.bounds[2] // 2, ref.bounds[1] + ref.bounds[3] // 2)
            self._paste_unicode_safe(text)
            return self._ok("type", {"action": "type", "channel": "physical_keyboard"})

        raise AgentDesktopError(
            f"Control '{ref.name}' does not accept non-intrusive text input.",
            code="ACTION_NOT_SUPPORTED",
            suggestion="Enable 'Allow physical mouse/keyboard input' in Screen Agent settings to type into custom editors.",
            retry="none",
        )

    @staticmethod
    def _paste_unicode_safe(text: str) -> None:
        import pyautogui

        pyautogui.FAILSAFE = True
        if text.isascii() and "\n" not in text and len(text) <= 80:
            pyautogui.write(text, interval=0.01)
            return
        try:
            import pyperclip

            prev = pyperclip.paste()
            try:
                pyperclip.copy(text)
                time.sleep(0.05)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.05)
            finally:
                try:
                    pyperclip.copy(prev)
                except Exception:
                    pass
        except Exception:
            pyautogui.write(text, interval=0.01)

    def _press(self, args: tuple[str, ...]) -> CommandResult:
        pos = _positional_args(args, set())
        if not pos:
            raise AgentDesktopError("Missing key name.", code="INVALID_ARGS")
        parts = _normalize_key_parts(pos[0])
        if not parts:
            raise AgentDesktopError("Invalid key specification.", code="INVALID_ARGS")

        if self.headed:
            import pyautogui

            pyautogui.FAILSAFE = True
            if self._last_hwnd:
                self._bring_to_front(self._last_hwnd)
            if len(parts) > 1:
                pyautogui.hotkey(*parts)
            else:
                pyautogui.press(parts[0])
            return self._ok("press", {"action": "press", "key": "+".join(parts), "channel": "physical_keyboard"})

        # Non-intrusive single-key PostMessage for basic navigation keys.
        if len(parts) == 1 and parts[0] in _WIN32_VK and self._last_hwnd:
            try:
                import win32con
                import win32gui

                vk = _WIN32_VK[parts[0]]
                win32gui.PostMessage(self._last_hwnd, win32con.WM_KEYDOWN, vk, 0)
                win32gui.PostMessage(self._last_hwnd, win32con.WM_KEYUP, vk, 0)
                return self._ok("press", {"action": "press", "key": parts[0], "channel": "win32_postmessage"})
            except Exception:
                pass

        raise AgentDesktopError(
            f"Sending shortcut '{'+'.join(parts)}' requires physical keyboard input.",
            code="ACTION_NOT_SUPPORTED",
            suggestion="Enable 'Allow physical mouse/keyboard input' in Screen Agent settings.",
            retry="none",
        )

    def _scroll(self, args: tuple[str, ...]) -> CommandResult:
        direction = _parse_flag(args, "--direction", "down").strip().casefold()
        if direction not in {"up", "down", "left", "right"}:
            raise AgentDesktopError("Invalid scroll direction.", code="INVALID_ARGS")
        pos = _positional_args(args, {"--direction"})
        ref = self._get_ref(pos[0]) if pos else None
        if ref is not None:
            wrapper = self._find_wrapper(ref)
            if wrapper is not None:
                try:
                    iface = getattr(wrapper, "iface_scroll", None)
                    if iface is not None:
                        if direction == "up":
                            iface.Scroll(2, 1)
                        elif direction == "down":
                            iface.Scroll(2, 4)
                        elif direction == "left":
                            iface.Scroll(1, 2)
                        else:
                            iface.Scroll(4, 2)
                        return self._ok("scroll", {
                            "action": "scroll",
                            "direction": direction,
                            "channel": "uia_scroll",
                            "disposition": {"delivery": "delivered_verified"},
                        })
                except Exception:
                    pass

        if self.headed:
            import pyautogui

            pyautogui.FAILSAFE = True
            if self._last_hwnd:
                self._bring_to_front(self._last_hwnd)
            amount = 360
            if direction == "up":
                pyautogui.scroll(amount)
            elif direction == "down":
                pyautogui.scroll(-amount)
            elif direction == "left":
                pyautogui.hscroll(-amount)
            else:
                pyautogui.hscroll(amount)
            return self._ok("scroll", {"action": "scroll", "direction": direction, "channel": "physical_mouse"})

        raise AgentDesktopError(
            "Scrolling this control requires UIA ScrollPattern or headed input.",
            code="ACTION_NOT_SUPPORTED",
            suggestion="Enable 'Allow physical mouse/keyboard input' in Screen Agent settings.",
            retry="none",
        )

    def _launch(self, args: tuple[str, ...]) -> CommandResult:
        pos = _positional_args(args, set())
        if not pos:
            raise AgentDesktopError("Missing app name to launch.", code="INVALID_ARGS")
        raw_app = " ".join(pos).strip()
        allowed, reason = app_context_allowed(raw_app, raw_app, [], [])
        if not allowed:
            raise AgentDesktopError(reason, code="APP_BLOCKED", retry="none")
        if is_confidential_context(raw_app):
            raise AgentDesktopError(
                "Launching a security/credential tool requires explicit user action.",
                code="APP_BLOCKED",
                retry="none",
            )
        # 1. Auto-detect installed software across all drives / UWP / Start Menu.
        try:
            from core.app_registry import (
                find_running_window_for_app,
                launch_installed_app,
                resolve_installed_app,
            )

            match = resolve_installed_app(raw_app)
            if match is not None:
                allowed_m, reason_m = app_context_allowed(match.name, match.launch_target, [], [])
                if not allowed_m:
                    raise AgentDesktopError(reason_m, code="APP_BLOCKED", retry="none")
                if is_confidential_context(match.name):
                    raise AgentDesktopError(
                        "Launching a security/credential tool requires explicit user action.",
                        code="APP_BLOCKED",
                        retry="none",
                    )
                hwnd = find_running_window_for_app(match.name, match.process_hint)
                if hwnd:
                    self._bring_to_front(hwnd)
                    self._last_hwnd = hwnd
                    return self._ok("launch", {"app": match.name, "target": match.launch_target, "focused_existing": True})
                ok, msg = launch_installed_app(match)
                if ok:
                    return self._ok("launch", {"app": match.name, "target": match.launch_target, "kind": match.kind})
                raise AgentDesktopError(msg, code="LAUNCH_FAILED", retry="none")
        except AgentDesktopError:
            raise
        except Exception:
            pass

        # 2. Fall back to A.U.R.A.'s existing open_app normalization.
        target = raw_app
        try:
            from actions.open_app import _normalize

            target = _normalize(raw_app)
        except Exception:
            pass
        if any(ch in target for ch in (";", "&", "|", "`", "$", "\n", "\r")):
            raise AgentDesktopError("App name contains unsafe characters.", code="INVALID_ARGS", retry="none")
        try:
            if target.startswith(("http://", "https://", "ms-settings:")):
                os.startfile(target)  # noqa: S606
            else:
                subprocess.Popen(
                    [target],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    shell=False,
                    **_win_hide_kwargs(),
                )
        except FileNotFoundError:
            try:
                os.startfile(target)  # noqa: S606
            except Exception as exc:
                if self.headed:
                    try:
                        from core.app_registry import start_menu_search_fallback

                        ok, msg = start_menu_search_fallback(raw_app)
                        if ok:
                            return self._ok("launch", {"app": raw_app, "target": "start_menu_search", "note": msg})
                    except Exception:
                        pass
                raise AgentDesktopError(
                    f"Could not launch '{raw_app}' ({type(exc).__name__}).",
                    code="APP_NOT_FOUND",
                    retry="none",
                ) from exc
        except OSError as exc:
            raise AgentDesktopError(
                f"Could not launch '{raw_app}' ({type(exc).__name__}).",
                code="LAUNCH_FAILED",
                retry="none",
            ) from exc
        return self._ok("launch", {"app": raw_app, "target": target})

    def _focus_window(self, args: tuple[str, ...]) -> CommandResult:
        app_flag = _parse_flag(args, "--app")
        window_id = _parse_flag(args, "--window-id")
        hwnd = self._resolve_hwnd(window_id=window_id, app=app_flag)
        self._bring_to_front(hwnd)
        app_name, title = self._window_meta(hwnd)
        self._last_hwnd = hwnd
        self._last_app = app_name
        self._last_title = title
        return self._ok("focus-window", {"hwnd": hwnd, "app": app_name, "title": title})

    def _close_app(self, args: tuple[str, ...]) -> CommandResult:
        import win32con
        import win32gui

        pos = _positional_args(args, {"--window-id", "--app"})
        app_flag = _parse_flag(args, "--app") or (pos[0] if pos else "")
        window_id = _parse_flag(args, "--window-id")
        hwnd = self._resolve_hwnd(window_id=window_id, app=app_flag)
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        return self._ok("close-app", {"hwnd": hwnd, "requested": True})

    def _window_state(self, command: str, args: tuple[str, ...]) -> CommandResult:
        import win32con
        import win32gui

        hwnd = self._resolve_hwnd(
            window_id=_parse_flag(args, "--window-id"),
            app=_parse_flag(args, "--app"),
        )
        cmd_map = {
            "maximize": win32con.SW_MAXIMIZE,
            "minimize": win32con.SW_MINIMIZE,
            "restore": win32con.SW_RESTORE,
        }
        win32gui.ShowWindow(hwnd, cmd_map[command])
        return self._ok(command, {
            "hwnd": hwnd,
            "disposition": {"delivery": "delivered_verified"},
        })

    def _move_window(self, args: tuple[str, ...]) -> CommandResult:
        import win32gui

        hwnd = self._resolve_hwnd(
            window_id=_parse_flag(args, "--window-id"),
            app=_parse_flag(args, "--app"),
        )
        x = int(_parse_flag(args, "--x", "0"))
        y = int(_parse_flag(args, "--y", "0"))
        rect = win32gui.GetWindowRect(hwnd)
        w, h = max(100, rect[2] - rect[0]), max(100, rect[3] - rect[1])
        win32gui.MoveWindow(hwnd, x, y, w, h, True)
        return self._ok("move-window", {
            "hwnd": hwnd,
            "disposition": {"delivery": "delivered_verified"},
        })

    def _resize_window(self, args: tuple[str, ...]) -> CommandResult:
        import win32gui

        hwnd = self._resolve_hwnd(
            window_id=_parse_flag(args, "--window-id"),
            app=_parse_flag(args, "--app"),
        )
        w = max(200, int(_parse_flag(args, "--width", "800")))
        h = max(150, int(_parse_flag(args, "--height", "600")))
        rect = win32gui.GetWindowRect(hwnd)
        win32gui.MoveWindow(hwnd, rect[0], rect[1], w, h, True)
        return self._ok("resize-window", {
            "hwnd": hwnd,
            "disposition": {"delivery": "delivered_verified"},
        })

    def _clipboard_get(self) -> CommandResult:
        try:
            import pyperclip

            text = pyperclip.paste()
            return self._ok("clipboard-get", {"found": bool(text), "text": str(text or "")})
        except Exception as exc:
            raise AgentDesktopError(
                f"Could not read clipboard ({type(exc).__name__}).",
                code="CLIPBOARD_ERROR",
            ) from exc

    def _clipboard_set(self, args: tuple[str, ...]) -> CommandResult:
        text = args[0] if args else ""
        try:
            import pyperclip

            pyperclip.copy(str(text))
            return self._ok("clipboard-set", {"length": len(str(text))})
        except Exception as exc:
            raise AgentDesktopError(
                f"Could not write clipboard ({type(exc).__name__}).",
                code="CLIPBOARD_ERROR",
            ) from exc
