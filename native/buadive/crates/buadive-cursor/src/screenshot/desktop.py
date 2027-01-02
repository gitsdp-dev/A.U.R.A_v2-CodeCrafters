"""One session for capture and input. Never send Wayland input via XWayland."""

import json
import os
import subprocess
import time
import uuid
import gi

gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, GLib

display = Gdk.Display.get_default()
if not display:
    raise RuntimeError("No desktop display")
wayland = "Wayland" in type(display).__name__
hypr = wayland and bool(os.getenv("HYPRLAND_INSTANCE_SIGNATURE"))
niri = wayland and bool(os.getenv("NIRI_SOCKET"))
direct = wayland and (hypr or niri or os.getenv("SWAYSOCK") or os.getenv("BUADIVE_WLR") == "1")
portal = None
xlib = None


def monitor(*point):
    mon = display.get_monitor_at_point(*point) if point else display.get_primary_monitor()
    r = (mon or display.get_monitor(0)).get_geometry()
    return r.x, r.y, r.width, r.height


class Portal:
    def __init__(self):
        import dbus
        from dbus.mainloop.glib import DBusGMainLoop

        DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SessionBus()
        desktop = self.bus.get_object(
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
        )
        self.remote = dbus.Interface(desktop, "org.freedesktop.portal.RemoteDesktop")
        cast = dbus.Interface(desktop, "org.freedesktop.portal.ScreenCast")
        self.session = dbus.ObjectPath(
            self.request(self.remote.CreateSession, session_handle_token="bua" + uuid.uuid4().hex)[
                "session_handle"
            ]
        )
        self.request(self.remote.SelectDevices, self.session, types=dbus.UInt32(3))
        self.request(cast.SelectSources, self.session, types=dbus.UInt32(1), multiple=False)
        response = self.request(self.remote.Start, self.session, "")
        self.devices = response.get("devices", 0)
        self.node, props = response["streams"][0]
        self.rect = (*props.get("position", (0, 0)), *props.get("size", monitor()[2:]))
        self.fd = cast.OpenPipeWireRemote(self.session, {}).take()
        gi.require_version("Gst", "1.0")
        gi.require_version("GstApp", "1.0")
        from gi.repository import Gst, GstApp  # noqa: F401

        Gst.init(None)
        self.gst = Gst
        self.pipe = Gst.parse_launch(
            f"pipewiresrc fd={self.fd} path={int(self.node)} "
            "! videoconvert ! video/x-raw,format=RGBA "
            "! appsink name=frames sync=false max-buffers=1 drop=true"
        )
        self.sink = self.pipe.get_by_name("frames")
        self.pipe.set_state(Gst.State.PLAYING)
        self.last = None

    def close(self):
        import dbus
        from gi.repository import Gst

        self.pipe.set_state(Gst.State.NULL)
        os.close(self.fd)
        obj = self.bus.get_object("org.freedesktop.portal.Desktop", self.session)
        dbus.Interface(obj, "org.freedesktop.portal.Session").Close()

    def request(self, method, *args, **options):
        token = "bua" + uuid.uuid4().hex
        sender = self.bus.get_unique_name()[1:].replace(".", "_")
        path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        loop = GLib.MainLoop()
        reply = []

        def done(code, result):
            if not code:
                reply.append(result)
            loop.quit()

        signal = self.bus.add_signal_receiver(
            done,
            "Response",
            "org.freedesktop.portal.Request",
            bus_name="org.freedesktop.portal.Desktop",
            path=path,
        )
        try:
            method(*args, dict(options, handle_token=token))
            loop.run()
        finally:
            signal.remove()
        if not reply:
            raise PermissionError("Desktop sharing was declined")
        return reply[0]

    def frame(self):
        sample = self.sink.try_pull_sample(3_000_000_000 if self.last is None else 50_000_000)
        if not sample:
            if self.last is None or self.sink.is_eos():
                raise RuntimeError("No PipeWire frame. Check screen sharing and GStreamer.")
            return self.last
        caps = sample.get_caps().get_structure(0)
        w, h = caps.get_value("width"), caps.get_value("height")
        buf = sample.get_buffer()
        captured_ns = self.frame_time(sample, buf.pts)
        raw = GLib.Bytes.new(buf.extract_dup(0, buf.get_size()))
        img = GdkPixbuf.Pixbuf.new_from_bytes(
            raw, GdkPixbuf.Colorspace.RGB, True, 8, w, h, buf.get_size() // h
        )
        self.last = (img, captured_ns)
        return self.last

    def frame_time(self, sample, pts):
        gst = self.gst
        clock = self.pipe.get_clock()
        segment = sample.get_segment()
        if clock and segment and pts != gst.CLOCK_TIME_NONE:
            running = segment.to_running_time(gst.Format.TIME, pts)
            if running != gst.CLOCK_TIME_NONE:
                age = max(0, clock.get_time() - self.pipe.get_base_time() - running)
                return max(0, time.monotonic_ns() - age)
        # Some streams omit PTS. Remember when we first received this sample.
        return time.monotonic_ns()

    def event(self, op, a, b):
        if not self.devices & (1 if op == "key" else 2):
            raise PermissionError("Input device was not shared")
        common = (self.session, {})
        if op == "move":
            x, y, w, h = self.rect
            if not (x <= a < x + w and y <= b < y + h):
                raise ValueError("Point outside shared display")
            self.remote.NotifyPointerMotionAbsolute(*common, self.node, a - x, b - y)
        elif op == "relative":
            self.remote.NotifyPointerMotion(*common, a, b)
        elif op == "button":
            self.remote.NotifyPointerButton(*common, {1: 272, 2: 274, 3: 273}[a], int(b))
        elif op == "scroll":
            self.remote.NotifyPointerAxisDiscrete(*common, a, b)
        elif op == "key":
            self.remote.NotifyKeyboardKeycode(*common, a, int(b))


