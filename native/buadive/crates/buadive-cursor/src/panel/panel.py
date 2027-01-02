# not Bend: upstream GTK/Cairo surface and scale notifications.
import os
import sys
import cairo
import gi
# not Bend: upstream GTK panel worker embedded by the Linux cursor backend.

gi.require_version("Gtk", "3.0")
layer = None
if os.getenv("WAYLAND_DISPLAY"):
    try:
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import GtkLayerShell as layer
    except (ValueError, ImportError):
        pass
    if "GNOME" in os.getenv("XDG_CURRENT_DESKTOP", "").upper() and os.getenv("DISPLAY"):
        os.environ["GDK_BACKEND"] = "x11"
from gi.repository import Gtk, Gdk, GLib


def notch_position():
    side, _, distance = os.getenv("BUADIVE_NOTCH_POSITION", "").partition(":")
    if side not in ("left", "right") or not distance.isdecimal():
        return None
    try:
        return side, int(distance)
    except ValueError:  # Python limits the length of integer strings.
        return None


def notch_left(width, w):
    if position is None:
        return (width - w) // 2
    # Keep the inner edge fixed as the panel expands, until it hits the screen edge.
    side, clearance = position
    if side == "left":
        return max(0, width // 2 - clearance - w)
    return max(0, min(width - w, (width + 1) // 2 + clearance))


notch = sys.argv[2] == "notch"
position = notch_position() if notch else None
over_bar = os.getenv("BUADIVE_NOTCH_OVER_BAR") == "1"
win = Gtk.Window(
    type=Gtk.WindowType.TOPLEVEL if layer and layer.is_supported() else Gtk.WindowType.POPUP
)
win.set_title(sys.argv[1])
win.set_decorated(False)
win.set_accept_focus(False)
win.set_keep_above(True)
win.set_skip_taskbar_hint(True)
win.set_app_paintable(True)
visual = win.get_screen().get_rgba_visual()
if visual:
    win.set_visual(visual)
if layer and layer.is_supported():
    layer.init_for_window(win)
    layer.set_namespace(win, "buadive")
    layer.set_layer(win, layer.Layer.OVERLAY)
    layer.set_anchor(win, layer.Edge.TOP, True)
    layer.set_anchor(win, layer.Edge.LEFT, not notch)
    if not notch:
        # Overlay coordinates are relative to the whole output, including
        # space reserved by desktop bars.
        layer.set_exclusive_zone(win, -1)
else:
    layer = None
surface = None
# GLib wakes us for bytes in the pipe, not bytes already prefetched into
# Python's buffer. Read exactly one message so a trailing hide always wakes us.
stream = sys.stdin.buffer.raw


def read_pixels(size):
    data = bytearray(size)
    remaining = memoryview(data)
    while remaining:
        n = stream.readinto(remaining)
        if not n:
            return None
        remaining = remaining[n:]
    return data


def draw(_, cr):
    cr.set_operator(cairo.OPERATOR_SOURCE)
    if surface:
        cr.set_source_surface(surface)
        cr.paint()
    return True


def frame(*_):
    global surface
    line = stream.readline()
    if not line:
        Gtk.main_quit()
        return False
    if line == b"hide\n":
        win.hide()
        return True
    x, y, w, h, opacity, *backing = line.split()
    x, y, w, h = map(int, (x, y, w, h))
    data = read_pixels(w * h * 4)
    if data is None:
        Gtk.main_quit()
        return False
    data[::4], data[2::4] = data[2::4], data[::4]
    surface = cairo.ImageSurface.create_for_data(data, cairo.FORMAT_ARGB32, w, h)
    # Frames queued before a monitor change still have their original scale.
    scale = int(backing[0]) if backing else 1
    surface.set_device_scale(scale, scale)
    w, h = (w + scale - 1) // scale, (h + scale - 1) // scale
    display = win.get_display()
    mon = display.get_primary_monitor() if notch else display.get_monitor_at_point(x, y)
    mon = mon or display.get_monitor(0)
    r = mon.get_geometry()
    bottom = notch and x == 1
    if layer:
        layer.set_monitor(win, mon)
        if not notch:
            layer.set_margin(win, layer.Edge.LEFT, x - r.x)
        if notch:
            if position is not None:
                layer.set_anchor(win, layer.Edge.LEFT, not bottom)
                layer.set_margin(win, layer.Edge.LEFT, 0 if bottom else notch_left(r.width, w))
            if over_bar:
                # Ignore existing reservations only at the top. Never reserve space.
                layer.set_exclusive_zone(win, 0 if bottom else -1)
            layer.set_anchor(win, layer.Edge.TOP, not bottom)
            layer.set_anchor(win, layer.Edge.BOTTOM, bottom)
            layer.set_margin(win, layer.Edge.BOTTOM, y if bottom else 0)
        layer.set_margin(win, layer.Edge.TOP, (0 if bottom else y) if notch else y - r.y)
    elif bottom:
        work = mon.get_workarea()
        win.move(r.x + (r.width - w) // 2, max(work.y, work.y + work.height - h - y))
    else:
        win.move(r.x + notch_left(r.width, w) if notch else x, r.y + y if notch else y)
    win.set_size_request(w, h)
    win.resize(w, h)
    win.set_opacity(float(opacity))
    win.show()
    if not notch:
        win.input_shape_combine_region(cairo.Region())
    win.queue_draw()
    return True


win.connect("draw", draw)
if notch:
    win.connect("notify::scale-factor", lambda widget, _: print("scale", widget.get_scale_factor()))
    print("scale", win.get_scale_factor())
    win.add_events(
        Gdk.EventMask.POINTER_MOTION_MASK
        | Gdk.EventMask.BUTTON_PRESS_MASK
        | Gdk.EventMask.BUTTON_RELEASE_MASK
        | Gdk.EventMask.LEAVE_NOTIFY_MASK
    )
    win.connect("motion-notify-event", lambda _, e: print("hover", int(e.x), int(e.y)))
    win.connect("leave-notify-event", lambda *_: print("leave"))
    def button_event(_, event):
        if event.type == Gdk.EventType.BUTTON_PRESS:
            if event.button == 3:
                print("mode")
            elif event.button == 1:
                print("down", int(event.x), int(event.y))
        elif event.type == Gdk.EventType.BUTTON_RELEASE and event.button == 1:
            print("up", int(event.x), int(event.y))

    win.connect("button-press-event", button_event)
    win.connect("button-release-event", button_event)
    win.connect("grab-broken-event", lambda *_: print("cancel"))
    if "X11" in type(win.get_display()).__name__:
        import ctypes as c

        lib = c.CDLL("libX11.so.6")
        lib.XOpenDisplay.restype = c.c_void_p
        xd = c.c_void_p(lib.XOpenDisplay(None))
        keys = (c.c_ubyte * 32)()
        down = False

        def check_escape():
            global down
            lib.XQueryKeymap(xd, keys)
            pressed = bool(keys[1] & 2)
            if pressed != down:
                print("escape" if pressed else "release")
                down = pressed
            return True

        if xd:
            GLib.timeout_add(40, check_escape)

GLib.io_add_watch(sys.stdin.fileno(), GLib.IO_IN | GLib.IO_HUP, frame)
Gtk.main()
