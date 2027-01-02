# A.U.R.A v2

### Autonomous User-Responsive Assistant

![A.U.R.A Hero](hero.svg)

**A.U.R.A v2** is an AI-powered desktop assistant designed to make everyday computer interaction more natural, intelligent, and automated.

It combines AI conversation, real-time voice interaction, desktop automation, system controls, persistent memory, web research, file processing, wake-up commands, offline speech recognition, local AI models, configurable text-to-speech, agent capabilities, face unlock, room monitoring, and a modular plugin architecture into a single desktop assistant.

Built by **CodeCrafters**.

---

## Overview

A.U.R.A is designed to work alongside the user rather than functioning as a conventional chatbot.

It can understand natural-language commands, interact with the desktop, perform supported system actions, remember information, research topics, process files, operate supported browser workflows, and respond through voice.

A.U.R.A v2 also introduces a flexible AI architecture that allows users to choose between cloud-based Gemini Live and locally running AI systems.

### AI Modes

A.U.R.A supports three primary AI configurations:

| Mode | Description |
|---|---|
| **Gemini Key Only** | Uses Gemini as the primary AI system. |
| **Local AI Only** | Runs the AI pipeline locally without requiring a Gemini API key. |
| **Gemini + Local Fallback** | Uses Gemini as the primary system and switches to a local AI provider when Gemini becomes unavailable. |

The AI configuration can be selected during setup or changed later through:

**Customize → Local AI / STT / TTS Settings**

Existing Gemini configuration files remain compatible with the newer configuration system.

### Automatic Gemini model routing

When **Auto model switching** is enabled, A.U.R.A. routes one-shot Gemini
generation to fast, smart, or deep free-tier model chains according to the task.
The chains and task-type rules are defined in [`model_router.py`](./model_router.py);
edit `TIERS` there to update model preferences. Accessible models are checked
against the user's Gemini key, and unavailable models are skipped. Complete
application, game, and project builds use the deep-tier `dev_agent`; individual
code-file writing and debugging use the smart-tier `code_helper`. The Live
conversation model itself remains unchanged. If all routed models fail, A.U.R.A.
tries the configured local engine in Gemini + Local Fallback mode, then its
existing one-shot Gemini fallback ladder before asking the user to retry.

Gemini free-tier prompts may be used by Google to improve its products. Users
should review Google's current terms before sending private or sensitive content.

## Memory System

A.U.R.A.'s long-term memory is stored locally and is organized into four categories:
**Protocols** (named routines), **Important Memories / Reminders**, **Personal
Lifestyle** facts, and **Important Instructions** (standing rules). You can create
memories by voice, for example: “remember my partner’s name is Alex”, “from now
on always use metric units”, “remind me to renew my passport”, or “create a
protocol called focus mode”.

Open **Settings → MEMORY** to search, filter, create, edit, export, or delete
entries. Voice-created entries are marked `VOICE`. The store is migrated from
older A.U.R.A. memory files automatically and backups are retained locally.
Relevant entries are sent to the configured AI model as clearly delimited context;
the original memory data remains on this device.

---

# Requirements

| Requirement | Details |
|---|---|
| **Operating System**| Windows 10 version 22H2 or higher required  | 
| **Python** | Python 3.12 is must required due to its versatility |
| **Internet** | Required for Gemini, web research, Edge TTS, ElevenLabs, and other online features |
| **Microphone** | Recommended for voice interaction |
| **Speaker / Headset** | Recommended for voice output |
| **Gemini API Key** | Required for Gemini Key Only and Gemini + Local Fallback |
| **Ollama** | Required when using Ollama local AI |
| **LM Studio** | Required when using LM Studio local AI |
| **Local AI Model** | Required for Local AI Only and local fallback |
| **Vosk Model** | Required for local speech recognition |
| **Kokoro Model** | Required for offline Kokoro speech synthesis |

> **Note:** The offline voice system can operate locally, but features that depend on Gemini, web research, online TTS providers, or other external services still require an internet connection.

---

# Recommended Local Configuration

For low- to mid-range computers, A.U.R.A recommends starting with:

```text
1B–3B quantized instruct model
Lightweight Vosk model
Kokoro local TTS
Concise spoken responses
```

Local generation is intentionally constrained to reduce latency and resource usage.

However, local response speed depends on:

- CPU performance
- Model size
- Model quantization
- Prompt size
- Tool usage
- Conversation history
- Cold-start time
- Speech-processing workload

Therefore, response times can vary significantly between systems.

---

# Known Limitations

Local AI mode currently has several differences from Gemini Live:

- Local mode uses endpointed speech recognition and text generation.
- It does not provide Gemini Live's native audio turn-taking.
- Proactive audio behavior available through Gemini Live is not provided by local models.
- CPU inference and local speech generation can be slower than Gemini Live.
- Vision is currently disabled for local models in this build.
- Gemini remains available for screen and camera understanding.
- Local tool calls are dispatched through A.U.R.A's existing tool executor and confirmation system.

---

# Features

