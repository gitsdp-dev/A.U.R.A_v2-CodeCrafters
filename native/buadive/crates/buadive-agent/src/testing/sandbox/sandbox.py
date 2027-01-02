import gi
import os
import json
import sys

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

window = Gtk.Window(title="BUADive Sandbox Target")
window.set_default_size(460, 220)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, border_width=12)
window.add(box)
query = Gtk.Entry()
query.get_accessible().set_name("Query")
submit = Gtk.Button(label="Submit Query")
turbo = Gtk.CheckButton(label="Enable Turbo")
counter = Gtk.Button(label="Increment Counter")
status = Gtk.Label()
state = dict(hwnd=(os.getpid() << 16) | 1, submitted_text="", counter=0)


def update(sender=None):
    state["query_text"] = query.get_text()
    state["turbo_enabled"] = turbo.get_active()
    if sender == submit:
        state["submitted_text"] = query.get_text()
    if sender == counter:
        state["counter"] += 1
    message = "Submitted " + state["submitted_text"] if state["submitted_text"] else "Ready"
    flag = "ON" if turbo.get_active() else "OFF"
    state["status_label"] = f"Status: {message} | Count: {state['counter']} | Turbo: {flag}"
    status.set_label(state["status_label"])
    with open(sys.argv[1] + ".tmp", "w") as file:
        json.dump(state, file)
    os.replace(sys.argv[1] + ".tmp", sys.argv[1])


for widget in (query, submit, turbo, counter, status):
    box.add(widget)
for button in (submit, counter, turbo):
    button.connect("clicked", update)
query.connect("changed", update)
window.connect("destroy", Gtk.main_quit)
window.show_all()
window.present()
update()
Gtk.main()
