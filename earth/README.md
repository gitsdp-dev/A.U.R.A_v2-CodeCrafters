# God's Eye · OSIRIS

The God's Eye panel is a PyQt6 `QWebEngineView` that loads
<https://osirisai.live> directly. It does not import, embed, or serve OSIRIS
source code, and it does not start Node.js, a local server, or the system
browser. Its named persistent profile, `aura_godseye`, stores cookies, local
storage, IndexedDB, permissions, and the disk cache under
`config/aura_godseye/`.

The panel uses A.U.R.A.'s black-and-orange HUD styling, keeps its web content
alive while hidden, and freezes the page while closed. Failed loads display an
in-panel retry state and retry with increasing delays; network recovery events
trigger an immediate retry. Fullscreen requests expand only within A.U.R.A.'s
window. Off-site top-level links are routed to A.U.R.A.'s existing in-app
browser. The system browser is never used.

## Universal Intelligent OSIRIS Architecture

The intelligent control layer is additive and isolated from the rest of
A.U.R.A.:

- `earth/osiris_capabilities.py` — Read-only DOM capability discovery and
  registry. Inspects visible controls (`button`, `input`, `role="combobox"`,
  `role="listbox"`, ARIA labels, titles, `aria-pressed`, `aria-expanded`,
  `disabled`) and safe text readouts (`STATUS`, scale bar, zoom readout).
  Tracks each capability as `verified`, `unavailable`, or
  `temporarily_inaccessible`.
- `earth/osiris_bridge.py` — Thread-safe `QObject` bridge attached lazily to
  `EarthWidget` via `get_osiris_bridge()`. All `QWebEnginePage` calls run
  strictly on the Qt GUI thread via queued signals; worker threads wait on
  bounded events with generation-based cancellation, duplicate-command
  suppression, and safe shutdown unblocking.
- `earth/osiris_context.py` — Lightweight, session-isolated in-memory context
  manager tracking current/previous verified destinations, recent navigation
  history (max 25 entries, never written to disk unnecessarily), active
  operation, and pending disambiguation choices. Safely notifies A.U.R.A.'s
  optional `session_memory` when present.
- `earth/osiris_commands.py` — Validates structured and natural-language map
  commands (including common speech-recognition typos), performs ambiguity
  checks via Open-Meteo geocoding (`earth/earth_services.py`), executes through
  `OsirisBridge`, verifies outcomes before updating context, and formats
  responses according to user preferences.
- `earth/osiris_agent.py` — Adaptive, multilingual, human-like UI operator
  powered by A.U.R.A.'s existing `core.gemini` router
  (`task_type="command_parsing"` → Free Tier Gemini `flash-lite` ladder, with
  local-AI fallback when configured). Tags visible controls with temporary
  `data-aura-tid` IDs and executes strictly whitelisted human-like actions
  (`click`, `type`, `press_key`, `select_option`, `hover`, `scroll`, `wait`,
  `panel_command`) to drive Live from Space cameras, CCTV/Surveillance
  previews, Live Alerts (news, weather warnings, earthquake "Show on map"),
  Terrain/Lidar, OSINT Recon, and non-English commands. For visual markers
  rendered inside the MapLibre WebGL canvas (red incident dots, green dots,
  camera/satellite icons, pink news TV icons such as WION), it attaches a
  compact JPEG screenshot of `QWebEngineView` and uses Free Tier Gemini Vision
  (`click_map_point` / `hover_map_point` via real Qt mouse events or JS
  pointer fallback) to click the marker and proactively describe the opened
  popup. The LLM never emits JavaScript.
- `actions/earth_control.py` — Auto-discovered action tool preserving all
  existing panel commands (`show`, `hide`, `toggle`, `maximize`, `minimize`,
  `route`) and adding `agent` (Free Tier Gemini multi-step operator),
  `fullscreen`, `navigate`, `zoom_in`, `zoom_out`, `set_mode`,
  `set_projection`, `toggle_layer`, `open_tool`, `clear_search`,
  `history_back`, `history_repeat`, `history_list`, and `natural`.
- `actions/earth_inspect.py` — Auto-discovered read-only inspection and
  geographical intelligence tool (`status`, `capabilities`, `current_view`,
  `history`, `explain_place`, `describe_region`, `nearby`).

No changes to `core/action_loader.py` or `main.py` are required; both actions
are discovered automatically at startup.

## Live OSIRIS Capabilities (Verified vs. Limitations)

Observed on the live <https://osirisai.live/> page:

