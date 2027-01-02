"""One independent contact, on a foreground Hyprland surface. No mouse axis or mouse button."""

import ctypes as c
import json
import os
import re
import socket
import subprocess
import time

# Linux input-event-codes.h. A direct type-B touchscreen, with only slot zero in use.
EV_KEY, EV_ABS, BTN_TOUCH = 1, 3, 330
ABS_X, ABS_Y, SLOT, MT_X, MT_Y, TRACKING_ID = 0, 1, 47, 53, 54, 57
MAX = 65535
NAME = f"buadive-touch-{os.getpid()}"


class Touch:
    def __init__(self):
        self.lib = lib = c.CDLL("libevdev.so.2")
        self.device = c.c_void_p()
        self.contact = 0
        lib.libevdev_new.restype = c.c_void_p
        dev = c.c_void_p(lib.libevdev_new())
        if not dev:
            raise RuntimeError("Cannot create touch descriptor")
        try:
            lib.libevdev_set_name(dev, NAME.encode())
            self.check(lib.libevdev_enable_property(dev, 1))  # INPUT_PROP_DIRECT
            self.check(lib.libevdev_enable_event_code(dev, EV_KEY, BTN_TOUCH, None))
            for axis, maximum in [
                (ABS_X, MAX),
                (ABS_Y, MAX),
                (SLOT, 1),
                (MT_X, MAX),
                (MT_Y, MAX),
                (TRACKING_ID, MAX),
            ]:
                # input_absinfo: value, minimum, maximum, fuzz, flat, resolution.
                info = (c.c_int * 6)(0, 0, maximum, 0, 0, 0)
                self.check(lib.libevdev_enable_event_code(dev, EV_ABS, axis, info))
            self.check(
                lib.libevdev_uinput_create_from_device(dev, -2, c.byref(self.device))
            )
        finally:
            lib.libevdev_free(dev)

    @staticmethod
    def check(rc):
        if rc < 0:
            raise OSError(-rc, os.strerror(-rc))

    def close(self):
        if self.device:
            self.lib.libevdev_uinput_destroy(self.device)
            self.device = None

    def send(self, kind, code, value):
        self.check(self.lib.libevdev_uinput_write_event(self.device, kind, code, value))

    def tap(self, x, y, duration=0.025):
        self.contact = self.contact % MAX + 1
        try:
            self.send(EV_KEY, BTN_TOUCH, 1)
            self.send(EV_ABS, SLOT, 0)
            self.send(EV_ABS, TRACKING_ID, self.contact)
            for code, value in [(MT_X, x), (MT_Y, y), (ABS_X, x), (ABS_Y, y)]:
                self.send(EV_ABS, code, value)
            self.send(0, 0, 0)
            time.sleep(duration)
        finally:
            self.send(EV_KEY, BTN_TOUCH, 0)
            self.send(EV_ABS, TRACKING_ID, -1)
            self.send(0, 0, 0)


def hypr(*args):
    # These are all read-only compositor queries. Use the same local JSON
    # protocol as hyprctl, avoiding a subprocess for each individual check.
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    instance = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if os.path.isabs(runtime) and instance and "/" not in instance:
        path = os.path.join(runtime, "hypr", instance, ".socket.sock")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(0.15)
                conn.connect(path)
                conn.sendall(("j/" + " ".join(args)).encode())
                with conn.makefile("rb") as stream:
                    return json.loads(stream.read(4 << 20))
        except (OSError, ValueError):
            pass
    return json.loads(subprocess.check_output(["hyprctl", "-j", *args], timeout=0.6))


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def inside(x, y, left, top, width, height):
    return left <= x < left + width and top <= y < top + height


def game_score(title):
    match = re.fullmatch(r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+) cookies? - (Cookie Clicker(?: [—-] .+)?)", title)
    require(match is not None, "Missing game score")
    return int(match[1].replace(",", "")), match[2]


def target(win, hwnd, title, bounds, x, y, score_address=None):
    require(
        win
        and win.get("mapped")
        and not win.get("hidden")
        and win.get("visible", True)
        and win.get("acceptsInput", True)
        and win.get("xwayland") is False,
        "Touch needs a visible native Wayland window",
    )
    same = -int(win["address"], 16) == hwnd if hwnd < 0 else win["pid"] == hwnd >> 16
    title_matches = win["title"] == title
    if score_address is not None:
        # Only the opt-in game loop can accept an increasing counter. Keep the
        # exact title (including the browser suffix) for all ordinary taps.
        before, suffix = game_score(title)
        after, live_suffix = game_score(win["title"])
        title_matches = (not score_address or score_address == win["address"]) and (
            after >= before and suffix == live_suffix
        )
    require(
        same
        and title_matches
        and win["at"] + win["size"] == bounds
        and inside(x, y, *bounds),
        "Target changed before tap. Refresh the window.",
    )
    return win["address"]


