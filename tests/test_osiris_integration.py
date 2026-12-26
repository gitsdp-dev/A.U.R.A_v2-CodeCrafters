"""Unit and QtWebEngine integration tests for Universal OSIRIS Control."""
from __future__ import annotations

import os
import pathlib
import sys
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from google.genai import types
from PyQt6.QtCore import QUrl
from PyQt6.QtWebEngineCore import QWebEngineProfile
from PyQt6.QtWidgets import QApplication, QMainWindow

from actions.earth_control import TOOL as EARTH_CONTROL_TOOL, earth_control
from actions.earth_inspect import TOOL as EARTH_INSPECT_TOOL, earth_inspect
from core.action_loader import discover_actions
from earth.earth_services import is_ambiguous_candidates
from earth.earth_widget import EarthWidget
from earth.osiris_bridge import OsirisBridge
from earth.osiris_capabilities import (
    CapabilityStatus,
    OsirisCapabilityManager,
    is_trusted_osiris_url,
)
from earth.osiris_commands import (
    OsirisCommandManager,
    ParsedMapCommand,
    parse_natural_command,
)
from earth.osiris_context import NavigationEntry, OsirisContextManager
from memory import config_manager

_APP = QApplication.instance() or QApplication(sys.argv or ["pytest"])

_MOCK_OSIRIS_HTML = r"""
<!doctype html>
<html>
<head><title>OSIRIS — Open Source Intelligence Platform</title></head>
<body>
  <div role="region" aria-label="Map" style="width:1280px;height:800px;position:relative;">
    <canvas id="mapcanvas" width="800" height="600" style="width:800px;height:600px;display:block;"></canvas>
  </div>
  <div id="status">STATUS: LIVE · V5.0</div>
  <div id="scale">20 km</div>
  <div id="zoom-readout">ZOOM · 8.0</div>

  <button id="zoom-in" aria-label="Zoom in" title="Zoom in — hold to keep going">+</button>
  <button id="zoom-out" aria-label="Zoom out" title="Zoom out — hold to keep going">-</button>
  <button id="btn-3d" aria-label="3D Globe" title="3D Globe" aria-pressed="true">3D</button>
  <button id="btn-2d" aria-label="2D Map" title="2D Map" aria-pressed="false">2D</button>
  <button id="btn-map" aria-label="Night Mode" title="Night Mode" aria-pressed="true">MAP</button>
  <button id="btn-sat" aria-label="Satellite View" title="Satellite View" aria-pressed="false">SAT</button>
  <button id="layer-weather" aria-expanded="false">WEATHER</button>
  <button id="layer-maritime" aria-label="MARITIME — 2 active" aria-expanded="false">MARITIME</button>
  <button id="tool-terrain" aria-expanded="false">Terrain</button>
  <button id="tool-directions" aria-expanded="false">Directions</button>
  <button id="search-btn" aria-expanded="false">Search</button>
  <button id="disabled-btn" aria-label="Disabled Tool" disabled>Disabled</button>

  <div id="search-modal" style="display:none;">
    <input id="search-input" role="combobox" aria-label="Search places"
           placeholder="Search places, addresses or coordinates" />
    <button id="search-clear" aria-label="Clear the search">Clear</button>
    <div id="listbox" role="listbox" aria-label="Places found" style="display:none;"></div>
  </div>

  <script>
    window._lastSearchValue = "";
    let zoomVal = 8.0;
    const scaleEl = document.getElementById("scale");
    const zoomEl = document.getElementById("zoom-readout");
    document.getElementById("zoom-in").addEventListener("click", () => {
      zoomVal += 1.0;
      zoomEl.textContent = "ZOOM · " + zoomVal.toFixed(1);
      scaleEl.textContent = Math.max(1, Math.round(20 / (zoomVal - 6))) + " km";
    });
    document.getElementById("zoom-out").addEventListener("click", () => {
      zoomVal = Math.max(1.0, zoomVal - 1.0);
      zoomEl.textContent = "ZOOM · " + zoomVal.toFixed(1);
      scaleEl.textContent = Math.round(20 + (8 - zoomVal) * 15) + " km";
    });
    document.getElementById("btn-3d").addEventListener("click", () => {
      document.getElementById("btn-3d").setAttribute("aria-pressed", "true");
      document.getElementById("btn-2d").setAttribute("aria-pressed", "false");
    });
    document.getElementById("btn-2d").addEventListener("click", () => {
      document.getElementById("btn-2d").setAttribute("aria-pressed", "true");
      document.getElementById("btn-3d").setAttribute("aria-pressed", "false");
    });
    document.getElementById("btn-map").addEventListener("click", () => {
      document.getElementById("btn-map").setAttribute("aria-pressed", "true");
      document.getElementById("btn-sat").setAttribute("aria-pressed", "false");
    });
    document.getElementById("btn-sat").addEventListener("click", () => {
      document.getElementById("btn-sat").setAttribute("aria-pressed", "true");
      document.getElementById("btn-map").setAttribute("aria-pressed", "false");
    });
    for (const id of ["layer-weather", "layer-maritime", "tool-terrain", "tool-directions"]) {
      const btn = document.getElementById(id);
      btn.addEventListener("click", () => {
        const cur = btn.getAttribute("aria-expanded") === "true";
        btn.setAttribute("aria-expanded", cur ? "false" : "true");
      });
    }
    const modal = document.getElementById("search-modal");
    const input = document.getElementById("search-input");
    const lb = document.getElementById("listbox");
    document.getElementById("search-btn").addEventListener("click", () => {
      modal.style.display = "block";
      document.getElementById("search-btn").setAttribute("aria-expanded", "true");
    });
    document.getElementById("search-clear").addEventListener("click", () => {
      input.value = "";
      lb.innerHTML = "";
      lb.style.display = "none";
    });
    input.addEventListener("input", () => {
      const q = input.value.trim();
      window._lastSearchValue = q;
      lb.innerHTML = "";
      if (!q) {
        lb.style.display = "none";
        return;
      }
      const items = [
        q + " — Primary Match",
        "London — Westminster, England, United Kingdom",
        "Paris — Ile-de-France, France",
        "Springfield — Illinois, United States",
      ];
      for (const label of items) {
        const opt = document.createElement("div");
        opt.setAttribute("role", "option");
        opt.textContent = label;
        opt.addEventListener("click", () => {
          modal.style.display = "none";
          lb.style.display = "none";
          document.getElementById("search-btn").setAttribute("aria-expanded", "false");
          scaleEl.textContent = "1 km";
          zoomEl.textContent = "ZOOM · 13.0";
        });
        lb.appendChild(opt);
      }
      lb.style.display = "block";
    });
  </script>
</body>
</html>
"""