- **Verified DOM controls:**
  - Location search toggle (`Search`), combobox (`Search places`), clear button,
    and suggestion listbox (`Places found`)
  - `Zoom in` / `Zoom out` buttons
  - Map style toggles: `Night Mode` (`MAP`) and `Satellite View` (`SAT`)
  - Projection toggles: `3D Globe` (`3D`) and `2D Map` (`2D`)
  - Layer category toggles (`WEATHER`, `AVIATION`, `MARITIME`, `GROUND TRANSIT`,
    `SPACE TRACKING`, `SURVEILLANCE`, `NATURAL HAZARDS`, `THREATS & INTEL`,
    `NETWORK INTEL`, `DISPLAY`)
  - Right-dock tool panels (`Terrain`, `Directions`, `Markets`, `Live Alerts`,
    `Draw`, `OSINT Recon`, `Live from Space`, `ArcGIS`, `World Remote`)
- **Limitations / Not exposed via DOM:**
  - MapLibre GL canvas internals (exact camera lat/lon/bearing/pitch, plotted
    entities, direct globe rotation, and clicking individual canvas markers)
    are not readable from the DOM.
  - There is no visible DOM fullscreen button on OSIRIS itself; A.U.R.A.
    uses its own panel fullscreen mode (`toggle_fullscreen()`).
  - `Terrain` is exposed as a tool panel, not a basemap style toggle.
  - Route plotting has no documented URL parameter on OSIRIS.
  - Deeper direct state read-back, programmatic camera flyTo, and marker
    querying would require an official public OSIRIS postMessage/JS API.

## Adding New Commands

1. Add capability classification rules in `earth/osiris_capabilities.py` if the
   new control uses a new ARIA/label pattern.
2. Add the bridge execution + post-action verification method in
   `earth/osiris_bridge.py` using JSON-serialized parameters and stable match
   descriptors (never positional CSS selectors or raw interpolated strings).
3. Wire the command in `earth/osiris_commands.py` and expose its parameter in
   `actions/earth_control.py` (or `actions/earth_inspect.py` for read-only
   queries).
4. Add unit and integration tests in `tests/test_osiris_integration.py`.

## Configuration

Optional settings live under `"osiris"` in `config/api_keys.json` via
`memory.config_manager.get_osiris_config()` / `save_osiris_config()`:

| Key | Allowed / Range | Default |
|---|---|---|
| `response_verbosity` | `concise`, `standard`, `detailed` | `standard` |
| `spoken_confirmation` | `minimal`, `standard`, `detailed` | `standard` |
| `navigation_mode` | `auto`, `confirm` | `auto` |
| `context_retention_minutes` | `5`–`240` | `60` |
| `capability_rediscovery_seconds` | `10`–`600` | `60` |
| `operation_timeout_seconds` | `2.0`–`30.0` | `12.0` |
| `explanation_detail` | `brief`, `standard`, `detailed` | `standard` |
| `preferred_interaction_mode` | `voice`, `text`, `auto` | `auto` |

## Security & Privacy

- Bridge JavaScript execution is strictly restricted to HTTPS URLs on
  `osirisai.live` (and its subdomains).
- All user-supplied text is serialized with `json.dumps(...)` into fixed,
  audited JS templates; raw voice transcripts are never executed as JS.
- Discovery scripts never read cookies, local/session storage, credentials, or
  unrelated window globals, and skip password/hidden inputs.
- Navigation history is kept strictly in memory per session and bounded to 25
  entries.
- Geolocation and clipboard permissions are granted only to the HTTPS OSIRIS
  domain; notification, media-capture, and other permissions are denied.

`AURA_GODSEYE_DEBUG=1` enables the page's developer tools (`Ctrl+Shift+I`) and
more detailed JavaScript console logging. In normal builds, context menus and
developer tools are disabled.

## Troubleshooting

- **Offline / DNS / TLS errors:** Check connectivity, DNS, system time, and
  certificate trust. Use **RETRY** or reconnect; the panel retries automatically.
- **"Still loading" / timeout responses:** Wait for OSIRIS's WebGL interface to
  finish initializing; repeated failures automatically invalidate cached
  capabilities.
- **Unsupported capability:** Run `earth_inspect` with
  `query_type="capabilities"` to view which controls are verified on the live
  OSIRIS layout right now.
- **Blank/unsupported map or WebGL2 message:** Update graphics drivers. If
  A.U.R.A.'s optional WebView2 engine is installed, it is used automatically
  when QtWebEngine cannot create a WebGL context.
- **Login or site data does not persist:** Ensure A.U.R.A. can write to
  `config/aura_godseye/`; profile data can be removed only while A.U.R.A. is
  closed if a corrupted cache needs repair.

The legacy local globe and MapLibre assets are retained under `_legacy/` for
reference only and are not imported by the active application.