| Feature | Description |
|---|---|
| **AI Voice Interaction** | Natural voice-based communication with A.U.R.A. |
| **Gemini Live** | Real-time AI interaction using Gemini Live when configured. |
| **Local AI Mode** | Run AI conversations locally using supported local inference providers. |
| **Gemini + Local Fallback** | Automatically fall back to a local AI system when Gemini becomes unavailable. |
| **Offline Speech Recognition** | Local speech recognition powered by Vosk. |
| **Offline British JARVIS Voice** | Local Kokoro ONNX speech synthesis with the `bm_george` British voice. |
| **Multiple TTS Engines** | Supports Kokoro, Edge TTS, and ElevenLabs depending on configuration. |
| **Wake-Up System** | Activate A.U.R.A through configurable wake commands. |
| **"Hey AURA"** | Natural voice activation command. |
| **"AURA, Wake Up"** | Dedicated wake-up command inspired by traditional cinematic AI assistants. |
| **"Wake Up, Daddy's Home"** | Custom wake-up command for a Tony Stark / Iron Man-inspired experience. |
| **Desktop Automation** | Execute supported desktop, keyboard, mouse, browser, and system actions. |
| **System Control** | Control supported system functions and desktop operations. |
| **Persistent Memory** | Store and retrieve useful information across sessions. |
| **Hybrid Interaction** | Switch between voice and keyboard-based interaction. |
| **Custom Microphone** | Select the microphone used for voice input. |
| **Custom Speaker** | Select the speaker, headset, or other output device. |
| **Web Research** | Retrieve and process information through supported online capabilities. |
| **Browser Interaction** | Perform supported browser-based tasks and automation. |
| **File Processing** | Work with supported local files and processing workflows. |
| **Agent Mode** | Allow A.U.R.A to perform supported actions through its tool system. |
| **Plugin System** | Extend A.U.R.A through modular plugins. |
| **Face Unlock** | Optional camera-based facial recognition for authorization. |
| **Room Checking** | Monitor the room through the camera with a draggable preview window. |
| **Assistant Customization** | Configure AI, voice, audio devices, and assistant preferences. |
| **Modular Architecture** | Separates core logic, actions, memory, plugins, configuration, UI, and voice components. |
| **GOD'S EYE (OSIRIS)** | Embedded view of OSIRIS, loaded from [osirisai.live](https://osirisai.live) inside A.U.R.A. |

---

## GOD'S EYE — OSIRIS

GOD'S EYE opens [osirisai.live](https://osirisai.live) in a floating panel
inside A.U.R.A. The panel can be moved, resized, minimized, or expanded to fill
the A.U.R.A. window. Its browser profile is stored locally so supported site
data can persist between sessions. An internet connection and working WebGL2
support are required for the OSIRIS experience; when the embedded renderer
cannot provide WebGL2, A.U.R.A. can use its optional Edge browser engine.

GOD'S EYE displays the OSIRIS website; it does not provide A.U.R.A.-specific
route plotting or location controls. External links are handled in A.U.R.A.'s
in-app browser rather than opening the system browser.