def _pump_until(predicate, timeout_s: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _APP.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _run_in_worker(fn, timeout_s: float = 10.0):
    box: dict = {}

    def _target():
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    th = threading.Thread(target=_target, daemon=True)
    th.start()
    assert _pump_until(lambda: not th.is_alive(), timeout_s=timeout_s)
    th.join(timeout=0.5)
    if "error" in box:
        raise box["error"]
    return box["result"]


def _make_mock_earth_widget(monkeypatch, html: str = _MOCK_OSIRIS_HTML, url: str = "https://osirisai.live/"):
    main = QMainWindow()
    monkeypatch.setattr(
        EarthWidget,
        "_create_profile",
        lambda self: QWebEngineProfile(self),
    )
    widget = EarthWidget(main)
    widget._started = True
    widget._check_http_status = lambda: widget._overlay.hide()
    widget._probe_webgl = lambda: None
    widget._load_site = lambda: None

    orig_accept = widget._page.acceptNavigationRequest

    def _allow_data(target_url, navigation_type, is_main_frame):
        if target_url.scheme().lower() == "data":
            return True
        return orig_accept(target_url, navigation_type, is_main_frame)

    widget._page.acceptNavigationRequest = _allow_data
    main.show()
    widget.show()
    widget._view.setHtml(html, QUrl(url))
    assert _pump_until(lambda: widget._loaded_once and not widget._overlay.isVisible())
    widget._page.acceptNavigationRequest = orig_accept
    return main, widget


def _cleanup(main: QMainWindow, widget: EarthWidget) -> None:
    if widget._osiris_bridge is not None:
        widget._osiris_bridge.shutdown()
    widget._retry_timer.stop()
    widget.close()
    main.close()
    _APP.processEvents()


def test_origin_trust_and_invalid_payload_handling():
    assert is_trusted_osiris_url("https://osirisai.live/")
    assert is_trusted_osiris_url("https://osirisai.live/?layers=maritime")
    assert is_trusted_osiris_url("https://sub.osirisai.live/")
    assert not is_trusted_osiris_url("http://osirisai.live/")
    assert not is_trusted_osiris_url("https://osirisai.live.evil.com/")
    assert not is_trusted_osiris_url("https://notosirisai.live/")
    assert not is_trusted_osiris_url("javascript:alert(1)")
    assert not is_trusted_osiris_url("")

    mgr = OsirisCapabilityManager()
    snap = mgr.update_from_probe({"error": "boom"})
    assert not snap.origin_trusted
    assert snap.capabilities["zoom_in"].status == CapabilityStatus.TEMPORARILY_INACCESSIBLE

    snap2 = mgr.update_from_probe({"url": "https://evil.example/", "controls": [{"tag": "button", "ariaLabel": "Zoom in"}]})
    assert not snap2.origin_trusted
    assert snap2.capabilities["zoom_in"].status == CapabilityStatus.UNAVAILABLE


def test_natural_language_parsing_and_typo_tolerance():
    for phrase in (
        "Take me to London.",
        "Can you show me London?",
        "I want to see London.",
        "Let's explore London.",
        "Navigate to London, please.",
        "Where is London?",
        "Find London on the map.",
    ):
        parsed = parse_natural_command(phrase)
        assert parsed is not None
        assert parsed.command == "navigate"
        assert parsed.destination == "London", f"Failed for {phrase!r}: {parsed}"

    assert parse_natural_command("zom in slightly").command == "zoom_in"
    assert parse_natural_command("zom in slightly").steps == 1
    assert parse_natural_command("zoom out significantly").command == "zoom_out"
    assert parse_natural_command("zoom out significantly").steps == 3
    assert parse_natural_command("show sattelite view").mode == "satellite"
    assert parse_natural_command("switch to 2d map").projection == "2d"
    assert parse_natural_command("go back to previous location").command == "history_back"
    assert parse_natural_command("repeat last navigation").command == "history_repeat"
    assert parse_natural_command("make it fullscreen").command == "fullscreen"


def test_destination_ambiguity_and_resolution():
    springfields = [
        {"name": "Springfield", "display_name": "Springfield, Illinois, United States", "admin1": "Illinois", "country": "United States", "latitude": 39.78, "longitude": -89.65, "population": 114394, "feature_code": "PPLA"},
        {"name": "Springfield", "display_name": "Springfield, Missouri, United States", "admin1": "Missouri", "country": "United States", "latitude": 37.21, "longitude": -93.29, "population": 169176, "feature_code": "PPLA2"},
        {"name": "Springfield", "display_name": "Springfield, Massachusetts, United States", "admin1": "Massachusetts", "country": "United States", "latitude": 42.10, "longitude": -72.59, "population": 155929, "feature_code": "PPLA2"},
    ]
    ambiguous, choices = is_ambiguous_candidates("Springfield", springfields)
    assert ambiguous is True
    assert len(choices) == 3

    ambiguous_qualified, _ = is_ambiguous_candidates("Springfield, Illinois", springfields)
    assert ambiguous_qualified is False

    londons = [
        {"name": "London", "display_name": "London, England, United Kingdom", "admin1": "England", "country": "United Kingdom", "latitude": 51.50, "longitude": -0.12, "population": 8961989, "feature_code": "PPLC"},
        {"name": "London", "display_name": "London, Ontario, Canada", "admin1": "Ontario", "country": "Canada", "latitude": 42.98, "longitude": -81.24, "population": 422324, "feature_code": "PPL"},
    ]
    ambiguous_london, _ = is_ambiguous_candidates("London", londons)
    assert ambiguous_london is False

    ctx = OsirisContextManager()
    mgr = OsirisCommandManager(context_manager=ctx, geocoder=lambda q, count=5: springfields if q == "Springfield" else [])

    class _FakeBridge:
        def __init__(self):
            self.nav_calls = []

        def configure(self, **_kw):
            pass

        def navigate_to(self, query, preferred_hint=""):
            self.nav_calls.append(query)
            from earth.osiris_bridge import BridgeResult
            return BridgeResult(
                True, "verified", f"OSIRIS navigated to {query}.",
                verified=True, verification_method="search_closed_and_readout_changed",
                data={"selected": query, "scale_text": "2 km"},
            )

    bridge = _FakeBridge()
    prompt = mgr.execute(ParsedMapCommand(command="navigate", destination="Springfield"), bridge, session_id="s1")
    assert "Which Springfield" in prompt
    assert bridge.nav_calls == []

    resolved = mgr.execute(ParsedMapCommand(command="navigate", destination="Illinois"), bridge, session_id="s1")
    assert "Springfield, Illinois, United States" in resolved
    assert bridge.nav_calls == ["Springfield, Illinois, United States"]


def test_session_context_isolation_and_history():
    ctx = OsirisContextManager(retention_seconds=120)
    mem_calls = []
    mem = SimpleNamespace(set_last_search=lambda query, response: mem_calls.append((query, response)))

    ctx.record_navigation(NavigationEntry(query="Paris", resolved_name="Paris, France", latitude=48.85, longitude=2.35), session_id="user_a", session_memory=mem)
    ctx.record_navigation(NavigationEntry(query="Rome", resolved_name="Rome, Italy", latitude=41.90, longitude=12.49), session_id="user_a")

    assert ctx.get_current_destination("user_a").resolved_name == "Rome, Italy"
    assert ctx.get_previous_destination("user_a").resolved_name == "Paris, France"
    assert ctx.get_current_destination("user_b") is None
    assert len(ctx.get_history("user_a")) == 2
    assert mem_calls and "Paris, France" in mem_calls[0][1]


def test_live_bridge_discovery_navigation_zoom_modes_layers_and_injection_safety(monkeypatch):
    main, widget = _make_mock_earth_widget(monkeypatch)
    try:
        bridge = widget.get_osiris_bridge()
        bridge._duplicate_window_seconds = 0.0

        # Capability discovery
        res, snap = _run_in_worker(lambda: bridge.refresh_capabilities(force=True))
        assert res.ok and snap.origin_trusted and snap.has_canvas
        assert snap.status_text == "STATUS: LIVE · V5.0"
        assert snap.scale_text == "20 km"
        assert snap.active_mode == "standard"
        assert snap.active_projection == "3d"
        assert snap.capabilities["zoom_in"].status == CapabilityStatus.VERIFIED
        assert snap.capabilities["mode_satellite"].status == CapabilityStatus.VERIFIED
        assert snap.capabilities["fullscreen"].status == CapabilityStatus.UNAVAILABLE
        assert snap.capabilities["tool:disabled_tool"].status == CapabilityStatus.TEMPORARILY_INACCESSIBLE

        # Navigation (opens search, fills combobox, selects listbox suggestion, verifies close + scale change)
        nav_res = _run_in_worker(lambda: bridge.navigate_to("London", preferred_hint="United Kingdom"))
        assert nav_res.ok and nav_res.verified
        assert "London" in nav_res.data["selected"]
        assert nav_res.data["scale_text"] == "1 km"

        # Zoom out and verify readout change
        zoom_res = _run_in_worker(lambda: bridge.zoom("out", steps=2))
        assert zoom_res.ok and zoom_res.verified
        assert zoom_res.data["readout_changed"] is True

        # Switch map style to satellite and verify aria-pressed
        sat_res = _run_in_worker(lambda: bridge.set_mode("satellite"))
        assert sat_res.ok and sat_res.verified

        # Terrain is exposed as a tool panel, not a basemap toggle — honest unsupported response
        ter_res = _run_in_worker(lambda: bridge.set_mode("terrain"))
        assert not ter_res.ok and ter_res.status == "unsupported"
        assert ter_res.data.get("suggested_tool") == "terrain"

        # Switch projection to 2D and verify aria-pressed
        proj_res = _run_in_worker(lambda: bridge.set_projection("2d"))
        assert proj_res.ok and proj_res.verified

        # Toggle layer and tool panels
        layer_res = _run_in_worker(lambda: bridge.toggle_named_control("layer:", "weather", "layer"))
        assert layer_res.ok and layer_res.verified
        tool_res = _run_in_worker(lambda: bridge.toggle_named_control("tool:", "terrain", "tool"))
        assert tool_res.ok and tool_res.verified

        # Injection safety: special characters passed to search are strictly JSON-encoded literal text
        evil = "London'); window._pwned = true; ('"
        inj_res = _run_in_worker(lambda: bridge.navigate_to(evil))
        assert inj_res.ok
        pwned = []
        widget._page.runJavaScript("Boolean(window._pwned)", lambda v: pwned.append(v))
        assert _pump_until(lambda: len(pwned) == 1)
        assert pwned[0] is False

        # Reload invalidates capability cache
        bridge.notify_page_loading()
        assert bridge.capabilities.is_stale()

        # Invalid arguments rejected
        assert _run_in_worker(lambda: bridge.navigate_to("")).status == "invalid_argument"
        assert _run_in_worker(lambda: bridge.navigate_to("x" * 200)).status == "invalid_argument"
        assert _run_in_worker(lambda: bridge.zoom("sideways", 1)).status == "invalid_argument"

        # GUI-thread sync call does not deadlock
        sync_res, _ = bridge.refresh_capabilities(force=True)
        assert not sync_res.ok and sync_res.status == "failed"
    finally:
        _cleanup(main, widget)


def test_worker_first_access_uses_gui_thread_bridge(monkeypatch):
    main, widget = _make_mock_earth_widget(monkeypatch)
    try:
        # Must already be bound to the Qt GUI thread immediately after __init__.
        assert widget._osiris_bridge is not None
        assert widget._osiris_bridge.thread() == widget.thread()

        def _call_from_worker():
            bridge = widget.get_osiris_bridge()
            assert bridge is not None
            assert bridge.thread() == widget.thread()
            res, snap = bridge.refresh_capabilities(force=True)
            assert res.ok and snap.origin_trusted
            nav = bridge.navigate_to("Paris", preferred_hint="France")
            assert nav.ok and nav.verified
            return nav

        nav_res = _run_in_worker(_call_from_worker)
        assert "Paris" in nav_res.data["selected"]
    finally:
        _cleanup(main, widget)


def test_compact_osiris_controls_classification():
    mgr = OsirisCapabilityManager()
    snap = mgr.update_from_probe({
        "url": "https://osirisai.live/",
        "title": "OSIRIS",
        "readyState": "complete",
        "hasCanvas": True,
        "controls": [
            {"tag": "button", "text": "SEARCH"},
            {"tag": "button", "text": "ROUTE"},
            {"tag": "button", "text": "LAYERS"},
            {"tag": "button", "ariaLabel": "Satellite View", "text": "SAT", "ariaPressed": False},
        ],
        "suggestions": [],
    })
    assert snap.capabilities["search_open"].status == CapabilityStatus.VERIFIED
    assert snap.capabilities["directions"].status == CapabilityStatus.VERIFIED
    assert snap.capabilities["layer_menu"].status == CapabilityStatus.VERIFIED
    assert snap.capabilities["mode_satellite"].status == CapabilityStatus.VERIFIED


def test_readiness_loading_error_and_timeout_recovery():
    loading_owner = SimpleNamespace(_page=object(), _loaded_once=False, _last_load_error="", _overlay=None, _retry_button=None)
    b1 = OsirisBridge(loading_owner)
    r1, _ = b1.refresh_capabilities()
    assert not r1.ok and r1.status == "loading"

    err_owner = SimpleNamespace(_page=object(), _loaded_once=False, _last_load_error="ERR_INTERNET_DISCONNECTED", _overlay=None, _retry_button=None)
    b2 = OsirisBridge(err_owner)
    r2, _ = b2.refresh_capabilities()
    assert not r2.ok and r2.status == "unavailable"

    class _SlowPage:
        def url(self):
            return QUrl("https://osirisai.live/")

        def runJavaScript(self, _script, _cb):
            # Never invokes callback — simulates hung page.
            pass

    slow_owner = SimpleNamespace(_page=_SlowPage(), _loaded_once=True, _last_load_error="", _overlay=None, _retry_button=None)
    b3 = OsirisBridge(slow_owner, timeout_seconds=2.0)
    r3, _ = _run_in_worker(lambda: b3.refresh_capabilities(force=True, timeout_s=0.6))
    assert not r3.ok and r3.status == "timeout"

    # Duplicate command suppression and shutdown unblocking
    b4 = OsirisBridge(slow_owner, duplicate_window_seconds=2.0)
    assert not b4._is_duplicate(("navigate", "paris"))
    assert b4._is_duplicate(("navigate", "paris"))
    b4.shutdown()
    r4, _ = b4.refresh_capabilities()
    assert not r4.ok and r4.status == "unavailable"


def test_actions_discovery_schemas_and_config_roundtrip(tmp_path, monkeypatch):
    # Both actions auto-discover without modifying core/action_loader.py
    reg = discover_actions(pathlib.Path("actions"), logger=lambda _m: None)
    assert reg.has("earth_control")
    assert reg.has("earth_inspect")

    # Valid Gemini FunctionDeclaration schemas
    for tool in (EARTH_CONTROL_TOOL, EARTH_INSPECT_TOOL):
        types.FunctionDeclaration.model_validate({
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["parameters"],
        })

    # Backward compatibility of legacy earth_control commands
    sent = []
    player = SimpleNamespace(
        request_earth_command=lambda c, o="", d="": sent.append((c, o, d)),
        get_osiris_bridge=lambda: None,
    )
    assert "sent: show" in earth_control({"command": "show"}, player=player)
    assert "sent: hide" in earth_control({"command": "hide"}, player=player)
    assert "sent: fullscreen" in earth_control({"command": "fullscreen"}, player=player)
    assert "needs both" in earth_control({"command": "route", "origin": "London"}, player=player)
    assert "not recognized" in earth_control({"command": "explode"}, player=player)
    assert "not recognized" in earth_inspect({"query_type": "invalid"}, player=player)
    assert ("show", "", "") in sent and ("fullscreen", "", "") in sent

    # Config persistence uses isolated temp file (never touches real api_keys.json)
    cfg_file = tmp_path / "api_keys.json"
    cfg_file.write_text('{"gemini_api_key": "test-placeholder"}', encoding="utf-8")
    monkeypatch.setattr(config_manager, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_manager, "CONFIG_FILE", cfg_file)
    config_manager.invalidate_config_cache()

    defaults = config_manager.get_osiris_config()
    assert defaults["response_verbosity"] == "standard"
    assert defaults["navigation_mode"] == "auto"

    saved = config_manager.save_osiris_config({
        "response_verbosity": "concise",
        "navigation_mode": "confirm",
        "operation_timeout_seconds": 15.0,
    })
    assert saved["response_verbosity"] == "concise"
    assert saved["navigation_mode"] == "confirm"
    assert saved["operation_timeout_seconds"] == 15.0
    assert config_manager.load_api_keys()["gemini_api_key"] == "test-placeholder"


def test_nested_search_option_clicks_primary_button_not_directions(monkeypatch):
    """Verify hands-free selection matches OSIRIS's real two-button [role='option'] DOM."""
    html = """
    <!doctype html>
    <html>
    <head><title>OSIRIS</title></head>
    <body>
      <canvas width="640" height="480" style="width:640px;height:480px;display:block;"></canvas>
      <div id="scale">20 km</div>
      <div id="zoom">ZOOM 5.3</div>
      <button id="search-btn">Search</button>
      <div id="modal" style="display:none;">
        <input id="q" role="combobox" aria-label="Search places" aria-expanded="true" />
        <div id="lb" role="listbox" aria-label="Places found" style="display:none;"></div>
      </div>
      <script>
        window._clickedDirections = false;
        window._clickedPrimary = false;
        const modal = document.getElementById("modal");
        const q = document.getElementById("q");
        const lb = document.getElementById("lb");
        document.getElementById("search-btn").onclick = () => { modal.style.display = "block"; };
        q.addEventListener("input", () => {
          lb.innerHTML = "";
          const opt = document.createElement("div");
          opt.setAttribute("role", "option");
          opt.setAttribute("aria-selected", "true");
          const primary = document.createElement("button");
          primary.type = "button";
          primary.textContent = "London Westminster, England, United Kingdom 7,172 km CITY";
          primary.addEventListener("click", () => {
            window._clickedPrimary = true;
            modal.style.display = "none";
            lb.style.display = "none";
            document.getElementById("scale").textContent = "1 km";
          });
          const dirs = document.createElement("button");
          dirs.type = "button";
          dirs.setAttribute("aria-label", "Directions to London");
          dirs.title = "Directions (Shift+Enter)";
          dirs.addEventListener("click", () => { window._clickedDirections = true; });
          opt.appendChild(primary);
          opt.appendChild(dirs);
          lb.appendChild(opt);
          lb.style.display = "block";
        });
      </script>
    </body>
    </html>
    """
    main, widget = _make_mock_earth_widget(monkeypatch, html=html)
    try:
        bridge = widget.get_osiris_bridge()
        bridge._duplicate_window_seconds = 0.0
        nav = _run_in_worker(lambda: bridge.navigate_to("London", preferred_hint="United Kingdom"))
        assert nav.ok and nav.verified
        assert nav.data["scale_text"] == "1 km"

        flags = []
        widget._page.runJavaScript(
            "({p: Boolean(window._clickedPrimary), d: Boolean(window._clickedDirections)})",
            lambda v: flags.append(v),
        )
        assert _pump_until(lambda: len(flags) == 1)
        assert flags[0] == {"p": True, "d": False}
    finally:
        _cleanup(main, widget)


def test_search_enter_key_fallback_selects_option(monkeypatch):
    """When clicking an option alone leaves modal open, Enter activates it hands-free."""
    html = """
    <!doctype html>
    <html>
    <head><title>OSIRIS</title></head>
    <body>
      <canvas width="640" height="480" style="width:640px;height:480px;display:block;"></canvas>
      <div id="scale">20 km</div>
      <button id="search-btn">Search</button>
      <div id="modal" style="display:none;">
        <input id="q" role="combobox" aria-label="Search places" />
        <div id="lb" role="listbox" style="display:none;"></div>
      </div>
      <script>
        const modal = document.getElementById("modal");
        const q = document.getElementById("q");
        const lb = document.getElementById("lb");
        document.getElementById("search-btn").onclick = () => { modal.style.display = "block"; };
        q.addEventListener("input", () => {
          lb.innerHTML = "";
          const opt = document.createElement("div");
          opt.setAttribute("role", "option");
          opt.textContent = "Tokyo, Japan";
          lb.appendChild(opt);
          lb.style.display = "block";
        });
        q.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            modal.style.display = "none";
            lb.style.display = "none";
            document.getElementById("scale").textContent = "2 km";
          }
        });
      </script>
    </body>
    </html>
    """
    main, widget = _make_mock_earth_widget(monkeypatch, html=html)
    try:
        bridge = widget.get_osiris_bridge()
        bridge._duplicate_window_seconds = 0.0
        nav = _run_in_worker(lambda: bridge.navigate_to("Tokyo", preferred_hint="Japan"))
        assert nav.ok and nav.verified
        assert nav.data["scale_text"] == "2 km"
    finally:
        _cleanup(main, widget)


def test_osiris_agent_multistep_alerts_space_camera_and_safety(monkeypatch):
    """Verify Gemini-driven multi-step OSIRIS agent handles alerts, previews, and multilingual goals."""
    from earth.osiris_agent import OsirisAgent

    html = """
    <!doctype html>
    <html>
    <head><title>OSIRIS</title></head>
    <body>
      <canvas width="640" height="480" style="width:640px;height:480px;display:block;"></canvas>
      <div id="scale">20 km</div>
      <div id="location-bar">LOCATION Pacific Ocean ZOOM 5.0</div>
      <button id="alerts-btn" aria-expanded="false">Live Alerts</button>
      <button id="space-btn" aria-expanded="false">Live from Space</button>
      <div id="alerts-panel" style="display:none;">
        <div role="tablist">
          <button role="tab" aria-selected="false" id="tab-quake">QUAKE</button>
        </div>
        <article id="quake-art" style="display:none;">
          <span>5.3 MAG Erciş, Turkey</span>
          <button id="quake-show">Show on map</button>
        </article>
      </div>
      <div id="space-panel" style="display:none;">
        <button id="cam-4k">4K EARTH</button>
        <iframe id="iss-frame" title="ISS live — 4K EARTH" style="display:none;width:300px;height:180px;"></iframe>
      </div>
      <script>
        document.getElementById("alerts-btn").onclick = () => {
          document.getElementById("alerts-panel").style.display = "block";
        };
        document.getElementById("tab-quake").onclick = () => {
          document.getElementById("tab-quake").setAttribute("aria-selected", "true");
          document.getElementById("quake-art").style.display = "block";
        };
        document.getElementById("quake-show").onclick = () => {
          document.getElementById("scale").textContent = "20 km";
          document.getElementById("location-bar").textContent = "LOCATION Erciş, Turkey ZOOM 9.5";
        };
        document.getElementById("space-btn").onclick = () => {
          document.getElementById("space-panel").style.display = "block";
        };
        document.getElementById("cam-4k").onclick = () => {
          document.getElementById("iss-frame").style.display = "block";
        };
      </script>
    </body>
    </html>
    """
    main, widget = _make_mock_earth_widget(monkeypatch, html=html)
    try:
        bridge = widget.get_osiris_bridge()
        bridge._duplicate_window_seconds = 0.0

        # 1) Multi-step earthquake hazard navigation (multilingual prompt)
        def _quake_planner(prompt: str):
            import json as _json
            marker = "LIVE OSIRIS SNAPSHOT: "
            snap = _json.loads(prompt.split(marker, 1)[1].split("\nReturn", 1)[0])
            els = snap["elements"]
            for el in els:
                if "show on map" in (el.get("text") or "").lower():
                    if "Erciş" in (snap.get("location") or ""):
                        return {"action": "done", "verified": True, "message": "Showing the M5.3 earthquake in Erciş, Turkey."}
                    return {"action": "click", "target_id": el["id"], "reason": "Jump to earthquake"}
            for el in els:
                if el.get("text") == "QUAKE" and not el.get("selected"):
                    return {"action": "click", "target_id": el["id"], "reason": "Filter quakes"}
            for el in els:
                if el.get("text") == "Live Alerts":
                    return {"action": "click", "target_id": el["id"], "reason": "Open Live Alerts"}
            return {"action": "cannot_do", "message": "Not found"}

        agent = OsirisAgent(planner=_quake_planner, max_steps=6)
        reply = _run_in_worker(lambda: agent.run("नवीनतम भूकंप दिखाओ", bridge))
        assert "Erciş" in reply

        # 2) Live from Space preview verification
        def _space_planner(prompt: str):
            import json as _json
            marker = "LIVE OSIRIS SNAPSHOT: "
            snap = _json.loads(prompt.split(marker, 1)[1].split("\nReturn", 1)[0])
            if snap.get("iframes"):
                return {"action": "done", "verified": True, "message": "Opened ISS 4K Earth live camera."}
            for el in snap["elements"]:
                if el.get("text") == "4K EARTH":
                    return {"action": "click", "target_id": el["id"], "reason": "Select 4K Earth"}
            for el in snap["elements"]:
                if el.get("text") == "Live from Space":
                    return {"action": "click", "target_id": el["id"], "reason": "Open Live from Space"}
            return {"action": "cannot_do", "message": "Unavailable"}

        space_agent = OsirisAgent(planner=_space_planner, max_steps=5)
        s_reply = _run_in_worker(lambda: space_agent.run("Open live ISS camera preview", bridge))
        assert "ISS 4K Earth" in s_reply

        # 3) Security: disallowed action like eval_js is never executed
        res_bad = _run_in_worker(lambda: bridge.execute_ui_action("eval_js", text="alert(1)"))
        assert not res_bad.ok and res_bad.status == "invalid_argument"
        res_key = _run_in_worker(lambda: bridge.execute_ui_action("press_key", key="F12"))
        assert not res_key.ok and res_key.status == "invalid_argument"

        # 4) Planner outage fails safely
        def _boom(_p):
            raise RuntimeError("429 quota")

        fail_agent = OsirisAgent(planner=_boom, max_steps=2)
        f_reply = _run_in_worker(lambda: fail_agent.run("show live cams", bridge))
        assert "temporarily unavailable" in f_reply.lower()
    finally:
        _cleanup(main, widget)


def test_vision_grounding_viewport_capture_and_canvas_dot_click(monkeypatch):
    """Verify Free Tier Gemini Vision can capture the map, click a red dot, and describe its popup."""
    from earth.osiris_agent import OsirisAgent

    html = """
    <!doctype html>
    <html>
    <head><title>OSIRIS</title></head>
    <body style="margin:0;background:#07090f;">
      <canvas id="map" width="600" height="400" style="width:600px;height:400px;display:block;background:#07090f;"></canvas>
      <div id="popup" class="maplibregl-popup-content" style="display:none;position:fixed;top:20px;left:20px;background:#111;color:#fff;padding:8px;">
        Incident: Coastal Thermal Anomaly · Visakhapatnam Port · Severity: High
      </div>
      <div id="location-bar">LOCATION Visakhapatnam, India ZOOM 9.2</div>
      <script>
        const c = document.getElementById("map");
        const ctx = c.getContext("2d");
        ctx.fillStyle = "#b91c1c";
        ctx.beginPath();
        ctx.arc(300, 200, 14, 0, Math.PI * 2);
        ctx.fill();
        c.addEventListener("click", (e) => {
          document.getElementById("popup").style.display = "block";
          window._lastCanvasClick = { x: e.clientX, y: e.clientY };
        });
      </script>
    </body>
    </html>
    """
    main, widget = _make_mock_earth_widget(monkeypatch, html=html)
    try:
        bridge = widget.get_osiris_bridge()
        bridge._duplicate_window_seconds = 0.0

        # Out-of-range coordinates rejected safely
        assert _run_in_worker(lambda: bridge.click_map_point(-5, 500)).status == "invalid_argument"
        assert _run_in_worker(lambda: bridge.click_map_point(500, 1500)).status == "invalid_argument"
        assert _run_in_worker(lambda: bridge.click_map_point("bad", 10)).status == "invalid_argument"

        # Viewport capture returns real JPEG bytes from worker thread
        cap_ok, jpeg, vw, vh, err = _run_in_worker(lambda: bridge.capture_viewport_jpeg(max_width=640, quality=75))
        assert cap_ok, err
        assert jpeg[:3] == b"\xff\xd8\xff"
        assert vw > 0 and vh > 0

        # End-to-end multimodal agent clicks red dot and proactively reads popup text
        seen_images = []

        def _vision_planner(prompt: str, image_jpeg: bytes | None = None):
            import json as _json
            seen_images.append(bool(image_jpeg))
            marker = "LIVE OSIRIS SNAPSHOT: "
            snap = _json.loads(prompt.split(marker, 1)[1].split("\nReturn", 1)[0])
            popups = snap.get("popups") or []
            if popups:
                return {
                    "action": "done",
                    "verified": True,
                    "message": f"Opened red dot details: {popups[0]}",
                }
            return {
                "action": "click_map_point",
                "x": 500,
                "y": 500,
                "reason": "Center red dot near Visakhapatnam",
            }

        agent = OsirisAgent(planner=_vision_planner, max_steps=4)
        reply = _run_in_worker(lambda: agent.run("Check out the red dot in Vishakhapatnam", bridge))
        assert any(seen_images), "Expected screenshot JPEG to be attached for visual dot command"
        assert "Visakhapatnam Port" in reply
    finally:
        _cleanup(main, widget)


def test_geocode_caching_aliases_and_comma_less_disambiguation(monkeypatch):
    from earth import earth_services

    earth_services.clear_geocode_cache()
    calls = []

    class _FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "results": [
                    {
                        "name": "Springfield",
                        "admin1": "Illinois",
                        "country": "United States",
                        "latitude": 39.78,
                        "longitude": -89.65,
                        "population": 114394,
                        "feature_code": "PPLA",
                    },
                    {
                        "name": "Springfield",
                        "admin1": "Missouri",
                        "country": "United States",
                        "latitude": 37.21,
                        "longitude": -93.29,
                        "population": 169176,
                        "feature_code": "PPLA2",
                    },
                ]
            }

    class _FakeSession:
        def get(self, url, params=None, timeout=None):
            calls.append((url, params, timeout))
            return _FakeResp()

    monkeypatch.setattr(earth_services, "_get_session", lambda: _FakeSession())

    # First call fetches; second call and count=1 geocode_place hit cache (0 extra network calls).
    res1 = earth_services.search_places("Springfield", count=5)
    res2 = earth_services.search_places("springfield", count=5)
    name, lat, lon = earth_services.geocode_place("Springfield")
    assert len(calls) == 1
    assert len(res1) == 2 and len(res2) == 2
    assert "Springfield" in name and abs(lat - 39.78) < 0.01 and abs(lon + 89.65) < 0.01

    # Comma-less region qualifier resolves ambiguity immediately.
    amb, ordered = earth_services.is_ambiguous_candidates("Springfield Illinois", res1)
    assert amb is False
    assert ordered[0]["admin1"] == "Illinois"

    # Country alias qualifier ("London UK") resolves ambiguity cleanly.
    londons = [
        {"name": "London", "display_name": "London, Ontario, Canada", "admin1": "Ontario", "country": "Canada", "latitude": 42.98, "longitude": -81.24, "population": 422324, "feature_code": "PPL"},
        {"name": "London", "display_name": "London, England, United Kingdom", "admin1": "England", "country": "United Kingdom", "latitude": 51.50, "longitude": -0.12, "population": 8961989, "feature_code": "PPL"},
    ]
    amb_uk, ordered_uk = earth_services.is_ambiguous_candidates("London UK", londons)
    assert amb_uk is False
    assert ordered_uk[0]["country"] == "United Kingdom"
    earth_services.clear_geocode_cache()