def capture(x, y, w, h, ow, oh):
    captured_ns = None
    if direct:
        data = subprocess.check_output(
            ["grim", "-l", "0", "-s", "1", "-g", f"{x},{y} {w}x{h}", "-"], timeout=5
        )
        loader = GdkPixbuf.PixbufLoader.new_with_type("png")
        loader.write(data)
        loader.close()
        img = loader.get_pixbuf()
    elif wayland:
        img, captured_ns = portal.frame()
        l, t, sw, sh = portal.rect
        sx, sy = img.get_width() / sw, img.get_height() / sh
        if x < l or y < t or x + w > l + sw or y + h > t + sh:
            raise ValueError("Capture outside shared display")
        img = img.new_subpixbuf(
            round((x - l) * sx),
            round((y - t) * sy),
            round((x + w - l) * sx) - round((x - l) * sx),
            round((y + h - t) * sy) - round((y - t) * sy),
        )
    else:
        img = Gdk.pixbuf_get_from_window(Gdk.get_default_root_window(), x, y, w, h)
    if not img:
        raise RuntimeError("Capture failed")
    if img.get_width() != ow or img.get_height() != oh:
        img = img.scale_simple(ow, oh, GdkPixbuf.InterpType.BILINEAR)
    if not img.get_has_alpha():
        img = img.add_alpha(False, 0, 0, 0)
    elif img.get_rowstride() != ow * 4:
        # A native-size PipeWire crop retains the parent stride, even with
        # scale_simple at 1:1. Copy only its visible pixels into packed rows.
        packed = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, ow, oh)
        img.copy_area(0, 0, ow, oh, packed, 0, 0)
        img = packed
    data = img.get_pixels()
    if len(data) != ow * oh * 4:
        raise RuntimeError("Unexpected frame stride")
    return captured_ns, data


def xtest(op, a, b):
    global xlib, xtst, xd
    if not xlib:
        import ctypes as c

        xlib = c.CDLL("libX11.so.6")
        xtst = c.CDLL("libXtst.so.6")
        xlib.XOpenDisplay.restype = c.c_void_p
        xd = c.c_void_p(xlib.XOpenDisplay(None))
        if not xd:
            raise RuntimeError("X11 display unavailable")
    if op == "move":
        scale = Gdk.get_default_root_window().get_scale_factor()
        ok = xtst.XTestFakeMotionEvent(xd, -1, a * scale, b * scale, 0)
    elif op == "relative":
        ok = xtst.XTestFakeRelativeMotionEvent(xd, a, b, 0)
    elif op == "button":
        ok = xtst.XTestFakeButtonEvent(xd, a, int(b), 0)
    elif op == "key":
        ok = xtst.XTestFakeKeyEvent(xd, a + 8, int(b), 0)
    elif op == "scroll":
        for _ in range(abs(b)):
            xtest("button", 4 + 2 * a + int(b > 0), True)
            xtest("button", 4 + 2 * a + int(b > 0), False)
        return
    if not ok:
        raise RuntimeError("XTest input failed")
    xlib.XSync(xd, 0)


def keycodes(parts):
    aliases = {
        "ctrl": "Control_L",
        "control": "Control_L",
        "shift": "Shift_L",
        "alt": "Alt_L",
        "win": "Super_L",
        "meta": "Super_L",
        "super": "Super_L",
        "cmd": "Super_L",
        "esc": "Escape",
        "escape": "Escape",
        "enter": "Return",
        "return": "Return",
        "backspace": "BackSpace",
        "del": "Delete",
        "pageup": "Page_Up",
        "pgup": "Page_Up",
        "pagedown": "Page_Down",
        "pgdn": "Page_Down",
        "space": "space",
        "volumeup": "AudioRaiseVolume",
        "volumedown": "AudioLowerVolume",
        "mute": "AudioMute",
        "playpause": "AudioPlay",
    }
    result = []
    for part in parts:
        name = aliases.get(part, part.capitalize())
        sym = Gdk.unicode_to_keyval(ord(part)) if len(part) == 1 else Gdk.keyval_from_name(name)
        ok, entries = Gdk.Keymap.get_for_display(display).get_entries_for_keyval(sym)
        if not ok:
            raise ValueError(f"Unknown key {part}")
        entry = entries[0]
        if entry.level == 1 and 42 not in result:
            result.append(42)
        result.append(entry.keycode - 8)
    return result


def dispatch(op, *args):
    global portal
    if op == "layout":
        screens = [display.get_monitor(i).get_geometry() for i in range(display.get_n_monitors())]
        left, top = min(m.x for m in screens), min(m.y for m in screens)
        return (
            left,
            top,
            max(m.x + m.width for m in screens) - left,
            max(m.y + m.height for m in screens) - top,
        )
    if op == "keys":
        return keycodes(args[0])
    if op == "position":
        if hypr:
            p = json.loads(subprocess.check_output(["hyprctl", "-j", "cursorpos"], timeout=2))
            return p["x"], p["y"]
        if wayland:
            return None
        return display.get_default_seat().get_pointer().get_position()[1:]
    if op == "monitor":
        return portal.rect if portal else monitor(*args)
    if wayland and not direct and portal is None:
        portal = Portal()
    if op == "capture":
        try:
            return capture(*args)
        except RuntimeError:
            if portal:
                portal.close()
                portal = None
            raise
    if direct:
        raise RuntimeError("Use the compositor virtual input protocols")
    if wayland:
        return portal.event(op, *args)
    return xtest(op, *args)