def position(win, monitors, clients, layers, output, x, y):
    (mon,) = [m for m in monitors if m["focused"] and m["id"] == win["monitor"]]
    require(
        output in ("", "[[Auto]]", mon["name"])
        and mon["transform"] == 0
        and mon.get("dpmsStatus", True)
        and not mon.get("disabled"),
        "Touch output is not the active unrotated display",
    )
    # Hyprland routes unbound direct touch to its focused monitor. Output mode
    # size is in physical pixels; activewindow and screenshots are logical.
    w, h = (round(mon[k] / mon["scale"]) for k in ("width", "height"))
    dx, dy = x - mon["x"], y - mon["y"]
    require(0 <= dx < w and 0 <= dy < h, "Tap outside active display")
    for other in clients:
        if (
            other["address"] != win["address"]
            and other.get("visible", other.get("mapped"))
            and not other.get("hidden")
            and (other["floating"] or other.get("pinned"))
            and inside(x, y, *other["at"], *other["size"])
        ):
            raise RuntimeError("Another window overlaps the tap")
    levels = layers[mon["name"]]["levels"]
    for level in ("2", "3"):
        for layer in levels.get(level, []):
            if (
                layer["namespace"] != "buadive"
                and layer.get("alpha", 1) > 0
                and inside(x, y, *(layer[k] for k in ("x", "y", "w", "h")))
            ):
                raise RuntimeError("An overlay covers the tap")
    return round(MAX * (dx + 0.5) / w), round(MAX * (dy + 0.5) / h)


device = None
pending = None


def session():
    info = subprocess.check_output(
        [
            "loginctl",
            "show-session",
            "auto",
            "-p",
            "User",
            "-p",
            "Seat",
            "-p",
            "Type",
            "-p",
            "Active",
            "-p",
            "LockedHint",
        ],
        text=True,
        timeout=0.6,
    )
    require(
        {
            "Active=yes",
            "LockedHint=no",
            "Seat=seat0",
            "Type=wayland",
            f"User={os.getuid()}",
        }.issubset(info.splitlines()),
        "No active unlocked Wayland seat",
    )


def dispatch(op, *args):
    global device, pending
    queued, pending = pending, None
    if op == "tap":
        require(queued is not None, "Tap expired")
        ticket, address, point, coords = queued
        require(
            args == (ticket,)
            and target(hypr("activewindow"), *point) == address
            and time.monotonic_ns() - ticket < 120_000_000,
            "Stale touch target",
        )
        try:
            if len(point) == 6 and point[-1]:
                device.tap(*coords, duration=0.014)
            else:
                device.tap(*coords)
        except Exception:
            device.close()
            device = None
            raise
        return
    require(
        op == "prepare"
        and os.getenv("HYPRLAND_INSTANCE_SIGNATURE")
        and os.getenv("WAYLAND_DISPLAY"),
        "Independent tap requires Hyprland",
    )
    if len(args) == 7:
        # Score checks are read-only. Neither create a device nor issue a
        # ticket until a fresh contact is due. A live target is still required.
        args, waiting = args[:-1], args[-1]
        if waiting is not None:
            win = hypr("activewindow")
            address = target(win, *args)
            score, _ = game_score(win["title"])
            require(score >= waiting, "Game score decreased")
            if score == waiting:
                return 0, address, score
    session()
    first = target(hypr("activewindow"), *args)
    if device is None:
        device = Touch()
    try:
        until = time.monotonic() + 1.3
        while not any(t["name"] == NAME for t in hypr("devices")["touch"]):
            require(
                time.monotonic() < until,
                "Hyprland did not attach the independent touchscreen",
            )
            time.sleep(0.04)
        require(
            hypr("getoption", "input:touchdevice:transform")["int"] in (-1, 0),
            "Custom touchscreen rotation",
        )
        output = hypr("getoption", "input:touchdevice:output")["str"]
        win = hypr("activewindow")
        address = target(win, *args)
        require(first == address, "Window changed during touch preparation")
        coords = position(
            win, hypr("monitors"), hypr("clients"), hypr("layers"), output, *args[3:5]
        )
        session()
        # The Rust executor checks Stop and the approval state between the two
        # phases. Never queue a delayed input when the caller has gone away.
        if len(args) == 6:
            # Bind the commit to this sample too, so a reset or tab change
            # between the frame check and contact cannot lower the score.
            score, _ = game_score(win["title"])
            args = (args[0], win["title"], *args[2:])
            pending = time.monotonic_ns(), address, args, coords
            return pending[0], address, score
        pending = time.monotonic_ns(), address, args, coords
        return pending[0]
    except Exception:
        device.close()
        device = None
        raise