def test_capability_synonyms_and_hyphen_preserving_badge_strip():
    mgr = OsirisCapabilityManager()
    snap = mgr.update_from_probe({
        "url": "https://osirisai.live/",
        "title": "OSIRIS",
        "readyState": "complete",
        "hasCanvas": True,
        "controls": [
            {"tag": "button", "ariaLabel": "AVIATION — 142 active"},
            {"tag": "button", "ariaLabel": "SURVEILLANCE — 18 active"},
            {"tag": "button", "ariaLabel": "MARITIME — 20 active"},
            {"tag": "button", "text": "Directions"},
            {"tag": "button", "text": "Live Alerts"},
            {"tag": "button", "text": "Live from Space"},
            {"tag": "button", "text": "Real-time Feed"},
        ],
        "suggestions": [],
    })
    assert mgr.find_by_keyword("layer:", "flights").name == "layer:aviation"
    assert mgr.find_by_keyword("layer:", "cctv").name == "layer:surveillance"
    assert mgr.find_by_keyword("layer:", "ships").name == "layer:maritime"
    assert mgr.find_by_keyword("tool:", "directions").name == "directions"
    assert mgr.find_by_keyword("tool:", "alerts").name == "tool:live_alerts"
    assert mgr.find_by_keyword("tool:", "iss").name == "tool:live_from_space"
    assert "tool:real_time_feed" in snap.capabilities


