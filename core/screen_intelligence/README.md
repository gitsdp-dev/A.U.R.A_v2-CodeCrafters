# A.U.R.A. v2 Screen Intelligence

Provider-independent, accessibility-first, non-intrusive desktop & browser control subsystem.

## Architecture

```
AI Engine (Gemini / Local AI)
        │  (8 structured tools via actions/screen_intelligence.py)
        ▼
  TaskController (core/screen_intelligence/task_controller.py)
   ├── Perception   : DOMInspector (Playwright) → WindowsUIABackend (pywinauto)
   │                  → ScreenCaptureService (PrintWindow / mss)
   │                  → [Optional lazy] OCREngine (RapidOCR) / VisualGrounder (OpenCV)
   ├── Reasoning    : TargetResolver, ConfidenceEngine, TaskPlanner, RecoveryEngine
   ├── Execution    : BrowserExecutor (isolated profile) → DesktopExecutor (UIA patterns / PostMessage)
   │                  → InputArbiter (Silent / Polite / Direct) → KeyboardMouseFallback
   ├── Verification : StateVerifier (DOM/UIA/Filesystem), ActionVerifier, CompletionChecker
   └── Learning     : TaskRecorder, FailureAnalyzer, StrategyOptimizer (local SQLite + JSONL)
```

## Control Modes (`screen_settings.py`)

- **Silent**: Invisible channels only (isolated Playwright, UIA patterns, Win32 `PostMessage`). Physical input is never used; tasks needing physical input pause and notify the user.
- **Polite (default)**: Invisible channels first; physical input only when the user is idle (`GetLastInputInfo >= idle_threshold_s`), with cursor/focus save & restore and immediate abort on user input.
- **Direct**: User-approved takeover for the active task, still protected by the global emergency-stop hotkey (`ctrl+alt+shift+x`).

## Safety & Guarantees

- **Fresh Refs**: Every `element_id` is bound to the latest `epoch`. Any UI change invalidates all refs and requires a fresh `observe()`.
- **No Raw Coordinates from AI**: AI engines only call `observe`, `find_element`, `click_element`, `type_text`, `press_key`, `scroll`, `wait_for_state`, and `verify_state`.
- **Confirmation & Secrets**: Sensitive actions (`delete`, `send`, `submit`, `pay`, etc.) route through `core/confirm.py`; password/secret fields are never auto-typed.
- **Low Idle RAM**: `rapidocr_onnxruntime` and `cv2` are off by default and lazy-loaded only on first use.