**Credit:** GOD'S EYE uses the OSIRIS project by
[Simplifai Soul](https://github.com/simplifaisoul/osiris), served from
[osirisai.live](https://osirisai.live).

---

# What's New in v2

A.U.R.A v2 significantly expands the original assistant architecture.

### AI & Local Intelligence

- Gemini Live remains the default cloud AI mode.
- Added **Local AI Only** mode.
- Added **Gemini + Local Fallback** mode.
- Added support for **Ollama**.
- Added support for **LM Studio** and OpenAI-compatible local endpoints.
- Added provider-aware model selection.
- Added local model status and availability detection.
- Added local agent/tool execution.
- Added configurable local model selection.
- Added local fallback when Gemini Live encounters connection or transport failures.

### Voice & Speech

- Added dedicated wake-up system.
- Added **"Hey AURA"** activation.
- Added **"AURA, Wake Up"** activation.
- Added **"DADDY's Home"** custom command.
- Added local Vosk speech recognition.
- Added offline Kokoro ONNX speech synthesis.
- Added British `bm_george` local voice.
- Added Edge TTS support.
- Added ElevenLabs support.
- Added configurable microphone selection.
- Added configurable speaker/output selection.
- Added continuous local microphone processing.
- Added configurable voice selection per TTS provider.
- Added selected-TTS support for Gemini spoken responses during fallback operation.

### Desktop & Security

- Expanded desktop automation.
- Added face unlock.
- Added room checking.
- Added confirmation gates for potentially sensitive agent actions.
- Added workspace restrictions for local agent tools.

### Background Assistant (v2.7.0)

![AURA Background Assistant](image.png)

- Keep A.U.R.A. running in the system tray or macOS menu bar after closing the main window.
- Optionally listen for the offline **"Hey AURA"** wake phrase using Vosk; the listener runs locally and can be paused or resumed from the tray menu.
- Open a floating voice orb for wake-word sessions, with a response panel for Markdown, scrolling, copy, text follow-ups, and Stop/Close controls.
- Start A.U.R.A. in the background with `python main.py --background`, configure launch at login, and customize listening and response behavior.

### CAD Designer (v2.7.0)

- Create 3D designs from typed or spoken requests, with guided questions to collect missing design details and choices.
- Build common Inline, Flat, and V-type engine layouts with deterministic parametric templates; other supported objects use the configured AI model route.
- Review builds in the built-in local WebGL viewer and save versioned projects as STL, OBJ, or GLB.
- Validate generated CAD code before running it in an isolated worker, check resulting meshes, and optionally reuse validated parametric parts from a local cache.
- Install the optional CAD dependencies from `requirements-cad.txt`; A.U.R.A. prompts for approval if a required package is missing.

### Room Watch Telegram Intruder Alerts & Remote Lock (v2.8.1)

- **Opt-in (OFF by default):** Extends Room Watch with silent intruder alerts sent to a paired Telegram chat through a free-plan Cloudflare Worker + D1 relay (`relay/`). With the feature off, A.U.R.A. behaves exactly as before.
- **Zero-cost, no bot token on the PC:** The developer deploys the relay once using Wrangler secrets (`BOT_TOKEN`, `WEBHOOK_SECRET`). Users pair via a single-use `t.me/<bot>?start=<code>` link or QR code (expires in 10 minutes), send a test alert, or unlink from the Initialisation screen, Room Watch `⚙` settings, or Customise Assistant. Device secrets are stored only in the OS credential store (`keyring`).
- **Two-stage CPU detection:** Reuses the single Room Watch camera stream with OpenCV's built-in HOG person detector (Apache 2.0 / 3-clause BSD) plus the existing YuNet (MIT) + SFace (Apache 2.0) models. Suppresses alerts whenever the enrolled owner is visible, confirms detections across multiple frames, labels distant/hidden faces as **Unidentified person**, and enforces a configurable cooldown (default 2 minutes).
- **Silent remote lock:** Alert replies include one-time **YES, lock** and **NO** buttons that expire after 2 minutes and are accepted only from the paired chat. A.U.R.A. polls `/commands` only for 2 minutes after an alert (every 2 seconds), locks silently (Windows `LockWorkStation`, plus macOS/Linux equivalents with error reporting), and replies **"PC locked"** only after confirmation. Diagnostics go only to `logs/room_watch_alerts.log`.
- **Setup guide:** See [`docs/ROOMWATCH_ALERTS.md`](./docs/ROOMWATCH_ALERTS.md).
- **Privacy:** When enabled, alert JPEG photos pass through Cloudflare and Telegram (never saved on disk or in D1, and face embeddings are never uploaded). Inform anyone who shares the monitored space and follow local law.
- **Limits:** Your PC must be awake, online, and running Room Watch; the shared relay uses free-tier quotas (100,000 Worker requests/day, 10 ms CPU/request, D1 free limits); your webcam LED may turn on; typical webcams cannot identify faces at 10 m; macOS locking uses `pmset displaysleepnow` and requires immediate password lock in System Settings.
- **Pending manual testing:** Real-hardware verification of owner alone, stranger, owner + stranger, hidden face, low light, offline behaviour, YES/NO/late button taps, locked-screen camera access, real-world detection/recognition distances, live Cloudflare/Telegram deployment, and macOS/Linux locking.

### Architecture

- Added modular plugin architecture.
- Improved separation between core assistant components.
- Expanded customization capabilities.
- Improved local AI configuration and provider management.

### Neural Mode

- Added a second HUD mode for an interactive, CPU-bounded neural map of a selected drive.
- The initial map shows up to three directory levels from its current root and renders a sparse brain-like clustered projection rather than a tree or circular graph.
- Click a folder node to open it as the new map root. Use **Previous map** to return through the navigation history.
- The same navigation is available by voice or typed command, for example: `show the map of folder Projects`.
- Neural Mode supports pan, zoom, transverse and longitudinal rotation, slow ambient motion, search, category filters, and a collapsible drive selector positioned below the weather overlay.
- Notifications are positioned below the active Neural Mode dialogue when that mode is selected.
- Large drives use bounded rendering and background scanning so the neural map does not delay assistant responses on CPU-only systems.

---

# Local AI

A.U.R.A keeps **Gemini Live as the default AI system**, while providing local alternatives for users who want to run AI processing on their own computer.

Local AI can be configured through:

**Customize → Local AI / STT / TTS Settings**

The three available modes are:

### Gemini Key Only

Uses Gemini as the assistant's AI engine.

A valid Gemini API key is required.

### Local AI Only

Runs the AI pipeline locally.

This mode does not require a Gemini API key.

### Gemini + Local Fallback

Gemini remains the primary AI system.

If Gemini becomes unavailable because of a connection or Live transport failure, A.U.R.A can switch to the configured local provider.

---

# Supported Local AI Providers

## Ollama

A.U.R.A can communicate with locally running Ollama models.

Example models include:

```text
qwen2.5:1.5b
llama3.2:1b
qwen2.5:3b
llama3.2:3b
```

The default Ollama endpoint is:

```text
http://127.0.0.1:11434
```

A.U.R.A can query a reachable provider for available models, while models still need to be installed separately.

For low- to mid-range computers, smaller quantized models are recommended because they generally require less memory and can provide lower inference latency.

---

## LM Studio

A.U.R.A also supports LM Studio through its OpenAI-compatible local server.

The default endpoint is:

```text
http://127.0.0.1:1234/v1
```

The local model must be loaded in LM Studio and its server must be started before A.U.R.A can communicate with it.

---

# Offline Voice & Speech

A.U.R.A v2 provides a complete local voice pipeline.

The local voice architecture consists of:

```text
Microphone
    ↓
Vosk Speech Recognition
    ↓
Wake-Up / Voice Input
    ↓
Local AI Provider
    ↓
Agent / Action Processing
    ↓
Text Response
    ↓
Kokoro / Edge TTS / ElevenLabs
    ↓
Selected Speaker
```

## Speech Recognition

Local speech recognition uses **Vosk**.

A.U.R.A processes microphone audio continuously as it arrives rather than waiting to perform a second full pass over the entire utterance.

This reduces unnecessary processing and improves local responsiveness.

Vosk models are downloaded once and cached locally when required.

---

## Text-to-Speech

A.U.R.A supports multiple speech synthesis engines:

| TTS Engine | Type | Internet |
|---|---|---|
| **Kokoro** | Local / Offline | Not required |
| **Edge TTS** | Online | Required |
| **ElevenLabs** | Online | Required + API key |

### Kokoro

Kokoro provides the default CPU-friendly offline speech system.

The local British voice is:

```text
bm_george
```

Kokoro also provides multiple voice groups and languages through the voice selector.

The selected voice is remembered independently for each TTS engine.

---

# Gemini + Local TTS

When using:

**Gemini + Local Fallback**

A.U.R.A can keep Gemini as the responding AI while using the selected local or online TTS engine for spoken output.

The option:

**Use selected TTS voice for Gemini responses**

allows Gemini-generated responses to be spoken using the selected TTS provider.

If local-provider synthesis fails, A.U.R.A can fall back to Gemini-generated audio when available.

---

# Voice & Device Customization

A.U.R.A allows users to select individual audio devices.

### Microphone

The user can select which microphone A.U.R.A uses for voice input.

### Speaker

The user can select which speaker, headset, or other output device A.U.R.A uses for speech.

This makes A.U.R.A suitable for systems with multiple microphones, speakers, headsets, or virtual audio devices.

---

# Wake-Up System

A.U.R.A v2 introduces a dedicated wake-up system designed for hands-free interaction.

Supported commands include:

```text
Hey AURA
AURA, Wake Up
Wake Up, Daddy's Home
```

The wake-up pipeline is designed to allow A.U.R.A to remain available without requiring continuous manual interaction with the interface.

---

# Agent Mode

A.U.R.A includes an agent system capable of executing supported tools and workflows.

Agent tools operate within the configured workspace sandbox.

Potentially sensitive actions such as:

- File overwrites
- Application launching
- Other configured system actions

can require confirmation before execution.

To extend the agent, tools can be added as typed and documented functions within the agent tool system.

## Confirmed File and Windows Settings Access

The `list_folder`, `read_file`, `search_files`, `get_file_info`, `create_folder`,
`create_file`, `write_file`, `copy`, `move`, `rename`, and `delete` tools show a
confirmation note before acting. File reads are text-only and capped at 2 MB;
searches and batches are bounded. Delete sends items to the Recycle Bin/Trash.
Protected system, credential, A.U.R.A source/configuration, and drive-root
locations cannot be modified; protected reads require the highest confirmation.
Session read grants are kept in memory and can be revoked under Customize →
Permissions. Permission decisions are appended to `memory/file_access_audit.jsonl`.

The Windows settings tool currently allows changing the current user's app
theme, hidden-file visibility, and file-extension visibility; UAC status is
read-only. Each change is confirmed, read back for verification, and recorded
for session undo. System-wide settings requiring administrator elevation are
not exposed until a safe, verifiable UAC helper is available. To add a setting,
add a `SettingSpec` to `core/windows_settings.py` with explicit values, getter,
setter, registry location, risk, and reversibility; never add a generic command
runner.

## Agent Mode, IDE Coding & Workflows

The generalized agent can plan arbitrary multi-step tasks using registered browser, screen, files, web research, Python sandbox, and application-launch tools. Each step has bounded execution, deterministic checks, optional Gemini evidence verification, and a final evidence check. Ambiguous plans ask one clarification question instead of guessing.

Phase 2 IDE coding is available through the `ide_agent` plugin. It detects an explicit or active project root, reads and searches files, applies atomic unified diffs with rollback, runs whitelisted tests, and shows large changes for confirmation. It never writes `.git`, secrets, or files outside the project root.

Phase 3 workflows are available through the `workflows` plugin for YouTube Markdown notes and verified FFmpeg edits. Successful plans are stored in `memory/agent_plans.json`; recurring goals are persisted in `memory/agent_schedule.json`. Safe defaults are configured under `agent:` in `config.yaml`.

Example requests:

```text
AURA, research three sources about battery recycling and write a linked report.
AURA, add login validation to this project and run the tests.
AURA, turn this YouTube video into timestamped Markdown notes.
AURA, trim the video from 00:01:00 to 00:02:30 and verify the new file.
```

---

# Agent Tool Calling

For local providers, tool support depends on the capabilities reported by the selected model/provider.

Ollama capability information can be checked automatically.

LM Studio may not always expose capability metadata. If a loaded model supports tool calling but its endpoint does not report that capability, tool calling can be explicitly enabled through the configuration.

Example:

```yaml
agent:
  tool_calling: true
```

Using:

```yaml
agent:
  tool_calling: auto
```

allows A.U.R.A to disable agent actions when tool support cannot be confirmed.

---

# Plugin Architecture

The `plugins/` system allows A.U.R.A to be extended through independent modules.

Plugins can introduce additional:

```text
Automation capabilities
Integrations
Commands
Tools
Workflows
Assistant functions
```

This keeps optional functionality separate from the core assistant and provides a foundation for expanding the A.U.R.A ecosystem.

---

## In-App Web Browser

A.U.R.A can open any website in its own floating HUD window, on a typed or spoken command, without opening the PC's browser. Say **"Run YouTube in you"** and YouTube appears in a draggable, resizable window with the A.U.R.A frame around it.

### Commands

Say or type a command that ends with where to run it (`in you`, `inside yourself`, `in aura`, `in your browser`, `in your window`, `here`, `in-app`).

| You say | What happens |
|---|---|
| `Run YouTube in you` | Opens YouTube in the A.U.R.A browser |
| `Open github dot com in you` | Opens a spoken domain |
| `Launch w3schools inside yourself` | Opens a known site by name |
| `Open codepen in you` | Unknown names are tried as `name.com`, then fall back to a web search |
| `Search lo-fi music on YouTube in you` | Runs a search on that site (YouTube, Google, Wikipedia, GitHub, Reddit, Amazon, Maps and more) |
| `Go to localhost:3000 in you` | Opens local web apps and dev servers |
| `Close the browser` | Closes the window and stops any playback |

Supported verbs: run, open, launch, start, load, show, play, go to, browse, visit, bring up, pull up, take me to, navigate to. A command without a place to run it ("open YouTube") is passed to the assistant as usual. Around 90 popular sites are recognised by name; anything else can be given as a domain or full URL.

### The window

- **Draggable** by its header and **resizable** from every edge and corner. Double-click the header to maximize.
- Opens at **3x the size of the news/briefing panel**, kept inside your screen.
- Toolbar: back, forward, reload/stop, address bar, sound on/off, and an **↗** button that opens the current page in your normal PC browser.
- The address bar accepts URLs, site names, search words and local `.html` file paths.
- Logins and cookies are saved between sessions. To sign out of everything, delete `config/browser_profile` (and `config/edge_profile` if present).
- A page's own fullscreen button works (for example on YouTube).
- Closing the window stops playback.
- While a page is playing sound, A.U.R.A's microphone closes so it does not answer the video. Press **F4** to talk, or type. The mic reopens when the page goes quiet.

### Two engines

| Engine | Used for | Can play |
|---|---|---|
| **Built-in** (Chromium via QtWebEngine) | Everything by default, including YouTube | Most sites; VP9, AV1, Opus, MP3 video and audio |
| **Edge** (Windows WebView2) | Sites that need H.264 video, picked automatically | Instagram reels, Twitch, TikTok, Facebook, X, Reddit, Vimeo |

The built-in engine cannot decode H.264 or play protected (DRM) video. On those sites A.U.R.A routes the page to the Edge engine automatically when it is installed. The window header then reads **BROWSER · EDGE**. Only one browser window is open at a time, and a new one takes the position of the old one.

Streaming services such as Netflix, Prime Video, Disney+ and Hotstar are also routed to the Edge engine, but protected playback is not guaranteed there. If a site will not play, use the **↗** button to open it in your PC browser.

If the Edge engine is not installed, a notice strip appears on those sites explaining why video stays black, with a button to open the page in your PC browser. When Edge is installed, the strip also offers **PLAY HERE · EDGE ENGINE**.

### Setup

```bash
# Required: the built-in browser
pip install PyQt6-WebEngine

# Optional, Windows only: the Edge engine (Instagram reels, Twitch, TikTok ...)
pip install pythonnet pywebview
```

- Install the packages into the **same Python** that runs A.U.R.A, then restart it.
- `pywebview` is only used to supply the WebView2 `.dll` files and is never imported. If you prefer not to install it, put `Microsoft.Web.WebView2.Core.dll`, `Microsoft.Web.WebView2.WinForms.dll` and the `runtimes` folder in `lib/webview2/`, or point the `AURA_WEBVIEW2_DIR` environment variable at them.
- The WebView2 runtime is built into Windows 11 and up-to-date Windows 10 with Edge.
- If `PyQt6-WebEngine` is missing, only the browser feature is disabled and the rest of A.U.R.A starts normally.

To open **every** site in the Edge engine when it is available, set `_BR_PREFER_EDGE = True` in `ui.py`.

### Use it from plugins and actions

These methods on the UI object are thread-safe, so they can be called from any worker thread:

```python
ui.open_in_browser("youtube")                 # a site name, domain or URL
ui.search_in_browser("lo-fi music", "youtube")  # query, site (default: google)
ui.close_browser()
```

### Good to know

- Voice commands are recognised from the live transcript. After one is handled, A.U.R.A suppresses Python-initiated opens in the PC browser for about 10 seconds so the page does not open twice.
- Sign-in pop-ups ("Sign in with Google" and similar) open in their own small window and keep their connection to the page that opened them. Google may still refuse sign-in in the built-in engine; the Edge engine may fare better.
- Downloads started in the built-in engine are saved to your Downloads folder.
- Browser data stays on your PC, in `config/`.

### Troubleshooting

| Problem | Fix |
|---|---|
| Reels or other videos stay black and there is no **PLAY HERE · EDGE ENGINE** button | Install `pythonnet` and `pywebview` in the same Python as A.U.R.A, then restart |
| `ERR: Edge engine could not start (...)` in the log | A.U.R.A has fallen back to the built-in browser. Check that the WebView2 runtime is installed |
| `ERR: The in-app browser needs the QtWebEngine package` | `pip install PyQt6-WebEngine` |
| Log shows `Browser video support — H.264 no` | Expected for the built-in engine; the Edge engine handles those sites |
| "Run X in you" does nothing | Make sure the command ends with `in you` (or one of the other phrases above) |

---

# Architecture

A.U.R.A v2 follows a modular Python architecture:

```text
A.U.R.A v2
│
├── actions/          # Desktop and system actions
├── config/           # Configuration and preferences
├── core/             # Core assistant and voice logic
│   └── agent/         # Typed registry, planning, verification, safety, scheduling
├── dashboard/        # Dashboard components
|-- earth/            # GOD'S EYE OSIRIS panel and compatibility services
├── memory/           # Persistent memory system
├── plugins/          # Plugin architecture
│   ├── ide_agent/     # IDE-independent coding tools and adapters
│   ├── workflows/     # YouTube notes and FFmpeg workflows
│   └── *_tool.py      # General browser, screen, files, research, sandbox tools
├── voices/           # Voice-related resources
│
├── aura/             # Local AI and agent components
│   └── agent/        # Local agent and tools
│
├── scripts/          # Setup and model utilities
├── tests/            # Focused application tests
│
├── main.py           # Application entry point
├── ui.py             # User interface
├── setup.py          # Setup configuration
├── config.yaml       # Runtime configuration
├── requirements.txt  # Python dependencies
└── .gitignore
```

This structure allows individual systems to be developed and maintained independently while keeping the main assistant modular and extensible.

---

# Voice Pipeline

The complete voice architecture can be represented as:

```text
                    ┌─────────────────┐
                    │   Microphone    │
                    └────────┬────────┘
                             │
                             ▼
                    ┌─────────────────┐
                    │ Wake Detection  │
                    └────────┬───────┘
                             |
                             ▼
                    ┌────────────────┐
                    │ Voice / Vosk    │
                    │ Recognition     │
                    └────────┬──────┘
                             │
                             ▼
                 ┌───────────────────────┐
                 │      AI Processing      │
                 │                         │
                 │ Gemini / Ollama /       │
                 │ LM Studio               │
                 └────────────┬─────────┘
                              │
                              ▼
                    ┌─────────────────┐
                    │ Agent / Actions │
                    └────────┬───────┘
                             │
                             ▼
                    ┌─────────────────┐
                    │ Text Response   |
                    └────────┬───────┘
                             │
                             ▼
                 ┌────────────────────────┐
                 │       TTS Engine        │
                 │                         │
                 │ Kokoro / Edge /         │
                 │ ElevenLabs              │
                 └────────────┬──────────┘
                              │
                              ▼
                    ┌─────────────────┐
                    │ Selected Output │
                    │    Speaker      |
                    └───────────────┘
```

---

# Installation

## 1. Clone the repository

```bash
git clone https://github.com/gitsdp-dev/A.U.R.A_v2-CodeCrafters.git
cd A.U.R.A_v2-CodeCrafters
```

## 2. Install dependencies

```bash
python setup_env.py
```

The setup script selects an installed Python 3.10–3.14 (preferring 3.12),
creates `.venv`, and installs the core requirements. Optional audio and Windows
integrations can be installed from `requirements-optional.txt`; failure to
install an optional package does not block core setup.

`setup.py` installs `requirements.txt`, `requirements-optional.txt`, and
`requirements-cad.txt`. When run with Python 3.12, it installs into that
interpreter's environment. When run with another Python version, it creates or
uses `.venv` with Python 3.12; Python 3.12 must be installed, and any existing
`.venv` with a different version is left untouched and reported.

Run A.U.R.A using the new environment:

```powershell
.\.venv\Scripts\python.exe main.py
```

```bash
./.venv/bin/python main.py
```

For the full local voice setup, download the required Vosk and Kokoro ONNX models:

```powershell
.\.venv\Scripts\python.exe setup.py
```

Alternatively, download the required models manually:

```powershell
.\.venv\Scripts\python.exe scripts\download_models.py
```

Install the real FFmpeg distribution for your OS and ensure both `ffmpeg` and
`ffprobe` are available on `PATH` for audio/video conversion and inspection.

---

# Running A.U.R.A

Just start the program by typing:

```bash
python main.py
```

The **Create Shortcut** button writes to the operating system's real Desktop
(including redirected OneDrive and XDG Desktop locations). It uses the project
`.venv` interpreter when A.U.R.A is running outside that environment, otherwise
the interpreter that launched A.U.R.A; Windows prefers `pythonw.exe` from that
same interpreter folder. Compiled builds link directly to the application.

# Configuration

Runtime configuration is primarily controlled through:

```text
config.yaml
```

This includes settings related to:

- AI provider
- Local model
- Audio device
- Voice settings
- Model paths
- Wake word
- Workspace sandbox
- Agent limits
- Tool calling

The application also maintains its AI/API configuration separately.

Existing Gemini configuration files remain compatible with the newer setup flow.

---

# Notifications

A.U.R.A. can collect application notifications published through its local
notification bus and, where permitted, desktop notifications. New items appear
as in-window toasts below the draggable weather widget; notification history
can be opened by saying **"AURA, show and read all notifications"** (or "show
me all notifications", "read my notifications", or "any new notifications").
Use **"stop"** or **"skip"** to interrupt an active local readout. Notifications
can also be enabled or disabled in the notification-center panel.

Notification text is stored in `memory/notifications.json`, scored and spoken
locally. It is not sent to Gemini or another online service. OTP and
verification-code text is withheld from speech by default; set
`read_sensitive_notifications` to `true` in `config/api_keys.json` to allow it.
The remaining settings in that file are `notifications_enabled`,
`toast_timeout_seconds` (4.0-5.0 seconds), `max_visible_toasts`,
`max_stored_notifications`, `app_priority_overrides`, and `blocked_apps`.
Blocked apps are not captured or displayed.

On Windows, A.U.R.A. first requests permission through WinRT
`UserNotificationListener`. Unpackaged Python applications are commonly denied
that permission; A.U.R.A. then attempts a read-only poll of the Windows
notification database. On Linux, notification capture uses the D-Bus
notification monitor and may be denied by the session bus policy. macOS system
notification capture is not currently supported and may require Full Disk
Access. Application notifications remain available on every platform.

Plugins can publish local notifications without depending on the UI:

```python
from core.notifications.bus import notify

notify("My plugin", "Task finished", "Your export is ready.", priority=60)
```

### Manual notification checks

- Trigger a Windows desktop notification and check that its in-window toast is
  aligned below the weather widget and fades after about 4.5 seconds.
- Hover over a toast to pause/reset its timer; verify **Close** and **Maximize**.
- Publish a notification with the plugin `notify()` helper and confirm it
  appears in the toast stack.
- Say **"AURA, show and read all notifications"** and check priority ordering.
- Say **"stop"** during readout and confirm the local voice stops.

---

# System Controls

The **System Controls** toolbar icon opens a local panel for volume and mute,
brightness, Wi-Fi, airplane-mode radio handling, energy saver, Live Captions,
Night light, accessibility features, and audio output devices. The UI shares
A.U.R.A.'s existing palette and uses worker threads for operating-system calls.
Every applied state is read back before A.U.R.A. reports success. Windows is
the primary supported platform; other platforms show unavailable controls
instead of pretending a change succeeded.

Voice commands include:

- "Open system settings", "open quick settings", "show system controls", and
  "close system settings".
- "Set volume to 50 percent", "volume 30", "mute", "unmute", and "increase
  volume by 10".
- "Set brightness to 50 percent", "brightness to minimum", and
  "increase/decrease brightness".
- "Turn Wi-Fi on/off", "list Wi-Fi networks", "connect to `<network>`",
  "disconnect Wi-Fi", and "which Wi-Fi am I connected to".
- "Turn airplane mode on/off", "turn energy saver on/off", and
  "turn live captions on/off".
- "Turn night light on/off", "set night light strength to 60 percent", and
  accessibility requests such as "enable narrator", "enable sticky keys",
  "enable high contrast", "enable mono audio", and "set text size to 150
  percent".
- "Switch audio output to `<device>`", "which speaker is being used", "what is
  the volume", and "is night light on".

Wi-Fi radio-off and airplane-mode-on requests require confirmation unless the
command includes "confirm" or "force"; the panel always asks before making
those changes. Wi-Fi passwords are entered only in the masked panel prompt,
are not logged or saved by A.U.R.A., and Windows stores the resulting profile.
System Controls does not require a paid service or cloud API. A.U.R.A.'s
optional Gemini and other third-party AI integrations remain subject to their
providers' terms and pricing; the Local AI configuration can be used without a
Gemini key.
Voice requests to change a system setting open A.U.R.A.'s System Controls
panel and use the same verified controls as its tiles and sliders. If Windows
denies an operation that can be retried with elevated permissions, A.U.R.A.
starts elevated and requests UAC approval at launch when needed. The desktop
shortcut and `python main.py` use the same startup check. If approval is
cancelled, the application exits without running.

Windows-specific notes:

- Wi-Fi state is read from the Windows Radio API or the hardware/software
  radio status reported by `netsh`. Radio toggling first tries the Windows
  Radio API, then the named WLAN adapter; if Windows denies that operation,
  the adapter command can be retried after per-operation UAC approval.
- Airplane mode is approximated by saving and changing radio states because
  Windows does not expose a public airplane-mode switch. The previous states
  are held for the current app session.
- Energy saver is configured through the current power plan's DC threshold.
  It is unavailable on desktops without a battery; actual behavior depends on
  the Windows build and power-plan policy.
- Night light reads and updates Windows' native per-user CloudStore settings,
  including its enabled state and intensity. Its registry format is
  undocumented and may vary by Windows build; A.U.R.A. reports unsupported or
  malformed formats instead of applying a display-only gamma-ramp imitation.
- Output-device switching uses Windows' undocumented `IPolicyConfig` COM
  interface. If that interface is unavailable or blocked, the switch is
  reported as failed.
- Brightness uses the installed display controller when available and falls
  back to Windows WMI for displays exposing the native brightness interface.
  Some desktops and external monitors do not expose adjustable brightness.
  Volume uses the Windows master audio endpoint.
- macOS and Linux controls are currently unavailable; the panel disables them
  with a platform-support message.

### Manual System Controls checklist

- Toggle Wi-Fi, airplane mode, energy saver, Live Captions, and Night light;
  compare each tile with the OS read-back. Confirm Wi-Fi-off and airplane-mode
  confirmations can be accepted or cancelled.
- Scan Wi-Fi networks; connect to a saved network and a new secured network;
  verify the SSID, disconnect, and forget a saved profile. Ensure passwords
  never appear in logs, notifications, or spoken responses.
- Toggle every accessibility control and text size; verify the matching
  Windows setting and try the More Settings links.
- Switch the default audio output, change volume/mute and brightness, and
  confirm displayed percentages match the OS afterwards.
- Test every voice example above, including numeric words, status questions,
  panel open/close, explicit confirmation, and verified spoken responses.
- Check the top-right close button on the main panel and each submenu, Escape
  behavior, keyboard focus, and panel placement within screen bounds near the
  toolbar without covering weather or notifications.
- Test denied/admin-only access, unsupported monitors, desktops without a
  battery, missing Live Captions, and non-Windows platforms; verify each
  failure remains visible and is never reported as success.

---

# Testing

Focused voice and agent checks can be run with:

```bash
python -m unittest tests.test_voice_agent
```

The Kokoro synthesis test runs when the required model files are available; otherwise, it reports a skip.

### Manual Test Checklist

1. Fresh setup with Gemini and an existing API key.
2. Fresh Local AI Only setup without a Gemini key.
3. Existing installation using an older `api_keys.json`.
4. Start and stop Ollama and verify provider/model refresh.
5. Start and stop LM Studio and verify provider status.
6. Switch between Ollama and LM Studio.
7. Verify Vosk recognition and local model responses.
8. Verify Kokoro, Edge TTS, and voice output.
9. Test Gemini + Local Fallback after making Gemini unavailable.
10. Restore Gemini and verify reconnection.
11. Verify missing STT/TTS packages are reported instead of crashing the application.
12. Test ElevenLabs voice configuration and voice refresh.
13. Test Edge TTS voice selection.
14. Test microphone and speaker selection.
15. Test wake-up commands.
16. Test agent confirmation behavior.

---

## Screen Agent

Screen Agent operates desktop apps through their operating-system accessibility
trees; it does not use screenshots or a vision model in its default path.

### Install and choose a local model

Install the open-source CLI separately, then restart A.U.R.A.:

```powershell
npm install -g agent-desktop
```

In A.U.R.A.'s **Plugin Settings → Screen Agent**, leave **Model engine** on
`auto` to try deterministic commands first and then A.U.R.A.'s configured local
model. For CPU-only use, install Ollama and choose a small instruct model such
as `qwen2.5:3b` or `llama3.2:3b` in A.U.R.A.'s existing Local AI settings. The
model name and Ollama endpoint are read from that configuration; choose a model
that fits your memory and CPU budget.

### Settings and privacy

Screen Agent settings include enable/disable, engine (`auto`, `local`, or
`gemini`), step and prompt-token limits, optional Gemini escalation, app
allow/deny lists, and physical input. Physical mouse/keyboard input is off by
default; enabling it may interfere with other work. Password managers and
banking/payment apps are blocked by default. You can add further denied apps or restrict access to an allow list.

Accessibility text stays on-device by default. Gemini is unavailable for
screen tasks until **Allow accessibility text to be sent to Google Gemini** is
explicitly enabled; escalation is also off by default. Gemini uses A.U.R.A.'s
existing API key and text-model configuration. Destructive actions and typing
into password-like fields require confirmation.

### Limits

Apps with incomplete accessibility trees may expose few or no usable controls.
Some apps or windows run elevated and may require A.U.R.A. to be run elevated
as well. Screen Agent cannot safely operate apps blocked by its default or user defined deny list.

---

# Project Status

A.U.R.A v2 is actively under development.

The architecture and feature set may continue to evolve as new:

- AI providers
- Automation capabilities
- Plugins
- Voice systems
- Agent tools
- Security features
- Integrations

are introduced.

---

# Contributions

Contributions are welcome.

You can contribute through:

- Bug fixes
- New features
- Plugin development
- UI improvements
- Voice-system improvements
- Local AI integrations
- Automation capabilities
- Agent tools
- Documentation
- Testing
- Performance improvements

For major changes, opening an issue before implementation is recommended.

---

# CodeCrafters

A.U.R.A is developed by **CodeCrafters**, an independent development team focused on:

- AI assistants
- Productivity software
- Developer tools
- Automation
- Experimental desktop applications

### GitHub

https://github.com/gitsdp-dev

### Instagram

https://instagram.com/_codecrafters._org_

---

# A.U.R.A Adaptive Intelligence (Self-Learning Subsystem)

A.U.R.A Adaptive Intelligence provides a high-performance, provider-agnostic, zero-hot-path-LLM learning layer that allows A.U.R.A to continuously adapt and improve from experience without model retraining, fine-tuning, or modifying any source code. Both the Gemini Live engine and the Local engine share one unified learning database, enabling offline local models to benefit from lessons learned during cloud sessions and vice versa.

> **Official GitHub Version**: Optimized for GitHub releases. All learned experiences, skills, and preferences are stored portably and locally in `memory/learning.db` inside your repository directory alongside existing local state.

---

### How to Use & Controls

1. **Learning Mode Toggle (Settings Drawer)**:
   - Click the **⚙ Gear Icon** in the top navigation bar to open the Quick Drawer.
   - Click **`◈  LEARNING MODE: ON`** to toggle self-learning on or off at any time (**enabled by default**).
   - When toggled OFF, self-learning is paused: no new experiences are recorded, and no background maintenance or reflection is executed.

2. **Knowledge Matrix HUD (`Ctrl+Shift+L`)**:
   - Access via the **`◈  KNOWLEDGE MATRIX`** button in the Settings Drawer or press **`Ctrl+Shift+L`**.
   - Inspect live statistics: total experiences, verified preferences, active skills, average confidence, and database size.
   - Browse the knowledge table, promote provisional observations to verified rules, manually edit lessons, or delete obsolete entries with a single click.
   - Run manual maintenance or purge all learned data safely at any time.

---

### Key Capabilities & Architecture

- **Levels 1–3 Self-Learning**: Covers episodic memory (Level 1), experience learning (Level 2), and behavioral adaptation (Level 3). The assistant adapts to your habits, corrects mistaken tool choices, and retains your explicit instructions without touching model weights.
- **Natural Language Correction Detection**:
  - Automatically identifies corrections and explicit instructions in English and Hinglish (`"always"`, `"never"`, `"remember"`, `"from now on"`, `"hamesha"`, `"kabhi mat"`, `"yaad rakhna"`).
  - Automatically infers rule scope: `global`, `project:<name>`, or `task_type:<type>`.
- **Zero Extra LLM Calls on Hot Path**:
  - Correction detection, outcome evaluation, confidence scoring, retrieval, and consolidation are 100% deterministic (regex/rules, SQLite FTS5 BM25, and mathematical models).
  - Voice responses and chat latency remain lightning-fast without burning API tokens.
- **Sub-30ms Hybrid Retrieval**:
  - Blends BM25 full-text matching, Bayesian Beta-distribution confidence scores, exponential recency decay, and scope specificity.
  - Benchmarked at `< 30ms` over 10,000+ stored records.
- **Prompt Injection Defense & Token Capping**:
  - Injected experience blocks are strictly capped at ~400 tokens (`chars/4` heuristic) and prioritized by score.
  - Anti-override sanitization strips adversarial instructions, ensuring third-party content or tool output never hijacks assistant instructions.
- **Automated Secret & PII Scrubbing**:
  - Every record passes through `core/learning/redaction.py` before hitting disk.
  - Google/Gemini API keys, OpenAI keys, GitHub tokens, AWS credentials, bearer tokens, passwords, and high-entropy base16/base64 strings are permanently scrubbed.
- **Optional Free-Tier Background Reflection**:
  - LLM-assisted reflection runs strictly in the background during idle periods and is disabled by default.
  - Protected by `LearningBudget`: token-bucket rate limiter, daily call caps, and exponential backoff with jitter on HTTP 429 quota exhaustion. Quota errors are handled silently without disturbing the user.

---

### Non-Negotiable Safety Guarantees

1. **Source Code is Immutable**: The self-learning engine writes solely to `memory/learning.db` and configuration. It never modifies application source code.
2. **Permissions Cannot Be Elevated**: Learned routines and procedures can never grant permissions, bypass user confirmation dialogs, or auto-execute dangerous operations (file deletions, system setting edits, terminal execution). A.U.R.A's native confirmation dialogs always take precedence.
3. **Transparent Curation**: Every learned preference and skill is fully user-viewable, editable, and deletable from the Knowledge Matrix. Deletions are real database deletions that remove entries from SQLite and FTS tables.
4. **Resilient Storage**: Features SQLite WAL mode, foreign keys, busy timeouts, automated periodic VACUUM/pruning, and auto-recovery with timestamped backups in case of sudden power loss.

---

# Native Computer-Use Engine (BUADive Rust Sidecar)

A.U.R.A.'s desktop automation layer integrates the **BUADive** Rust engine (vendored inside `native/buadive/`, MIT License, Copyright (c) 2026 Ali Sharjeel — see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and [native/buadive/UPSTREAM_CHANGES.md](native/buadive/UPSTREAM_CHANGES.md)) as a single persistent sidecar binary (`bin/aura-engine.exe`). Crediting Him for his Best efforts to make BUADive. Absolutely love his project. helped me a lot through making A.U.R.A's Screen Control Systems. 

### Three-Layer Architecture

| Layer | Role | Owns |
|---|---|---|
| **Gemini** | Brain | Understanding, planning, decisions, conversation (via the user's own API key and `model_router.py`) |
| **BUADive (Rust)** | Hands & eyes | Windows UI Automation, native input, tile-based change detection, waits, verification, steering hub |
| **A.U.R.A. (Python)** | Butler | Voice, wake word, personality, memory, tasks, confirmations, UI, proactive Butler policy |

### Build Steps (Contributors Only)

End users do **not** need Rust installed; ship the compiled `bin/aura-engine.exe` alongside A.U.R.A. (no self-updater or downloaded executables in Store builds).

```powershell
cd native\buadive
cargo build --release -p aura-engine
Copy-Item target\release\aura-engine.exe ..\..\bin\aura-engine.exe
```

### Privacy, Free-Tier Discipline & Attribution

- **Zero API keys in Rust:** Gemini calls are executed in Python via `core/gemini.py` and `model_router.py` through versioned JSON-RPC (`aura-engine/1.0`) over stdin/stdout.
- **No subscription CLIs or paid fallbacks:** Upstream `byos/` CLI runners, `byok/` HTTP clients, `reqwest`, `jev`, `buadive-app`, and GPL `tinyasr` were removed.
- **Quota discipline:** Clear local commands run with **0 model calls**; readiness probes, background pre-warm, and model-based pre-compaction are disabled; partial speech stays local; verification checks UIA + tile-based diff before sending screenshots.
- **Note on billing:** Free-tier limits are per Google AI Studio project and may change. If your API key has billing enabled, usage can incur charges that A.U.R.A. cannot detect on its own.
- **Safety & privacy:** Password fields are redacted from UI snapshots before leaving Rust; consequential actions require confirmation through `ConfirmationBroker` (deny-by-default); `cancel` and parent-exit release held inputs immediately. Screenshots stay in memory; traces are stored locally under `memory/engine/` and can be cleared via `clear_history`.
- **Legacy fallback:** Keep `screen_agent.backend` set to `"legacy"` in Screen Agent settings to force the previous Python backend, or `"auto"` (default) to use `aura-engine.exe` when bundled.

---

# License

This project is licensed under the **MIT License**.

See the `LICENSE` file for details.

---

# A.U.R.A

### Autonomous User-Responsive Assistant

## Your Desktop. Smarter Than Ever.

### Built by CodeCrafters.