def test_compound_commands_ordinals_confirm_and_zero_llm_routing(monkeypatch):
    from earth.osiris_commands import parse_natural_commands

    # Inline modifier + compound voice commands
    c1 = parse_natural_commands("Go to Tokyo in satellite view")
    assert [(c.command, c.destination, c.mode) for c in c1] == [
        ("navigate", "Tokyo", ""),
        ("set_mode", "", "satellite"),
    ]
    c2 = parse_natural_commands("Show Mumbai, zoom in 2 steps, and enable weather")
    assert [(c.command, c.destination, c.steps, c.layer) for c in c2] == [
        ("navigate", "Mumbai", 1, ""),
        ("zoom_in", "", 2, ""),
        ("toggle_layer", "", 1, "weather"),
    ]
    c3 = parse_natural_commands("switch to sattelite and 3d glbe")
    assert [(c.command, c.mode, c.projection) for c in c3] == [
        ("set_mode", "satellite", ""),
        ("set_projection", "", "3d"),
    ]
    # Visual marker / non-English commands still go straight to Vision agent.
    assert parse_natural_commands("check out the red dot in Visakhapatnam") == []
    assert parse_natural_commands("open the WION TV icon") == []
    assert parse_natural_commands("नवीनतम भूकंप दिखाओ") == []

    # Spoken ordinal disambiguation & history_back skips geocoder completely.
    springfields = [
        {"name": "Springfield", "display_name": "Springfield, Illinois, United States", "admin1": "Illinois", "country": "United States", "latitude": 39.78, "longitude": -89.65, "population": 114394, "feature_code": "PPLA"},
        {"name": "Springfield", "display_name": "Springfield, Missouri, United States", "admin1": "Missouri", "country": "United States", "latitude": 37.21, "longitude": -93.29, "population": 169176, "feature_code": "PPLA2"},
    ]
    geo_calls = []

    def _geocoder(q, count=5):
        geo_calls.append(q)
        return springfields if q == "Springfield" else [
            {"name": q, "display_name": f"{q}, Country", "admin1": "", "country": "Country", "latitude": 1.0, "longitude": 2.0, "population": 500000}
        ]

    class _FakeBridge:
        def __init__(self):
            self.calls = []
            self.capabilities = SimpleNamespace(is_stale=lambda: False)

        def configure(self, **_kw):
            pass

        def navigate_to(self, query, preferred_hint=""):
            self.calls.append(("nav", query))
            from earth.osiris_bridge import BridgeResult
            return BridgeResult(True, "verified", f"OSIRIS navigated to {query}.", verified=True, verification_method="readout_changed", data={"selected": query, "scale_text": "2 km"})

        def zoom(self, direction, steps=1):
            self.calls.append(("zoom", direction, steps))
            from earth.osiris_bridge import BridgeResult
            return BridgeResult(True, "verified", f"Zoomed {direction} ({steps} steps).", verified=True, verification_method="readout_changed")

        def set_mode(self, mode):
            self.calls.append(("mode", mode))
            from earth.osiris_bridge import BridgeResult
            if mode == "terrain":
                return BridgeResult(False, "unsupported", "Terrain is a tool", data={"suggested_tool": "terrain"})
            return BridgeResult(True, "verified", f"Switched to {mode}.", verified=True)

        def toggle_named_control(self, prefix, name, kind_label):
            self.calls.append(("toggle", prefix, name))
            from earth.osiris_bridge import BridgeResult
            return BridgeResult(True, "verified", f"OSIRIS {kind_label} '{name}' opened.", verified=True, data={"expanded": True})

    ctx = OsirisContextManager()
    mgr = OsirisCommandManager(context_manager=ctx, geocoder=_geocoder)
    bridge = _FakeBridge()

    # Ordinal disambiguation ("the second one" picks #2 by population, Illinois, without re-geocoding!)
    prompt = mgr.execute(ParsedMapCommand(command="navigate", destination="Springfield"), bridge, session_id="ord")
    assert "1) Springfield, Missouri" in prompt and "2) Springfield, Illinois" in prompt
    geo_before_pick = len(geo_calls)
    reply = mgr.execute(ParsedMapCommand(command="navigate", destination="the second one"), bridge, session_id="ord")
    assert "Illinois" in reply
    assert len(geo_calls) == geo_before_pick

    # Navigate to another city, then history_back MUST NOT call geocoder again!
    mgr.execute(ParsedMapCommand(command="navigate", destination="Rome"), bridge, session_id="ord")
    before_geo = len(geo_calls)
    back_reply = mgr.execute(ParsedMapCommand(command="history_back"), bridge, session_id="ord")
    assert "Illinois" in back_reply
    assert len(geo_calls) == before_geo

    # Proactive terrain fallback opens the Terrain tool automatically.
    ter_reply = mgr.execute(ParsedMapCommand(command="set_mode", mode="terrain"), bridge, session_id="ord")
    assert "tool panel" in ter_reply.lower()
    assert ("toggle", "tool:", "terrain") in bridge.calls

    # Pending confirmation flow with spoken "yes" / "cancel".
    monkeypatch.setattr(config_manager, "get_osiris_config", lambda: {
        "response_verbosity": "standard",
        "spoken_confirmation": "standard",
        "navigation_mode": "confirm",
        "context_retention_minutes": 60,
        "capability_rediscovery_seconds": 60,
        "operation_timeout_seconds": 12.0,
        "explanation_detail": "standard",
        "preferred_interaction_mode": "auto",
    })
    ask_conf = mgr.execute(ParsedMapCommand(command="navigate", destination="Paris"), bridge, session_id="conf")
    assert "Confirmation required" in ask_conf
    done_conf = mgr.execute(ParsedMapCommand(command="confirm"), bridge, session_id="conf")
    assert "Paris" in done_conf

    # earth_control(command="agent") fast-paths direct commands WITHOUT calling Gemini!
    import earth.osiris_agent as osiris_agent_mod
    monkeypatch.setattr(
        osiris_agent_mod,
        "get_osiris_agent",
        lambda: (_ for _ in ()).throw(AssertionError("Vision agent should not run for direct command")),
    )
    monkeypatch.setattr(config_manager, "get_osiris_config", lambda: {
        "response_verbosity": "standard",
        "spoken_confirmation": "standard",
        "navigation_mode": "auto",
        "context_retention_minutes": 60,
        "capability_rediscovery_seconds": 60,
        "operation_timeout_seconds": 12.0,
        "explanation_detail": "standard",
        "preferred_interaction_mode": "auto",
    })
    sent = []
    player = SimpleNamespace(
        request_earth_command=lambda c, o="", d="": sent.append(c),
        get_osiris_bridge=lambda: bridge,
    )
    fast_out = earth_control({"command": "agent", "query": "zoom in 2 steps and switch to satellite"}, player=player)
    assert "Zoomed in" in fast_out and "Switched to satellite" in fast_out


def test_agent_deduplicates_unchanged_screenshots_and_adds_stall_hint():
    from earth.osiris_agent import OsirisAgent, _compact_snapshot

    # _compact_snapshot omits empty fields for lean prompts
    compact = _compact_snapshot({"searchOpen": False, "hasCanvas": True, "statusText": "", "popups": [], "elements": []})
    assert "status" not in compact and "popups" not in compact

    class _StaticBridge:
        def snapshot_interactive(self, wait_if_loading_s=0.0):
            return True, {"searchOpen": False, "hasCanvas": True, "elements": [{"id": 1, "tag": "button", "text": "Map"}]}, ""

        def capture_viewport_jpeg(self, **_kw):
            return True, b"\xff\xd8\xffSTATIC_FRAME", 640, 480, ""

        def click_map_point(self, x, y):
            from earth.osiris_bridge import BridgeResult
            return BridgeResult(True, "verified", f"Clicked ({x}, {y})", verified=True)

        def hover_map_point(self, x, y):
            return self.click_map_point(x, y)

    seen_imgs = []
    prompts = []

    def _planner(prompt, image_jpeg=None):
        seen_imgs.append(bool(image_jpeg))
        prompts.append(prompt)
        if len(prompts) == 1:
            return {"action": "click_map_point", "x": 500, "y": 500, "reason": "Try dot"}
        return {"action": "cannot_do", "message": "No popup appeared."}

    agent = OsirisAgent(planner=_planner, max_steps=3)
    out = agent.run("check out the red dot", _StaticBridge())
    assert out == "No popup appeared."
    assert seen_imgs == [True, False]
    assert "omitted to save bandwidth" in prompts[1]
    assert "HINT:" in prompts[1]



