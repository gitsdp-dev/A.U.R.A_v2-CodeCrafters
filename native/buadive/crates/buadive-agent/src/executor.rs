use anyhow::{anyhow, Context, Result};
use buadive_core::{AppCommand, AppConfig, MemoryStore, SteeringHub};
use buadive_cursor::{
    apply_set_of_mark, candidates_to_number_annotations, capture_cv_region, capture_screenshot,
    capture_screenshot_with_som, capture_snippet, capture_snippet_sized, clear_screen_annotations,
    clipboard_read,
    clipboard_write_files, clipboard_write_image_file, clipboard_write_text,
    emergency_release_all_inputs, ensure_foreground_pointer_allowed, focus_window_by_hwnd,
    foreground_window_rect, format_som_legend, generate_arc_points, generate_ellipse_points,
    generate_star_points, hold_key, hover_point, manage_window_hwnd, mouse_click,
    mouse_drag_cancellable, mouse_scroll, relative_move, send_hotkey, show_screen_annotations,
    wait_for_visual_transition, wait_for_visual_transition_cancellable,
    AnnotationItem, AppCatalog, BatchCursorScope, ClipboardContent, CursorAnimator, DragOptions,
    EaseCurve, MouseButton, ScreenResolution, ScreenshotScope, WindowAction, shell_covering,
};
use buadive_cursor::input::{mouse_drag_drop_tracked, mouse_multi_drag_drop_tracked, draw_paced};
use buadive_providers::ChatImage;
use buadive_uia::{BrowserTab, UiNode, UiSnapshot, UiaChangeSignal, UiaEngine, WindowInfo};
use serde_json::Value;
use std::sync::Arc;
use std::time::{Duration, Instant};

#[cfg(target_os = "linux")]
pub(crate) use crate::games::repeat_game::{
    game_window as cookie_window, repeat_game_requested, repeat_game_target,
};

#[derive(Debug, Clone)]
pub struct ExecutedImageMeta {
    #[cfg(target_os = "linux")]
    pub(crate) progress_frame: Option<buadive_cursor::LumaFrame>,
    pub width: u32,
    pub height: u32,
    pub encode_ms: u64,
    pub encoded_bytes: u64,
    pub is_snippet: bool,
}

#[derive(Debug, Clone)]
pub struct ExecutedAction {
    /// None for ordinary actions. A missed condition must invalidate the batch suffix.
    pub watch_matched: Option<bool>,
    #[cfg(target_os = "linux")]
    pub(crate) opened_fallback: bool,
    pub tool: String,
    pub summary: String,
    pub output: String,
    pub duration_ms: u64,
    /// Offset from `execute_observed` start right before native OS dispatch began (D4.0).
    pub dispatched_at_offset_ms: u64,
    /// Time spent observing post-action visual/DOM settle (`cv_watch` + UIA refresh).
    pub observation_ms: u64,
    /// True only when real evidence confirmed an effect (DOM diff, CV change, watch hit, or direct read-only output).
    pub observed_effect: bool,
    pub cv_checked: bool,
    /// Multi-frame visual transition on one window, distinct from a moving animation.
    #[cfg(target_os = "linux")]
    pub(crate) settled_visual_change: bool,
    pub uia_full_snapshots: usize,
    pub image_meta: Option<ExecutedImageMeta>,
    /// Resolved panel bounds and target point when `tool == "scroll"` (used by D4.3 panel verification).
    pub scroll_panel_rect: Option<buadive_uia::Rect>,
    pub scroll_point: Option<(i32, i32)>,
    pub new_snapshot: Option<UiSnapshot>,
    pub attached_image: Option<ChatImage>,
    pub aborted_by_user: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct ShotTransform {
    pub orig_left: i32,
    pub orig_top: i32,
    pub orig_width: i32,
    pub orig_height: i32,
    pub img_width: i32,
    pub img_height: i32,
}

impl ShotTransform {
    pub fn to_screen_point(self, ix: f64, iy: f64) -> (i32, i32) {
        let iw = self.img_width.max(1) as f64;
        let ih = self.img_height.max(1) as f64;
        let x = self.orig_left + ((ix * self.orig_width as f64) / iw).round() as i32;
        let y = self.orig_top + ((iy * self.orig_height as f64) / ih).round() as i32;
        (x, y)
    }

    pub fn to_screen_rect(self, ix1: f64, iy1: f64, ix2: f64, iy2: f64) -> (i32, i32, i32, i32) {
        let (x1, y1) = self.to_screen_point(ix1.min(ix2), iy1.min(iy2));
        let (x2, y2) = self.to_screen_point(ix1.max(ix2), iy1.max(iy2));
        (x1, y1, (x2 - x1).abs().max(16), (y2 - y1).abs().max(16))
    }
}

#[cfg(target_os = "macos")]
type ActionSpeech = Arc<dyn Fn(&str) + Send + Sync>;

#[derive(Clone)]
pub struct ToolExecutor {
    pub uia: UiaEngine,
    pub cursor: Option<CursorAnimator>,
    pub apps: AppCatalog,
    pub memory: MemoryStore,
    pub uia_signal: Option<UiaChangeSignal>,
    pub numbers: Arc<crate::numbers::NumberOverlayStore>,
    pub(crate) last_shot: Arc<parking_lot::Mutex<Option<ShotTransform>>>,
    #[cfg(target_os = "macos")]
    action_speech: Option<ActionSpeech>,
}

/// Linux only moves the overlay for an action with an actual screen target.
/// A tool that hasn't specified a location can update the notch instead.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum ToolCue {
    Passive,
    Keyboard,
    Status,
    Spatial,
}

pub(crate) fn tool_cue(tool: &str) -> ToolCue {
    match tool {
        "hotkey" | "hold_key" | "escape" | "press" | "press_key" | "keypress" | "key"
        | "type_text" => ToolCue::Keyboard,
        "click" | "click_number" | "toggle" | "select" | "expand" | "scroll"
        | "drag" | "drag_drop" | "draw_strokes" | "highlight" | "annotate_screen" => ToolCue::Spatial,
        "inspect" | "read_page" | "screenshot" | "snippet" | "wait" | "watch_dom" | "list_windows"
        | "list_apps" | "list_files" | "read_file" | "memory_search" | "memory_read"
        | "clipboard_read" => ToolCue::Passive,
        _ => ToolCue::Status,
    }
}

#[test]
fn cursor_only_tracks_spatial_actions() {
    for tool in [
        "screenshot", "snippet", "inspect", "read_page", "watch_dom", "wait", "read_file", "list_apps",
        "list_windows", "memory_search", "clipboard_read",
    ] {
        assert_eq!(tool_cue(tool), ToolCue::Passive, "{tool}");
    }
    for tool in ["hotkey", "press", "hold_key", "key", "type_text", "press_key", "keypress", "escape"] {
        assert_eq!(tool_cue(tool), ToolCue::Keyboard, "{tool}");
    }
    for tool in ["open_app", "open_url", "window_control", "clipboard_write", "unknown"] {
        assert_eq!(tool_cue(tool), ToolCue::Status, "{tool}");
    }
    for tool in ["click", "click_number", "drag_drop", "annotate_screen", "toggle", "scroll", "highlight", "drag", "draw_strokes"] {
        assert_eq!(tool_cue(tool), ToolCue::Spatial, "{tool}");
    }
}

/// Short verbs for the notch and overlay. Never expose clipboard or typed content here.
pub(crate) fn action_label(tool: &str) -> &'static str {
    match tool {
        "open_app" => "Opening app",
        "open_url" => "Opening link",
        "switch_tab" => "Switching tab",
        "open_path" => "Opening file or folder",
        "list_apps" => "Finding apps",
        "list_files" => "Listing files",
        "read_file" => "Reading file",
        "list_windows" => "Finding windows",
        "window_control" => "Managing window",
        "focus_window" => "Switching windows",
        "click" => "Clicking",
        "type_text" => "Typing",
        "toggle" => "Toggling",
        "select" => "Selecting",
        "expand" => "Updating menu",
        "hotkey" | "press" | "press_key" | "keypress" | "key" => "Sending shortcut",
        "scroll" => "Scrolling",
        "drag" => "Dragging",
        "drag_drop" => "Dragging and dropping",
        "hold_key" => "Holding key",
        "relative_move" => "Moving pointer",
        "clipboard_copy_files" => "Copying files",
        "clipboard_read" => "Reading clipboard",
        "clipboard_write" => "Copying to clipboard",
        "draw_strokes" => "Drawing",
        "snippet" => "Capturing region",
        "screenshot" => "Capturing screen",
        "annotate_screen" | "highlight" => "Highlighting",
        "clear_annotations" => "Clearing highlights",
        "show_numbers" => "Showing numbers",
        "hide_numbers" => "Hiding numbers",
        "click_number" => "Clicking number",
        "app_control" => "Updating BUA Dive",
        "inspect" => "Reading controls",
        "read_page" => "Reading page",
        "wait" | "watch_dom" => "Watching for changes",
        "memory_save" => "Saving memory",
        "memory_search" => "Searching memory",
        "memory_read" => "Reading memory",
        _ => "Working",
    }
}

pub(crate) fn action_caption(tool: &str, args: &Value) -> String {
    let arg = |key: &str| args.get(key).and_then(Value::as_str).unwrap_or("").trim();
    let (verb, target) = match tool {
        "open_url" => ("Opening", arg("url").split_once("://").map_or(arg("url"), |(_, s)| s)
            .split(['/', '?', '#']).next().unwrap_or("").rsplit('@').next().unwrap_or("").trim_start_matches("www.")),
        "open_app" => ("Opening", arg("app")),
        "switch_tab" => (
            "Switching to",
            args.get("target")
                .or_else(|| args.get("query"))
                .or_else(|| args.get("title"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim(),
        ),
        "annotate_screen" | "highlight" => {
            let item = args["items"].get(0).unwrap_or(args);
            let label = item["label"].as_str().unwrap_or("").trim();
            match item["type"].as_str().unwrap_or("") {
                "line" | "polyline" | "stroke" | "freehand" => return "Drawing on screen".into(),
                "arrow" if label.is_empty() => return "Drawing an arrow".into(),
                "circle" | "oval" | "ellipse" if !label.is_empty() => ("Circling", label),
                _ => ("Highlighting", label),
            }
        }
        "scroll" => ("Scrolling", arg("direction")),
        "hotkey" | "press" | "press_key" | "keypress" | "key" => ("Pressing", arg("keys")),
        "click" | "select" | "toggle" => (action_label(tool), arg("name")),
        "clipboard_write" | "clipboard_copy_files" if args["paste"] == true => return "Pasting".into(),
        _ => return action_label(tool).into(),
    };
    if target.is_empty() { action_label(tool).into() } else { format!("{verb} {}", short_label(target, 30)) }
}

/// Hands a command for BUA Dive itself to the app and says what happens next.
fn app_control(args: &Value, hub: Option<&SteeringHub>) -> Result<&'static str> {
    let action = args["action"].as_str().unwrap_or("");
    let command = AppCommand::from_id(action).ok_or_else(|| anyhow!("unknown app_control action '{action}'"))?;
    anyhow::ensure!(hub.is_some_and(|hub| hub.send_app_commands(&[command])), "BUA Dive's window and notch are not running");
    Ok(match command {
        AppCommand::StopListening => "Listening stops when the user finishes this sentence.",
        AppCommand::HideNotch => "Hid the notch.",
        AppCommand::HideOutput => "Dismissed the current reply.",
        AppCommand::StopSpeaking => "Stopped reading aloud.",
        AppCommand::ShowNotch => "The notch is visible.",
        AppCommand::OpenWindow => "Opened the BUA Dive window.",
    })
}

impl ToolExecutor {
    pub fn new(uia: UiaEngine, cursor: Option<CursorAnimator>, apps: AppCatalog) -> Self {
        Self {
            uia,
            cursor,
            apps,
            memory: MemoryStore::new_default(),
            uia_signal: None,
            numbers: Arc::new(crate::numbers::NumberOverlayStore::new()),
            last_shot: Arc::new(parking_lot::Mutex::new(None)),
            #[cfg(target_os = "macos")]
            action_speech: None,
        }
    }

    #[cfg(target_os = "macos")]
    pub fn with_action_speech(mut self, speak: impl Fn(&str) + Send + Sync + 'static) -> Self {
        self.action_speech = Some(Arc::new(speak));
        self
    }

    pub fn with_uia_signal(mut self, signal: UiaChangeSignal) -> Self {
        self.uia_signal = Some(signal);
        self
    }

    /// What the user must approve before `execute` runs this action: the label of a control that
    /// sends, publishes, buys or deletes, or a note that the control has none.
    pub fn approval_label(&self, tool: &str, args: &Value, last_snap: Option<&UiSnapshot>) -> Option<String> {
        let number = args.get("number").and_then(|v| v.as_u64()).and_then(|n| self.numbers.resolve(n as usize));
        crate::consent::approval_label(tool, args, last_snap, number.as_ref().map(|(_, badge)| badge)).or_else(|| {
            // The fuzzy app search also finds a shell for "comman" or "windows term".
            let app = args["app"].as_str().filter(|_| tool == "open_app")?;
            let target = self.apps.launch_targets(app).into_iter().find(|t| crate::consent::is_shell_or_script_app(t))?;
            Some(format!("launch '{target}'"))
        })
    }

    pub async fn execute(
        &self,
        tool: &str,
        args: &Value,
        last_snap: Option<&UiSnapshot>,
        cfg: &AppConfig,
    ) -> Result<ExecutedAction> {
        self.execute_observed(tool, args, last_snap, cfg, true, None).await
    }

    /// `execute`, ended early when `cancel_hub` is cancelled.
    pub async fn execute_observed(
        &self, tool: &str, args: &Value, last_snap: Option<&UiSnapshot>, cfg: &AppConfig,
        observe_after: bool, cancel_hub: Option<SteeringHub>,
    ) -> Result<ExecutedAction> {
        self.execute_batch_step(
            tool, args, last_snap, cfg, observe_after, cancel_hub,
            false,
            true,
        ).await
    }

    /// `snapshot_is_current` is false when an earlier step in the same batch
    /// acted without taking a new snapshot.
    pub(crate) async fn execute_batch_step(
        &self, tool: &str, args: &Value, last_snap: Option<&UiSnapshot>, cfg: &AppConfig,
        observe_after: bool, cancel_hub: Option<SteeringHub>,
        frame_follows_keys: bool,
        snapshot_is_current: bool,
    ) -> Result<ExecutedAction> {
        let independent = cfg.pointer_independent_mode;
        let generation = cancel_hub.as_ref().map(SteeringHub::intent_generation);
        let interrupted = || cancel_hub.as_ref().is_some_and(|hub| {
            hub.is_cancelled() || hub.is_suspended() || Some(hub.intent_generation()) != generation
        });
        let check_cancel = || -> Result<()> {
            anyhow::ensure!(!interrupted(), "Action interrupted");
            Ok(())
        };
        let check_pointer_fallback = || -> Result<()> {
            ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, tool)?;
            check_cancel()
        };
        check_cancel()?;
        let started = Instant::now();
        let cursor = self.cursor.as_ref().filter(|_| cfg.animate_cursor);
        let cursor = {
            // End the previous animation before capture, even if a wait has
            // a pre-watch delay or cursor animation has just been disabled.
            if cursor.is_none() || tool_cue(tool) != ToolCue::Spatial {
                if let Some(c) = &self.cursor { c.hide(); }
                None
            } else {
                cursor
            }
        };
        let mut attached_image: Option<ChatImage> = None;
        let mut image_meta: Option<ExecutedImageMeta> = None;
        #[cfg(target_os = "linux")]
        let mut opened_fallback = false;
        #[cfg(target_os = "macos")]
        let mut launched_app_q = None;
        let mut confirmed_site = None;
        let mut need_dom_refresh = false;
        let mut settle_ms: u64 = 24;
        let mut refresh_budget = 0;
        let mut wait_until_change = false;
        let mut change_watch = false;
        let mut dom_watch_spec: Option<DomWatchSpec> = None;
        let mut aborted_by_user = false;
        let mut cv_checked = false;
        let mut cv_saw_change = false;
        #[cfg(target_os = "linux")]
        let mut settled_visual_change = false;
        let mut uia_full_snapshots = 0usize;
        let mut dom_watch_hit = false;
        let mut scroll_panel_rect: Option<buadive_uia::Rect> = None;
        let mut scroll_point: Option<(i32, i32)> = None;
        let summary: String;
        let mut output: String;
        // Subscribe BEFORE dispatch so event-driven DOM waits wake immediately on real WinEvents!
        let mut uia_rev_rx = self.uia_signal.as_ref().map(|s| s.subscribe());

        let window = last_snap.map_or(0, |s| s.window.hwnd);
        let has_dom_watch_args = matches!(tool, "wait" | "watch_dom")
            && parse_dom_watch_spec(args, last_snap).is_some();
        let wait_until_change_arg = matches!(tool, "wait" | "watch_dom")
            && args
                .get("until_change")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
        // Optional pre-watch delay on `wait(until_change:true, delay_ms:450)` so an immediately
        // preceding click/move animation (e.g. our own chess piece sliding) finishes settling
        // BEFORE capturing `cv_baseline` — preventing false wakeups before the opponent replies!
        if observe_after && matches!(tool, "wait" | "watch_dom") && !has_dom_watch_args {
            if let Some(delay) = args.get("delay_ms").and_then(|v| v.as_u64()) {
                let clamped = delay.min(1500);
                if clamped > 0 {
                    let pause = tokio::time::sleep(Duration::from_millis(clamped));
                    match &cancel_hub {
                        Some(hub) => tokio::select! {
                            _ = hub.cancelled() => {}
                            _ = pause => {}
                        },
                        None => pause.await,
                    }
                    check_cancel()?;
                }
            }
        }
        // Optional screen-space CV watch crop: explicit `region:[x,y,w,h]` on `wait`, or automatic
        // 8x8 board crop on Chess.com/Lichess so background YouTube PiP videos or ads in the same
        // browser window NEVER trigger false CV wakeups!
        let cv_region = if matches!(tool, "wait" | "watch_dom") && wait_until_change_arg {
            parse_explicit_cv_region(args)
                .or_else(|| last_snap.and_then(chess_board_cv_region))
        } else {
            None
        };
        // Capture a 96x54 luma+edge baseline (~3-5ms) before visual UI actions so the pure-Rust
        // temporal CV watcher can detect exact transition onset & settle immediately after.
        // Skip CV baseline when watching a semantic parsed-DOM predicate (zero false pixel wakeups!)
        // or if GPU readback is slow (>85ms, e.g. 4K OpenGL Blender).
        let native_workspace_check = cfg!(target_os = "linux") && tool == "window_control"
            && args.get("action").and_then(Value::as_str) == Some("workspace")
            && (std::env::var_os("HYPRLAND_INSTANCE_SIGNATURE").is_some_and(|s| !s.is_empty())
                || std::env::var_os("NIRI_SOCKET").is_some_and(|s| !s.is_empty()));
        let cv_baseline = if observe_after && !native_workspace_check && !frame_follows_keys
            && !has_dom_watch_args
            && matches!(
                tool,
                "click"
                    | "select"
                    | "toggle"
                    | "expand"
                    | "hotkey"
                    | "scroll"
                    | "open_url"
                    | "switch_tab"
                    | "open_app"
                    | "open_path"
                    | "window_control"
                    | "focus_window"
                    | "wait"
            ) {
            let t0 = Instant::now();
            let capture = move || capture_cv_region((window != 0).then_some(window), cv_region).ok();
            let frame = if tool == "wait" {
                // Let the harness receive a redirect while native capture is still running.
                tokio::task::spawn_blocking(capture).await.ok().flatten()
            } else {
                capture()
            };
            if t0.elapsed() > Duration::from_millis(85) && tool != "wait" {
                None
            } else {
                frame
            }
        } else {
            None
        };
        let cue = |target: Option<(i32, i32)>, label: &str, ripple: bool| -> Result<()> {
            if let Some(c) = cursor {
                let Some((x, y)) = target else {
                    c.hide();
                    return Ok(());
                };
                anyhow::ensure!(c.glide_to(x, y, cfg.cursor_glide_ms, label, ripple), "Cancelled by user");
            }
            Ok(())
        };
        // Record exact monotonic offset right before the native tool operation runs (D4.0).
        #[cfg(target_os = "linux")]
        check_cancel()?;
        let dispatched_at_offset_ms = started.elapsed().as_millis() as u64;
        #[cfg(target_os = "macos")]
        if let Some(speak) = &self.action_speech
            && matches!(tool, "open_app" | "open_url" | "open_path" | "switch_tab" | "focus_window" | "window_control")
        {
            speak(&action_caption(tool, args));
        }

        match tool {
            "open_url" => {
                let url = args.get("url").and_then(|v| v.as_str()).unwrap_or("").trim();
                if url.is_empty() {
                    return Err(anyhow!("open_url requires non-empty 'url'"));
                }
                let incognito = args
                    .get("incognito")
                    .or_else(|| args.get("private"))
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                let prev_title = last_snap.map(|s| s.window.title.clone()).unwrap_or_default();
                let reused_tab = if !incognito {
                    if let Some(site_key) = reusable_tab_query_for_url(url, args) {
                        self.try_activate_existing_tab(&site_key, Some(url), cancel_hub.as_ref()).await
                    } else {
                        None
                    }
                } else {
                    None
                };

                check_cancel()?;
                if let Some((win, tab)) = reused_tab {
                    summary = format!("Switched to {}", short_label(&tab.title, 22));
                    output = format!(
                        "Switched to already-open tab \"{}\" in {} (avoided duplicate tab for {})",
                        tab.title, win.process_name, url
                    );
                    need_dom_refresh = true;
                    settle_ms = 65;
                } else {
                    summary = if incognito {
                        format!("Opening {} (incognito)", short_label(url, 20))
                    } else {
                        format!("Opening {}", short_label(url, 26))
                    };
                    output = if incognito {
                        AppCatalog::open_url_incognito(url)?
                    } else {
                        AppCatalog::open_url(url)?
                    };
                    if observe_after {
                        // Wait briefly until the browser opens/switches to the new window or tab
                        let wait_ms = if incognito { 2200 } else { 1200 };
                        let deadline = Instant::now() + Duration::from_millis(wait_ms);
                        while Instant::now() < deadline {
                            if cancel_hub.as_ref().is_some_and(|h| h.is_cancelled()) {
                                break;
                            }
                            tokio::time::sleep(Duration::from_millis(160)).await;
                            if let Ok(wins) = self.uia.list_windows().await {
                                if let Some(fg) = wins.iter().find(|w| w.is_foreground) {
                                    if !prev_title.is_empty() && fg.title != prev_title {
                                        break;
                                    }
                                }
                            }
                        }
                    }
                    need_dom_refresh = true;
                    settle_ms = 85;
                }
            }

            "switch_tab" => {
                let raw_target = args
                    .get("target")
                    .or_else(|| args.get("query"))
                    .or_else(|| args.get("title"))
                    .or_else(|| args.get("tab"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim();
                if raw_target.is_empty() {
                    return Err(anyhow!("switch_tab requires 'target' (or 'query')"));
                }
                let target_low = raw_target.to_ascii_lowercase();
                let is_generic_browser = matches!(
                    target_low.as_str(),
                    "browser" | "my browser" | "the browser" | "web browser"
                );
                let fallback_url = args
                    .get("fallback_url")
                    .or_else(|| args.get("url"))
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let fallback_app = args
                    .get("fallback_app")
                    .or_else(|| args.get("app"))
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty());

                // OPEN labels can identify a window without enumerating browser tabs.
                let labeled = if target_low.ends_with(')') && target_low.contains(" (") {
                    let wins = self.uia.list_windows().await.unwrap_or_default();
                    unique_open_label(&wins, &target_low)
                } else {
                    None
                };
                // Profile pages often omit the site name from the tab title. Confirm the
                // document again before preserving a deep page instead of opening the root.
                if let (Some(prev), Some(root)) = (last_snap, fallback_url)
                    && matches_active_site(prev, &target_low, root)
                    && foreground_window_rect().is_some_and(|w| w.0 == prev.window.hwnd)
                {
                    uia_full_snapshots += 1;
                    confirmed_site = self.uia.snapshot_foreground(VIEW_NODES).await.ok().filter(|s| {
                        s.window.hwnd == prev.window.hwnd && matches_active_site(s, &target_low, root)
                            && foreground_window_rect().is_some_and(|w| w.0 == s.window.hwnd)
                    });
                }
                if let Some(site) = &confirmed_site {
                    summary = format!("Already on {}", short_label(raw_target, 22));
                    output = format!("Already on requested site in {}. Use the current page.", site.window.title);
                    need_dom_refresh = true;
                } else if labeled.is_none() && !is_generic_browser
                    && let Some((win, tab)) = self
                        .try_activate_existing_tab(raw_target, fallback_url, cancel_hub.as_ref())
                        .await
                {
                    summary = format!("Switched to {}", short_label(&tab.title, 22));
                    output = format!(
                        "Switched to existing browser tab \"{}\" in {}",
                        tab.title, win.process_name
                    );
                    need_dom_refresh = true;
                    settle_ms = 65;
                } else {
                    // 2. Check open non-self desktop windows (e.g. Dia/Chrome for "browser",
                    //    Paint, Blender, File Explorer, T3 Code — including projects named BUADive!).
                    let wins = match labeled {
                        Some(win) => vec![win],
                        None => self.uia.list_windows().await.unwrap_or_default(),
                    };
                    let matched_win = if is_generic_browser {
                        best_browser_window(wins.clone())
                    } else {
                        wins.iter()
                            .find(|w| !buadive_uia::is_self_window(w) && window_matches_query(w, &target_low))
                            .cloned()
                    };
                    check_cancel()?;
                    if let Some(win) = matched_win {
                        manage_window_hwnd(win.hwnd, WindowAction::Focus)?;
                        self.memory
                            .record_visit(None, &win.title, &win.title, &win.process_name);
                        summary = format!("Focused {}", short_label(&win.title, 22));
                        output = format!("Focused already-open window \"{}\"", win.title);
                        need_dom_refresh = true;
                        settle_ms = 45;
                    } else if is_self_target_query(&target_low) {
                        return Err(anyhow!(
                            "Never switch to BUA Dive's own window; target the user's browser tab or app instead"
                        ));
                    } else if let Some(url) = fallback_url {
                        #[cfg(target_os = "linux")]
                        { opened_fallback = true; }
                        // 3. No open tab/window found -> open fallback URL cleanly and wait for
                        // the browser to take foreground so subsequent Ctrl+V/hotkeys never hit the old app!
                        let prev_title = last_snap.map(|s| s.window.title.clone()).unwrap_or_default();
                        summary = format!("Opening {}", short_label(raw_target, 22));
                        output = format!(
                            "No open '{}' tab found; {}",
                            raw_target,
                            AppCatalog::open_url(url)?
                        );
                        if observe_after {
                            let deadline = Instant::now() + Duration::from_millis(1600);
                            while Instant::now() < deadline {
                                if cancel_hub.as_ref().is_some_and(|h| h.is_cancelled()) {
                                    break;
                                }
                                tokio::time::sleep(Duration::from_millis(140)).await;
                                if let Ok(wins) = self.uia.list_windows().await {
                                    if let Some(fg) = wins.iter().find(|w| w.is_foreground) {
                                        if buadive_uia::is_browser_process(&fg.process_name)
                                            && (prev_title.is_empty() || fg.title != prev_title)
                                        {
                                            break;
                                        }
                                    }
                                }
                            }
                        }
                        need_dom_refresh = true;
                        settle_ms = 100;
                    } else if let Some(app) = fallback_app {
                        // 4. Launch desktop app fallback
                        summary = format!("Opening {}", short_label(app, 22));
                        output = format!(
                            "No open '{}' window found; {}",
                            raw_target,
                            self.apps.launch_app(app, None)?
                        );
                        need_dom_refresh = true;
                        settle_ms = 85;
                    } else {
                        // Return all currently open browser tabs & windows so the LLM can pick immediately!
                        let mut open_tabs = Vec::new();
                        for w in wins.iter().filter(|w| buadive_uia::is_browser_process(&w.process_name)) {
                            if let Ok(tabs) = self.uia.list_browser_tabs(w.hwnd).await {
                                for t in tabs.into_iter().take(12) {
                                    open_tabs.push(format!("\"{}\"", short_label(&t.title, 32)));
                                }
                            }
                        }
                        let open_wins: Vec<String> = wins
                            .iter()
                            .take(8)
                            .map(|w| format!("\"{}\"", short_label(&w.title, 32)))
                            .collect();
                        return Err(anyhow!(
                            "No open tab or window matching '{}'. Open browser tabs: [{}]. Open windows: [{}].",
                            raw_target,
                            open_tabs.join(", "),
                            open_wins.join(", ")
                        ));
                    }
                }
            }

            "open_app" => {
                let raw_app = args.get("app").and_then(|v| v.as_str()).unwrap_or("");
                let app = raw_app.trim();
                let extra_args = args.get("args").and_then(|v| v.as_str());
                if app.is_empty() {
                    return Err(anyhow!("open_app requires 'app'"));
                }
                let app_low = app.to_ascii_lowercase();
                if is_self_target_query(&app_low) {
                    return Err(anyhow!(
                        "BUA Dive is already running as the overlay agent — never launch or focus BUA Dive's own window; target the user's app or browser instead"
                    ));
                }
                #[cfg(target_os = "macos")]
                let window_keys = app_window_keys_for(app, None);
                #[cfg(not(target_os = "macos"))]
                let window_keys = app_window_keys(app, &self.apps);
                let reuse_existing = extra_args.is_none() && is_reuse_window_app(&window_keys);
                #[cfg(target_os = "macos")]
                let request = self.apps.macos_open_app(raw_app)?;
                #[cfg(target_os = "macos")]
                let reuse_existing = reuse_existing && request.reuse_names().is_some();
                #[cfg(target_os = "macos")]
                let matches_app = |w: &WindowInfo| request.reuse_names().as_ref().is_some_and(|q| mac_app_matches(w, q));
                #[cfg(not(target_os = "macos"))]
                let matches_app = |w: &WindowInfo| {
                    !buadive_uia::is_self_window(w) && window_matches_app(w, &window_keys)
                };
                let existing_win = if reuse_existing {
                    self.uia.list_windows().await.ok().and_then(|wins| {
                        wins.into_iter()
                            .filter(matches_app)
                            .next_back()
                    })
                } else {
                    None
                };
                #[cfg(target_os = "macos")]
                {
                    launched_app_q = if existing_win.is_some() { request.reuse_names() } else { request.names() };
                }
                if let Some(existing) = existing_win {
                    let was_minimized = existing.is_minimized;
                    manage_window_hwnd(existing.hwnd, WindowAction::Focus).with_context(|| {
                        format!(
                            "Could not restore already-open '{}' ({})",
                            existing.title, existing.process_name
                        )
                    })?;
                    // A minimized X11 window is restored by the window manager, so
                    // confirm it actually came to the front instead of guessing.
                    let deadline = Instant::now() + Duration::from_millis(900);
                    loop {
                        let front = self.uia.foreground_window_info().await;
                        #[cfg(target_os = "macos")]
                        let front = front.ok().filter(matches_app);
                        let front = front.map(|w| w.hwnd).unwrap_or(0);
                        if front == existing.hwnd {
                            break;
                        }
                        if Instant::now() >= deadline
                            || cancel_hub.as_ref().is_some_and(|h| h.is_cancelled())
                        {
                            return Err(anyhow!(
                                "Could not focus already-open '{}' ({}) — the desktop did not activate it",
                                existing.title,
                                existing.process_name
                            ));
                        }
                        tokio::time::sleep(Duration::from_millis(30)).await;
                    }
                    summary = format!("Focused {}", short_label(&existing.title, 22));
                    output = if was_minimized {
                        format!(
                            "Restored minimized '{}' ({})",
                            existing.title, existing.process_name
                        )
                    } else {
                        format!(
                            "Focused already-open '{}' ({})",
                            existing.title, existing.process_name
                        )
                    };
                } else {
                    summary = format!("Opening {}", short_label(app, 22));
                    #[cfg(target_os = "macos")]
                    let launch = request.launch(extra_args);
                    #[cfg(not(target_os = "macos"))]
                    let launch = self.apps.launch_app(app, extra_args);
                    #[cfg(windows)]
                    let launch = if extra_args.is_none() && !app.contains([':', '/', '\\']) {
                        launch.context("If the requested app is not already open, press hotkey(win), verify Start is focused, type only the app name, inspect results and click the matching installed app. Never run a command or select an uncertain match.")
                    } else {
                        launch
                    };
                    output = launch?;
                    #[cfg(target_os = "macos")]
                    let observe_after = observe_after && launched_app_q.is_some();
                    if observe_after {
                        let wait_budget_ms = if is_slow_launch_app(&app_low) { 4500 } else { 1500 };
                        let settle_after_ms = if is_slow_launch_app(&app_low) { 500 } else { 260 };
                        let deadline = Instant::now() + Duration::from_millis(wait_budget_ms);
                        while Instant::now() < deadline {
                            if cancel_hub.as_ref().is_some_and(|h| h.is_cancelled()) {
                                break;
                            }
                            tokio::time::sleep(Duration::from_millis(180)).await;
                            if let Ok(wins) = self.uia.list_windows().await {
                                if let Some(launched) = wins.into_iter().find(matches_app) {
                                    let _ = manage_window_hwnd(launched.hwnd, WindowAction::Focus);
                                    tokio::time::sleep(Duration::from_millis(settle_after_ms)).await;
                                    break;
                                }
                            }
                        }
                    }
                }
                need_dom_refresh = true;
                settle_ms = 85;
            }

            "list_apps" => {
                let query = args.get("query").and_then(|v| v.as_str());
                let (list, total) = self.apps.search_with_total(query, 24);
                let (list_summary, list_output) = format_list_apps_result(&list, total);
                summary = list_summary;
                output = list_output;
            }

            "open_path" => {
                let path = args.get("path").and_then(|v| v.as_str()).unwrap_or("");
                summary = format!("Opening {}", short_label(path, 22));
                output = AppCatalog::open_path(path)?;
                need_dom_refresh = true;
                settle_ms = 85;
            }

            "list_files" => {
                let path = args.get("path").and_then(|v| v.as_str());
                let query = args.get("query").and_then(|v| v.as_str());
                let sort_newest = args
                    .get("sort")
                    .and_then(|v| v.as_str())
                    .map(|s| {
                        let l = s.to_ascii_lowercase();
                        l == "newest" || l == "recent" || l == "modified"
                    })
                    .unwrap_or_else(|| {
                        path.is_some_and(|p| p.trim().eq_ignore_ascii_case("downloads"))
                    });
                let (root, entries) = AppCatalog::list_files_sorted(path, query, 30, sort_newest)?;
                summary = format!("Listed {} items in {}", entries.len(), root.display());
                if entries.is_empty() {
                    output = format!("No matching files in {}", root.display());
                } else {
                    let lines: Vec<String> = entries
                        .into_iter()
                        .map(|e| {
                            if e.is_dir {
                                format!("[DIR] {} ({})", e.name, e.path)
                            } else {
                                format!("[FILE {}B] {} ({})", e.size_bytes, e.name, e.path)
                            }
                        })
                        .collect();
                    output = format!(
                        "Dir: {}{}\n{}",
                        root.display(),
                        if sort_newest { " (newest first)" } else { "" },
                        lines.join("\n")
                    );
                }
            }

            "read_file" => {
                let path = args.get("path").and_then(|v| v.as_str()).unwrap_or("");
                let max_chars = args.get("max_chars").and_then(|v| v.as_u64()).unwrap_or(1500) as usize;
                summary = format!("Reading {}", short_label(path, 22));
                output = AppCatalog::read_file_preview(path, max_chars)?;
            }

            "list_windows" => {
                let wins = self.uia.list_windows().await?;
                summary = format!("Listed {} windows", wins.len());
                output = wins
                    .into_iter()
                    .take(20)
                    .map(|w| {
                        let flag = if w.is_foreground { "*FG* " } else if w.is_minimized { "[min] " } else { "" };
                        format!("{}\"{}\" ({})", flag, w.title, w.process_name)
                    })
                    .collect::<Vec<_>>()
                    .join("\n");
            }

            #[cfg(target_os = "linux")]
            "window_control"
                if !matches!(
                    args.get("action")
                        .and_then(Value::as_str)
                        .unwrap_or("focus")
                        .to_ascii_lowercase()
                        .as_str(),
                    "focus" | "minimize" | "maximize" | "restore" | "close"
                ) =>
            {
                anyhow::ensure!(
                    buadive_cursor::confirm_dialog_hwnd() == 0,
                    "Confirmation pending"
                );
                if let Some(keys) = buadive_uia::desktop_action(args)? {
                    send_hotkey(&keys)?;
                }
                summary = format!("Desktop {}", args["action"].as_str().unwrap_or_default());
                need_dom_refresh = true;
                if native_workspace_check {
                    let compositor = if std::env::var_os("NIRI_SOCKET").is_some_and(|s| !s.is_empty()) {
                        "Niri"
                    } else {
                        "Hyprland"
                    };
                    output = format!("{compositor} confirmed workspace {} is active.", args["workspace"]);
                    settle_ms = 0;
                } else {
                    output = format!("{summary} requested. Verify the new desktop state.");
                    settle_ms = 180;
                }
            }

            "window_control" | "focus_window" => {
                let action_str = args
                    .get("action")
                    .and_then(|v| v.as_str())
                    .unwrap_or("focus");
                let title_q = args
                    .get("title")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_ascii_lowercase();
                let is_minimize_or_close = matches!(
                    action_str.to_ascii_lowercase().as_str(),
                    "minimize" | "close"
                );
                let is_generic_browser = matches!(
                    title_q.as_str(),
                    "browser" | "my browser" | "the browser" | "web browser"
                );
                let wins = self.uia.list_windows().await?;
                let target_opt = if title_q.is_empty() {
                    wins.into_iter().find(|w| w.is_foreground).or_else(|| {
                        // Allow minimizing/closing if BUA Dive's companion window happens to be foreground
                        // and the user explicitly said "minimize this app" with empty title.
                        is_minimize_or_close
                            .then(|| last_snap.map(|s| s.window.clone()))
                            .flatten()
                            .filter(|w| w.hwnd != 0)
                    })
                } else if is_generic_browser {
                    best_browser_window(wins)
                } else {
                    // Always search real non-self windows first (e.g. T3 Code / VS Code / GitHub
                    // tabs whose title contains "BUADive-Computer") before rejecting self queries!
                    wins.into_iter().find(|w| {
                        !buadive_uia::is_self_window(w) && window_matches_query(w, &title_q)
                    })
                };

                if target_opt.is_none() && is_self_target_query(&title_q) && !is_minimize_or_close {
                    return Err(anyhow!(
                        "Cannot focus/open BUA Dive's own window — focus the user's browser or target app instead"
                    ));
                }

                if target_opt.is_none() && is_generic_browser && action_str.eq_ignore_ascii_case("focus") {
                    summary = "Opening default browser".into();
                    output = AppCatalog::open_url("https://www.google.com/")?;
                    need_dom_refresh = true;
                    settle_ms = 120;
                } else {
                    let target = target_opt
                        .ok_or_else(|| anyhow!("no open window matching '{}'", title_q))?;
                    let action = match action_str.to_ascii_lowercase().as_str() {
                        "minimize" => WindowAction::Minimize,
                        "maximize" => WindowAction::Maximize,
                        "restore" => WindowAction::Restore,
                        "close" => WindowAction::Close,
                        _ => WindowAction::Focus,
                    };
                    // Guard against accidentally closing an entire multi-tab browser window on an
                    // ambiguous ASR typo (e.g. "close main" misheard from "close paint" matching
                    // Dia's "Main: ..." title!). Require an explicit browser name when >1 tab is open.
                    if matches!(action, WindowAction::Close)
                        && buadive_uia::is_browser_process(&target.process_name)
                        && !title_q.is_empty()
                    {
                        let proc_stem = target
                            .process_name
                            .trim_end_matches(".exe")
                            .to_ascii_lowercase();
                        let explicit_browser = is_generic_browser
                            || [
                                "dia", "chrome", "edge", "firefox", "brave", "opera", "vivaldi",
                                "arc", "browser", "window",
                            ]
                            .iter()
                            .any(|b| title_q.contains(b))
                            || (!proc_stem.is_empty() && title_q.contains(&proc_stem));
                        if !explicit_browser {
                            let tab_count = self
                                .uia
                                .list_browser_tabs(target.hwnd)
                                .await
                                .map(|t| t.len())
                                .unwrap_or(0);
                            if tab_count > 1 {
                                return Err(anyhow!(
                                    "Blocked closing multi-tab browser '{}' ({tab_count} open tabs) on ambiguous query '{}'. Name the browser explicitly or close a specific tab/app instead.",
                                    target.title,
                                    title_q
                                ));
                            }
                        }
                    }
                    manage_window_hwnd(target.hwnd, action)?;
                    if is_generic_browser && action_str.eq_ignore_ascii_case("focus") {
                        let deadline = Instant::now() + Duration::from_millis(200);
                        while foreground_window_rect().map(|w| w.0) != Some(target.hwnd) {
                            if Instant::now() >= deadline || cancel_hub.as_ref().is_some_and(|h| h.is_cancelled()) {
                                return Err(anyhow!("Browser focus was not confirmed"));
                            }
                            tokio::time::sleep(Duration::from_millis(12)).await;
                        }
                    }
                    summary = format!("{} \"{}\"", action_str, short_label(&target.title, 20));
                    output = format!("Window action '{}' applied to \"{}\"", action_str, target.title);
                    need_dom_refresh = true;
                    settle_ms = 24;
                }
            }

            "click" => {
                let id = args.get("id").and_then(|v| v.as_str());
                let name = args.get("name").and_then(|v| v.as_str());
                let visual = args
                    .get("visual")
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let double = args.get("double").and_then(|v| v.as_bool()).unwrap_or(false);
                let right = args.get("right").and_then(|v| v.as_bool()).unwrap_or(false);
                let mut explicit_xy = match (
                    args.get("x").and_then(|v| v.as_i64()),
                    args.get("y").and_then(|v| v.as_i64()),
                ) {
                    (Some(x), Some(y)) => Some((x.try_into()?, y.try_into()?)),
                    _ => match (
                        args.get("ix").and_then(|v| v.as_f64()),
                        args.get("iy").and_then(|v| v.as_f64()),
                    ) {
                        (Some(ix), Some(iy)) => {
                            let shot = *self.last_shot.lock();
                            shot.map(|tr| tr.to_screen_point(ix, iy))
                        }
                        _ => None,
                    },
                };

                let looked_up: Option<UiNode>;
                let mut matched_node: Option<&UiNode> = last_snap.and_then(|s| s.find_node(id, name));
                let number_hit = if matched_node.is_none() {
                    args.get("number")
                        .and_then(|v| v.as_u64())
                        .and_then(|n| self.numbers.resolve(n as usize))
                } else {
                    None
                };
                if matched_node.is_none() {
                    if let Some((_, ref cand)) = number_hit {
                        matched_node = last_snap.and_then(|s| s.find_node(Some(&cand.element_id), None));
                    }
                }
                explicit_xy = explicit_xy.or_else(|| number_hit.as_ref().map(|(_, c)| c.center()));
                // A named control past the snapshot's node cap is still in the live tree:
                // asking UIA takes milliseconds, visual grounding takes seconds.
                looked_up = match name.map(str::trim).filter(|s| !s.is_empty()) {
                    Some(label) if matched_node.is_none() && explicit_xy.is_none() && window != 0 => {
                        let roles = ["btn", "link", "tab", "menu", "item", "chk", "rad", "combo"];
                        self.uia
                            .query_controls(window, roles.map(String::from).to_vec(), Some(label.into()), 24)
                            .await
                            .ok()
                            .and_then(|found| only_exact_match(found, label))
                    }
                    _ => None,
                };
                matched_node = matched_node.or(looked_up.as_ref());
                // Dive-Vision 2-Stage Foveated Local Hands: when `visual` is requested (or a `name`
                // isn't in UIA) and local `Dive-Vision-0.8B` has vision ready, ground via 480p
                // coarse + 1:1 native 448x448 crop zoom locally with zero cloud screenshot upload!
                // A name missing from a full UIA tree is not on screen, so grounding it guesses
                // a spot: seconds spent and the wrong control clicked. Pixels only when asked,
                // or where the tree says little (canvas and sparse windows).
                let pixels_needed = visual.is_some()
                    || last_snap.is_none_or(|s| s.is_sparse || crate::harness::is_canvas_app_snap(s));
                if matched_node.is_none()
                    && explicit_xy.is_none()
                    && pixels_needed
                    && cfg.local_reflex_enabled
                    && buadive_providers::discover_dive_vision().has_vision()
                {
                    if let Some(vis_desc) = visual.or(name) {
                        if let Some((pt, _ms, _zoomed)) =
                            ground_visual_foveated(vis_desc, visual_area(args, last_snap)).await
                        {
                            explicit_xy = Some(pt);
                            if let Some(snap) = last_snap {
                                matched_node = visual_control_at(&snap.nodes, pt)?;
                            }
                        }
                    }
                }
                #[cfg(windows)]
                if independent && matched_node.is_none() && !right && !double
                    && id.is_none() && name.is_none() && args.get("number").is_none()
                {
                    if let (Some(snap), Some((x, y))) = (last_snap, explicit_xy) {
                        // Only resolve within the observed window. verify_target below
                        // must still confirm the control before any UIA action.
                        matched_node = independent_target(&snap.nodes, x, y)?;
                    }
                }
                // Resolve the agent cursor against live accessibility bounds. A virtual
                // mouse device on the user's Wayland seat would move their pointer.
                #[cfg(target_os = "linux")]
                let hits;
                #[cfg(target_os = "linux")]
                if independent && matched_node.is_none() && !right && !double {
                    if let Some((x, y)) = explicit_xy {
                        anyhow::ensure!(window != 0, "No target window for independent click");
                        let point = buadive_uia::Rect { left: x, top: y, right: x, bottom: y };
                        hits = self.uia.query_region(window, point, 64).await?;
                        matched_node = independent_target(&hits, x, y)?;
                        if matched_node.is_none() {
                            anyhow::ensure!(id.is_none() && name.is_none() && args.get("number").is_none(),
                                "Stale named target. Refresh controls before clicking.");
                            anyhow::ensure!(!last_snap.is_some_and(|s| s.nodes.iter().any(|n|
                                n.rect.contains_point(x,y) && (n.is_protected || (!n.is_enabled && n.is_interactive())))),
                                "Protected or disabled target");
                        }
                    }
                }
                let target_label = matched_node
                    .map(|n| if !n.name.is_empty() { n.name.clone() } else { n.id.clone() })
                    .or_else(|| name.map(|s| s.to_string()))
                    .or_else(|| visual.map(|s| s.to_string()))
                    .or_else(|| id.map(|s| s.to_string()))
                    .unwrap_or_else(|| {
                        explicit_xy
                            .map(|(x, y)| format!("({},{})", x, y))
                            .unwrap_or_else(|| "target".into())
                    });
                summary = format!("Clicking \"{}\"", short_label(&target_label, 20));

                let coords = matched_node
                    .filter(|n| !n.rect.is_empty())
                    .map(|n| n.center()).or(explicit_xy);
                if let Some((cx, cy)) = coords {
                    if cfg.animate_cursor {
                        if let Some(animator) = cursor {
                            let glide_ms = if observe_after {
                                cfg.cursor_glide_ms
                            } else {
                                cfg.cursor_glide_ms.min(55)
                            };
                            let ok = animator.glide_to(cx, cy, glide_ms, &summary, true);
                            if !ok {
                                aborted_by_user = true;
                            }
                        }
                    }
                }

                if aborted_by_user {
                    output = "Aborted by user override.".into();
                } else if let Some(node) = matched_node {
                    if node.is_protected {
                        return Err(anyhow!(
                            "Blocked: '{}' is a protected password field",
                            node.name
                        ));
                    }
                    // DIVE3 §3.1: Re-verify live UIA properties right before clicking so
                    // moving/reordering lists or morphed destructive labels abort safely.
                    let mut live_center = node.center();
                    let verification = self.uia.verify_target(&node.id, &node.role, &node.name, node.rect).await;
                    if independent && matches!(&verification, Err(_) | Ok(buadive_uia::TargetVerification::NotCached)) {
                        return Err(anyhow!("Stale accessibility target. Refresh controls before clicking."));
                    }
                    if let Ok(ver) = verification {
                        match ver {
                            buadive_uia::TargetVerification::Matched { center } => {
                                live_center = center;
                            }
                            buadive_uia::TargetVerification::StaleTarget { reason } => {
                                // Chromium/Dia popup menus (e.g. YouTube "Switch account") often
                                // rebuild transient UIA element handles on minor ticks while the
                                // exact control is still visible in the same window. Attempt one
                                // fast live exact-(role,name) re-resolution before failing!
                                let mut rescued = None;
                                if !independent && !node.name.trim().is_empty() {
                                    if let Ok(fresh) = self.uia.snapshot_foreground(VIEW_NODES).await {
                                        let same_win = last_snap.map_or(true, |s| {
                                            s.window.hwnd == fresh.window.hwnd
                                                || s.window.process_name.eq_ignore_ascii_case(&fresh.window.process_name)
                                        });
                                        if same_win {
                                            let matches: Vec<&buadive_uia::UiNode> = fresh
                                                .nodes
                                                .iter()
                                                .filter(|n| {
                                                    n.is_enabled
                                                        && n.role == node.role
                                                        && n.name.eq_ignore_ascii_case(&node.name)
                                                        && !n.is_protected
                                                        && !n.rect.is_empty()
                                                })
                                                .collect();
                                            if matches.len() == 1 {
                                                rescued = Some(matches[0].center());
                                            }
                                        }
                                    }
                                }
                                if let Some(center) = rescued {
                                    live_center = center;
                                } else {
                                    return Err(anyhow!(
                                        "stale_target: {reason}; refresh controls before clicking"
                                    ));
                                }
                            }
                            buadive_uia::TargetVerification::ProtectedField { name } => {
                                return Err(anyhow!(
                                    "Blocked: '{}' is a protected password field",
                                    name
                                ));
                            }
                            buadive_uia::TargetVerification::NotCached => {}
                        }
                    }
                    // Chromium/Dia web apps (WhatsApp Web, Slack, Discord, Gmail) expose stub
                    // LegacyIAccessible.DoDefaultAction on `item`/`group`/`text`/`custom` rows
                    // that report S_OK without firing React onClick — use hardware mouse_click!
                    #[cfg(target_os = "linux")]
                    check_cancel()?;
                    let is_explorer_file_item = last_snap.is_some_and(|s| {
                        s.window.process_name.eq_ignore_ascii_case("explorer.exe")
                            && matches!(node.role.as_str(), "item" | "edit" | "group")
                    });
                    let prefer_hw_click = double
                        || right
                        || (!independent && is_explorer_file_item)
                        || !independent && last_snap.is_some_and(|s| {
                            is_chromium_or_browser(&s.window.process_name)
                                && (!matches!(
                                    node.role.as_str(),
                                    "btn" | "link" | "tab" | "menu" | "chk" | "rad"
                                )
                                // macOS Chromium can report AXPress on a link as done without
                                // opening it, so click the link itself while it is in view.
                                || (cfg!(target_os = "macos")
                                    && node.role == "link"
                                    && s.window.rect.contains_point(live_center.0, live_center.1)))
                        });
                    if !prefer_hw_click {
                        // Prefer instant UIA pattern first, fall back cleanly to a real hardware click.
                        // CRITICAL: On Chromium/Electron React apps (T3 Code, VS Code, Dia, Chrome, Discord),
                        // `LegacyIAccessible.DoDefaultAction` often returns S_OK without firing React's
                        // pointer `onClick` (e.g. "Show full message") — always use verified `mouse_click`
                        // whenever invoke only fell back to `LegacyIAccessible`!
                        let is_chromium = last_snap
                            .is_some_and(|s| is_chromium_or_browser(&s.window.process_name));
                        let activation = if independent && node.role == "edit" {
                            self.uia.focus(&node.id).await
                        } else if independent && node.actions.contains(&buadive_uia::UiAction::Select)
                            && !node.actions.contains(&buadive_uia::UiAction::Invoke)
                        {
                            self.uia.select(&node.id).await
                        } else {
                            self.uia.invoke(&node.id).await
                        };
                        match activation {
                            Ok(res)
                                if res.used_pattern
                                    && !(is_chromium && res.message.contains("LegacyIAccessible")) =>
                            {
                                output = format!("{} (\"{}\")", res.message, node.name);
                            }
                            _ => {
                                ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, "click fallback")?;
                                let (cx, cy) = element_click_point(window, node.rect, live_center, &node.name)?;
                                mouse_click(window, cx, cy, false, false)?;
                                output = format!("Sent click to \"{}\" at ({},{})", node.name, cx, cy);
                            }
                        }
                    } else {
                        ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, "pointer click")?;
                        let (cx, cy) = element_click_point(window, node.rect, live_center, &node.name)?;
                        mouse_click(window, cx, cy, right, double)?;
                        output = format!("Sent click to \"{}\" at ({},{})", node.name, cx, cy);
                    }
                } else if let Some((cx, cy)) = explicit_xy {
                    #[cfg(target_os = "linux")]
                    let touch = independent && !right && !double;
                    #[cfg(not(target_os = "linux"))]
                    let touch = false;
                    if touch {
                        #[cfg(target_os = "linux")]
                        {
                            let target = &last_snap.ok_or_else(|| anyhow!("No window for independent tap"))?.window;
                            buadive_cursor::input::independent_tap(target, cx, cy, || check_cancel().is_err())
                                .await.map_err(|e| anyhow!("No accessible control. Independent tap unavailable ({e}). Do not repeat blind clicks or search the page for a control."))?;
                        }
                        output = format!("Sent independent touch at ({cx},{cy}). Verify the result visually.");
                    } else {
                        // Safety guard (multi-monitor sign-drop protection): block raw `(x, y)`
                        // coordinate clicks that fall far outside the active window bounds (e.g.
                        // dropping a minus sign `y=+1085` when active window is on an upper monitor
                        // at `y=-2171..-61`, which would otherwise click the desktop and select files!),
                        // while allowing verified macOS system HUD overlays (e.g. Cmd+Shift+5 bar,
                        // Control Center, Menu Bar Extras, Notification Center, Spotlight).
                        // A point inside the window that the taskbar covers was meant for the window.
                        if last_snap.is_some_and(|s| s.window.rect.contains_point(cx, cy))
                            && shell_covering(window, cx, cy).is_some()
                        {
                            return Err(anyhow!("({cx},{cy}) is under the taskbar; scroll the target into view first"));
                        }
                        if let Some(win) = last_snap.map(|s| s.window.rect).filter(|r| !r.is_empty()) {
                            if is_off_window_click(win, cx, cy) {
                                #[cfg(target_os = "macos")]
                                let hits_system_hud = buadive_uia::is_system_hud_at(cx, cy);
                                #[cfg(not(target_os = "macos"))]
                                let hits_system_hud = false;
                                if should_block_off_window_click(win, cx, cy, hits_system_hud) {
                                    return Err(anyhow!(
                                        "Blocked off-window click at ({cx},{cy}): active window is [{},{}..{},{}] — check coordinate signs (upper/left monitors use negative coords!) and stay inside WIN bounds!",
                                        win.left, win.top, win.right, win.bottom
                                    ));
                                }
                            }
                        }
                        ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, "coordinate click")?;
                        mouse_click(window, cx, cy, right, double)?;
                        output = format!("Sent click to ({},{})", cx, cy);
                    }
                } else {
                    return Err(anyhow!(
                        "click target not found (id={:?}, name={:?}); check latest UIA IDs, or use {{\"visual\":\"...\"}} for something only drawn on screen",
                        id,
                        name
                    ));
                }
                need_dom_refresh = !aborted_by_user;
                settle_ms = 24;
            }

            "type_text" => {
                let text = args.get("text").and_then(|v| v.as_str()).unwrap_or("");
                let id = args.get("id").and_then(|v| v.as_str());
                let name = args.get("name").and_then(|v| v.as_str());
                let clear = args.get("clear").and_then(|v| v.as_bool()).unwrap_or(false);
                let press_enter = args.get("press_enter").and_then(|v| v.as_bool()).unwrap_or(false);

                summary = format!("Typing \"{}\"", short_label(text, 18));
                let matched_node = last_snap.and_then(|s| s.find_node(id, name));


                if let Some(node) = matched_node.filter(|n| n.role == "edit" && n.name.to_lowercase().contains("comment")) {
                    if !matches!(self.uia.verify_target(&node.id,&node.role,&node.name,node.rect).await,
                        Ok(buadive_uia::TargetVerification::Matched { center }) if center == node.center()) {
                        return Err(anyhow!("Comment editor moved or expired. Refresh the thread before typing."));
                    }
                }
                let mut value_set = false;
                if let Some(node) = matched_node {
                    if node.is_protected {
                        return Err(anyhow!(
                            "Blocked: '{}' is a protected password field; enter credentials manually",
                            node.name
                        ));
                    }
                    let (cx, cy) = node.center();
                    if !aborted_by_user {
                        // NEVER use UIA `ValuePattern::SetValue` on Chromium/Electron/browser editors
                        // (WhatsApp Web Lexical, Slack, Discord, Docs, Gmail) — Chromium returns S_OK
                        // without firing React/Lexical input events, leaving the box visually blank!
                        let is_browser_editor = last_snap
                            .is_some_and(|s| is_chromium_or_browser(&s.window.process_name));
                        if clear && node.role == "edit" && !press_enter && !is_browser_editor {
                            check_cancel()?;
                            value_set = self.uia.set_value(&node.id, text).await?.used_pattern;
                            check_cancel()?;
                        }
                        if !value_set {
                            let fg_hwnd = foreground_window_rect().map(|(fg, ..)| fg);
                            let preserve_caret = should_preserve_caret_without_click(
                                clear,
                                node.has_focus,
                                window,
                                fg_hwnd,
                            );
                            if window != 0 {
                                let _ = focus_window_by_hwnd(window);
                            }
                            if !preserve_caret {
                                let focused = self.uia.focus(&node.id).await;
                                #[cfg(target_os = "linux")]
                                check_cancel()?;
                                if independent {
                                    anyhow::ensure!(focused?.used_pattern, "Unable to focus the requested field");
                                } else {
                                    match element_click_point(window, node.rect, (cx, cy), &node.name) {
                                        Ok((x, y)) => {
                                            let _ = mouse_click(window, x, y, false, false);
                                        }
                                        // Focused through UIA, so the typing still reaches the field.
                                        Err(_) if focused.is_ok_and(|f| f.used_pattern) => {}
                                        Err(err) => return Err(err),
                                    }
                                }
                                tokio::time::sleep(Duration::from_millis(20)).await;
                                if should_move_caret_to_end(
                                    clear,
                                    preserve_caret,
                                    node.value.as_deref(),
                                ) {
                                    let _ = send_hotkey(MOVE_TO_END);
                                }
                            }
                        }
                    }
                } else if id.is_some() || name.is_some() {
                    return Err(anyhow!("Typing target missing from the observed window"));
                } else {
                    if window != 0 {
                        let _ = focus_window_by_hwnd(window);
                    }
                }

                if aborted_by_user {
                    output = "Aborted by user override.".into();
                } else {
                    check_cancel()?;
                    if clear && !value_set {
                        send_hotkey(SELECT_ALL)?;
                        if text.is_empty() {
                            check_cancel()?;
                            send_hotkey("backspace")?;
                        }
                    }
                    if !value_set && !text.is_empty() {
                        check_cancel()?;
                        #[cfg(target_os = "macos")]
                        buadive_cursor::input::type_unicode_text_interruptible(text, interrupted)?;
                        #[cfg(not(target_os = "macos"))]
                        buadive_cursor::type_unicode_text(text)?;
                    }
                    if press_enter {
                        check_cancel()?;
                        send_hotkey("enter")?;
                    }
                    output = format!(
                        "Typed {} chars{}",
                        text.chars().count(),
                        if press_enter { " + Enter" } else { "" }
                    );
                }
                need_dom_refresh = !aborted_by_user;
                settle_ms = if press_enter { 50 } else { 16 };
            }

            "toggle" => {
                let id = args.get("id").and_then(|v| v.as_str());
                let name = args.get("name").and_then(|v| v.as_str());
                let node = last_snap
                    .and_then(|s| s.find_node(id, name))
                    .ok_or_else(|| anyhow!("toggle target not found"))?;
                let wanted = args["expect_checked"].as_bool();
                let current = node.state.as_deref().and_then(crate::verify::checked_value);
                let already_set = wanted.is_some() && wanted == current;
                if wanted.is_some() && current.is_none() {
                    return Err(anyhow!("Cannot verify current toggle state. Refresh before changing it."));
                }
                summary = format!("Toggling \"{}\"", short_label(&node.name, 20));
                if !already_set && cfg.animate_cursor {
                    if let Some(animator) = cursor.filter(|_| !node.rect.is_empty()) {
                        let (cx, cy) = node.center();
                        if !animator.glide_to(cx, cy, cfg.cursor_glide_ms, &summary, true) {
                            aborted_by_user = true;
                        }
                    }
                }
                if aborted_by_user {
                    output = "Aborted by user override.".into();
                } else {
                    if already_set {
                        output = format!("{} is already in the requested state", node.name);
                    } else {
                        match self.uia.toggle(&node.id).await {
                            Ok(res) if res.used_pattern => output = res.message,
                            // A failed readback may follow a successful dispatch.
                            // A fallback click could undo the change.
                            Err(err) => return Err(err),
                            Ok(_) => {
                                let (cx, cy) = element_click_point(window, node.rect, node.center(), &node.name)?;
                                check_pointer_fallback()?;
                                mouse_click(window, cx, cy, false, false)?;
                                output = format!("Clicked to toggle \"{}\"", node.name);
                            }
                        }
                    }
                }
                need_dom_refresh = !aborted_by_user && !already_set;
                settle_ms = 24;
            }

            "select" => {
                let id = args.get("id").and_then(|v| v.as_str());
                let name = args.get("name").and_then(|v| v.as_str());
                let node = last_snap
                    .and_then(|s| s.find_node(id, name))
                    .ok_or_else(|| anyhow!("select target not found"))?;
                summary = format!("Selecting \"{}\"", short_label(&node.name, 20));
                cue((!node.rect.is_empty()).then(|| node.center()), &summary, true)?;
                match self.uia.select(&node.id).await {
                    Ok(res) if res.used_pattern => output = res.message,
                    _ => {
                        let (cx, cy) = element_click_point(window, node.rect, node.center(), &node.name)?;
                        check_pointer_fallback()?;
                        mouse_click(window, cx, cy, false, false)?;
                        output = format!("Clicked to select \"{}\"", node.name);
                    }
                }
                need_dom_refresh = true;
                settle_ms = 24;
            }

            "expand" => {
                let id = args.get("id").and_then(|v| v.as_str());
                let name = args.get("name").and_then(|v| v.as_str());
                let expand = args.get("expand").and_then(|v| v.as_bool()).unwrap_or(true);
                let node = last_snap
                    .and_then(|s| s.find_node(id, name))
                    .ok_or_else(|| anyhow!("expand target not found"))?;
                summary = format!("{} \"{}\"", if expand { "Expanding" } else { "Collapsing" }, short_label(&node.name, 18));
                cue((!node.rect.is_empty()).then(|| node.center()), &summary, true)?;
                match self.uia.expand(&node.id, expand).await {
                    Ok(res) if res.used_pattern => output = res.message,
                    _ => {
                        let (cx, cy) = element_click_point(window, node.rect, node.center(), &node.name)?;
                        check_pointer_fallback()?;
                        mouse_click(window, cx, cy, false, false)?;
                        output = format!("Clicked to toggle expand \"{}\"", node.name);
                    }
                }
                need_dom_refresh = true;
                settle_ms = 24;
            }

            "hotkey" | "escape" | "press" | "press_key" | "keypress" | "key" => {
                let keys_owned = if tool == "escape" {
                    "escape".to_string()
                } else {
                    extract_hotkey_string(args)
                };
                let keys = keys_owned.as_str();
                let explicit_hover = match (
                    args.get("x").and_then(|v| v.as_i64()),
                    args.get("y").and_then(|v| v.as_i64()),
                ) {
                    (Some(x), Some(y)) => Some((x.try_into()?, y.try_into()?)),
                    _ => None,
                };
                // Hover-routed apps (Blender GHOST 3D viewport, Krita, Excalidraw, Figma, etc.)
                // route shortcuts to whichever panel the pointer is hovering over — automatically
                // hover the active viewport center inside BatchCursorScope if no explicit (x,y) was given.
                let hover_xy = explicit_hover.or_else(|| {
                    last_snap.and_then(|snap| viewport_hover_point(snap))
                });
                summary = format!("Pressing {}", keys);
                if frame_follows_keys {
                    // Never steal focus to continue a rapid sequence after a
                    // switch. Revalidate each key against the live foreground.
                    let live = self.uia.foreground_window_info().await?;
                    anyhow::ensure!(window != 0 && live.hwnd == window
                        && !cfg.is_app_excluded(&live.process_name, &live.title)
                        && !buadive_uia::is_self_window(&live),
                        "Active window changed before keyboard input");
                    check_cancel()?;
                }
                check_cancel()?;
                if window != 0 && !frame_follows_keys {
                    let _ = focus_window_by_hwnd(window);
                }
                if let Some((hx, hy)) = hover_xy.filter(|_| !independent) {
                    let _scope = BatchCursorScope::enter();
                    let _ = hover_point(window, hx, hy);
                    check_cancel()?;
                    send_hotkey(keys)?;
                } else {
                    check_cancel()?;
                    send_hotkey(keys)?;
                }
                if last_snap.is_some_and(is_3d_viewport_app) {
                    let kl = keys.trim().to_ascii_lowercase();
                    let extra_ms = match kl.as_str() {
                        "ctrl+pageup" | "ctrl+pagedown" | "alt+p" => 240,
                        "alt+n" | "z" | "escape" | "esc" => 120,
                        _ => 0,
                    };
                    if extra_ms > 0 {
                        tokio::time::sleep(Duration::from_millis(extra_ms)).await;
                    }
                }
                output = format!("Sent hotkey '{}'", keys);
                need_dom_refresh = true;
                // Preserve the key-down/up interval and the final accessibility
                // refresh. The requested frame replaces the additional CV poll.
                settle_ms = if frame_follows_keys { 0 } else { 24 };
            }

            "scroll" => {
                let dir = args
                    .get("direction")
                    .and_then(|v| v.as_str())
                    .unwrap_or("down");
                let raw_amount = args.get("amount").and_then(|v| v.as_i64()).unwrap_or(3) as i32;
                let amount = normalize_scroll_ticks(raw_amount);
                let id = args.get("id").and_then(|v| v.as_str());
                let name = args.get("name").and_then(|v| v.as_str());
                let explicit_xy = args
                    .get("x")
                    .and_then(|v| v.as_i64())
                    .zip(args.get("y").and_then(|v| v.as_i64()))
                    .map(|(x, y)| (x as i32, y as i32));
                let require_panel = args
                    .get("require_panel")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                summary = format!("Scrolling {}", dir);
                if let Some(snap) = last_snap {
                    let (point, target_kind, panel_rect) = resolve_scroll_target_detailed(
                        snap,
                        id,
                        name,
                        explicit_xy,
                        require_panel,
                        None,
                    )?;
                    scroll_panel_rect = Some(panel_rect);
                    scroll_point = Some(point);
                    // An inferred viewport center is not a visible target.
                    cue((explicit_xy.is_some() || id.is_some() || name.is_some()).then_some(point), &summary, false)?;
                    // Chromium/Electron UIA ScrollPattern frequently reports success without moving
                    // web scrollers (e.g. LinkedIn/YouTube/Dia). Use hardware SendInput wheel at target
                    // directly for browser/Electron hosts, and UIA ScrollPattern for native Win32 lists.
                    let accessible = if independent {
                        id.or_else(|| snap.find_node(None, name).map(|n| n.id.as_str()))
                            .or_else(|| {
                                if explicit_xy.is_none() && !require_panel {
                                    snap.nodes
                                        .iter()
                                        .filter(|n| {
                                            n.is_enabled
                                                && n.actions.contains(&buadive_uia::UiAction::Scroll)
                                                && n.rect.contains_point(point.0, point.1)
                                        })
                                        .min_by_key(|n| n.rect.area())
                                        .map(|n| n.id.as_str())
                                } else {
                                    None
                                }
                            })
                    } else {
                        id.filter(|_| explicit_xy.is_none() && !is_chromium_or_browser(&snap.window.process_name))
                    };
                    let scrolled = if let Some(elem_id) = accessible {
                        self.uia.scroll(elem_id, dir).await.ok().filter(|res| res.used_pattern)
                    } else { None };
                    if let Some(res) = scrolled {
                        output = res.message;
                    } else if cfg!(target_os = "linux") && independent && id.is_none() && name.is_none()
                        && explicit_xy.is_none() && !require_panel && snap.window.is_foreground
                        && matches!(dir, "up" | "down")
                    {
                        // Only unscoped page navigation can safely use keyboard scrolling.
                        #[cfg(target_os = "linux")]
                        check_cancel()?;
                        send_hotkey(if dir == "down" { "pagedown" } else { "pageup" })?;
                        output = format!("Sent page {dir} to the active window");
                    } else {
                        check_pointer_fallback()?;
                        mouse_scroll(window, point, dir, amount)?;
                        output = format!("Sent scroll {} x{} at ({},{}) [{}]",
                            dir, amount, point.0, point.1, target_kind);
                    }
                } else if require_panel {
                    return Err(anyhow!("panel_unresolved: missing foreground tree"));
                } else if id.is_none() && name.is_none() {
                    let (fg_hwnd, l, t, r, b) = foreground_window_rect()
                        .ok_or_else(|| anyhow!("Scroll requires an active foreground window"))?;
                    let center = explicit_xy.unwrap_or(((l + r) / 2, (t + b) / 2));
                    cue(None, &summary, false)?;
                    ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, tool)?;
                    mouse_scroll(fg_hwnd, center, dir, amount)?;
                    output = format!("Sent scroll {} x{} at ({},{})", dir, amount, center.0, center.1);
                } else {
                    return Err(anyhow!("Scroll by element id/name requires an observed window"));
                }
                need_dom_refresh = true;
                settle_ms = 24;
            }

            "drag" => {
                ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, "drag")?;
                let req = parse_drag_request(args, last_snap)?;
                let mod_prefix = req
                    .modifiers
                    .as_deref()
                    .filter(|m| !m.is_empty())
                    .map(|m| format!("{m}+"))
                    .unwrap_or_default();
                summary = if req.button != MouseButton::Left || !mod_prefix.is_empty() {
                    format!(
                        "{}{} drag ({},{})->({},{})",
                        mod_prefix,
                        req.button.label(),
                        req.fx,
                        req.fy,
                        req.tx,
                        req.ty
                    )
                } else {
                    format!("Dragging ({},{})->({},{})", req.fx, req.fy, req.tx, req.ty)
                };
                let opts = DragOptions {
                    button: Some(req.button),
                    modifiers: req.modifiers.as_deref(),
                    hold_ms: req.hold_ms,
                    step_ms: req.step_ms,
                    steps: req.steps,
                    duration_ms: args.get("duration_ms").and_then(|v| v.as_u64()),
                    easing: args
                        .get("easing")
                        .and_then(|v| v.as_str())
                        .map(EaseCurve::from_str_loose)
                        .unwrap_or_default(),
                    relative: req.relative,
                };
                cue(Some((req.fx, req.fy)), &format!("{} drag", req.button.label()), false)?;
                let res = mouse_drag_cancellable(window, req.fx, req.fy, req.tx, req.ty, &opts, cursor, || {
                    interrupted()
                });
                if res.is_err() {
                    let _ = emergency_release_all_inputs();
                }
                res?;
                output = summary.clone();
                need_dom_refresh = true;
                settle_ms = if req.is_3d { 48 } else { 24 };
            }

            "hold_key" => {
                let key = args
                    .get("key")
                    .or_else(|| args.get("keys"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim();
                if key.is_empty() {
                    return Err(anyhow!("hold_key requires non-empty 'key'"));
                }
                let duration_ms = args
                    .get("duration_ms")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(300)
                    .clamp(20, 5000);
                summary = format!("Holding '{}' ({}ms)", key, duration_ms);
                let res = hold_key(window, key, duration_ms, || {
                    interrupted()
                });
                if res.is_err() {
                    let _ = emergency_release_all_inputs();
                }
                let held_ms = res?;
                output = format!("Held '{}' for {}ms and released cleanly.", key, held_ms);
                need_dom_refresh = true;
                settle_ms = 20;
            }

            "relative_move" => {
                ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, "relative_move")?;
                let dx = args.get("dx").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                let dy = args.get("dy").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                let duration_ms = args
                    .get("duration_ms")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(160)
                    .clamp(16, 4000);
                let easing = args
                    .get("easing")
                    .and_then(|v| v.as_str())
                    .map(EaseCurve::from_str_loose)
                    .unwrap_or(EaseCurve::EaseInOut);
                summary = format!("Moving pointer ({:+},{:+})", dx, dy);
                relative_move(window, dx, dy, duration_ms, easing, || {
                    interrupted()
                })?;
                output = format!("Moved pointer relatively by ({:+},{:+}) over {}ms.", dx, dy, duration_ms);
                need_dom_refresh = false;
                settle_ms = 16;
            }

            "drag_drop" => {
                ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, "drag_drop")?;
                // Support dragging ONE OR MULTIPLE files/items natively without copy/paste!
                let mut src_points: Vec<(i32, i32)> = Vec::new();
                let mut src_labels: Vec<String> = Vec::new();
                if let Some(arr) = args.get("from_ids").and_then(|v| v.as_array()) {
                    for v in arr {
                        if let Some(id) = v.as_str() {
                            if let Some(n) = last_snap.and_then(|s| s.find_node(Some(id), None)) {
                                src_points.push(n.center());
                                src_labels.push(short_label(&n.name, 14));
                            }
                        }
                    }
                }
                if let Some(arr) = args.get("from_names").and_then(|v| v.as_array()) {
                    for v in arr {
                        if let Some(nm) = v.as_str() {
                            if let Some(n) = last_snap.and_then(|s| s.find_node(None, Some(nm))) {
                                let pt = n.center();
                                if !src_points.contains(&pt) {
                                    src_points.push(pt);
                                    src_labels.push(short_label(&n.name, 14));
                                }
                            }
                        }
                    }
                }
                if let Some(arr) = args.get("from_points").and_then(|v| v.as_array()) {
                    for v in arr {
                        if let Some(pair) = v.as_array() {
                            if let (Some(x), Some(y)) = (
                                pair.first().and_then(|n| n.as_i64()),
                                pair.get(1).and_then(|n| n.as_i64()),
                            ) {
                                src_points.push((x as i32, y as i32));
                            }
                        }
                    }
                }
                if src_points.is_empty() {
                    let from_id = args.get("from_id").or_else(|| args.get("id")).and_then(|v| v.as_str());
                    let from_name = args.get("from_name").or_else(|| args.get("name")).and_then(|v| v.as_str());
                    let from_node = last_snap.and_then(|s| s.find_node(from_id, from_name));
                    let (fx, fy) = if let Some(n) = from_node {
                        src_labels.push(short_label(&n.name, 16));
                        n.center()
                    } else {
                        let x = args.get("from_x").and_then(|v| v.as_i64()).ok_or_else(|| {
                            anyhow!("drag_drop requires from_id/from_ids/from_name/from_names or from_x/from_y")
                        })? as i32;
                        let y = args.get("from_y").and_then(|v| v.as_i64()).ok_or_else(|| {
                            anyhow!("drag_drop requires from_id/from_ids/from_name/from_names or from_x/from_y")
                        })? as i32;
                        (x, y)
                    };
                    src_points.push((fx, fy));
                }
                let (fx, fy) = src_points[0];

                let to_window_q = args
                    .get("to_window")
                    .and_then(|v| v.as_str())
                    .map(|s| s.trim().to_ascii_lowercase())
                    .filter(|s| !s.is_empty());

                let (dst_hwnd, default_dst_xy) = if let Some(ref q) = to_window_q {
                    let wins = self.uia.list_windows().await?;
                    let is_generic_browser = matches!(q.as_str(), "browser" | "my browser" | "web browser");
                    let other_win = wins
                        .iter()
                        .find(|w| {
                            w.hwnd != window
                                && (if is_generic_browser {
                                    is_chromium_or_browser(&w.process_name)
                                } else {
                                    window_matches_query(w, q)
                                })
                        })
                        .cloned();
                    if let Some(target_win) = other_win {
                        (Some(target_win.hwnd), Some(target_win.rect.center()))
                    } else if wins.iter().any(|w| {
                        w.hwnd == window
                            && (if is_generic_browser {
                                is_chromium_or_browser(&w.process_name)
                            } else {
                                window_matches_query(w, q)
                            })
                    }) {
                        // Model passed `to_window` naming the CURRENT active window (same-window
                        // drag, e.g. dragging files into a folder inside the same File Explorer
                        // window) — treat cleanly as same-window drag!
                        (None, None)
                    } else {
                        let open_list: Vec<String> = wins
                            .iter()
                            .filter(|w| w.hwnd != window && !w.title.is_empty())
                            .take(6)
                            .map(|w| format!("\"{}\"", short_label(&w.title, 28)))
                            .collect();
                        return Err(anyhow!(
                            "no destination window matching '{}' (open windows: {})",
                            q,
                            open_list.join(", ")
                        ));
                    }
                } else {
                    (None, None)
                };

                let to_id = args.get("to_id").and_then(|v| v.as_str());
                let to_name = args.get("to_name").and_then(|v| v.as_str());
                let to_node = last_snap.and_then(|s| s.find_node(to_id, to_name));
                let (tx, ty) = if let (Some(x), Some(y)) = (
                    args.get("to_x").and_then(|v| v.as_i64()),
                    args.get("to_y").and_then(|v| v.as_i64()),
                ) {
                    (x as i32, y as i32)
                } else if let Some(n) = to_node {
                    n.center()
                } else if let Some(xy) = default_dst_xy {
                    xy
                } else {
                    return Err(anyhow!(
                        "drag_drop requires to_window, to_id/to_name, or to_x/to_y"
                    ));
                };

                let src_label = if src_points.len() > 1 {
                    format!("{} items", src_points.len())
                } else {
                    src_labels
                        .first()
                        .cloned()
                        .unwrap_or_else(|| format!("({fx},{fy})"))
                };
                let dst_label = to_window_q
                    .as_deref()
                    .map(|q| short_label(q, 16))
                    .or_else(|| to_node.map(|n| short_label(&n.name, 16)))
                    .unwrap_or_else(|| format!("({tx},{ty})"));
                summary = format!("Dropping {} -> {}", src_label, dst_label);
                cue(Some((fx, fy)), "Dragging to destination", false)?;
                if src_points.len() > 1 {
                    mouse_multi_drag_drop_tracked(window, &src_points, dst_hwnd, tx, ty, cursor)?;
                    output = format!(
                        "Multi-selected {} item(s) and dragged them directly onto {} at ({},{}) without copy/paste.",
                        src_points.len(), dst_label, tx, ty
                    );
                } else {
                    mouse_drag_drop_tracked(window, fx, fy, dst_hwnd, tx, ty, cursor)?;
                    output = format!(
                        "Dragged {} from ({},{}) and dropped onto {} at ({},{}).",
                        src_label, fx, fy, dst_label, tx, ty
                    );
                }
                need_dom_refresh = true;
                settle_ms = 60;
            }

            "clipboard_copy_files" => {
                let mut paths: Vec<String> = Vec::new();
                if let Some(arr) = args.get("paths").and_then(|v| v.as_array()) {
                    for p in arr {
                        if let Some(s) = p.as_str().filter(|s| !s.trim().is_empty()) {
                            paths.push(s.to_string());
                        }
                    }
                } else if let Some(single) = args.get("path").and_then(|v| v.as_str()) {
                    if !single.trim().is_empty() {
                        paths.push(single.to_string());
                    }
                }
                let paste = args.get("paste").and_then(|v| v.as_bool()).unwrap_or(false);
                let as_image = args.get("as_image").and_then(|v| v.as_bool()).unwrap_or(false);
                let single_img = paths.len() == 1 && {
                    let low = paths[0].to_ascii_lowercase();
                    low.ends_with(".png") || low.ends_with(".jpg") || low.ends_with(".jpeg")
                };
                if as_image && single_img {
                    let (p, w, h) = clipboard_write_image_file(&paths[0])?;
                    summary = if paste {
                        format!("Pasting image ({w}x{h})")
                    } else {
                        format!("Copied image ({w}x{h})")
                    };
                    if paste {
                        if window != 0 {
                            let _ = focus_window_by_hwnd(window);
                        }
                        send_hotkey(PASTE)?;
                        need_dom_refresh = true;
                        settle_ms = 50;
                    }
                    output = format!(
                        "Copied image pixels ({w}x{h}) from {} to clipboard{}.",
                        p.display(),
                        if paste { " and pasted" } else { "" }
                    );
                } else {
                    let resolved = clipboard_write_files(&paths)?;
                    summary = if paste {
                        format!("Pasting {} file(s)", resolved.len())
                    } else {
                        format!("Copied {} file(s)", resolved.len())
                    };
                    if paste {
                        if window != 0 {
                            let _ = focus_window_by_hwnd(window);
                        }
                        send_hotkey(PASTE)?;
                        need_dom_refresh = true;
                        settle_ms = 50;
                    }
                    let names: Vec<String> = resolved
                        .iter()
                        .map(|p| p.display().to_string())
                        .collect();
                    output = format!(
                        "Placed {} file(s) on the clipboard{}: {}",
                        resolved.len(),
                        if paste { " and pasted" } else { "" },
                        names.join(", ")
                    );
                }
            }

            "draw_strokes" => {
                ensure_foreground_pointer_allowed(cfg.pointer_independent_mode, "draw_strokes")?;
                let smooth = args.get("smooth").and_then(|v| v.as_bool()).unwrap_or(true);
                let strokes = parse_draw_strokes_args(args)?;
                summary = format!("Drawing {} stroke(s)", strokes.len());
                cue(strokes.iter().flatten().next().copied(), "Drawing", false)?;
                let browser = last_snap.is_some_and(|s| is_chromium_or_browser(&s.window.process_name));
                let drawn = draw_paced(window, &strokes, smooth, cursor, browser,
                    || interrupted())?;
                output = format!("Drew {} smooth stroke(s) on canvas.", drawn);
                need_dom_refresh = true;
                settle_ms = 24;
            }

            "clipboard_read" => {
                let max_chars = args
                    .get("max_chars")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(4000) as usize;
                summary = "Reading clipboard".into();
                output = match clipboard_read(max_chars)? {
                    ClipboardContent::Text(t) => {
                        format!("Clipboard text ({} chars):\n{}", t.chars().count(), t)
                    }
                    ClipboardContent::Image { width, height } => {
                        format!("Clipboard contains an image ({width}x{height} px).")
                    }
                    ClipboardContent::Empty => "Clipboard is empty.".into(),
                };
            }

            "clipboard_write" => {
                let text = args.get("text").and_then(|v| v.as_str()).unwrap_or("");
                let paste = args.get("paste").and_then(|v| v.as_bool()).unwrap_or(false);
                let hover_xy = match (
                    args.get("x").and_then(|v| v.as_i64()),
                    args.get("y").and_then(|v| v.as_i64()),
                ) {
                    (Some(x), Some(y)) => Some((x.try_into()?, y.try_into()?)),
                    _ => None,
                };
                summary = if paste {
                    format!("Pasting {} chars", text.chars().count())
                } else {
                    format!("Copied {} chars", text.chars().count())
                };
                clipboard_write_text(text)?;
                if paste {
                    if window != 0 {
                        let _ = focus_window_by_hwnd(window);
                    }
                    if let Some((hx, hy)) = hover_xy.filter(|_| !independent) {
                        let _scope = BatchCursorScope::enter();
                        let _ = hover_point(window, hx, hy);
                        send_hotkey(PASTE)?;
                        tokio::time::sleep(Duration::from_millis(120)).await;
                    } else {
                        send_hotkey(PASTE)?;
                    }
                    need_dom_refresh = true;
                    settle_ms = 24;
                    output = format!("Copied {} chars to clipboard and pasted.", text.chars().count());
                } else {
                    output = format!("Copied {} chars to the clipboard.", text.chars().count());
                }
            }

            "snippet" => {
                let res_str = args
                    .get("resolution")
                    .and_then(|v| v.as_str())
                    .unwrap_or("360p");
                let resolution = ScreenResolution::from_str_loose(res_str);
                let copy_to_clipboard = args
                    .get("copy_to_clipboard")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(true);
                let save_path = args.get("save_path").and_then(|v| v.as_str());
                let max_width = args
                    .get("max_width")
                    .and_then(|v| v.as_u64())
                    .map(|v| v.clamp(240, 1920) as u32)
                    .unwrap_or(1920);
                let attach = args
                    .get("attach")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(true);
                let crop_mode = args
                    .get("crop")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_ascii_lowercase();
                let crop_bool = args.get("crop").and_then(|v| v.as_bool()).unwrap_or(false);
                let target_window = args
                    .get("window")
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty());

                // Optional `window` argument: cleanly focus the target app window or browser tab first!
                let mut focused_snap: Option<UiSnapshot> = None;
                if let Some(win_q) = target_window {
                    let q_low = win_q.to_ascii_lowercase();
                    let mut switched = false;
                    if let Ok(wins) = self.uia.list_windows().await {
                        if let Some(w) = wins.into_iter().find(|w| {
                            !buadive_uia::is_self_window(w) && window_matches_query(w, &q_low)
                        }) {
                            check_cancel()?;
                            let _ = manage_window_hwnd(w.hwnd, WindowAction::Focus);
                            switched = true;
                        }
                    }
                    if !switched && !is_self_target_query(&q_low) {
                        let _ = self.try_activate_existing_tab(win_q, None, cancel_hub.as_ref()).await;
                    }
                    check_cancel()?;
                    tokio::time::sleep(Duration::from_millis(160)).await;
                    focused_snap = self.uia.snapshot_foreground(50).await.ok();
                }
                let active_snap = focused_snap.as_ref().or(last_snap);
                if let Some(snap) = active_snap {
                    if cfg.is_app_excluded(&snap.window.process_name, &snap.window.title) {
                        return Err(anyhow!(
                            "Blocked: '{}' is in privacy excluded_apps; snippet capture refused",
                            snap.window.process_name
                        ));
                    }
                }
                if let Ok(fg) = self.uia.foreground_window_info().await {
                    if cfg.is_app_excluded(&fg.process_name, &fg.title) {
                        return Err(anyhow!(
                            "Blocked: '{}' is in privacy excluded_apps; snippet capture refused",
                            fg.process_name
                        ));
                    }
                }
                let scope = if let Some(reg) = parse_region_scope(args, active_snap) {
                    reg
                } else if crop_bool || matches!(crop_mode.as_str(), "canvas" | "content" | "viewport") {
                    smart_content_crop_scope(active_snap).unwrap_or(ScreenshotScope::Window)
                } else {
                    ScreenshotScope::Window
                };

                let cap_t0 = Instant::now();
                let res = capture_snippet_sized(
                    resolution,
                    scope,
                    copy_to_clipboard,
                    save_path,
                    max_width,
                )?;
                let cap_ms = cap_t0.elapsed().as_millis() as u64;
                let shot = res.screenshot;
                summary = format!(
                    "Snippet {}x{}{}",
                    shot.orig_width,
                    shot.orig_height,
                    if res.copied_to_clipboard { " (copied)" } else { "" }
                );
                let mut extra = Vec::new();
                if res.copied_to_clipboard {
                    extra.push("Copied crisp PNG image to the clipboard (ready to paste).".to_string());
                }
                if let Some(p) = res.saved_path {
                    extra.push(format!("Saved PNG to {p}."));
                }
                *self.last_shot.lock() = Some(ShotTransform {
                    orig_left: shot.orig_left,
                    orig_top: shot.orig_top,
                    orig_width: shot.orig_width as i32,
                    orig_height: shot.orig_height as i32,
                    img_width: shot.img_width as i32,
                    img_height: shot.img_height as i32,
                });
                output = format!(
                    "Snippet captured ({}, {}x{}, {} bytes). Screen origin=({},{}), region={}x{}. EASIEST & EXACT (no math needed): pass image pixels directly as click {{\"ix\":X,\"iy\":Y}} or annotate_screen {{\"img_rect\":[x1,y1,x2,y2],\"label\":\"...\"}} — BUA Dive converts automatically! (Or manual screen coords: x = {} + ix*{}/{}, y = {} + iy*{}/{}.) {}",
                    shot.resolution,
                    shot.img_width,
                    shot.img_height,
                    shot.size_bytes,
                    shot.orig_left,
                    shot.orig_top,
                    shot.orig_width,
                    shot.orig_height,
                    shot.orig_left,
                    shot.orig_width,
                    shot.img_width.max(1),
                    shot.orig_top,
                    shot.orig_height,
                    shot.img_height.max(1),
                    extra.join(" ")
                );
                if attach {
                    let b64_len = shot.base64_data.len() as u64;
                    image_meta = Some(ExecutedImageMeta {
                        #[cfg(target_os = "linux")]
                        progress_frame: shot.progress_frame,
                        width: shot.img_width,
                        height: shot.img_height,
                        encode_ms: cap_ms,
                        encoded_bytes: b64_len,
                        is_snippet: true,
                    });
                    attached_image = Some(ChatImage {
                        mime_type: shot.mime_type,
                        base64_data: shot.base64_data,
                    });
                }
            }

            "annotate_screen" | "highlight" => {
                let duration_ms = args
                    .get("duration_ms")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(9000);
                let append = args.get("append").and_then(|v| v.as_bool()).unwrap_or(false);
                let shot_tr = *self.last_shot.lock();
                // If `name` was requested and isn't in the capped 82-node `last_snap` (e.g. GitHub
                // right-sidebar "Releases"), do one fast <35ms deep live UIA lookup first!
                let mut enriched_snap: Option<UiSnapshot> = None;
                let direct_name = args
                    .get("name")
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                if let Some(nm) = direct_name {
                    let missing = last_snap.is_none_or(|s| s.find_node(None, Some(nm)).is_none());
                    if missing && window != 0 {
                        if let Ok(found) = self
                            .uia
                            .query_controls(
                                window,
                                vec![
                                    "link".into(),
                                    "btn".into(),
                                    "text".into(),
                                    "group".into(),
                                    "item".into(),
                                    "tab".into(),
                                ],
                                Some(nm.to_string()),
                                12,
                            )
                            .await
                        {
                            if !found.is_empty() {
                                let mut s = last_snap.cloned().unwrap_or_default();
                                for n in found {
                                    if !n.rect.is_empty() {
                                        s.nodes.push(n);
                                    }
                                }
                                enriched_snap = Some(s);
                            }
                        }
                    }
                }
                let snap_for_parse = enriched_snap.as_ref().or(last_snap);
                let visual_target = args
                    .get("visual")
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let mut items = match parse_annotation_args(args, snap_for_parse, shot_tr) {
                    Ok(parsed) => parsed,
                    Err(parse_err) => {
                        if cfg.local_reflex_enabled
                            && buadive_providers::discover_dive_vision().has_vision()
                        {
                            if let Some(vis_desc) = visual_target.or(direct_name) {
                                if let Some(((gx, gy), _ms, _zoomed)) =
                                    ground_visual_foveated(vis_desc, visual_area(args, snap_for_parse)).await
                                {
                                    let top_color = args
                                        .get("color")
                                        .and_then(|v| v.as_str())
                                        .map(|s| s.to_string())
                                        .or_else(|| Some("cyan".to_string()));
                                    let lbl = args
                                        .get("label")
                                        .or_else(|| args.get("text"))
                                        .and_then(|v| v.as_str())
                                        .map(|s| s.trim().to_string())
                                        .filter(|s| !s.is_empty())
                                        .unwrap_or_else(|| vis_desc.to_string());
                                    vec![AnnotationItem::Box {
                                        x: gx - 56,
                                        y: gy - 20,
                                        width: 112,
                                        height: 40,
                                        color: top_color,
                                        label: Some(lbl),
                                        fill_alpha: args
                                            .get("fill_alpha")
                                            .and_then(|v| v.as_u64())
                                            .map(|v| v as u8),
                                    }]
                                } else {
                                    return Err(parse_err);
                                }
                            } else {
                                return Err(parse_err);
                            }
                        } else {
                            return Err(parse_err);
                        }
                    }
                };

                // Precision UIA snap: when a visual highlight box carries a short UI label (like
                // "Releases" or "Releases (6)") that was past the 82-node snapshot cap, query live
                // UIA and snap the box to the exact real element rect if found nearby (<600px) so
                // LLM mental-math or 480p-grid offsets drop to 0 pixels!
                let used_explicit_uia = args.get("id").is_some() || direct_name.is_some();
                if !used_explicit_uia && window != 0 && items.len() == 1 {
                    if let AnnotationItem::Box {
                        ref mut x,
                        ref mut y,
                        ref mut width,
                        ref mut height,
                        ref label,
                        ..
                    } = items[0]
                    {
                        if let Some(kw) = label.as_deref().and_then(extract_annotation_uia_keyword) {
                            if let Ok(found) = self
                                .uia
                                .query_controls(
                                    window,
                                    vec![
                                        "link".into(),
                                        "btn".into(),
                                        "text".into(),
                                        "group".into(),
                                        "item".into(),
                                        "tab".into(),
                                    ],
                                    Some(kw.clone()),
                                    12,
                                )
                                .await
                            {
                                let box_cx = *x + *width / 2;
                                let box_cy = *y + *height / 2;
                                let kw_low = kw.to_ascii_lowercase();
                                // Prefer a matching control whose center is closest to the visual box
                                // (within 600px so we never jump to an unrelated link in a far header!).
                                if let Some(best) = found
                                    .into_iter()
                                    .filter(|n| {
                                        !n.rect.is_empty()
                                            && n.rect.width() >= 12
                                            && n.rect.height() >= 10
                                            && n.name.to_ascii_lowercase().contains(&kw_low)
                                    })
                                    .filter_map(|n| {
                                        let (nx, ny) = n.center();
                                        let dist = ((nx - box_cx) as f64).hypot((ny - box_cy) as f64);
                                        (dist <= 600.0).then_some((dist, n))
                                    })
                                    .min_by(|a, b| a.0.total_cmp(&b.0))
                                    .map(|(_, n)| n)
                                {
                                    let pad = 8;
                                    *x = best.rect.left - pad;
                                    *y = best.rect.top - pad;
                                    *width = (best.rect.width() + pad * 2).max(28);
                                    *height = (best.rect.height() + pad * 2).max(24);
                                }
                            }
                        }
                    }
                }
                let count = buadive_cursor::annotate::show_with_pointer(
                    items, duration_ms, append, cursor, cfg.cursor_glide_ms,
                )?;
                summary = format!("Highlighted {} item(s) on screen", count);
                output = if duration_ms == 0 {
                    format!("Drew {} persistent click-through annotation(s) on screen.", count)
                } else {
                    format!(
                        "Drew {} click-through annotation(s) on screen (auto-fades in {}s).",
                        count,
                        (duration_ms + 500) / 1000
                    )
                };
            }

            "clear_annotations" => {
                clear_screen_annotations()?;
                self.numbers.clear();
                summary = "Cleared screen annotations".into();
                output = "Cleared all on-screen highlights and drawings.".into();
            }

            "show_numbers" => {
                let snap = match last_snap {
                    Some(s) => s.clone(),
                    None => self.uia.snapshot_foreground(VIEW_NODES).await?,
                };
                if cfg.is_app_excluded(&snap.window.process_name, &snap.window.title) {
                    return Err(anyhow!(
                        "Blocked: '{}' is in privacy excluded_apps",
                        snap.window.process_name
                    ));
                }
                let cands = crate::numbers::build_som_candidates(&snap);
                if cands.is_empty() {
                    self.numbers.clear();
                    summary = "No numbered controls found".into();
                    output = "No interactive controls available to number on this window.".into();
                } else {
                    let anns = candidates_to_number_annotations(&cands);
                    let count = show_screen_annotations(
                        anns,
                        crate::numbers::NUMBER_OVERLAY_TTL.as_millis() as u64,
                        false,
                    )?;
                    self.numbers.set(snap.window.hwnd, cands.clone());
                    summary = format!("Showing {} numbered controls", count);
                    output = format!(
                        "Displayed {} numbered badges (auto-clears in 20s). {}",
                        count,
                        format_som_legend(&cands)
                    );
                }
            }

            "hide_numbers" => {
                self.numbers.clear();
                let _ = clear_screen_annotations();
                summary = "Hid control numbers".into();
                output = "Cleared numbered control badges.".into();
            }

            "click_number" => {
                let num = args
                    .get("number")
                    .and_then(|v| v.as_u64())
                    .ok_or_else(|| anyhow!("click_number requires a positive integer 'number'"))?
                    as usize;
                let Some((badge_hwnd, cand)) = self.numbers.resolve(num) else {
                    self.numbers.clear();
                    let _ = clear_screen_annotations();
                    return Err(anyhow!(
                        "Number #{num} is not active or has expired. Say 'Show numbers' first."
                    ));
                };
                let (mut cx, mut cy) = cand.center();
                let expected_rect = buadive_uia::Rect {
                    left: cand.rect.0,
                    top: cand.rect.1,
                    right: cand.rect.2,
                    bottom: cand.rect.3,
                };
                if let Ok(ver) = self
                    .uia
                    .verify_target(&cand.element_id, &cand.role, &cand.name, expected_rect)
                    .await
                {
                    match ver {
                        buadive_uia::TargetVerification::Matched { center } => {
                            cx = center.0;
                            cy = center.1;
                        }
                        buadive_uia::TargetVerification::StaleTarget { reason } => {
                            self.numbers.clear();
                            let _ = clear_screen_annotations();
                            return Err(anyhow!(
                                "stale_target for #{num}: {reason}; say 'Show numbers' to refresh"
                            ));
                        }
                        buadive_uia::TargetVerification::ProtectedField { name } => {
                            return Err(anyhow!(
                                "Blocked: '{}' is a protected password field",
                                name
                            ));
                        }
                        buadive_uia::TargetVerification::NotCached => {}
                    }
                }
                self.numbers.clear();
                let _ = clear_screen_annotations();
                summary = format!("Clicking #{} \"{}\"", num, short_label(&cand.name, 18));
                cue(Some((cx, cy)), &summary, true)?;
                let is_chromium = last_snap
                    .is_some_and(|s| is_chromium_or_browser(&s.window.process_name));
                match self.uia.invoke(&cand.element_id).await {
                    Ok(res)
                        if res.used_pattern
                            && !(is_chromium && res.message.contains("LegacyIAccessible")) =>
                    {
                        output = format!("{} (#{} \"{}\")", res.message, num, cand.name);
                    }
                    _ => {
                        ensure_foreground_pointer_allowed(
                            cfg.pointer_independent_mode,
                            "click_number",
                        )?;
                        let target_hwnd = if badge_hwnd != 0 { badge_hwnd } else { window };
                        let (cx, cy) = element_click_point(target_hwnd, expected_rect, (cx, cy), &cand.name)?;
                        mouse_click(target_hwnd, cx, cy, false, false)?;
                        output = format!("Clicked #{} \"{}\" at ({},{})", num, cand.name, cx, cy);
                    }
                }
                need_dom_refresh = true;
                settle_ms = 24;
            }

            "app_control" => {
                output = app_control(args, cancel_hub.as_ref())?.into();
                summary = output.clone();
            }

            "wait" | "watch_dom" => {
                dom_watch_spec = parse_dom_watch_spec(args, last_snap);
                wait_until_change = args
                    .get("until_change")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                let has_watch = dom_watch_spec.is_some();
                let default_ms = if has_watch {
                    12_000
                } else if wait_until_change {
                    15_000
                } else {
                    500
                };
                let asked_ms = args
                    .get("ms")
                    .and_then(|v| v.as_u64())
                    .or_else(|| args.get("seconds").and_then(|v| v.as_u64()).map(|s| s * 1000))
                    .unwrap_or(default_ms);
                // A long wait with no condition means "until something happens". Watch the
                // screen's text for that, instead of sleeping or asking the model to poll.
                // Canvas apps and windows with next to no UIA tree keep the pixel watcher.
                change_watch = !has_watch
                    && observe_after
                    && cv_region.is_none()
                    && (wait_until_change || asked_ms >= CHANGE_WATCH_MIN_MS)
                    && last_snap.is_some_and(|s| !s.is_sparse && !crate::harness::is_canvas_app_snap(s));
                // A game or video moves on without any text changing: look again soon.
                let moving_picture = last_snap.is_some_and(|s| crate::harness::media_region(s).is_some());
                let max_ms = if moving_picture && !has_watch {
                    3_000
                } else if has_watch || wait_until_change || change_watch {
                    30_000
                } else {
                    4_000
                };
                let ms = asked_ms.clamp(16, max_ms);
                summary = if let Some(ref spec) = dom_watch_spec {
                    format!("Watching DOM: {}", short_label(&spec.describe(), 24))
                } else if wait_until_change {
                    "Watching for next reply/update".into()
                } else if change_watch {
                    "Watching the screen for a change".into()
                } else {
                    "Waiting for state settle".into()
                };
                if !observe_after && !has_watch && !wait_until_change {
                    // Mid-batch mechanical settle sleep (e.g. menu open -> submenu hotkey):
                    // sleep exact requested duration without burning 350ms on an unused UIA DOM scan!
                    let sleep_ms = ms.min(2500);
                    if let Some(ref hub) = cancel_hub {
                        tokio::select! {
                            biased;
                            _ = hub.cancelled() => { aborted_by_user = true; }
                            _ = tokio::time::sleep(Duration::from_millis(sleep_ms)) => {}
                        }
                    } else {
                        tokio::time::sleep(Duration::from_millis(sleep_ms)).await;
                    }
                    need_dom_refresh = false;
                    settle_ms = 0;
                    output = format!("Slept {sleep_ms}ms for UI settle");
                } else {
                    need_dom_refresh = true;
                    settle_ms = ms.min(60);
                    output = if let Some(ref spec) = dom_watch_spec {
                        format!("Watching parsed DOM for {} (timeout {ms}ms)", spec.describe())
                    } else if wait_until_change {
                        format!("Monitored screen for new message/change (window {ms}ms)")
                    } else {
                        format!("Waited for visual settle (budget {ms}ms)")
                    };
                    refresh_budget = ms;
                }
            }

            "inspect" => {
                // Refresh errors are dropped below, and the model would plan against an empty screen.
                #[cfg(target_os = "macos")]
                anyhow::ensure!(buadive_uia::ax::trusted(), buadive_uia::ax::ACCESS_HELP);
                summary = "Inspecting UIA DOM".into();
                output = "Refreshed foreground UIA DOM.".into();
                need_dom_refresh = true;
                settle_ms = 0;
            }

            "read_page" => {
                let find = args.get("find").and_then(Value::as_str).map(str::trim).filter(|q| !q.is_empty());
                let max_chars = args.get("max_chars").and_then(Value::as_u64).unwrap_or(4000).clamp(500, 12_000);
                let snap = match last_snap {
                    Some(s) => s.clone(),
                    None => self.uia.snapshot_foreground(VIEW_NODES).await?,
                };
                if cfg.is_app_excluded(&snap.window.process_name, &snap.window.title) {
                    return Err(anyhow!("Blocked: '{}' is in privacy excluded_apps", snap.window.process_name));
                }
                let text = self.uia.read_page(snap.window.hwnd, 40_000).await?;
                summary = match find {
                    Some(query) => format!("Searching the page for \"{}\"", query.chars().take(40).collect::<String>()),
                    None => "Reading the page".into(),
                };
                output = page_excerpt(&text, find, max_chars as usize);
                settle_ms = 0;
            }

            "screenshot" => {
                // A plain screenshot of a game or video page shows the picture itself.
                let mut media = None;
                if args.get("scope").is_none() {
                    if let Some(snap) = last_snap {
                        if self.uia.foreground_window_info().await.is_ok_and(|w| w.hwnd == snap.window.hwnd) {
                            media = crate::harness::media_region(snap);
                        }
                    }
                }
                let res_str = args
                    .get("resolution")
                    .and_then(|v| v.as_str())
                    .unwrap_or(if media.is_some() { "480p" } else { "240p" });
                let scope_str = args
                    .get("scope")
                    .and_then(|v| v.as_str())
                    .unwrap_or("window");
                let annotate = args
                    .get("annotate")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                let copy_to_clipboard = args
                    .get("copy_to_clipboard")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                let save_path = args.get("save_path").and_then(|v| v.as_str());
                let resolution = ScreenResolution::from_str_loose(res_str);
                if let Some(snap) = last_snap {
                    if cfg.is_app_excluded(&snap.window.process_name, &snap.window.title) {
                        return Err(anyhow!(
                            "Blocked: '{}' is in privacy excluded_apps; screenshot refused",
                            snap.window.process_name
                        ));
                    }
                }
                if let Ok(fg) = self.uia.foreground_window_info().await {
                    if cfg.is_app_excluded(&fg.process_name, &fg.title) {
                        return Err(anyhow!(
                            "Blocked: '{}' is in privacy excluded_apps; screenshot refused",
                            fg.process_name
                        ));
                    }
                }
                let explicit = parse_region_scope(args, last_snap);
                let media = media.filter(|_| explicit.is_none());
                let scope = if let Some(reg) = explicit {
                    reg
                } else if let Some(r) = media {
                    ScreenshotScope::Region { left: r.left, top: r.top, width: r.width(), height: r.height() }
                } else if scope_str.eq_ignore_ascii_case("screen") {
                    ScreenshotScope::Screen
                } else {
                    ScreenshotScope::Window
                };

                let want_som = args
                    .get("som")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(cfg.set_of_mark_enabled && !copy_to_clipboard && save_path.is_none());
                let som_cands = if want_som {
                    last_snap
                        .map(crate::numbers::build_som_candidates)
                        .unwrap_or_default()
                } else {
                    Vec::new()
                };

                let cap_t0 = Instant::now();
                let (shot, extra_note, applied_som) = if copy_to_clipboard || save_path.is_some() {
                    let snip = capture_snippet(resolution, scope, copy_to_clipboard, save_path)?;
                    let mut notes = Vec::new();
                    if snip.copied_to_clipboard {
                        notes.push("Copied image to the clipboard.".to_string());
                    }
                    if let Some(p) = snip.saved_path {
                        notes.push(format!("Saved PNG to {p}."));
                    }
                    let mut s = snip.screenshot;
                    let applied = if !som_cands.is_empty() {
                        apply_set_of_mark(&mut s, &som_cands, resolution.jpeg_quality())
                            .unwrap_or_default()
                    } else {
                        Vec::new()
                    };
                    (s, notes.join(" "), applied)
                } else {
                    let boxes: Vec<(i32, i32, i32, i32)> = if annotate {
                        last_snap
                            .map(|s| {
                                s.nodes
                                    .iter()
                                    .filter(|n| n.is_interactive())
                                    .map(|n| (n.rect.left, n.rect.top, n.rect.right, n.rect.bottom))
                                    .collect()
                            })
                            .unwrap_or_default()
                    } else {
                        Vec::new()
                    };
                    let (s, applied) =
                        capture_screenshot_with_som(resolution, scope, &boxes, &som_cands)?;
                    (s, String::new(), applied)
                };
                let som_note = if !applied_som.is_empty() {
                    if let Some(snap) = last_snap {
                        self.numbers.set(snap.window.hwnd, applied_som.clone());
                    }
                    format!(" {}", format_som_legend(&applied_som))
                } else {
                    String::new()
                };
                summary = format!(
                    "Captured {} {} ({}KB)",
                    shot.resolution,
                    scope_str,
                    (shot.size_bytes + 512) / 1024
                );
                *self.last_shot.lock() = Some(ShotTransform {
                    orig_left: shot.orig_left,
                    orig_top: shot.orig_top,
                    orig_width: shot.orig_width as i32,
                    orig_height: shot.orig_height as i32,
                    img_width: shot.img_width as i32,
                    img_height: shot.img_height as i32,
                });
                output = format!(
                    "Screenshot captured ({}, {}x{}, {} bytes). Screen origin=({},{}), original size={}x{}. EASIEST & EXACT (no math needed): pass image pixels directly as click {{\"ix\":X,\"iy\":Y}} or annotate_screen {{\"img_rect\":[x1,y1,x2,y2],\"label\":\"...\"}} — BUA Dive converts automatically! (Or manual screen coords: x = {} + ix*{}/{}, y = {} + iy*{}/{}.){}{}",
                    shot.resolution,
                    shot.img_width,
                    shot.img_height,
                    shot.size_bytes,
                    shot.orig_left,
                    shot.orig_top,
                    shot.orig_width,
                    shot.orig_height,
                    shot.orig_left,
                    shot.orig_width,
                    shot.img_width.max(1),
                    shot.orig_top,
                    shot.orig_height,
                    shot.img_height.max(1),
                    if extra_note.is_empty() { String::new() } else { format!(" {extra_note}") },
                    som_note
                );
                if media.is_some() {
                    output.push_str(" This is the page's picture area only; pass \"scope\":\"window\" for the whole window.");
                }
                let cap_ms = cap_t0.elapsed().as_millis() as u64;
                let b64_len = shot.base64_data.len() as u64;
                image_meta = Some(ExecutedImageMeta {
                    #[cfg(target_os = "linux")]
                    progress_frame: shot.progress_frame,
                    width: shot.img_width,
                    height: shot.img_height,
                    encode_ms: cap_ms,
                    encoded_bytes: b64_len,
                    is_snippet: false,
                });
                attached_image = Some(ChatImage {
                    mime_type: shot.mime_type,
                    base64_data: shot.base64_data,
                });
            }

            "memory_save" => {
                let kind = args
                    .get("kind")
                    .and_then(|v| v.as_str())
                    .unwrap_or("memory");
                let key = args.get("key").and_then(|v| v.as_str()).unwrap_or("");
                let content = args.get("content").and_then(|v| v.as_str()).unwrap_or("");
                summary = format!("Saved memory \"{}\"", short_label(key, 20));
                output = self.memory.save(kind, key, content)?;
            }

            "memory_search" => {
                let query = args.get("query").and_then(|v| v.as_str()).unwrap_or("");
                let limit = args.get("limit").and_then(|v| v.as_u64()).unwrap_or(5) as usize;
                let hits = self.memory.search(query, limit)?;
                summary = format!("Memory search ({} hits)", hits.len());
                if hits.is_empty() {
                    output = format!("No markdown memory entries matched '{}'.", query);
                } else {
                    output = hits
                        .into_iter()
                        .map(|h| format!("[{}] {}\n{}", h.file, h.heading, h.snippet))
                        .collect::<Vec<_>>()
                        .join("\n---\n");
                }
            }

            "memory_read" => {
                let file = args
                    .get("file")
                    .and_then(|v| v.as_str())
                    .unwrap_or("scratchpad.md");
                let max_chars = args.get("max_chars").and_then(|v| v.as_u64()).unwrap_or(2400) as usize;
                summary = format!("Read {}", short_label(file, 20));
                output = self.memory.read(file, max_chars)?;
            }

            other => {
                return Err(anyhow!("unknown tool '{}'", other));
            }
        }

        let obs_t0 = Instant::now();
        // `until_change` gates the rest of a batch like a named condition does.
        let had_dom_watch_spec = dom_watch_spec.is_some() || (change_watch && wait_until_change);
        let new_snapshot = if confirmed_site.is_some() {
            confirmed_site
        } else if change_watch {
            let watched = self
                .watch_screen_change(
                    last_snap,
                    snapshot_is_current,
                    Duration::from_millis(refresh_budget),
                    cancel_hub.as_ref(),
                    uia_rev_rx.as_mut(),
                )
                .await;
            uia_full_snapshots += watched.snapshots;
            let elapsed_ms = started.elapsed().as_millis();
            output = match &watched.changes {
                _ if watched.cancelled => format!("Watch cancelled after {elapsed_ms}ms."),
                Some(changes) => format!("[SCREEN CHANGED after {elapsed_ms}ms]\n{changes}"),
                None => format!("No change to the text or values on screen for {elapsed_ms}ms (running numbers aside)."),
            };
            aborted_by_user |= watched.cancelled;
            dom_watch_hit = watched.changes.is_some();
            watched.latest
        } else if let Some(spec) = dom_watch_spec.filter(|_| observe_after) {
            // Code-level parsed-DOM element-change trigger: polls UIA DOM in pure Rust with
            // zero LLM turns and triggers the EXACT millisecond the target element appears,
            // disappears, or changes from its baseline value (instantly cancellable via Stop!).
            let deadline = Instant::now() + Duration::from_millis(refresh_budget.max(100));
            let mut latest: Option<UiSnapshot> = None;
            let mut triggered_msg: Option<String> = None;
            let mut recheck = None;
            let mut missing_once = false;
            loop {
                if cancel_hub.as_ref().is_some_and(|h| h.is_cancelled()) {
                    aborted_by_user = true;
                    break;
                }
                uia_full_snapshots += 1;
                if let Ok(snap) = self.uia.snapshot_foreground(WATCH_NODES).await {
                    if last_snap.is_some_and(|prior| prior.window.hwnd != snap.window.hwnd) {
                        recheck = Some("Window changed. Resolve the original target again.");
                        break;
                    }
                    let hit = eval_dom_watch_predicate(&spec, &snap, last_snap);
                    // Pages drop elements for a frame while they redraw.
                    if hit.is_some() && (!spec.reports_absence(&snap) || missing_once) {
                        triggered_msg = hit;
                        dom_watch_hit = true;
                        latest = Some(snap);
                        break;
                    }
                    missing_once = hit.is_some();
                    if let Some(expected) = &spec.wait_for_exact {
                        if latest.as_ref().or(last_snap).is_some_and(|old| new_status_candidate(expected, old, &snap)) {
                            recheck = Some("New text contains the expected status but no unique exact match. Verify the row and meaning before acting.");
                            latest = Some(snap);
                            break;
                        }
                    }
                    latest = Some(snap);
                }
                let now = Instant::now();
                if now >= deadline {
                    break;
                }
                let pause = Duration::from_millis(60).min(deadline - now);
                if !next_poll(cancel_hub.as_ref(), uia_rev_rx.as_mut(), pause).await {
                    aborted_by_user = true;
                    break;
                }
            }
            let elapsed_ms = started.elapsed().as_millis();
            if aborted_by_user {
                output = format!("DOM watch cancelled after {elapsed_ms}ms.");
            } else if let Some(reason) = recheck {
                output = format!("[WATCH RECHECK after {elapsed_ms}ms] {reason}");
            } else if let Some(hit) = triggered_msg {
                output = format!("[DOM TRIGGERED in {elapsed_ms}ms]: {hit}");
            } else {
                output = format!(
                    "[DOM WATCH TIMEOUT after {elapsed_ms}ms]: Condition ({}) did not trigger yet.",
                    spec.describe()
                );
            }
            latest
        } else if need_dom_refresh && observe_after {
            // Pure-Rust temporal CV transition watcher: exits the INSTANT the new screen state
            // paints and stabilizes instead of sleeping fixed multi-second delays!
            let cv_report = if let Some(base) = cv_baseline {
                let (onset_ms, settle_cap_ms, poll_ms) = match tool {
                    "open_url" | "open_app" | "open_path" => (750, 380, 24),
                    "window_control" | "focus_window" => (180, 140, 20),
                    "drag" | "draw_strokes" if cfg.realtime_mode => (45, 75, 16),
                    "drag" | "draw_strokes" => (60, 100, 18),
                    "wait" if wait_until_change => (refresh_budget, 240, 50),
                    "wait" => (refresh_budget.clamp(60, 600), refresh_budget.min(220), 24),
                    _ if cfg.realtime_mode => (45, 85, 14),
                    _ => (75, 135, 18),
                };
                let hub_for_cv = cancel_hub.clone();
                tokio::task::spawn_blocking(move || {
                    if let Some(hub) = hub_for_cv {
                        wait_for_visual_transition_cancellable(
                            &base,
                            onset_ms,
                            settle_cap_ms,
                            poll_ms,
                            move || hub.is_cancelled(),
                        )
                    } else {
                        wait_for_visual_transition(&base, onset_ms, settle_cap_ms, poll_ms)
                    }
                })
                .await
                .ok()
            } else {
                if settle_ms > 0 {
                    tokio::time::sleep(Duration::from_millis(settle_ms)).await;
                }
                None
            };
            if cancel_hub.as_ref().is_some_and(|h| h.is_cancelled()) {
                aborted_by_user = true;
            }
            if let Some(ref rep) = cv_report {
                cv_checked = true;
                cv_saw_change = rep.changed;
                #[cfg(target_os = "linux")]
                {
                    // A slow single-frame capture can be marked settled by the time cap.
                    settled_visual_change = rep.changed && rep.settled
                        && rep.frames_sampled >= 2 && !rep.window_switched;
                }
                output.push(' ');
                output.push_str(&rep.summary_tag());
            }
            // For static-chrome GPU apps (e.g. Blender / games exposing <=8 UIA nodes),
            // if the same HWND is still foreground after click/hotkey/drag/scroll/wait, reuse
            // `last_snap` in 0ms instead of stalling 400-2180ms re-walking an empty UIA tree!
            let same_sparse_gpu_window = last_snap.is_some_and(|s| {
                s.nodes.len() <= 8
                    && window != 0
                    && matches!(
                        tool,
                        "click" | "hotkey" | "drag" | "draw_strokes" | "scroll" | "wait"
                    )
                    && foreground_window_rect().is_some_and(|(fg, ..)| fg == window)
            });
            let mut fresh = if same_sparse_gpu_window {
                last_snap.cloned()
            } else {
                uia_full_snapshots += 1;
                self.uia.snapshot_foreground(VIEW_NODES).await.ok()
            };
            // Browser navigation and sorting can briefly expose the old results.
            // Recheck locally only when needed (CV already settled normal clicks & waits!).
            let opened_url = if tool == "open_url" {
                args.get("url").and_then(|v| v.as_str()).unwrap_or("")
            } else {
                ""
            };
            let is_new_google_doc = opened_url.contains("docs.new")
                || opened_url.contains("sheets.new")
                || opened_url.contains("slides.new");
            let is_youtube_results = opened_url.contains("youtube.com/results?");
            #[cfg(not(target_os = "macos"))]
            let launched_app_q = if tool == "open_app" {
                args.get("app")
                    .and_then(|v| v.as_str())
                    .map(|s| s.trim().to_ascii_lowercase())
            } else {
                None
            };
            let cv_already_settled = cv_report.as_ref().is_some_and(|r| r.changed && r.settled);
            let is_yt_sort_tab = matches!(tool, "click" | "select")
                && last_snap.is_some_and(|prev| {
                    is_channel(prev)
                        && prev.find_node(args["id"].as_str(), args["name"].as_str()).is_some_and(|n| {
                            n.role == "tab" && matches!(n.name.as_str(), "Oldest" | "Latest" | "Popular")
                        })
                });
            let budget = match tool {
                "open_url" if is_new_google_doc => 2800,
                "open_url" if is_youtube_results => 2200,
                "open_app" => 3200,
                "open_url" | "open_path" if cv_already_settled => 350,
                "open_url" | "open_path" => 1100,
                "click" | "select" if is_yt_sort_tab => 700,
                "wait" if wait_until_change || cv_already_settled || refresh_budget <= 300 => 0,
                "wait" => refresh_budget.min(600),
                _ => 0,
            };
            let mut tried_restore_existing = false;
            while started.elapsed() < Duration::from_millis(budget) {
                let Some(now) = fresh.as_ref() else { break; };
                let still_self = matches!(tool, "open_url" | "open_app" | "open_path")
                    && buadive_uia::is_self_process(&now.window.process_name);
                #[cfg(target_os = "macos")]
                let app_ready = launched_app_q.as_ref().is_none_or(|q| mac_app_matches(&now.window, q));
                #[cfg(not(target_os = "macos"))]
                let app_ready = if let Some(ref q) = launched_app_q {
                    let q_key = match q.as_str() {
                        "calc" => "calculator",
                        "wt" | "terminal" => "terminal",
                        "vscode" | "vs code" => "visual studio code",
                        other => other,
                    };
                    now.window.title.to_ascii_lowercase().contains(q_key)
                        || now.window.process_name.to_ascii_lowercase().contains(q_key)
                } else {
                    true
                };
                // If an already-open minimized app (e.g. Notepad) didn't jump to foreground on launch,
                // automatically restore & focus its window instead of wasting 3 LLM turns!
                if !app_ready && !tried_restore_existing && started.elapsed() >= Duration::from_millis(450) {
                    if let Some(ref q) = launched_app_q {
                        #[cfg(not(target_os = "macos"))]
                        let q_key = match q.as_str() {
                            "calc" => "calculator",
                            other => other,
                        };
                        if let Ok(wins) = self.uia.list_windows().await {
                            #[cfg(target_os = "macos")]
                            let found = wins.into_iter().find(|w| mac_app_matches(w, q));
                            #[cfg(not(target_os = "macos"))]
                            let found = wins.into_iter().find(|w| {
                                w.title.to_ascii_lowercase().contains(q_key)
                                    || w.process_name.to_ascii_lowercase().contains(q_key)
                            });
                            if let Some(found) = found {
                                tried_restore_existing = true;
                                if found.is_minimized {
                                    let _ = manage_window_hwnd(found.hwnd, WindowAction::Restore);
                                }
                                let _ = manage_window_hwnd(found.hwnd, WindowAction::Focus);
                            }
                        }
                    }
                }
                let doc_still_loading = is_new_google_doc
                    && !now.nodes.iter().any(|n| {
                        n.role == "doc"
                            && n.value.as_deref().is_some_and(|v| {
                                v.contains("docs.google.com/document/d/")
                                    || v.contains("docs.google.com/spreadsheets/d/")
                                    || v.contains("docs.google.com/presentation/d/")
                            })
                    });
                let yt_results_loading =
                    (is_youtube_results || is_youtube_search(now)) && first_video(now).is_none();
                let pending = if still_self || doc_still_loading || yt_results_loading || !app_ready {
                    true
                } else if let Some(prev) = last_snap {
                    match tool {
                        "wait" => !crate::settle::has_meaningful_ui_change(prev, now),
                        "open_url" | "open_app" | "open_path" => {
                            !crate::settle::has_meaningful_ui_change(prev, now)
                                || channel_loading(now)
                        }
                        "click" | "select" => {
                            let target = prev.find_node(args["id"].as_str(), args["name"].as_str());
                            target.is_some_and(|n| {
                                n.role == "tab"
                                    && matches!(n.name.as_str(), "Oldest" | "Latest" | "Popular")
                            }) && is_channel(prev)
                                && first_video(prev) == first_video(now)
                        }
                        _ => false,
                    }
                } else {
                    false
                };
                if !pending { break; }
                tokio::time::sleep(Duration::from_millis(65)).await;
                uia_full_snapshots += 1;
                fresh = self.uia.snapshot_foreground(VIEW_NODES).await.ok();
            }
            fresh
        } else {
            None
        };
        let observation_ms = if observe_after && (need_dom_refresh || had_dom_watch_spec) {
            obs_t0.elapsed().as_millis() as u64
        } else {
            0
        };

        let dom_changed = new_snapshot
            .as_ref()
            .zip(last_snap)
            .is_some_and(|(new, old)| new.diff_from(old).is_some());
        if tool == "inspect" && observe_after {
            let snap = new_snapshot.as_ref().ok_or_else(|| anyhow!(
                "Foreground UIA inspection failed. Previous element IDs may be stale."
            ))?;
            output = format!("{} ({} nodes). Use the current DOM below.",
                if dom_changed { "Updated foreground UIA" } else { "No UIA change detected" },
                snap.nodes.len());
        }
        let is_raw_xy_click = tool == "click"
            && args.get("id").is_none()
            && args.get("name").is_none()
            && args.get("x").is_some()
            && args.get("y").is_some();
        if is_raw_xy_click && observe_after {
            let cv_unchanged = output.contains("CV: unchanged") || !output.contains("CV: screen changed");
            if !dom_changed && cv_unchanged {
                output.push_str(
                    " [NO EFFECT — POSSIBLE STALE COORDS]: Clicking (x,y) produced zero visual or DOM change. Controls may have shifted after a filter/dropdown change or been covered by a popup — re-read live UIA IDs or capture a fresh 360p screenshot before clicking again.",
                );
            }
        }

        // Honest effect detection (D4.0): never infer desktop effect merely from returning Ok(()).
        // Read-only / capture / memory tools complete directly; mutating desktop actions require
        // observed DOM change, CV change, watch trigger, or verified pattern readback when observed.
        let is_read_only_tool = matches!(
            tool,
            "list_apps"
                | "list_files"
                | "read_file"
                | "list_windows"
                | "inspect"
                | "read_page"
                | "screenshot"
                | "snippet"
                | "clipboard_read"
                | "memory_save"
                | "memory_search"
                | "memory_read"
                | "annotate_screen"
                | "highlight"
                | "clear_annotations"
                | "show_numbers"
                | "hide_numbers"
        );
        let observed_effect = !aborted_by_user
            && (is_read_only_tool
                || dom_watch_hit
                || dom_changed
                || cv_saw_change);

        Ok(ExecutedAction {
            watch_matched: had_dom_watch_spec.then_some(dom_watch_hit),
            #[cfg(target_os = "linux")]
            opened_fallback,
            tool: tool.to_string(),
            summary,
            output,
            duration_ms: started.elapsed().as_millis() as u64,
            dispatched_at_offset_ms,
            observation_ms,
            observed_effect,
            cv_checked,
            #[cfg(target_os = "linux")]
            settled_visual_change,
            uia_full_snapshots,
            image_meta,
            scroll_panel_rect,
            scroll_point,
            new_snapshot,
            attached_image,
            aborted_by_user,
        })
    }

    /// Waits until the screen reads differently from what the model saw, so
    /// nothing that changed while it was thinking is missed and no model turn
    /// is spent while the screen stays the same.
    async fn watch_screen_change(
        &self,
        observed: Option<&UiSnapshot>,
        observed_is_current: bool,
        budget: Duration,
        cancel_hub: Option<&SteeringHub>,
        mut uia_rev: Option<&mut tokio::sync::watch::Receiver<u64>>,
    ) -> ScreenWatch {
        let deadline = Instant::now() + budget;
        let mut watch = ScreenWatch::default();
        let observed = observed.filter(|_| observed_is_current);
        // The model's view was captured at VIEW_NODES: a different size would
        // report text as appearing or disappearing.
        let mut baseline = observed.cloned();
        let mut readings = crate::settle::Readings::default();
        // A difference must be seen twice, so a page caught mid-render does not count.
        let mut seen = false;
        loop {
            if cancel_hub.is_some_and(SteeringHub::is_cancelled) {
                watch.cancelled = true;
                break;
            }
            watch.snapshots += 1;
            if let Ok(snap) = self.uia.snapshot_foreground(VIEW_NODES).await {
                match baseline.as_ref() {
                    None => baseline = Some(snap.clone()),
                    Some(before) => {
                        if crate::settle::screen_changes_ignoring_counters(before, &snap).is_some() {
                            if seen {
                                watch.changes = crate::settle::screen_changes(before, &snap);
                            }
                            seen = true;
                        } else {
                            seen = false;
                            let numbers = crate::settle::number_changes(before, &snap);
                            watch.changes = readings.settled(numbers, Instant::now(), COUNTER_HOLD);
                        }
                    }
                }
                watch.latest = Some(snap);
                if watch.changes.is_some() {
                    break;
                }
            }
            let now = Instant::now();
            if now >= deadline {
                break;
            }
            let pause = Duration::from_millis(if seen { 80 } else { 200 }).min(deadline - now);
            if !next_poll(cancel_hub, uia_rev.as_deref_mut(), pause).await {
                watch.cancelled = true;
                break;
            }
        }
        watch
    }

    pub fn focus_hwnd(&self, hwnd: isize) -> Result<()> {
        focus_window_by_hwnd(hwnd)
    }

    /// Searches all open desktop browser windows (Dia/Arc/Chrome/Edge/Brave/Firefox) for an
    /// already-open tab matching `query`, known site aliases, or remembered `MemoryStore` tab titles.
    /// Direct tab-title & active-window-title matches ALWAYS take priority over memory-recalled aliases.
    /// If found, focuses/restores that browser window and activates that exact tab via UIA
    /// (`SelectionItemPattern::Select` / `InvokePattern::Invoke`) without opening a duplicate tab!
    async fn try_activate_existing_tab(
        &self,
        query: &str,
        url_hint: Option<&str>,
        hub: Option<&SteeringHub>,
    ) -> Option<(WindowInfo, BrowserTab)> {
        let cancelled = || hub.is_some_and(|h| h.is_cancelled());
        if cancelled() { return None; }
        let (direct_candidates, memory_candidates) =
            self.build_tab_search_candidates(query, url_hint);
        if direct_candidates.is_empty() && memory_candidates.is_empty() {
            return None;
        }
        let mut wins = self.uia.list_windows().await.ok()?;
        wins.retain(|w| buadive_uia::is_browser_process(&w.process_name));
        // Check foreground browser window first
        wins.sort_by_key(|w| !w.is_foreground);

        let mut all_tabs: Vec<(WindowInfo, BrowserTab)> = Vec::new();
        let mut fallback_title_win: Option<(usize, WindowInfo)> = None;
        for win in wins {
            if cancelled() { return None; }
            // Also check the browser's live window title directly so even if an occluded/minimized
            // WinUI browser returns 0 tabs from `list_browser_tabs`, an active matching tab STILL matches!
            let wscore = buadive_uia::score_browser_tab_match(&win.title, &direct_candidates);
            if wscore > 0
                && fallback_title_win
                    .as_ref()
                    .is_none_or(|(bs, _)| wscore > *bs)
            {
                fallback_title_win = Some((wscore, win.clone()));
            }
            if let Ok(tabs) = self.uia.list_browser_tabs(win.hwnd).await {
                for tab in tabs {
                    all_tabs.push((win.clone(), tab));
                }
            }
        }

        // Pass 1: Direct match against live tab titles (or the active tab's browser window title,
        // e.g. Dia tab "(39) lofi music" whose window title is "Main: (39) lofi music - YouTube").
        let mut best: Option<(usize, WindowInfo, BrowserTab)> = None;
        for (win, tab) in &all_tabs {
            let mut score = buadive_uia::score_browser_tab_match(&tab.title, &direct_candidates);
            if score == 0 && tab.is_selected {
                let win_score =
                    buadive_uia::score_browser_tab_match(&win.title, &direct_candidates);
                if win_score > 0 {
                    score = win_score.min(72);
                }
            }
            if score > 0 && best.as_ref().is_none_or(|(bs, _, _)| score > *bs) {
                best = Some((score, win.clone(), tab.clone()));
            }
        }

        // Pass 2: Memory-recalled tab titles (e.g. "youtube" -> "(39) lofi music" from recent-tabs.json).
        // Require EXACT normalized key match (never loose substring like "Ali Sharjeel" matching
        // GitHub tab "AliSharjeell (Ali Sharjeel)") AND skip any tab whose latest recorded host
        // explicitly belongs to a DIFFERENT site brand!
        let mut matched_via_memory = false;
        let requested_brand = buadive_core::memory::detect_known_site_brand(query)
            .or_else(|| url_hint.and_then(buadive_core::memory::detect_known_site_brand));
        if best.is_none() && !memory_candidates.is_empty() {
            let mem_keys: Vec<String> = memory_candidates
                .iter()
                .map(|m| buadive_core::memory::normalize_tab_match_key(m))
                .filter(|k| k.len() >= 2)
                .collect();
            for (win, tab) in &all_tabs {
                let tab_key = buadive_core::memory::normalize_tab_match_key(&tab.title);
                if tab_key.len() < 2 {
                    continue;
                }
                if let Some(req_brand) = requested_brand {
                    if let Some(tab_brand) = buadive_core::memory::detect_known_site_brand(&tab.title)
                        .or_else(|| {
                            self.memory
                                .host_for_tab_title(&tab.title)
                                .as_deref()
                                .and_then(buadive_core::memory::detect_known_site_brand)
                        })
                    {
                        if tab_brand != req_brand {
                            continue;
                        }
                    }
                }
                if mem_keys.iter().any(|mk| mk == &tab_key) {
                    best = Some((60, win.clone(), tab.clone()));
                    matched_via_memory = true;
                    break;
                }
            }
        }

        // Pass 3: Fallback to browser window whose live title already matches (e.g. occluded Dia window)
        if best.is_none() {
            if let Some((wscore, win)) = fallback_title_win {
                let tab = BrowserTab {
                    title: win.title.clone(),
                    is_selected: true,
                    hwnd: win.hwnd,
                    process_name: win.process_name.clone(),
                };
                best = Some((wscore, win, tab));
            }
        }

        let (_, win, tab) = best?;
        if cancelled() { return None; }
        let was_minimized = win.is_minimized;
        let _ = manage_window_hwnd(win.hwnd, WindowAction::Focus);
        if was_minimized {
            tokio::time::sleep(Duration::from_millis(80)).await;
        }
        if !tab.is_selected {
            if cancelled() { return None; }
            let _ = self
                .uia
                .activate_browser_tab(win.hwnd, vec![tab.title.clone()])
                .await;
            tokio::time::sleep(Duration::from_millis(80)).await;
        }
        // Read the POST-switch window title so recent-tabs.json ALWAYS pairs `tab.title` with
        // its own live window title (e.g. "(39) lofi music" <-> "Main: (39) lofi music - YouTube")
        // and NEVER pollutes it with the previous tab's title!
        let fresh_win_title = self
            .uia
            .list_windows()
            .await
            .ok()
            .and_then(|ws| ws.into_iter().find(|w| w.hwnd == win.hwnd))
            .map(|w| w.title)
            .filter(|t| t != &win.title || tab.is_selected)
            .unwrap_or_else(|| tab.title.clone());
        self.memory.record_visit(
            if matched_via_memory { None } else { url_hint },
            &tab.title,
            &fresh_win_title,
            &win.process_name,
        );
        Some((win, tab))
    }

    fn build_tab_search_candidates(
        &self,
        query: &str,
        url_hint: Option<&str>,
    ) -> (Vec<String>, Vec<String>) {
        let mut direct: Vec<String> = Vec::new();
        let mut memory: Vec<String> = Vec::new();
        let push_unique = |list: &mut Vec<String>, s: &str| {
            let t = s.trim();
            if t.len() >= 2 && !list.iter().any(|x| x.eq_ignore_ascii_case(t)) {
                list.push(t.to_string());
            }
        };

        let q_low = query.trim().to_ascii_lowercase();
        push_unique(&mut direct, &q_low);
        for alias in site_tab_title_aliases(&q_low) {
            push_unique(&mut direct, alias);
        }
        for remembered in self.memory.lookup_recent_tab_titles(&q_low) {
            if !direct.iter().any(|d| d.eq_ignore_ascii_case(&remembered)) {
                push_unique(&mut memory, &remembered);
            }
        }
        if let Some(url) = url_hint {
            if let Some(site_key) = site_key_from_url(url) {
                push_unique(&mut direct, &site_key);
                for alias in site_tab_title_aliases(&site_key) {
                    push_unique(&mut direct, alias);
                }
                for remembered in self.memory.lookup_recent_tab_titles(&site_key) {
                    if !direct.iter().any(|d| d.eq_ignore_ascii_case(&remembered)) {
                        push_unique(&mut memory, &remembered);
                    }
                }
            }
            for remembered in self.memory.lookup_recent_tab_titles(url) {
                if !direct.iter().any(|d| d.eq_ignore_ascii_case(&remembered)) {
                    push_unique(&mut memory, &remembered);
                }
            }
        }
        (direct, memory)
    }
}

pub(crate) fn extract_hotkey_string(args: &Value) -> String {
    let val = args
        .get("keys")
        .or_else(|| args.get("key"))
        .or_else(|| args.get("combo"));
    match val {
        Some(Value::String(s)) => s.trim().to_string(),
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(|v| v.as_str().map(str::trim).filter(|s| !s.is_empty()))
            .collect::<Vec<_>>()
            .join("+"),
        _ => String::new(),
    }
}

fn short_label(s: &str, max_chars: usize) -> String {
    let t = s.trim();
    if t.chars().count() <= max_chars {
        t.to_string()
    } else {
        format!("{}…", t.chars().take(max_chars.saturating_sub(1)).collect::<String>())
    }
}

/// Normalizes LLM `scroll.amount` into natural mouse-wheel notches (`1..=8`):
/// - Models frequently pass pixel distances (`300`, `500`, `650`) instead of notches; convert
///   values `>= 30` at ~150 px/notch so a 600px request scrolls ~4 notches (~half page) rather
///   than slamming 100 notches (10+ full pages!).
/// - Standard notch counts (`1..=29`) clamp cleanly to `1..=8` (~2=little, 3=normal, 6=a lot).
pub(crate) fn normalize_scroll_ticks(raw: i32) -> i32 {
    if raw <= 0 {
        3
    } else if raw >= 30 {
        ((raw + 75) / 150).clamp(1, 8)
    } else {
        raw.clamp(1, 8)
    }
}

fn is_channel(snap: &UiSnapshot) -> bool {
    snap.nodes.iter().any(|n| n.role == "doc" && n.value.as_deref().is_some_and(|url|
        url.starts_with("https://www.youtube.com/@") && url.contains("/videos")))
}

fn is_youtube_search(snap: &UiSnapshot) -> bool {
    snap.nodes.iter().any(|n| {
        n.role == "doc"
            && n.value
                .as_deref()
                .is_some_and(|url| url.contains("youtube.com/results?"))
    })
}

fn first_video(snap: &UiSnapshot) -> Option<&str> {
    snap.nodes.iter().find(|n| n.role == "link" && n.value.as_deref().is_some_and(|v|
        v.starts_with("https://www.youtube.com/watch?"))).map(|n| n.name.as_str())
}

fn channel_loading(snap: &UiSnapshot) -> bool {
    is_channel(snap) && first_video(snap).is_none()
}

/// Generic words from desktop-entry display names ("... Web Browser",
/// "... Text Editor") that must never identify an app's window on their own.
const GENERIC_APP_WORDS: &[&str] = &[
    "app", "application", "browser", "client", "desktop", "editor", "file", "for", "image",
    "launcher", "manager", "media", "music", "player", "studio", "suite", "text", "the", "video",
    "viewer", "web", "window",
];

/// Keys identifying the windows of `app_query`: its significant words plus the
/// desktop entry's executable stem (`Firefox ESR Web Browser` →
/// `firefox-esr.desktop` → `firefox-esr`, `firefox`).
#[cfg(not(target_os = "macos"))]
fn app_window_keys(app_query: &str, apps: &AppCatalog) -> Vec<String> {
    let launch_target = apps
        .search(Some(app_query), 1)
        .into_iter()
        .next()
        .map(|app| app.launch_target);
    app_window_keys_for(app_query, launch_target.as_deref())
}

fn app_window_keys_for(app_query: &str, launch_target: Option<&str>) -> Vec<String> {
    let mut keys: Vec<String> = Vec::new();
    for word in app_query.split(|c: char| !(c.is_ascii_alphanumeric() || c == '-')) {
        push_app_window_key(&mut keys, word);
    }
    if let Some(id) = launch_target.and_then(|target| target.strip_prefix("desktop:")) {
        let stem = id.strip_suffix(".desktop").unwrap_or(id);
        push_app_window_key(&mut keys, stem);
        if let Some((brand, _)) = stem.split_once('-') {
            push_app_window_key(&mut keys, brand);
        }
    }
    keys
}

fn push_app_window_key(keys: &mut Vec<String>, word: &str) {
    let key = word.trim().to_ascii_lowercase();
    if key.len() < 3 || GENERIC_APP_WORDS.contains(&key.as_str()) || keys.contains(&key) {
        return;
    }
    keys.push(key);
}

// Core Graphics reports the owner separately. A document title cannot identify an app.
#[cfg(target_os = "macos")]
fn mac_app_matches(w: &WindowInfo, &(name, full): &(&str, &str)) -> bool {
    let owner = w.process_name.trim();
    if owner.is_empty() || !u32::try_from(w.hwnd).is_ok_and(|id| id != 0) || buadive_uia::is_self_window(w) {
        return false;
    }
    owner.eq_ignore_ascii_case(name) || owner.eq_ignore_ascii_case(full)
        || (name.eq_ignore_ascii_case("Visual Studio Code") && owner.eq_ignore_ascii_case("Code"))
        || (name.eq_ignore_ascii_case("OBS Studio") && owner.eq_ignore_ascii_case("OBS"))
}

#[cfg(any(test, not(target_os = "macos")))]
fn window_matches_app(window: &WindowInfo, keys: &[String]) -> bool {
    if keys.is_empty() || window.title.trim().is_empty() {
        return false;
    }
    let title = window.title.to_ascii_lowercase();
    let process = window.process_name.to_ascii_lowercase();
    keys.iter().any(|key| {
        if process.contains(key.as_str()) {
            return true;
        }
        if key.len() >= 4 {
            title.contains(key.as_str())
        } else {
            // Short keys such as "obs" or "esr" only match a whole title word.
            title
                .split(|c: char| !c.is_ascii_alphanumeric())
                .any(|word| word == key)
        }
    })
}

fn is_reuse_window_app(keys: &[String]) -> bool {
    const REUSE: &[&str] = &[
        "blender", "spotify", "discord", "slack", "obsidian", "notion", "figma", "dia", "chrome",
        "edge", "msedge", "firefox", "brave", "arc", "teams", "steam", "obs",
    ];
    keys.iter().any(|key| REUSE.contains(&key.as_str()))
}

fn is_slow_launch_app(app_low: &str) -> bool {
    ["blender", "capcut", "gimp", "krita", "photoshop", "obs", "unity", "unreal"]
        .iter()
        .any(|k| app_low.contains(k))
}

fn is_self_target_query(q: &str) -> bool {
    let compact: String = q
        .trim()
        .to_ascii_lowercase()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .collect();
    matches!(compact.as_str(), "buadive" | "buadiveexe" | "buadivecomputer")
}

/// Returns a site-matching query when `open_url` targets a root app/site homepage that should
/// switch to an already-open tab instead of spawning a duplicate tab (unless `new_tab: true`).
fn reusable_tab_query_for_url(url: &str, args: &Value) -> Option<String> {
    if args.get("new_tab").and_then(|v| v.as_bool()) == Some(true) {
        return None;
    }
    let trimmed = url.trim();
    let lower = trimmed.to_ascii_lowercase();
    // Never reuse a tab for explicit "create new" domains, search queries, or specific deep pages
    if lower.contains('?')
        || lower.contains("docs.new")
        || lower.contains("sheets.new")
        || lower.contains("slides.new")
        || lower.contains("forms.new")
        || lower.contains("meet.new")
        || lower.contains("cal.new")
        || lower.contains("repo.new")
    {
        return None;
    }
    let after_scheme = trimmed.split_once("://").map_or(trimmed, |(_, r)| r);
    let path = after_scheme
        .split_once('/')
        .map_or("", |(_, p)| p.trim_matches('/'));
    // Allow root homepages ("", "/", "/feed", "/home") to reuse existing tabs; let deep URLs open directly
    if !path.is_empty() && !matches!(path.to_ascii_lowercase().as_str(), "home" | "feed" | "app") {
        return None;
    }
    site_key_from_url(trimmed)
}

fn matches_active_site(s: &UiSnapshot, query: &str, root: &str) -> bool {
    buadive_uia::is_browser_process(&s.window.process_name)
        && s.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.as_deref())
            .is_some_and(|page| matches_site_root(page, query, root))
}

fn matches_site_root(page: &str, query: &str, root: &str) -> bool {
    let Some(host) = root.strip_prefix("https://") else { return false };
    let host = host.strip_suffix('/').unwrap_or(host);
    if !host.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'-')) {
        return false;
    }
    let Some(page) = page.strip_prefix("https://") else { return false };
    let active = page.split(['/', '?', '#']).next().unwrap_or_default();
    let brand = host.strip_prefix("www.").unwrap_or(host);
    let Some((name, suffix)) = brand.split_once('.') else { return false };
    let q = query.split_whitespace().collect::<String>();
    !name.is_empty() && !suffix.is_empty() && active.eq_ignore_ascii_case(host)
        && (q.eq_ignore_ascii_case(brand) || (!suffix.contains('.') && q.eq_ignore_ascii_case(name)))
}

#[test]
fn preserve_active_profile_only_for_matching_site_root() {
    let page = "https://huggingface.co/alisharjeell";
    let root = "https://huggingface.co";
    assert!(matches_site_root(page, "hugging face", root));
    assert!(!matches_site_root(page, "collections", root));
    assert!(!matches_site_root(page, "hugging face", "https://huggingface.co/new"));
    assert!(!matches_site_root("https://huggingface.co.example/", "hugging face", root));
    assert!(!matches_site_root("https://huggingface.co@other.example/", "hugging face", root));
}

fn site_key_from_url(url: &str) -> Option<String> {
    let after_scheme = url.trim().split_once("://").map_or(url.trim(), |(_, r)| r);
    let host = after_scheme
        .split(['/', '?', '#'])
        .next()?
        .rsplit('@')
        .next()?
        .split(':')
        .next()?
        .trim()
        .trim_start_matches("www.")
        .to_ascii_lowercase();
    if host.is_empty() || !host.contains('.') {
        return None;
    }
    match host.as_str() {
        "web.whatsapp.com" | "whatsapp.com" => Some("whatsapp".into()),
        "mail.google.com" => Some("gmail".into()),
        "docs.google.com" => Some("google docs".into()),
        "sheets.google.com" => Some("google sheets".into()),
        "slides.google.com" => Some("google slides".into()),
        "drive.google.com" => Some("google drive".into()),
        "calendar.google.com" => Some("google calendar".into()),
        "gemini.google.com" => Some("gemini".into()),
        "youtube.com" | "m.youtube.com" => Some("youtube".into()),
        "x.com" | "twitter.com" => Some("twitter".into()),
        "github.com" => Some("github".into()),
        "excalidraw.com" => Some("excalidraw".into()),
        "linkedin.com" => Some("linkedin".into()),
        "chess.com" => Some("chess".into()),
        "krillion.io" => Some("krillion".into()),
        "chatgpt.com" => Some("chatgpt".into()),
        "claude.ai" => Some("claude".into()),
        "figma.com" => Some("figma".into()),
        "notion.so" => Some("notion".into()),
        "reddit.com" => Some("reddit".into()),
        "netflix.com" => Some("netflix".into()),
        "twitch.tv" => Some("twitch".into()),
        "instagram.com" => Some("instagram".into()),
        "perplexity.ai" => Some("perplexity".into()),
        other => {
            let label = other.split('.').next()?.trim();
            (label.len() >= 3 && label != "web" && label != "app").then(|| label.to_string())
        }
    }
}

fn site_tab_title_aliases(key: &str) -> &'static [&'static str] {
    match key {
        "whatsapp" | "whats app" => &["whatsapp"],
        "youtube" | "you tube" | "yt" => &["youtube"],
        "gmail" | "google mail" => &["gmail", "inbox"],
        "x" | "twitter" => &["/ x", "twitter"],
        "github" | "git hub" => &["github"],
        "excalidraw" => &["excalidraw"],
        "linkedin" | "linked in" => &["linkedin"],
        "chess" | "chess.com" => &["chess"],
        "krillion" | "krillian" => &["krillion"],
        "chatgpt" | "chat gpt" => &["chatgpt"],
        "claude" => &["claude"],
        "gemini" => &["gemini"],
        "google docs" | "docs" => &["google docs"],
        "google drive" | "drive" => &["google drive"],
        "google calendar" | "calendar" => &["google calendar"],
        _ => &[],
    }
}

const PASTE: &str = if cfg!(target_os = "macos") { "cmd+v" } else { "ctrl+v" };
const SELECT_ALL: &str = if cfg!(target_os = "macos") { "cmd+a" } else { "ctrl+a" };
const MOVE_TO_END: &str = if cfg!(target_os = "macos") { "cmd+down" } else { "ctrl+end" };

/// Preserves an already-focused field's caret when appending (`clear == false`) so
/// multi-line editors (T3 Code, WhatsApp, Slack, Docs) never get center-clicked mid-paragraph.
pub(crate) fn should_preserve_caret_without_click(
    clear: bool,
    node_focused: bool,
    window: isize,
    fg_window: Option<isize>,
) -> bool {
    !clear && node_focused && (window == 0 || fg_window == Some(window))
}

/// Moves the caret to the end of existing text after clicking to focus a non-empty field
/// for an append (`clear == false`), avoiding mid-sentence insertion.
pub(crate) fn should_move_caret_to_end(
    clear: bool,
    preserved_caret: bool,
    existing_value: Option<&str>,
) -> bool {
    !clear && !preserved_caret && existing_value.is_some_and(|v| !v.trim().is_empty())
}

fn best_browser_window(windows: Vec<WindowInfo>) -> Option<WindowInfo> {
    windows.into_iter().filter(|w| {
        let title = w.title.trim().to_ascii_lowercase();
        let name = w.process_name.to_ascii_lowercase();
        let browser = if cfg!(any(target_os = "macos", target_os = "linux")) {
            buadive_uia::is_browser_process(&name)
        } else {
            matches!(name.trim_end_matches(".exe"), "dia" | "chrome" | "chromium" | "msedge"
                | "arc" | "brave" | "firefox" | "opera" | "vivaldi" | "zen")
        };
        browser && w.hwnd != 0 && !title.is_empty()
            && !title.contains("drag destination") && !title.starts_with("devtools -")
            && !title.contains("picture-in-picture")
            && (w.is_minimized || (w.rect.width() >= 240 && w.rect.height() >= 160))
    }).max_by_key(|w| (w.is_foreground, !w.is_minimized,
        i64::from(w.rect.width()) * i64::from(w.rect.height())))
}

/// Matches a window query against a live `WindowInfo`, handling plain titles/process names,
/// truncated `…` / `...` prefixes copied from compact DOM `WIN:`/`OPEN:` headers, AND nested
/// `"Title… (T3 Code (Beta))"` process suffixes.
fn window_matches_query(w: &WindowInfo, query_low: &str) -> bool {
    fn strip_ellipsis(s: &str) -> &str {
        s.trim()
            .trim_end_matches('…')
            .trim_end_matches("...")
            .trim()
    }
    let q = strip_ellipsis(query_low);
    if q.is_empty() {
        return false;
    }
    let title = w.title.to_ascii_lowercase();
    let proc = w.process_name.to_ascii_lowercase();
    let proc_stem = proc.trim_end_matches(".exe");
    if title.contains(q) || proc.contains(q) {
        return true;
    }
    if !proc_stem.is_empty() {
        let formatted = format!("{title} ({proc_stem})");
        if formatted.contains(q) {
            return true;
        }
    }
    // Parse a balanced trailing "(process)" group so nested parens like
    // "BUADive-Computer / Build BUAD… (T3 Code (Beta))" extract paren="t3 code (beta)"!
    if q.ends_with(')') {
        let mut depth = 0usize;
        let mut open_idx = None;
        for (idx, ch) in q.char_indices().rev() {
            match ch {
                ')' => depth += 1,
                '(' => {
                    depth = depth.saturating_sub(1);
                    if depth == 0 {
                        open_idx = Some(idx);
                        break;
                    }
                }
                _ => {}
            }
        }
        if let Some(open) = open_idx {
            let base = strip_ellipsis(&q[..open]);
            let paren = q[open + 1..q.len() - 1].trim().trim_end_matches(".exe");
            let base_ok = !base.is_empty() && (title.contains(base) || proc.contains(base));
            let paren_ok = paren.is_empty() || proc.contains(paren) || proc_stem == paren;
            if base_ok && paren_ok {
                return true;
            }
            if base.is_empty() && !paren.is_empty() && (proc.contains(paren) || proc_stem == paren) {
                return true;
            }
        }
    }
    false
}

fn unique_open_label(wins: &[WindowInfo], query_low: &str) -> Option<WindowInfo> {
    let mut matches = wins.iter().filter(|w| {
        let proc = w.process_name.to_ascii_lowercase();
        let suffix = format!(" ({})", proc.trim_end_matches(".exe"));
        !buadive_uia::is_self_window(w)
            && query_low.strip_suffix(&suffix).is_some_and(|title| {
                let prefix = title.trim_end_matches('…').trim_end_matches("...").trim();
                !prefix.is_empty() && w.title.to_ascii_lowercase().starts_with(prefix)
                    && (prefix.len() != title.len() || prefix.len() == w.title.len())
            })
    });
    let win = matches.next()?;
    matches.next().is_none().then(|| win.clone())
}

#[test]
fn literal_open_label_skips_tab_search_only_for_unique_windows() {
    let dia = WindowInfo {
        hwnd: 9, title: "Main: alisharjeell (Ali Sharjeel)".into(),
        process_name: "Dia.exe".into(), ..Default::default()
    };
    let label = "main: alisharjeell (ali sharj… (dia)";
    assert_eq!(unique_open_label(&[dia.clone()], label).unwrap().hwnd, 9);
    assert!(unique_open_label(&[dia.clone()], "main: ali (dia)").is_none());
    assert!(unique_open_label(&[dia.clone(), dia], label).is_none());
}

fn is_chromium_or_browser(process_name: &str) -> bool {
    let p = process_name.to_ascii_lowercase();
    if cfg!(target_os = "linux") && buadive_uia::is_browser_process(&p) {
        return true;
    }
    // VS Code's Mac process is only called "Code".
    if cfg!(target_os = "macos") && (p == "code" || buadive_uia::is_browser_process(process_name)) {
        return true;
    }
    [
        "chrome", "msedge", "dia", "arc", "brave", "firefox", "opera", "vivaldi", "electron",
        "t3 code", "code.exe", "discord", "spotify", "slack", "notion", "obsidian", "figma",
    ]
    .iter()
    .any(|k| p.contains(k))
}

fn is_3d_viewport_app(snap: &UiSnapshot) -> bool {
    let proc = snap.window.process_name.to_ascii_lowercase();
    let title = snap.window.title.to_ascii_lowercase();
    [
        "blender",
        "maya",
        "houdini",
        "cinema",
        "unity",
        "unreal",
        "godot",
        "fusion",
        "solidworks",
        "freecad",
        "zbrush",
        "nomad",
        "3dsmax",
    ]
    .iter()
    .any(|k| proc.contains(k) || title.contains(k))
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct ParsedDragRequest {
    fx: i32,
    fy: i32,
    tx: i32,
    ty: i32,
    button: MouseButton,
    modifiers: Option<String>,
    hold_ms: Option<u64>,
    step_ms: Option<u64>,
    steps: Option<i32>,
    relative: bool,
    is_3d: bool,
}

fn parse_drag_request(args: &Value, last_snap: Option<&UiSnapshot>) -> Result<ParsedDragRequest> {
    let is_3d = last_snap.is_some_and(is_3d_viewport_app);
    let explicit_from = args
        .get("from_x")
        .or_else(|| args.get("start_x"))
        .or_else(|| args.get("x"))
        .and_then(|v| v.as_i64())
        .zip(
            args.get("from_y")
                .or_else(|| args.get("start_y"))
                .or_else(|| args.get("y"))
                .and_then(|v| v.as_i64()),
        );
    let (fx, fy) = if let Some((x, y)) = explicit_from {
        (x as i32, y as i32)
    } else if let Some(pt) = last_snap.and_then(viewport_hover_point) {
        pt
    } else if let Some(snap) = last_snap {
        snap.window.rect.center()
    } else if let Some((_, l, t, r, b)) = foreground_window_rect() {
        ((l + r) / 2, (t + b) / 2)
    } else {
        return Err(anyhow!("drag requires from_x/from_y or an active window"));
    };

    let explicit_to = args
        .get("to_x")
        .or_else(|| args.get("end_x"))
        .and_then(|v| v.as_i64())
        .zip(
            args.get("to_y")
                .or_else(|| args.get("end_y"))
                .and_then(|v| v.as_i64()),
        );
    let has_dx_dy = args.get("dx").is_some() || args.get("dy").is_some();
    let (tx, ty) = if let Some((x, y)) = explicit_to {
        (x as i32, y as i32)
    } else if has_dx_dy {
        let dx = args.get("dx").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
        let dy = args.get("dy").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
        (fx + dx, fy + dy)
    } else {
        return Err(anyhow!("drag requires to_x/to_y or dx/dy"));
    };

    let explicit_button = args
        .get("button")
        .or_else(|| args.get("mouse_button"))
        .and_then(|v| v.as_str())
        .map(MouseButton::from_str_loose);
    let button = explicit_button.unwrap_or_else(|| {
        if is_3d && explicit_from.is_none() && has_dx_dy {
            MouseButton::Middle
        } else {
            MouseButton::Left
        }
    });

    let modifiers = args
        .get("modifiers")
        .or_else(|| args.get("modifier"))
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());

    let relative = args
        .get("relative")
        .and_then(|v| v.as_bool())
        .unwrap_or_else(|| button == MouseButton::Middle || (is_3d && modifiers.is_some()));

    let hold_ms = args
        .get("hold_ms")
        .and_then(|v| v.as_u64())
        .or(if is_3d { Some(36) } else { None });
    let steps = args
        .get("steps")
        .and_then(|v| v.as_i64())
        .map(|v| v as i32);
    let step_ms = if let Some(dur) = args.get("duration_ms").and_then(|v| v.as_u64()) {
        let s = steps.unwrap_or(28).max(4) as u64;
        Some((dur / s).clamp(2, 50))
    } else if is_3d {
        Some(8)
    } else {
        None
    };

    Ok(ParsedDragRequest {
        fx,
        fy,
        tx,
        ty,
        button,
        modifiers,
        hold_ms,
        step_ms,
        steps,
        relative,
        is_3d,
    })
}

/// Where to click a control of `window` whose center is `center`. One cut off at the bottom of a
/// maximized window has its center under the taskbar, where a click opens whatever is pinned
/// there, so the click moves into the part still showing, or is refused.
fn element_click_point(window: isize, rect: buadive_uia::Rect, center: (i32, i32), name: &str) -> Result<(i32, i32)> {
    match shell_covering(window, center.0, center.1) {
        None => Ok(center),
        Some(shell) => uncovered_point(rect, shell)
            .ok_or_else(|| anyhow!("'{name}' is under the taskbar; scroll it into view first")),
    }
}

/// The middle of what the strip `(left, top, right, bottom)` leaves showing of `rect`.
fn uncovered_point(rect: buadive_uia::Rect, strip: (i32, i32, i32, i32)) -> Option<(i32, i32)> {
    let (left, top, right, bottom) = strip;
    let mut part = rect;
    if right - left >= bottom - top {
        // A taskbar along the top or bottom.
        if top > rect.top { part.bottom = part.bottom.min(top) } else { part.top = part.top.max(bottom) }
    } else if left > rect.left {
        part.right = part.right.min(left)
    } else {
        part.left = part.left.max(right)
    }
    (part.right - part.left >= 4 && part.bottom - part.top >= 4).then(|| part.center())
}

#[test]
fn a_control_cut_off_by_the_taskbar_is_clicked_where_it_still_shows() {
    let rect = |top, bottom| buadive_uia::Rect { left: 100, top, right: 300, bottom };
    let taskbar = (0, 1824, 3072, 1920);
    assert_eq!(uncovered_point(rect(1790, 1890), taskbar), Some((200, 1807)));
    assert_eq!(uncovered_point(rect(1840, 1890), taskbar), None);
    // A taskbar along the top, and one down the left side.
    assert_eq!(uncovered_point(rect(40, 140), (0, 0, 3072, 96)), Some((200, 118)));
    assert_eq!(uncovered_point(rect(500, 540), (0, 0, 150, 1920)), Some((225, 520)));
}

/// For hover-routed creative / 3D apps (Blender GHOST 3D viewport, Krita, Figma, Excalidraw),
/// return the main viewport center so keyboard shortcuts route reliably into the canvas
/// even when the user's physical cursor is on another monitor or near the Dynamic Notch.
fn viewport_hover_point(snap: &UiSnapshot) -> Option<(i32, i32)> {
    let r = snap.window.rect;
    let w = r.right - r.left;
    let h = r.bottom - r.top;
    if w < 120 || h < 120 {
        return None;
    }
    let proc = snap.window.process_name.to_ascii_lowercase();
    let title = snap.window.title.to_ascii_lowercase();
    if proc.contains("blender") || title.contains("blender") {
        // Blender's 3D Viewport sits slightly left-of-center because Outliner + Properties sit on the right.
        return Some((r.left + (w * 42) / 100, r.top + (h * 46) / 100));
    }
    let hover_canvas = [
        "excalidraw", "figma", "tldraw", "miro", "canva", "whiteboard", "krita", "photoshop",
        "photopea", "gimp", "illustrator", "maya", "houdini", "cinema", "unity", "unreal",
        "godot", "mspaint", "paint", "draw.io", "diagrams.net",
    ]
    .iter()
    .any(|k| proc.contains(k) || title.contains(k));
    if hover_canvas {
        Some(r.center())
    } else {
        None
    }
}

fn parse_points_array(val: &Value) -> Vec<(i32, i32)> {
    let Some(arr) = val.as_array() else {
        return Vec::new();
    };
    arr.iter()
        .filter_map(|pt| {
            if let Some(pair) = pt.as_array() {
                if pair.len() >= 2 {
                    return Some((pair[0].as_i64()? as i32, pair[1].as_i64()? as i32));
                }
            }
            Some((pt.get("x")?.as_i64()? as i32, pt.get("y")?.as_i64()? as i32))
        })
        .collect()
}

/// Recenter out-of-bounds geometry on new blank paper only. Use one transform
/// for every stroke so wheel centers and shared edges stay aligned.
pub(crate) fn fit_paper(args: &mut Value, [l,t,r,b]: [i32;4]) {
    let Ok(mut lines) = parse_draw_strokes_args(args) else { return };
    let mut bounds = [i32::MAX, i32::MAX, i32::MIN, i32::MIN];
    for &(x,y) in lines.iter().flatten() {
        bounds = [bounds[0].min(x),bounds[1].min(y),bounds[2].max(x),bounds[3].max(y)];
    }
    let [x0,y0,x1,y1] = bounds;
    if x0 >= l && y0 >= t && x1 <= r && y1 <= b { return; }
    let w = (x1 as f64 - x0 as f64).max(1.);
    let h = (y1 as f64 - y0 as f64).max(1.);
    let k = (0.88 * ((r-l) as f64/w).min((b-t) as f64/h)).min(1.);
    for (x,y) in lines.iter_mut().flatten() {
        *x = (((l+r) as f64 + k*(2.* *x as f64-x0 as f64-x1 as f64))*0.5).round() as i32;
        *y = (((t+b) as f64 + k*(2.* *y as f64-y0 as f64-y1 as f64))*0.5).round() as i32;
    }
    // The points already include tessellated circles and arcs.
    let smooth = args["smooth"].as_bool().unwrap_or(true);
    *args = serde_json::json!({"strokes":lines,"smooth":smooth});
}

#[test]
fn keeps_an_oversized_sketch_inside_blank_paper() {
    let mut args = serde_json::json!({"strokes":[[[100,100],[1500,500]]],"smooth":false});
    fit_paper(&mut args, [800,600,1800,1200]);
    let points = parse_draw_strokes_args(&args).unwrap();
    assert!(points[0].iter().all(|&(x,y)| x>800 && x<1800 && y>600 && y<1200));
    assert_eq!(points[0][0].0+points[0][1].0,2600);
}

pub(crate) fn parse_draw_strokes_args(args: &Value) -> Result<Vec<Vec<(i32, i32)>>> {
    let mut strokes: Vec<Vec<(i32, i32)>> = Vec::new();

    if let Some(raw_strokes) = args.get("strokes").and_then(|v| v.as_array()) {
        for s in raw_strokes {
            let pts = if let Some(inner) = s.get("points") {
                parse_points_array(inner)
            } else {
                parse_points_array(s)
            };
            if pts.len() >= 2 {
                strokes.push(pts);
            }
        }
    }

    if let Some(pts_val) = args.get("points") {
        let pts = parse_points_array(pts_val);
        if pts.len() >= 2 {
            strokes.push(pts);
        }
    }

    if let Some(shapes) = args.get("shapes").and_then(|v| v.as_array()) {
        for sh in shapes {
            let kind = sh
                .get("type")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_ascii_lowercase();
            match kind.as_str() {
                "circle" | "oval" | "ellipse" => {
                    let cx = sh.get("cx").or_else(|| sh.get("x")).and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    let cy = sh.get("cy").or_else(|| sh.get("y")).and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    let rx = sh.get("rx").or_else(|| sh.get("r")).or_else(|| sh.get("radius")).and_then(|v| v.as_i64()).unwrap_or(40) as i32;
                    let ry = sh.get("ry").and_then(|v| v.as_i64()).map(|v| v as i32).unwrap_or(rx);
                    let segs = sh.get("segments").and_then(|v| v.as_u64()).unwrap_or(32) as usize;
                    strokes.push(generate_ellipse_points(cx, cy, rx.abs().max(4), ry.abs().max(4), segs));
                }
                "arc" => {
                    let cx = sh.get("cx").or_else(|| sh.get("x")).and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    let cy = sh.get("cy").or_else(|| sh.get("y")).and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    let rx = sh.get("rx").or_else(|| sh.get("r")).or_else(|| sh.get("radius")).and_then(|v| v.as_i64()).unwrap_or(40) as i32;
                    let ry = sh.get("ry").and_then(|v| v.as_i64()).map(|v| v as i32).unwrap_or(rx);
                    let start_deg = sh.get("start_deg").and_then(|v| v.as_f64()).unwrap_or(180.0);
                    let end_deg = sh.get("end_deg").and_then(|v| v.as_f64()).unwrap_or(360.0);
                    let segs = sh.get("segments").and_then(|v| v.as_u64()).unwrap_or(20) as usize;
                    strokes.push(generate_arc_points(cx, cy, rx.abs().max(4), ry.abs().max(4), start_deg, end_deg, segs));
                }
                "rect" | "rectangle" | "box" => {
                    let x = sh.get("x").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    let y = sh.get("y").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    let w = sh.get("width").or_else(|| sh.get("w")).and_then(|v| v.as_i64()).unwrap_or(100) as i32;
                    let h = sh.get("height").or_else(|| sh.get("h")).and_then(|v| v.as_i64()).unwrap_or(80) as i32;
                    strokes.push(vec![(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)]);
                }
                "polygon" | "poly" => {
                    if let Some(p) = sh.get("points") {
                        let mut pts = parse_points_array(p);
                        if pts.len() >= 2 {
                            if pts.first() != pts.last() {
                                if let Some(first) = pts.first().copied() {
                                    pts.push(first);
                                }
                            }
                            strokes.push(pts);
                        }
                    }
                }
                "star" => {
                    let cx = sh.get("cx").or_else(|| sh.get("x")).and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    let cy = sh.get("cy").or_else(|| sh.get("y")).and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    let ro = sh.get("r_outer").or_else(|| sh.get("r")).and_then(|v| v.as_i64()).unwrap_or(50) as i32;
                    let ri = sh.get("r_inner").and_then(|v| v.as_i64()).map(|v| v as i32).unwrap_or(ro / 2);
                    let tips = sh.get("tips").or_else(|| sh.get("points")).and_then(|v| v.as_u64()).unwrap_or(5) as usize;
                    strokes.push(generate_star_points(cx, cy, ro.abs().max(6), ri.abs().max(3), tips));
                }
                "line" | "curve" | "polyline" => {
                    if let Some(p) = sh.get("points") {
                        let pts = parse_points_array(p);
                        if pts.len() >= 2 {
                            strokes.push(pts);
                        }
                    }
                }
                _ => {}
            }
        }
    }

    if strokes.is_empty() {
        return Err(anyhow!(
            "draw_strokes requires 'strokes' ([[[x,y],...]]) or 'shapes' ([{{\"type\":\"circle|arc|rect|polygon|star\",...}}])"
        ));
    }
    Ok(strokes)
}

/// Computes a clean, chrome-free content/canvas crop region for Paint, Blender 3D Viewport,
/// or browser web canvases (Excalidraw/Figma/whiteboards) without hardcoding screen sizes.
fn smart_content_crop_scope(snap: Option<&UiSnapshot>) -> Option<ScreenshotScope> {
    let snap = snap?;
    let r = snap.window.rect;
    let w = r.width();
    let h = r.height();
    if w < 120 || h < 120 {
        return None;
    }
    let proc = snap.window.process_name.to_ascii_lowercase();
    let title = snap.window.title.to_ascii_lowercase();

    // MS Paint: crop tightly to the painted (or blank) canvas (strips dark backdrop, ribbon & status bar!)
    if proc.contains("mspaint") {
        if let Ok(shot) = capture_screenshot(ScreenResolution::P360, ScreenshotScope::Window, &[]) {
            if let Some([l, t, right, b]) = shot.painted_canvas() {
                let cw = (right - l).max(80);
                let ch = (b - t).max(80);
                return Some(ScreenshotScope::Region {
                    left: l,
                    top: t,
                    width: cw,
                    height: ch,
                });
            }
        }
        return Some(ScreenshotScope::Region {
            left: r.left + (w * 19) / 100,
            top: r.top + (h * 25) / 100,
            width: (w * 62) / 100,
            height: (h * 68) / 100,
        });
    }

    // Blender: crop cleanly to the 3D Viewport (excludes Outliner, Properties & Timeline!)
    if proc.contains("blender") {
        return Some(ScreenshotScope::Region {
            left: r.left + (w * 4) / 100,
            top: r.top + (h * 11) / 100,
            width: (w * 74) / 100,
            height: (h * 75) / 100,
        });
    }

    // Browser web canvas (Excalidraw, Figma, etc.): crop to `doc` element, trimming top toolbar
    if let Some(doc) = snap.nodes.iter().find(|n| n.role == "doc" && n.rect.width() > 200) {
        let top_trim = if title.contains("excalidraw") {
            (doc.rect.height() * 11) / 100
        } else {
            0
        };
        let bottom_trim = if title.contains("excalidraw") {
            (doc.rect.height() * 8) / 100
        } else {
            0
        };
        let cw = doc.rect.width().max(80);
        let ch = (doc.rect.height() - top_trim - bottom_trim).max(80);
        return Some(ScreenshotScope::Region {
            left: doc.rect.left,
            top: doc.rect.top + top_trim,
            width: cw,
            height: ch,
        });
    }

    None
}

fn parse_region_obj(obj: &serde_json::Map<String, Value>) -> Option<ScreenshotScope> {
    let x = obj.get("x").or_else(|| obj.get("left")).and_then(|v| v.as_i64())? as i32;
    let y = obj.get("y").or_else(|| obj.get("top")).and_then(|v| v.as_i64())? as i32;
    let w = obj.get("width").or_else(|| obj.get("w")).and_then(|v| v.as_i64())? as i32;
    let h = obj.get("height").or_else(|| obj.get("h")).and_then(|v| v.as_i64())? as i32;
    (w > 4 && h > 4).then_some(ScreenshotScope::Region {
        left: x,
        top: y,
        width: w,
        height: h,
    })
}

fn parse_region_scope(args: &Value, last_snap: Option<&UiSnapshot>) -> Option<ScreenshotScope> {
    if let Some(arr) = args.get("region").and_then(|v| v.as_array()) {
        if arr.len() >= 4 {
            let x = arr[0].as_i64()? as i32;
            let y = arr[1].as_i64()? as i32;
            let w = arr[2].as_i64()? as i32;
            let h = arr[3].as_i64()? as i32;
            if w > 4 && h > 4 {
                return Some(ScreenshotScope::Region {
                    left: x,
                    top: y,
                    width: w,
                    height: h,
                });
            }
        }
    }
    if let Some(obj) = args.get("region").and_then(|v| v.as_object()) {
        if let Some(scope) = parse_region_obj(obj) {
            return Some(scope);
        }
    }
    if let Some(obj) = args.get("crop").and_then(|v| v.as_object()) {
        if let Some(scope) = parse_region_obj(obj) {
            return Some(scope);
        }
    }
    if let Some(obj) = args.as_object() {
        if let Some(scope) = parse_region_obj(obj) {
            return Some(scope);
        }
    }
    let id = args.get("id").and_then(|v| v.as_str());
    let name = args.get("name").and_then(|v| v.as_str());
    if id.is_some() || name.is_some() {
        if let Some(node) = last_snap.and_then(|s| s.find_node(id, name)) {
            let pad = 16;
            let w = (node.rect.width() + pad * 2).max(24);
            let h = (node.rect.height() + pad * 2).max(24);
            return Some(ScreenshotScope::Region {
                left: node.rect.left - pad,
                top: node.rect.top - pad,
                width: w,
                height: h,
            });
        }
    }
    None
}

fn extract_annotation_uia_keyword(label: &str) -> Option<String> {
    let trimmed = label.trim();
    if trimmed.is_empty() {
        return None;
    }
    // Strip trailing parenthetical counts like "Releases (6)" -> "Releases"
    let base = trimmed.split('(').next().unwrap_or(trimmed).trim();
    let base = base
        .strip_suffix(" section")
        .or_else(|| base.strip_suffix(" button"))
        .or_else(|| base.strip_suffix(" card"))
        .or_else(|| base.strip_suffix(" area"))
        .or_else(|| base.strip_suffix(" link"))
        .unwrap_or(base)
        .trim();
    let wc = base.split_whitespace().count();
    if base.len() >= 3 && wc >= 1 && wc <= 3 {
        Some(base.to_string())
    } else {
        None
    }
}

fn parse_single_annotation(
    obj: &Value,
    last_snap: Option<&UiSnapshot>,
    default_color: Option<&str>,
    default_label: Option<&str>,
    shot_tr: Option<ShotTransform>,
) -> Option<Vec<AnnotationItem>> {
    let color = obj
        .get("color")
        .and_then(|v| v.as_str())
        .or(default_color)
        .map(|s| s.to_string());
    let label = obj
        .get("label")
        .or_else(|| obj.get("text"))
        .and_then(|v| v.as_str())
        .or(default_label)
        .map(|s| s.to_string());
    let kind = obj
        .get("type")
        .or_else(|| obj.get("shape"))
        .and_then(|v| v.as_str())
        .unwrap_or("box")
        .to_ascii_lowercase();

    // Auto-resolve UIA element id / name into exact screen bounding box + optional pointer arrow!
    let id = obj.get("id").and_then(|v| v.as_str());
    let name = obj.get("name").and_then(|v| v.as_str());
    if id.is_some() || name.is_some() {
        if let Some(node) = last_snap.and_then(|s| s.find_node(id, name)) {
            let pad = 6;
            let x = node.rect.left - pad;
            let y = node.rect.top - pad;
            let w = (node.rect.width() + pad * 2).max(24);
            let h = (node.rect.height() + pad * 2).max(20);
            let lbl = label.or_else(|| {
                (!node.name.is_empty()).then(|| node.name.clone())
            });
            let mut out = Vec::new();
            if kind == "circle" || kind == "oval" {
                out.push(AnnotationItem::Circle {
                    cx: x + w / 2,
                    cy: y + h / 2,
                    rx: (w / 2).max(16),
                    ry: Some((h / 2).max(14)),
                    color: color.clone(),
                    label: lbl,
                });
            } else {
                out.push(AnnotationItem::Box {
                    x,
                    y,
                    width: w,
                    height: h,
                    color: color.clone(),
                    label: lbl,
                    fill_alpha: None,
                });
            }
            if obj.get("arrow").and_then(|v| v.as_bool()).unwrap_or(false) {
                out.push(AnnotationItem::Arrow {
                    from_x: x - 68,
                    from_y: y - 34,
                    to_x: x - 4,
                    to_y: y + h / 2,
                    color,
                    label: None,
                });
            }
            return Some(out);
        }
    }

    match kind.as_str() {
        "arrow" => Some(vec![AnnotationItem::Arrow {
            from_x: obj.get("from_x").or_else(|| obj.get("x1"))?.as_i64()? as i32,
            from_y: obj.get("from_y").or_else(|| obj.get("y1"))?.as_i64()? as i32,
            to_x: obj.get("to_x").or_else(|| obj.get("x2"))?.as_i64()? as i32,
            to_y: obj.get("to_y").or_else(|| obj.get("y2"))?.as_i64()? as i32,
            color,
            label,
        }]),
        "circle" | "oval" | "ellipse" => Some(vec![AnnotationItem::Circle {
            cx: obj.get("cx").or_else(|| obj.get("x"))?.as_i64()? as i32,
            cy: obj.get("cy").or_else(|| obj.get("y"))?.as_i64()? as i32,
            rx: obj.get("rx").or_else(|| obj.get("r")).or_else(|| obj.get("radius"))?.as_i64()? as i32,
            ry: obj.get("ry").and_then(|v| v.as_i64()).map(|v| v as i32),
            color,
            label,
        }]),
        "line" | "polyline" | "stroke" | "freehand" => {
            let pts = obj.get("points").map(parse_points_array).unwrap_or_default();
            if pts.len() < 2 {
                return None;
            }
            Some(vec![AnnotationItem::Line {
                points: pts,
                color,
                width: obj.get("width").and_then(|v| v.as_f64()).map(|v| v as f32),
            }])
        }
        "label" | "text" | "callout" => Some(vec![AnnotationItem::Label {
            x: obj.get("x")?.as_i64()? as i32,
            y: obj.get("y")?.as_i64()? as i32,
            text: label?,
            color,
        }]),
        _ => {
            // 1. Exact zero-math image-pixel rectangle `img_rect: [ix1, iy1, ix2, iy2]` or `ix, iy`!
            if let Some(tr) = shot_tr {
                if let Some(ir) = obj
                    .get("img_rect")
                    .or_else(|| obj.get("image_rect"))
                    .and_then(|v| v.as_array())
                    .filter(|a| a.len() == 4)
                {
                    let (x, y, w, h) = tr.to_screen_rect(
                        ir[0].as_f64()?,
                        ir[1].as_f64()?,
                        ir[2].as_f64()?,
                        ir[3].as_f64()?,
                    );
                    return Some(vec![AnnotationItem::Box {
                        x,
                        y,
                        width: w,
                        height: h,
                        color,
                        label,
                        fill_alpha: obj.get("fill_alpha").and_then(|v| v.as_u64()).map(|v| v as u8),
                    }]);
                }
                if let (Some(ix), Some(iy)) = (
                    obj.get("ix").and_then(|v| v.as_f64()),
                    obj.get("iy").and_then(|v| v.as_f64()),
                ) {
                    let (x, y, w, h) = match (
                        obj.get("iw").or_else(|| obj.get("width")).or_else(|| obj.get("w")).and_then(|v| v.as_f64()),
                        obj.get("ih").or_else(|| obj.get("height")).or_else(|| obj.get("h")).and_then(|v| v.as_f64()),
                    ) {
                        (Some(iw), Some(ih)) => tr.to_screen_rect(ix, iy, ix + iw, iy + ih),
                        _ => {
                            let (sx, sy) = tr.to_screen_point(ix, iy);
                            (sx - 60, sy - 24, 120, 48)
                        }
                    };
                    return Some(vec![AnnotationItem::Box {
                        x,
                        y,
                        width: w,
                        height: h,
                        color,
                        label,
                        fill_alpha: obj.get("fill_alpha").and_then(|v| v.as_u64()).map(|v| v as u8),
                    }]);
                }
            }
            // 2. Screen-space `[x1, y1, x2, y2]` under `rect` / `bbox` / `bounds` (common on Gemini models!)
            if let Some(rect_arr) = obj
                .get("rect")
                .or_else(|| obj.get("bbox"))
                .or_else(|| obj.get("bounds"))
                .and_then(|v| v.as_array())
                .filter(|a| a.len() == 4)
            {
                let x1 = rect_arr[0].as_i64()? as i32;
                let y1 = rect_arr[1].as_i64()? as i32;
                let x2 = rect_arr[2].as_i64()? as i32;
                let y2 = rect_arr[3].as_i64()? as i32;
                return Some(vec![AnnotationItem::Box {
                    x: x1.min(x2),
                    y: y1.min(y2),
                    width: (x2 - x1).abs().max(12),
                    height: (y2 - y1).abs().max(12),
                    color,
                    label,
                    fill_alpha: obj.get("fill_alpha").and_then(|v| v.as_u64()).map(|v| v as u8),
                }]);
            }
            let x = obj.get("x")?.as_i64()? as i32;
            let y = obj.get("y")?.as_i64()? as i32;
            let (bx, by, w, h) = match (
                obj.get("width").or_else(|| obj.get("w")).and_then(|v| v.as_i64()),
                obj.get("height").or_else(|| obj.get("h")).and_then(|v| v.as_i64()),
            ) {
                (Some(w), Some(h)) => (x, y, (w as i32).max(12), (h as i32).max(12)),
                _ => {
                    // Graceful point-highlight default when model passes `{x, y, label}` without w/h
                    let dw = 110;
                    let dh = 42;
                    (x - dw / 2, y - dh / 2, dw, dh)
                }
            };
            Some(vec![AnnotationItem::Box {
                x: bx,
                y: by,
                width: w,
                height: h,
                color,
                label,
                fill_alpha: obj.get("fill_alpha").and_then(|v| v.as_u64()).map(|v| v as u8),
            }])
        }
    }
}

fn parse_annotation_args(
    args: &Value,
    last_snap: Option<&UiSnapshot>,
    shot_tr: Option<ShotTransform>,
) -> Result<Vec<AnnotationItem>> {
    let mut out = Vec::new();
    let explicit_coords_used = args.get("id").is_none() && args.get("name").is_none();
    let top_color = args.get("color").and_then(|v| v.as_str());
    let top_label = args
        .get("label")
        .or_else(|| args.get("text"))
        .and_then(|v| v.as_str());
    if let Some(items) = args.get("items").and_then(|v| v.as_array()) {
        for item in items {
            if let Some(parsed) = parse_single_annotation(item, last_snap, top_color, top_label, shot_tr) {
                out.extend(parsed);
            }
        }
    } else if let Some(parsed) = parse_single_annotation(args, last_snap, None, None, shot_tr) {
        out.extend(parsed);
    }
    if out.is_empty() {
        return Err(anyhow!(
            "annotate_screen requires 'id'/'name' (UIA target), explicit box/circle/arrow/line/label args, or 'items' array"
        ));
    }
    // Catch unconverted 480p/360p screenshot pixel coords on multi-monitor setups (e.g. y=55 when
    // active window is on an upper monitor at y=-2171..-61) so highlights ALWAYS land on the target!
    if explicit_coords_used {
        if let Some(win) = last_snap.map(|s| s.window.rect).filter(|r| !r.is_empty()) {
            let margin = 140;
            for item in &out {
                let pt = match item {
                    AnnotationItem::Box { x, y, width, height, .. } => (*x + *width / 2, *y + *height / 2),
                    AnnotationItem::Circle { cx, cy, .. } => (*cx, *cy),
                    AnnotationItem::Label { x, y, .. } => (*x, *y),
                    AnnotationItem::Arrow { to_x, to_y, .. } => (*to_x, *to_y),
                    AnnotationItem::Line { points, .. } => points.first().copied().unwrap_or((win.left, win.top)),
                };
                let dropped_y_sign = win.bottom < 0 && pt.1 > 0;
                let dropped_x_sign = win.right < 0 && pt.0 > 0;
                if dropped_y_sign
                    || dropped_x_sign
                    || pt.0 < win.left - margin
                    || pt.0 > win.right + margin
                    || pt.1 < win.top - margin
                    || pt.1 > win.bottom + margin
                {
                    return Err(anyhow!(
                        "annotate_screen coord ({},{}) is outside active window [{},{}..{},{}] — convert screenshot (ix,iy) pixels to real screen coords using the screenshot formula (or pass UIA id/name)!",
                        pt.0, pt.1, win.left, win.top, win.right, win.bottom
                    ));
                }
            }
        }
    }
    Ok(out)
}

#[derive(Debug, Clone)]
struct DomWatchSpec {
    wait_for_exact: Option<String>,
    wait_for_button: Option<String>,
    wait_for: Option<String>,
    wait_gone: Option<String>,
    watch_id: Option<String>,
    watch_name: Option<String>,
    watch_text: Option<String>,
    current_value: Option<String>,
    /// The watched element as the model saw it. `eN` ids are renumbered on every snapshot.
    anchor: Option<WatchAnchor>,
    /// What the watched element and everything inside it said then.
    content: Option<Vec<String>>,
}

#[derive(Debug, Clone)]
struct WatchAnchor {
    role: String,
    name: String,
    automation_id: String,
    center: (i32, i32),
}

impl WatchAnchor {
    fn of(node: &UiNode) -> Self {
        Self {
            role: node.role.clone(),
            name: node.name.clone(),
            automation_id: node.automation_id.clone(),
            center: node.center(),
        }
    }

    fn find<'a>(&self, snap: &'a UiSnapshot) -> Option<&'a UiNode> {
        let distance = |n: &UiNode| {
            let (x, y) = n.center();
            (x - self.center.0).abs() + (y - self.center.1).abs()
        };
        let same = |n: &&UiNode| {
            n.role == self.role
                && if self.automation_id.is_empty() {
                    n.name == self.name
                } else {
                    n.automation_id == self.automation_id
                }
        };
        snap.nodes.iter().filter(same).min_by_key(|n| distance(n)).or_else(|| {
            // A status line renames itself when it changes, so take what sits where it was.
            snap.nodes
                .iter()
                .filter(|n| n.role == self.role && distance(n) <= 24)
                .min_by_key(|n| distance(n))
        })
    }
}

/// The element and the labels drawn inside it, without running clocks. A panel
/// keeps its own name when its text changes, so its name alone says nothing.
fn watched_content(snap: &UiSnapshot, target: &UiNode) -> Vec<String> {
    let line = |n: &UiNode| crate::settle::without_ticks(&node_state_signature(n));
    let mut lines = vec![line(target)];
    lines.extend(
        snap.nodes
            .iter()
            .filter(|n| {
                let (x, y) = n.center();
                n.id != target.id && n.rect.area() < target.rect.area() && target.rect.contains_point(x, y)
            })
            .map(line),
    );
    lines
}

impl DomWatchSpec {
    /// Whether a hit on this snapshot would rest on something not being there.
    fn reports_absence(&self, snap: &UiSnapshot) -> bool {
        self.wait_gone.is_some()
            || (self.wait_for.is_none()
                && self.wait_for_exact.is_none()
                && self.wait_for_button.is_none()
                && self.anchor.as_ref().is_some_and(|anchor| anchor.find(snap).is_none()))
    }

    fn describe(&self) -> String {
        if let Some(ref s) = self.wait_for_exact {
            return format!("exact status '{s}'");
        }
        if let Some(ref s) = self.wait_for_button {
            return format!("enabled button '{s}'");
        }
        if let Some(ref s) = self.wait_for {
            return format!("appear '{s}'");
        }
        if let Some(ref s) = self.wait_gone {
            return format!("disappear '{s}'");
        }
        if let Some(ref s) = self.watch_text {
            return format!("change/new reply after '{s}'");
        }
        let target = self
            .watch_name
            .as_deref()
            .or(self.watch_id.as_deref())
            .unwrap_or("element");
        if let Some(ref cur) = self.current_value {
            format!("'{target}' change from '{cur}'")
        } else {
            format!("'{target}' change")
        }
    }
}

fn text_matches_needle(haystack: &str, needle: &str) -> bool {
    let n = needle.trim().to_ascii_lowercase();
    if n.is_empty() {
        return false;
    }
    let h = haystack.to_ascii_lowercase();
    // For short single alphanumeric words (e.g. "RARE", "PLAY", "DONE"), require word boundaries
    // so "RARE" matches "RARE · 60" but NEVER falsely matches "rarer"!
    let single_short_word = n.len() <= 7 && n.chars().all(|c| c.is_ascii_alphanumeric());
    if single_short_word {
        let bytes = h.as_bytes();
        let nb = n.as_bytes();
        let mut start = 0usize;
        while let Some(pos) = h[start..].find(&n) {
            let abs = start + pos;
            let end = abs + nb.len();
            let left_ok = abs == 0 || !bytes[abs - 1].is_ascii_alphanumeric();
            let right_ok = end == bytes.len() || !bytes[end].is_ascii_alphanumeric();
            if left_ok && right_ok {
                return true;
            }
            start = abs + 1;
        }
        return false;
    }
    h.contains(&n)
}

/// A plain wait this long is waiting for something to happen, not for an
/// animation to settle.
const CHANGE_WATCH_MIN_MS: u64 = 3000;
/// Watches read further down a page than a planning snapshot does.
const WATCH_NODES: usize = 300;

/// Controls and text the planner sees. At 90, text past the 57th node was
/// dropped, so new chat lines and pager buttons never reached it.
pub(crate) const VIEW_NODES: usize = 160;
/// How long a change in bare numbers alone must hold, since counters tick each second.
const COUNTER_HOLD: Duration = Duration::from_millis(1300);

#[derive(Default)]
struct ScreenWatch {
    changes: Option<String>,
    latest: Option<UiSnapshot>,
    cancelled: bool,
    snapshots: usize,
}

/// Sleeps one poll interval, or less when UI Automation reports a change.
/// Returns false when the user cancelled.
async fn next_poll(
    cancel_hub: Option<&SteeringHub>,
    uia_rev: Option<&mut tokio::sync::watch::Receiver<u64>>,
    pause: Duration,
) -> bool {
    let woken = async {
        match uia_rev {
            Some(rev) => tokio::select! {
                _ = rev.changed() => {}
                _ = tokio::time::sleep(pause) => {}
            },
            None => tokio::time::sleep(pause).await,
        }
    };
    match cancel_hub {
        Some(hub) => tokio::select! {
            biased;
            _ = hub.cancelled() => false,
            _ = woken => true,
        },
        None => {
            woken.await;
            true
        }
    }
}

/// Page text as the planner reads it: non-empty lines without image placeholders
/// or immediate repeats. With `find`, only the matching lines and two around each.
fn page_excerpt(text: &str, find: Option<&str>, max_chars: usize) -> String {
    let mut lines: Vec<String> = Vec::new();
    for line in text.lines() {
        let line = line.replace(['\u{fffc}', '\u{200b}'], " ");
        let line = line.split_whitespace().collect::<Vec<_>>().join(" ");
        if !line.is_empty() && lines.last() != Some(&line) {
            lines.push(line);
        }
    }
    if lines.is_empty() {
        return "This page has no readable text. Use screenshot.".into();
    }
    let shown = match find {
        None => lines.join("\n"),
        Some(query) => {
            let query = query.to_lowercase();
            let lower: Vec<String> = lines.iter().map(|l| l.to_lowercase()).collect();
            let matching = |needles: &[&str]| -> Vec<usize> {
                (0..lines.len()).filter(|&i| needles.iter().any(|n| lower[i].contains(n))).collect()
            };
            let mut hits = matching(&[query.as_str()]);
            if hits.is_empty() {
                let words: Vec<&str> = query.split_whitespace().filter(|w| w.len() >= 3).collect();
                hits = matching(&words);
            }
            if hits.is_empty() {
                return format!("No line of this page mentions \"{query}\". Call read_page without find to read it all.");
            }
            let mut ranges: Vec<(usize, usize)> = Vec::new();
            for i in hits {
                let (from, to) = (i.saturating_sub(2), (i + 3).min(lines.len()));
                match ranges.last_mut() {
                    Some(last) if from <= last.1 => last.1 = to,
                    _ => ranges.push((from, to)),
                }
            }
            ranges.iter().map(|&(from, to)| lines[from..to].join("\n")).collect::<Vec<_>>().join("\n…\n")
        }
    };
    let total = shown.chars().count();
    if total <= max_chars {
        return format!("[PAGE TEXT, including off-screen content]\n{shown}");
    }
    let cut: String = shown.chars().take(max_chars).collect();
    format!("[PAGE TEXT, including off-screen content; cut at {max_chars} of {total} chars, narrow it with find]\n{cut}")
}

/// A document or address bar URL names the page, not something shown on it.
fn is_url(value: &str) -> bool {
    let v = value.trim();
    !v.contains(char::is_whitespace)
        && (v.contains("://")
            || v.starts_with("about:")
            || v.starts_with("file:")
            // Address bars usually drop the scheme: "127.0.0.1:8080/page".
            || v.split_once('/').is_some_and(|(host, _)| host.contains(['.', ':'])))
}

/// Whether `part` shows up on the node. A URL only counts for a needle that is
/// itself part of an address, and a developer id only for a control with no
/// visible name, which is the one case where the model is shown that id.
fn node_shows(node: &UiNode, part: &str, skip_value: bool) -> bool {
    text_matches_needle(&node.name, part)
        || (!skip_value
            && node.value.as_deref().is_some_and(|v| {
                (!is_url(v) || part.contains(['/', '.'])) && text_matches_needle(v, part)
            }))
        || (node.name.is_empty() && text_matches_needle(&node.automation_id, part))
}

/// For `wait_for` (appear), skip matching the typed `value` of a focused `edit` input so
/// `type_text("Siam") -> wait(wait_for="Siam")` waits for real search results rather than
/// immediately matching the search input box itself! Still matches `edit.name` (e.g. "Your answer").
fn node_matches_wait_for(node: &UiNode, spec_pattern: &str) -> Option<String> {
    let ignore_value = node.role == "edit" && node.has_focus;
    spec_pattern
        .split('|')
        .map(str::trim)
        .find(|part| !part.is_empty() && node_shows(node, part, ignore_value))
        .map(str::to_string)
}

fn node_matches_any_needle(node: &UiNode, spec_pattern: &str) -> Option<String> {
    spec_pattern
        .split('|')
        .map(str::trim)
        .find(|part| !part.is_empty() && node_shows(node, part, false))
        .map(str::to_string)
}

fn node_matches_substring(node: &UiNode, needle_low: &str) -> bool {
    node_matches_any_needle(node, needle_low).is_some()
}

fn node_state_signature(node: &UiNode) -> String {
    format!(
        "{}|{}|{}",
        node.name.trim(),
        node.value.as_deref().unwrap_or("").trim(),
        node.state.as_deref().unwrap_or("").trim()
    )
}

pub(crate) fn has_semantic_dom_watch(args: &Value) -> bool {
    parse_dom_watch_spec(args, None).is_some()
}

fn parse_explicit_cv_region(args: &Value) -> Option<(i32, i32, i32, i32)> {
    let arr = args.get("region").and_then(|v| v.as_array())?;
    if arr.len() < 4 {
        return None;
    }
    let x = arr[0].as_i64()? as i32;
    let y = arr[1].as_i64()? as i32;
    let w = arr[2].as_i64()? as i32;
    let h = arr[3].as_i64()? as i32;
    (w >= 24 && h >= 24).then_some((x, y, w, h))
}

fn chess_board_cv_region(snap: &UiSnapshot) -> Option<(i32, i32, i32, i32)> {
    let title = snap.window.title.to_ascii_lowercase();
    let doc_url = snap
        .nodes
        .iter()
        .find(|n| n.role == "doc")
        .and_then(|n| n.value.as_deref())
        .unwrap_or("")
        .to_ascii_lowercase();
    if !title.contains("chess.com")
        && !title.contains("lichess")
        && !doc_url.contains("chess.com")
        && !doc_url.contains("lichess.org")
    {
        return None;
    }
    snap.nodes
        .iter()
        .find(|n| {
            n.role == "img"
                && n.rect.width() >= 260
                && n.rect.height() >= 260
                && (n.rect.width() - n.rect.height()).abs() <= 24
        })
        .map(|n| (n.rect.left, n.rect.top, n.rect.width(), n.rect.height()))
}

fn parse_dom_watch_spec(args: &Value, last_snap: Option<&UiSnapshot>) -> Option<DomWatchSpec> {
    let get_str = |keys: &[&str]| -> Option<String> {
        keys.iter().find_map(|k| {
            args.get(*k)
                .and_then(|v| v.as_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
        })
    };
    let get_str_or_pipe = |keys: &[&str]| -> Option<String> {
        keys.iter().find_map(|k| {
            let val = args.get(*k)?;
            if let Some(s) = val.as_str() {
                let t = s.trim();
                return (!t.is_empty()).then(|| t.to_string());
            }
            if let Some(arr) = val.as_array() {
                let joined: Vec<&str> = arr
                    .iter()
                    .filter_map(|v| v.as_str().map(str::trim).filter(|s| !s.is_empty()))
                    .collect();
                return (!joined.is_empty()).then(|| joined.join("|"));
            }
            None
        })
    };
    let wait_for_exact = get_str(&["wait_for_exact"]);
    let wait_for_button = get_str_or_pipe(&["wait_for_button"]);
    let wait_for = get_str_or_pipe(&["wait_for", "until_appears", "appear"]);
    let wait_gone = get_str_or_pipe(&["wait_gone", "until_gone", "disappear"]);
    let watch_id = get_str(&["watch_id", "id"]);
    let watch_name = get_str(&["watch_name", "name"]);
    let watch_text = get_str(&["watch_text", "last_message"]);
    let mut current_value = get_str(&["current_value", "current", "from_value"]);

    if wait_for_exact.is_none() && wait_for_button.is_none() && wait_for.is_none()
        && wait_gone.is_none()
        && watch_id.is_none()
        && watch_name.is_none()
        && watch_text.is_none()
    {
        return None;
    }

    // If caller passed watch_id/watch_name, remember the element the model meant and, unless
    // it named the value to leave, what the element says right now.
    let watched = last_snap
        .filter(|_| watch_id.is_some() || watch_name.is_some())
        .and_then(|s| Some((s, s.find_node(watch_id.as_deref(), watch_name.as_deref())?)));
    let anchor = watched.map(|(_, node)| WatchAnchor::of(node));
    let content = watched
        .filter(|_| current_value.is_none())
        .map(|(s, node)| watched_content(s, node));
    if current_value.is_none() {
        current_value = watched.map(|(_, node)| node_state_signature(node));
    }

    Some(DomWatchSpec {
        wait_for_exact,
        wait_for_button,
        wait_for,
        wait_gone,
        watch_id,
        watch_name,
        watch_text,
        current_value,
        anchor,
        content,
    })
}

/// Match only a unique enabled action, even if the same words appear in surrounding text.
pub(crate) fn enabled_button<'a>(snap: &'a UiSnapshot, alternatives: &str) -> Option<&'a UiNode> {
    let mut candidates = snap.nodes.iter().filter(|node| {
        node.role == "btn" && node.is_enabled && !node.name.trim().is_empty()
            && alternatives.split('|').any(|n| n.trim().eq_ignore_ascii_case(node.name.trim()))
    });
    let first = candidates.next()?;
    candidates.next().is_none().then_some(first)
}

/// Return an observation early, never a positive trigger. Dynamic labels can
/// include subject, timestamp and status in a single accessibility node.
fn new_status_candidate(expected: &str, before: &UiSnapshot, after: &UiSnapshot) -> bool {
    let matches = |node: &UiNode| {
        !node.is_protected && matches!(node.role.as_str(), "text" | "status" | "label" | "item")
            && (text_matches_needle(&node.name, expected)
                || node.value.as_deref().is_some_and(|s| text_matches_needle(s, expected)))
    };
    after.nodes.iter().any(matches) && !before.nodes.iter().any(matches)
}

/// Evaluates a semantic parsed-DOM watch condition against a live `UiSnapshot`.
/// Returns `Some(reason)` the exact instant the condition triggers, or `None` to keep polling.
fn eval_dom_watch_predicate(
    spec: &DomWatchSpec,
    snap: &UiSnapshot,
    baseline: Option<&UiSnapshot>,
) -> Option<String> {
    if let Some(expected) = &spec.wait_for_exact {
        if baseline.is_some_and(|b| b.window.hwnd != snap.window.hwnd) {
            return None;
        }
        let mut hits = snap.nodes.iter().filter(|node| {
            matches!(node.role.as_str(), "text" | "status" | "label")
                && (node.name.trim().eq_ignore_ascii_case(expected)
                    || node.value.as_deref().is_some_and(|v| v.trim().eq_ignore_ascii_case(expected)))
        });
        let hit = hits.next()?;
        return hits.next().is_none().then(|| format!("Exact status {expected} ({})", hit.id));
    }
    if let Some(ref names) = spec.wait_for_button {
        return enabled_button(snap, names).map(|n| format!("Enabled {} ({})", n.name, n.id));
    }
    if let Some(ref needle) = spec.wait_for {
        for part in needle.split('|').map(str::trim).filter(|s| !s.is_empty()) {
            if text_matches_needle(&snap.window.title, part) {
                return Some(format!("Window title now matches '{part}': \"{}\"", snap.window.title));
            }
        }
        for node in &snap.nodes {
            if let Some(matched) = node_matches_wait_for(node, needle) {
                return Some(format!(
                    "Element matching '{matched}' appeared: {} {} \"{}\"",
                    node.id, node.role, node.name
                ));
            }
        }
        // A phrase can span nodes, such as a name followed by its status.
        let phrases = || needle.split('|').map(str::trim).filter(|p| p.contains(' '));
        if phrases().next().is_some() {
            for run in snap.nodes.windows(2).filter(|run| !run.iter().any(|n| n.is_protected)) {
                let joined = format!("{} {}", run[0].name.trim(), run[1].name.trim());
                if let Some(part) = phrases().find(|p| text_matches_needle(&joined, p)) {
                    return Some(format!("Text matching '{part}' appeared: \"{joined}\""));
                }
            }
        }
        return None;
    }

    if let Some(ref needle) = spec.wait_gone {
        let title_matches = needle
            .split('|')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .any(|part| text_matches_needle(&snap.window.title, part));
        let still_present = title_matches
            || snap
                .nodes
                .iter()
                .any(|n| node_matches_any_needle(n, needle).is_some());
        if !still_present {
            return Some(format!("Element matching '{needle}' disappeared from DOM."));
        }
        return None;
    }

    if let Some(ref anchor) = spec.watch_text {
        let low = anchor.to_ascii_lowercase();
        let tail_after = |s: &UiSnapshot| -> Option<Vec<String>> {
            let pos = s.nodes.iter().rposition(|n| node_matches_substring(n, &low))?;
            Some(
                s.nodes[(pos + 1)..]
                    .iter()
                    .filter(|n| !n.name.trim().is_empty())
                    .map(|n| format!("{}:{}", n.role, n.name.trim()))
                    .collect(),
            )
        };
        let base_tail = baseline.and_then(tail_after);
        let curr_tail = tail_after(snap);
        match (base_tail, curr_tail) {
            (Some(bt), Some(ct)) if ct != bt => {
                let newest = ct.last().cloned().unwrap_or_default();
                return Some(format!(
                    "New content appeared after '{anchor}' (latest: {newest})."
                ));
            }
            (Some(_), None) => {
                return Some(format!("Watched text '{anchor}' scrolled/changed in DOM."));
            }
            (None, _) => {
                if let Some(prev) = baseline {
                    if let Some(diff) = snap.diff_from(prev) {
                        return Some(format!("DOM changed while watching '{anchor}': {diff}"));
                    }
                }
            }
            _ => {}
        }
        return None;
    }

    // Element value/text/state change watch (`watch_id` / `watch_name` + `current_value`)
    let target_node = match &spec.anchor {
        Some(anchor) => anchor.find(snap),
        None => snap.find_node(spec.watch_id.as_deref(), spec.watch_name.as_deref()),
    };
    if let (Some(node), Some(before)) = (target_node, &spec.content) {
        let now = watched_content(snap, node);
        return (now != *before).then(|| {
            let fresh: Vec<&str> = now
                .iter()
                .filter(|line| !before.contains(line))
                .map(|line| line.trim_end_matches('|'))
                .take(4)
                .collect();
            format!(
                "Watched {} \"{}\" changed. Now: {}",
                node.role,
                node.name,
                if fresh.is_empty() { "some of its text is gone".into() } else { fresh.join("; ") }
            )
        });
    }
    match (target_node, spec.current_value.as_deref()) {
        (Some(node), Some(cur)) => {
            let cur_low = cur.trim().to_ascii_lowercase();
            let sig = node_state_signature(node);
            let unchanged = sig.to_ascii_lowercase() == cur_low
                || node.name.trim().eq_ignore_ascii_case(cur.trim())
                || node
                    .value
                    .as_deref()
                    .is_some_and(|v| v.trim().eq_ignore_ascii_case(cur.trim()))
                || node
                    .state
                    .as_deref()
                    .is_some_and(|s| s.trim().eq_ignore_ascii_case(cur.trim()));
            if !unchanged {
                return Some(format!(
                    "Watched element {} ({}) changed from '{}' -> '{}'",
                    node.id, node.role, cur, sig
                ));
            }
            None
        }
        (None, Some(cur)) => Some(format!(
            "Watched element (was '{cur}') is no longer present / replaced in DOM."
        )),
        _ => None,
    }
}

/// Picks the best screen `(x, y)` coordinate to receive a hardware scroll wheel event.
/// When no explicit `id`/`name`/`(x, y)` is passed (including instant `"scroll down"` voice
/// commands), automatically detects open popups/overlays/dropdowns (e.g. YouTube's right-anchored
/// Accounts menu, year picker dropdowns, or scrollable modal lists) so the wheel scrolls the
/// active popup instead of hitting the locked background page at `window.rect.center()`.
pub(crate) fn resolve_scroll_target_point(
    snap: &UiSnapshot,
    id: Option<&str>,
    name: Option<&str>,
    explicit_xy: Option<(i32, i32)>,
) -> Result<((i32, i32), &'static str)> {
    resolve_scroll_target_detailed(snap, id, name, explicit_xy, false, None)
        .map(|(pt, kind, _)| (pt, kind))
}

/// Extended D4.3 scroll target resolver that also returns the resolved panel bounding box,
/// honors a recently verified scroll panel, and refuses to fall back to `window_center` when
/// `require_panel_target` is true (e.g. `"scroll this list"` when the popup is unresolved).
pub(crate) fn resolve_scroll_target_detailed(
    snap: &UiSnapshot,
    id: Option<&str>,
    name: Option<&str>,
    explicit_xy: Option<(i32, i32)>,
    require_panel_target: bool,
    verified_panel: Option<(buadive_uia::Rect, (i32, i32))>,
) -> Result<((i32, i32), &'static str, buadive_uia::Rect)> {
    let win = snap.window.rect;
    let rail = snap.nodes.iter().find(|n| {
        matches!(n.automation_id.as_str(), "main-menu" | "navigation-rail" | "side-menu")
            && n.role == "menu" && !n.rect.is_empty()
    }).map(|n| n.rect);
    let in_rail = |n: &UiNode| rail.is_some_and(|r| {
        let (x, y) = n.center();
        x >= r.left && x <= r.right && y >= r.top && y <= r.bottom
    });
    let chart_doc = snap.nodes.iter().find(|n| n.role == "doc" && !n.rect.is_empty()
        && (n.value.as_deref().is_some_and(|s| s.starts_with("https://studio.youtube.com/") && s.contains("/analytics"))
            || snap.nodes.iter().any(|c| matches!(c.role.as_str(), "chart" | "graph") && !c.rect.is_empty())));
    let gutter = |doc: &UiNode| {
        let r = doc.rect;
        let right = r.right.min(win.right);
        let top = r.top.max(win.top);
        let bottom = r.bottom.min(win.bottom);
        ((right - (r.width() / 32).clamp(16, 96), top + (bottom - top) / 4), "document_gutter", r)
    };
    if let Some(pt) = explicit_xy {
        // Recover the full live popup for explicit points rather than testing a synthetic patch.
        if let Ok((_, kind, rect)) = resolve_scroll_target_detailed(snap, None, None, None, true, None) {
            if pt.0 >= rect.left && pt.0 < rect.right && pt.1 >= rect.top && pt.1 < rect.bottom {
                return Ok((pt, kind, rect));
            }
        }
        if require_panel_target {
            return Err(anyhow!("panel_unresolved: previous panel no longer contains the target"));
        }
        if let Some(doc) = chart_doc {
            let (x,y) = doc.center();
            if (i64::from(pt.0) - i64::from(x)).abs() < 24 && (i64::from(pt.1) - i64::from(y)).abs() < 24 {
                return Ok(gutter(doc));
            }
        }
        let r = buadive_uia::Rect {
            left: pt.0 - 160,
            top: pt.1 - 160,
            right: pt.0 + 160,
            bottom: pt.1 + 160,
        };
        return Ok((pt, "coords", r));
    }
    if id.is_some() || name.is_some() {
        let node = snap
            .find_node(id, name)
            .ok_or_else(|| anyhow!("Scroll target missing"))?;
        if node.role == "doc" && chart_doc.is_some() && !require_panel_target {
            return Ok(gutter(node));
        }
        if require_panel_target && (node.role == "doc" || in_rail(node)) {
            return Err(anyhow!("panel_unresolved: expected a popup or scroller"));
        }
        return Ok((node.center(), "element", node.rect));
    }

    let win_w = win.width().max(1);
    let win_h = win.height().max(1);

    // 0. Recently verified panel for contextual follow-ups ("more down") when still inside window!
    if let Some((vrect, vpt)) = verified_panel {
        if !vrect.is_empty()
            && vpt.0 >= win.left
            && vpt.0 <= win.right
            && vpt.1 >= win.top
            && vpt.1 <= win.bottom
        {
            return Ok((vpt, "verified_panel", vrect));
        }
    }

    // 1. Explicit floating overlay/popup menu or dialog (e.g. dropdown list, Accounts popover)
    let overlay_nodes: Vec<&buadive_uia::UiNode> = snap
        .nodes
        .iter()
        .filter(|n| {
            matches!(
                n.layer,
                Some(buadive_uia::UiLayer::Menu | buadive_uia::UiLayer::Dialog | buadive_uia::UiLayer::Sheet)
            ) && !in_rail(n) && !n.rect.is_empty()
                && n.rect.width() < (win_w * 85) / 100
        })
        .collect();
    if let Some(container) = overlay_nodes
        .iter()
        .filter(|n| n.rect.height() >= 80 && n.rect.width() >= 90)
        .max_by_key(|n| {
            (
                n.has_focus as i32,
                n.actions.contains(&buadive_uia::UiAction::Scroll) as i32,
                n.rect.width() * n.rect.height(),
            )
        })
    {
        return Ok((container.center(), "overlay", container.rect));
    }
    if overlay_nodes.len() >= 3 {
        let l = overlay_nodes.iter().map(|n| n.rect.left).min().unwrap_or(win.left);
        let t = overlay_nodes.iter().map(|n| n.rect.top).min().unwrap_or(win.top);
        let r = overlay_nodes.iter().map(|n| n.rect.right).max().unwrap_or(win.right);
        let b = overlay_nodes.iter().map(|n| n.rect.bottom).max().unwrap_or(win.bottom);
        if (b - t) >= 80 && (r - l) < (win_w * 75) / 100 {
            let rect = buadive_uia::Rect { left: l, top: t, right: r, bottom: b };
            return Ok((rect.center(), "overlay_menu", rect));
        }
    }

    if let Some(doc) = chart_doc.filter(|_| !require_panel_target && !snap.nodes.iter().any(|n|
        n.has_focus && matches!(n.role.as_str(), "list" | "menu" | "item" | "combo") && !in_rail(n))) {
        return Ok(gutter(doc));
    }

    // 2. Narrow scrollable sub-container (dropdown list, Accounts scroller, modal pane)
    let focused_pt = snap
        .nodes
        .iter()
        .find(|n| n.has_focus && !n.rect.is_empty())
        .map(|n| n.center());
    let mut scroll_containers: Vec<(&buadive_uia::UiNode, i32)> = snap
        .nodes
        .iter()
        .filter(|n| {
            n.actions.contains(&buadive_uia::UiAction::Scroll)
                && !n.rect.is_empty()
                && n.rect.width() >= 100
                && n.rect.height() >= 100
                && !in_rail(n)
                && n.rect.width() < (win_w * 78) / 100
        })
        .map(|n| {
            let contains_focus = focused_pt.is_some_and(|(fx, fy)| {
                fx >= n.rect.left && fx <= n.rect.right && fy >= n.rect.top && fy <= n.rect.bottom
            });
            let is_popup_role = matches!(n.role.as_str(), "list" | "menu" | "combo");
            let score = (contains_focus as i32) * 1000
                + (is_popup_role as i32) * 200
                + (n.rect.height() * 100 / win_h);
            (n, score)
        })
        .collect();
    scroll_containers.sort_by_key(|(_, sc)| std::cmp::Reverse(*sc));
    if let Some((best, _)) = scroll_containers.first() {
        return Ok((best.center(), "scrollable_panel", best.rect));
    }

    // 2b. Focused floating popup/group/dialog container (e.g. YouTube's "Accounts" switcher
    //     exposed as `group "Back Accounts ..." *FOCUS*` whose items are mostly `text` nodes
    //     rather than >=4 `menu`/`link` rows — MUST beat unfocused sidebars like YouTube's Guide!).
    let top_chrome_cutoff = win.top + 92;
    let max_popup_w = ((win_w * 35) / 100).clamp(460, 720);
    if let Some(foc_popup) = snap
        .nodes
        .iter()
        .filter(|n| {
            n.has_focus
                && !n.rect.is_empty()
                && !in_rail(n)
                && matches!(n.role.as_str(), "group" | "dialog" | "menu" | "list" | "pane")
                && n.rect.top >= top_chrome_cutoff
                && n.rect.width() >= 180
                && n.rect.width() <= max_popup_w + 120
                && n.rect.height() >= 180
        })
        .min_by_key(|n| (n.rect.width() as i64) * (n.rect.height() as i64))
    {
        return Ok((foc_popup.center(), "focused_popup", foc_popup.rect));
    }

    // 3. Narrow floating vertical popup column (e.g. YouTube's "Accounts" channel switcher where
    //    Chromium exposes stacked `menu`/`item`/`link`/`btn` rows without advertising `UiLayer::Menu`
    //    or `ScrollPattern`).
    //    D4.3 CRITICAL: Keep `has_focus` STRICTLY above `menu_role` and `count` so a focused popup
    //    ALWAYS beats a denser inset sidebar regardless of left/right monitor layout!
    let popup_rows: Vec<&buadive_uia::UiNode> = snap
        .nodes
        .iter()
        .filter(|n| {
            matches!(n.role.as_str(), "menu" | "item" | "link" | "btn")
                && !n.rect.is_empty()
                && !in_rail(n)
                && n.rect.top >= top_chrome_cutoff
                && n.rect.width() >= 90
                && n.rect.width() <= max_popup_w
                && n.rect.height() >= 20
                && n.rect.height() <= 140
        })
        .collect();
    // (has_focus, has_menu_role, count, l, t, r, b)
    let mut best_cluster: Option<(bool, bool, usize, i32, i32, i32, i32)> = None;
    for anchor in &popup_rows {
        let mut count = 0usize;
        let mut l = anchor.rect.left;
        let mut r = anchor.rect.right;
        let mut t = anchor.rect.top;
        let mut b = anchor.rect.bottom;
        let mut has_focus = anchor.has_focus;
        let mut has_menu_role = anchor.role == "menu";
        for other in &popup_rows {
            if (other.rect.left - anchor.rect.left).abs() <= 48
                && (other.rect.right - anchor.rect.right).abs() <= 64
            {
                count += 1;
                l = l.min(other.rect.left);
                r = r.max(other.rect.right);
                t = t.min(other.rect.top);
                b = b.max(other.rect.bottom);
                has_focus |= other.has_focus;
                has_menu_role |= other.role == "menu";
            }
        }
        let span_h = b - t;
        let span_w = r - l;
        // Exclude unfocused flush-left navigation sidebars; focused columns are ALWAYS eligible
        // even when mirrored onto the left side of the window!
        let is_unfocused_left_edge = l <= win.left + 32 && !has_focus && !has_menu_role;
        if count >= 4 && span_h >= 160 && span_w <= max_popup_w + 40 && !is_unfocused_left_edge {
            let key = (has_focus, has_menu_role, count);
            let take = match best_cluster {
                None => true,
                Some((bf, bm, bc, ..)) => key > (bf, bm, bc),
            };
            if take {
                best_cluster = Some((has_focus, has_menu_role, count, l, t, r, b));
            }
        }
    }
    if let Some((_, _, _, l, t, r, b)) = best_cluster {
        let rect = buadive_uia::Rect { left: l, top: t, right: r, bottom: b };
        return Ok((rect.center(), "popup_column", rect));
    }

    // 4. Focused control inside a dropdown/list below the top bar
    if let Some(foc) = snap.nodes.iter().find(|n| {
        n.has_focus
            && !n.rect.is_empty()
            && !in_rail(n)
            && n.rect.top > top_chrome_cutoff
            && matches!(n.role.as_str(), "menu" | "list" | "item" | "combo")
    }) {
        return Ok((foc.center(), "focused_list", foc.rect));
    }

    if require_panel_target {
        return Err(anyhow!(
            "panel_unresolved: active list or popup could not be resolved; refusing to scroll window center"
        ));
    }

    Ok((win.center(), "window_center", win))
}

#[cfg(test)]
mod tests {
    #[cfg(target_os = "macos")]
    #[tokio::test]
    async fn inspect_reports_missing_accessibility_permission() {
        if buadive_uia::ax::trusted() { return; }
        let uia = buadive_uia::UiaEngine::start().unwrap();
        let executor = super::ToolExecutor::new(uia, None, buadive_cursor::AppCatalog::new_indexed());
        let result = executor.execute("inspect", &serde_json::json!({}), None, &Default::default()).await;
        assert!(result.err().unwrap().to_string().contains("Accessibility permission is off"));
    }

    #[test]
    fn app_control_reaches_the_app_and_reports_when_it_cannot() {
        let hub = SteeringHub::new();
        let hide = serde_json::json!({"action": "hide_notch"});
        assert!(app_control(&hide, Some(&hub)).is_err(), "nothing is listening");
        let mut app = hub.subscribe_app_commands();
        assert_eq!(app_control(&hide, Some(&hub)).unwrap(), "Hid the notch.");
        assert_eq!(app.try_recv().unwrap(), AppCommand::HideNotch);
        assert!(app_control(&serde_json::json!({"action": "start_listening"}), Some(&hub)).is_err());
        assert!(app_control(&hide, None).is_err());
    }

    #[test]
    fn action_captions_do_not_echo_typed_text_clipboard_or_url_secrets() {
        use super::action_caption;
        let args = serde_json::json!({
            "url": "https://user:secret@www.example.com/private?token=key",
            "text": "secret", "paste": true, "direction": "down"
        });
        assert_eq!(action_caption("open_url", &args), "Opening example.com");
        assert_eq!(action_caption("type_text", &args), "Typing");
        assert_eq!(action_caption("clipboard_write", &args), "Pasting");
        assert_eq!(action_caption("scroll", &args), "Scrolling down");
    }

    use super::*;
    use buadive_uia::{Rect, WindowInfo};

    #[test]
    fn blender_and_canvas_apps_compute_viewport_hover_center() {
        let mut snap = UiSnapshot::default();
        snap.window = WindowInfo {
            hwnd: 1,
            title: "Blender 4.2".into(),
            process_name: "blender.exe".into(),
            rect: Rect { left: 0, top: 0, right: 2000, bottom: 1000 },
            is_foreground: true,
            ..Default::default()
        };
        assert_eq!(viewport_hover_point(&snap), Some((840, 460)));

        snap.window.title = "Main: Excalidraw Whiteboard".into();
        snap.window.process_name = "Dia.exe".into();
        assert_eq!(viewport_hover_point(&snap), Some((1000, 500)));

        snap.window.title = "Untitled - Notepad".into();
        snap.window.process_name = "Notepad.exe".into();
        assert_eq!(viewport_hover_point(&snap), None);
    }

    #[test]
    fn parses_blender_middle_and_modifier_viewport_drags() {
        let mut snap = UiSnapshot::default();
        snap.window = WindowInfo {
            hwnd: 1,
            title: "Blender 5.3".into(),
            process_name: "blender.exe".into(),
            rect: Rect { left: 0, top: 0, right: 2000, bottom: 1000 },
            is_foreground: true,
            ..Default::default()
        };

        // Omitting from_x/from_y in Blender with dx/dy auto-targets 3D viewport center + MMB relative orbit!
        let orbit = parse_drag_request(
            &serde_json::json!({"dx": 240, "dy": -60}),
            Some(&snap),
        )
        .unwrap();
        assert_eq!((orbit.fx, orbit.fy), (840, 460));
        assert_eq!((orbit.tx, orbit.ty), (1080, 400));
        assert_eq!(orbit.button, MouseButton::Middle);
        assert!(orbit.relative);
        assert_eq!(orbit.hold_ms, Some(36));

        // Shift + Middle pan
        let pan = parse_drag_request(
            &serde_json::json!({"button": "middle", "modifiers": "shift", "dx": -150, "dy": 80}),
            Some(&snap),
        )
        .unwrap();
        assert_eq!(pan.button, MouseButton::Middle);
        assert_eq!(pan.modifiers.as_deref(), Some("shift"));
        assert!(pan.relative);

        // Explicit Left drag on Blender's XYZ Navigation Gizmo keeps exact coords with 36ms hold!
        let gizmo = parse_drag_request(
            &serde_json::json!({"from_x": 1480, "from_y": 170, "to_x": 1360, "to_y": 210}),
            Some(&snap),
        )
        .unwrap();
        assert_eq!(gizmo.button, MouseButton::Left);
        assert!(!gizmo.relative);
        assert_eq!(gizmo.hold_ms, Some(36));
        assert_eq!(gizmo.step_ms, Some(8));
    }

    #[test]
    fn guards_against_targeting_own_bua_dive_window_or_app() {
        assert!(is_self_target_query("BUA Dive"));
        assert!(is_self_target_query("buadive.exe"));
        assert!(is_self_target_query("buadive"));
        assert!(!is_self_target_query("Dia"));
        assert!(!is_self_target_query("WhatsApp"));

        // Smart open_url reuse detects root app URLs vs search/creation/deep URLs
        assert_eq!(
            reusable_tab_query_for_url("https://web.whatsapp.com/", &serde_json::json!({})).as_deref(),
            Some("whatsapp")
        );
        assert_eq!(
            reusable_tab_query_for_url("https://excalidraw.com/", &serde_json::json!({})).as_deref(),
            Some("excalidraw")
        );
        assert!(reusable_tab_query_for_url(
            "https://web.whatsapp.com/",
            &serde_json::json!({"new_tab": true})
        )
        .is_none());
        assert!(reusable_tab_query_for_url(
            "https://www.youtube.com/results?search_query=lofi",
            &serde_json::json!({})
        )
        .is_none());
        assert!(reusable_tab_query_for_url("https://docs.new", &serde_json::json!({})).is_none());
    }

    #[test]
    fn recognizes_chromium_and_electron_scroll_hosts() {
        assert!(is_chromium_or_browser("Dia.exe"));
        assert!(is_chromium_or_browser("chrome.exe"));
        assert!(is_chromium_or_browser("T3 Code.exe"));
        assert!(!is_chromium_or_browser("explorer.exe"));
    }

    #[test]
    fn parses_draw_strokes_shapes_and_uia_highlight_annotations() {
        let strokes = parse_draw_strokes_args(&serde_json::json!({
            "shapes": [
                {"type": "circle", "cx": 500, "cy": 500, "rx": 60},
                {"type": "star", "cx": 700, "cy": 400, "r_outer": 40, "tips": 5}
            ],
            "strokes": [[[100, 100], [140, 80], [180, 100]]]
        }))
        .unwrap();
        assert_eq!(strokes.len(), 3);

        let mut snap = UiSnapshot::default();
        snap.nodes.push(UiNode {
            id: "e18".into(),
            role: "item".into(),
            name: "setup.exe".into(),
            automation_id: String::new(),
            value: None,
            state: None,
            rect: Rect { left: 400, top: 320, right: 640, bottom: 348 },
            actions: vec![buadive_uia::UiAction::Invoke],
            has_focus: false,
            is_enabled: true,
            runtime_id: Vec::new(),
            ..Default::default()
        });
        let ann = parse_annotation_args(
            &serde_json::json!({"id": "e18", "color": "green", "label": "setup.exe is here", "arrow": true}),
            Some(&snap),
            None,
        )
        .unwrap();
        assert_eq!(ann.len(), 2); // Box + pointer Arrow!

        let reg = parse_region_scope(&serde_json::json!({"name": "setup.exe"}), Some(&snap)).unwrap();
        assert!(matches!(reg, ScreenshotScope::Region { left: 384, top: 304, .. }));
    }

    #[test]
    fn evaluates_parsed_dom_watch_predicates_for_appear_gone_change_and_chat_reply() {
        let mk_node = |id: &str, role: &str, name: &str, val: Option<&str>| UiNode {
            id: id.into(),
            role: role.into(),
            name: name.into(),
            automation_id: String::new(),
            value: val.map(|s| s.into()),
            state: None,
            rect: Rect::default(),
            actions: vec![],
            has_focus: false,
            is_enabled: true,
            runtime_id: vec![],
            ..Default::default()
        };

        // Vary the event order and delay. Neither instructions nor a matching
        // control in another window may release the queued action.
        for delay in 1..=24 {
            let mut board = UiSnapshot::default();
            board.nodes.push(mk_node("e1", "text", "Wait for Relay online", None));
            board.nodes.push(mk_node("e2", "btn", "Relay online", None));
            board.nodes.push(mk_node("e3", "text", "Relay online soon", None));
            let initial = board.clone();
            let gate = parse_dom_watch_spec(&serde_json::json!({"wait_for_exact":"Relay online"}), None).unwrap();
            for tick in 0..=delay {
                if tick == delay {
                    board.nodes[2].name = " RELAY ONLINE ".into();
                }
                assert_eq!(eval_dom_watch_predicate(&gate, &board, Some(&initial)).is_some(), tick == delay);
            }
            board.window.hwnd += 1;
            assert!(eval_dom_watch_predicate(&gate, &board, Some(&initial)).is_none());
            board.window.hwnd = initial.window.hwnd;
            board.nodes.push(mk_node("e4", "text", "Relay online", None));
            assert!(eval_dom_watch_predicate(&gate, &board, Some(&initial)).is_none());
        }

        let mut old = UiSnapshot::default();
        old.nodes.push(mk_node("e1", "text", "Build 12: running", None));
        let mut new = old.clone();
        new.nodes[0].name = "Build 12: not ready".into();
        assert!(new_status_candidate("ready", &old, &new));
        assert!(!new_status_candidate("ready", &new, &new));
        let gate = parse_dom_watch_spec(&serde_json::json!({"wait_for_exact":"ready"}), None).unwrap();
        assert!(eval_dom_watch_predicate(&gate, &new, Some(&old)).is_none());

        let mut round = UiSnapshot::default();
        let alternatives = serde_json::json!({"wait_for_button":["DESCEND ▼","SURFACE ▲"]});
        let spec = parse_dom_watch_spec(&alternatives, None).unwrap();
        round.nodes.push(mk_node("e1", "text", "SURFACE ▲", None));
        round.nodes.push(mk_node("e2", "btn", "DESCEND ▼", None));
        round.nodes[1].is_enabled = false;
        assert!(eval_dom_watch_predicate(&spec, &round, None).is_none());
        round.nodes.push(mk_node("e3", "btn", "SURFACE ▲", None));
        assert!(eval_dom_watch_predicate(&spec, &round, None).unwrap().contains("e3"));
        round.nodes[1].is_enabled = true;
        assert!(eval_dom_watch_predicate(&spec, &round, None).is_none());

        // A phrase split across nodes, a name then its status, still matches.
        let mut row = UiSnapshot::default();
        row.nodes.push(mk_node("e1", "text", "Samir Farah", None));
        row.nodes.push(mk_node("e2", "text", "Declined", None));
        let declined = parse_dom_watch_spec(&serde_json::json!({"wait_for":"Samir Farah declined"}), None).unwrap();
        assert!(eval_dom_watch_predicate(&declined, &row, None).is_some());
        row.nodes[1].name = "Pending".into();
        assert!(eval_dom_watch_predicate(&declined, &row, None).is_none());

        // 1. wait_for: triggers exact moment "DESCEND" button appears
        let mut s1 = UiSnapshot::default();
        s1.nodes.push(mk_node("e1", "text", "RARE · 60", None));
        let spec_appear = parse_dom_watch_spec(&serde_json::json!({"wait_for": "DESCEND"}), Some(&s1)).unwrap();
        assert!(eval_dom_watch_predicate(&spec_appear, &s1, Some(&s1)).is_none());
        let mut s2 = s1.clone();
        s2.nodes.push(mk_node("e2", "btn", "DESCEND ▼", None));
        assert!(eval_dom_watch_predicate(&spec_appear, &s2, Some(&s1)).is_some());

        // 2. wait_gone: triggers exact moment countdown disappears
        let mut c1 = UiSnapshot::default();
        c1.nodes.push(mk_node("e1", "text", "descending · the clock starts in 2", None));
        let spec_gone = parse_dom_watch_spec(&serde_json::json!({"wait_gone": "clock starts in"}), Some(&c1)).unwrap();
        assert!(eval_dom_watch_predicate(&spec_gone, &c1, Some(&c1)).is_none());
        let c2 = UiSnapshot::default();
        assert!(eval_dom_watch_predicate(&spec_gone, &c2, Some(&c1)).is_some());

        // 3. watch_id + current_value: triggers exact moment score changes from 205 -> 290
        let mut g1 = UiSnapshot::default();
        g1.nodes.push(mk_node("e28", "text", "205", None));
        let spec_chg = parse_dom_watch_spec(
            &serde_json::json!({"watch_id": "e28", "current_value": "205"}),
            Some(&g1),
        )
        .unwrap();
        assert!(eval_dom_watch_predicate(&spec_chg, &g1, Some(&g1)).is_none());
        let mut g2 = UiSnapshot::default();
        g2.nodes.push(mk_node("e28", "text", "290", None));
        assert!(eval_dom_watch_predicate(&spec_chg, &g2, Some(&g1)).is_some());

        // 4. watch_text: chat reply triggers exact moment new message arrives after our last text
        let mut chat1 = UiSnapshot::default();
        chat1.nodes.push(mk_node("e10", "text", "Hey what's up", None));
        let spec_chat = parse_dom_watch_spec(&serde_json::json!({"watch_text": "Hey what's up"}), Some(&chat1)).unwrap();
        assert!(eval_dom_watch_predicate(&spec_chat, &chat1, Some(&chat1)).is_none());
        let mut chat2 = chat1.clone();
        chat2.nodes.push(mk_node("e11", "text", "Yo not much, you?", None));
        let hit = eval_dom_watch_predicate(&spec_chat, &chat2, Some(&chat1)).unwrap();
        assert!(hit.contains("Yo not much, you?"));

        // 5. Word-boundary guard: wait_gone "RARE" MUST NOT be blocked by "▼ rarer answers sink deeper ▼"!
        let mut r_snap = UiSnapshot::default();
        r_snap.nodes.push(mk_node("e22", "text", "▼ rarer answers sink deeper ▼", None));
        let spec_rare = parse_dom_watch_spec(&serde_json::json!({"wait_gone": "RARE"}), Some(&r_snap)).unwrap();
        assert!(eval_dom_watch_predicate(&spec_rare, &r_snap, Some(&r_snap)).is_some());

        // 6. Multi-target pipe/array wait_for ("DESCEND|SURFACE")
        let mut sf_snap = UiSnapshot::default();
        sf_snap.nodes.push(mk_node("e34", "btn", "SURFACE ▲", None));
        let spec_multi = parse_dom_watch_spec(
            &serde_json::json!({"wait_for": "DESCEND|SURFACE"}),
            Some(&s1),
        )
        .unwrap();
        assert!(eval_dom_watch_predicate(&spec_multi, &sf_snap, Some(&s1)).is_some());
    }

    #[test]
    fn page_excerpt_keeps_matching_lines_with_their_surroundings() {
        let text = "Orders\nOrders\n\u{fffc}\nNotes\nWindow 12:00 - 14:00\nReplaces 15:00 - 18:00\nFooter A\nFooter B\nFooter C\nFooter D\nHelp\nContact";
        let all = page_excerpt(text, None, 4000);
        assert!(all.starts_with("[PAGE TEXT") && all.contains("Orders\nNotes"), "{all}");
        let found = page_excerpt(text, Some("window 12"), 4000);
        assert!(found.contains("Notes\nWindow 12:00 - 14:00\nReplaces") && !found.contains("Footer C"), "{found}");
        assert!(page_excerpt(text, Some("Contact details"), 4000).contains("Help\nContact"));
        assert!(page_excerpt(text, Some("zebra"), 4000).starts_with("No line"));
        assert!(page_excerpt(text, None, 10).contains("narrow it with find"));
    }

    #[test]
    fn watches_read_what_the_page_shows_and_follow_renumbered_elements() {
        let at = |id: &str, role: &str, name: &str, rect: (i32, i32, i32, i32)| UiNode {
            id: id.into(),
            role: role.into(),
            name: name.into(),
            rect: Rect { left: rect.0, top: rect.1, right: rect.2, bottom: rect.3 },
            is_enabled: true,
            ..Default::default()
        };
        let watch = |args: serde_json::Value, snap: &UiSnapshot| parse_dom_watch_spec(&args, Some(snap)).unwrap();

        // The page address mentions the event; the page does not yet.
        let mut page = UiSnapshot::default();
        let mut doc = at("e1", "doc", "Shop scene", (0, 0, 800, 600));
        doc.value = Some("127.0.0.1:15091/rt_cue_at_the_door_a?episode=1".into());
        page.nodes.push(doc);
        let door = watch(serde_json::json!({"wait_for":"door"}), &page);
        assert!(eval_dom_watch_predicate(&door, &page, Some(&page)).is_none());
        let route = watch(serde_json::json!({"wait_for":"/rt_cue_at_the_door_a"}), &page);
        assert!(eval_dom_watch_predicate(&route, &page, Some(&page)).is_some());

        // A relay panel keeps its own name while its lines and ids change.
        page.nodes.push(at("e2", "group", "Booth relay", (500, 0, 800, 200)));
        page.nodes.push(at("e3", "text", "Stage: 0:12", (520, 20, 700, 40)));
        let relay = watch(serde_json::json!({"watch_name":"Booth relay","until_change":true}), &page);
        let mut later = page.clone();
        later.nodes[1].id = "e9".into();
        later.nodes[2].name = "Stage: 0:13".into();
        assert!(eval_dom_watch_predicate(&relay, &later, Some(&page)).is_none(), "a clock is not news");
        later.nodes.push(at("e10", "text", "The shop door opens.", (520, 50, 700, 70)));
        let hit = eval_dom_watch_predicate(&relay, &later, Some(&page)).unwrap();
        assert!(hit.contains("The shop door opens."), "{hit}");
        assert!(!relay.reports_absence(&later));

        // `e3` now names a different element; the watch still follows the text it was given.
        let score = watch(serde_json::json!({"watch_id":"e3","current_value":"Stage: 0:12"}), &page);
        let mut shuffled = page.clone();
        shuffled.nodes[2].id = "e4".into();
        shuffled.nodes.push(at("e3", "btn", "GO", (0, 500, 60, 560)));
        assert!(eval_dom_watch_predicate(&score, &shuffled, Some(&page)).is_none());

        // A developer id only counts for a control shown by that id.
        let mut ids = UiSnapshot::default();
        let mut button = at("e1", "btn", "Save", (0, 0, 10, 10));
        button.automation_id = "open-door".into();
        ids.nodes.push(button);
        let by_id = watch(serde_json::json!({"wait_for":"door"}), &ids);
        assert!(eval_dom_watch_predicate(&by_id, &ids, Some(&ids)).is_none());
        ids.nodes[0].name.clear();
        assert!(eval_dom_watch_predicate(&by_id, &ids, Some(&ids)).is_some());
        let gone = watch(serde_json::json!({"wait_gone":"Spinner"}), &ids);
        assert!(gone.reports_absence(&ids));
    }

    #[test]
    fn scroll_auto_targets_youtube_accounts_popup_and_dropdown_overlays() {
        let mut snap = UiSnapshot::default();
        snap.window = WindowInfo {
            hwnd: 1,
            title: "YouTube - Dia".into(),
            process_name: "Dia.exe".into(),
            rect: Rect { left: 0, top: 0, right: 1920, bottom: 1080 },
            is_foreground: true,
            ..Default::default()
        };
        // Simulate YouTube's right-anchored Accounts channel list popup (x=1420..1760)
        for (i, label) in [
            "Ali Sharjeel @AwesomeAliTV",
            "GameSome @GameSomeTV",
            "Calrunner @calrunnerr",
            "Algorizz @Algorizz",
            "Ideali @idealii",
            "MinuteTale @MinuteTale.",
        ]
        .iter()
        .enumerate()
        {
            let top = 180 + (i as i32) * 68;
            snap.nodes.push(buadive_uia::UiNode {
                id: format!("e{}", i + 10),
                role: "item".into(),
                name: (*label).into(),
                rect: Rect { left: 1420, top, right: 1760, bottom: top + 60 },
                is_enabled: true,
                ..Default::default()
            });
        }
        let (pt, kind) = resolve_scroll_target_point(&snap, None, None, None).unwrap();
        assert_eq!(kind, "popup_column");
        assert!(pt.0 >= 1420 && pt.0 <= 1760, "expected scroll inside right popup, got {:?}", pt);
        assert!(pt.1 >= 180 && pt.1 <= 620, "expected scroll vertically centered in popup, got {:?}", pt);

        // Explicit (x, y) overrides auto-detection
        let (xy_pt, xy_kind) = resolve_scroll_target_point(&snap, None, None, Some((300, 400))).unwrap();
        assert_eq!((xy_pt, xy_kind), ((300, 400), "coords"));

        // Explicit UiLayer::Menu dropdown overlay takes top priority
        let mut dd = snap.clone();
        dd.nodes.push(buadive_uia::UiNode {
            id: "e50".into(),
            role: "list".into(),
            name: "Year".into(),
            rect: Rect { left: 420, top: 240, right: 620, bottom: 520 },
            layer: Some(buadive_uia::UiLayer::Menu),
            actions: vec![buadive_uia::UiAction::Scroll],
            is_enabled: true,
            ..Default::default()
        });
        let (dd_pt, dd_kind) = resolve_scroll_target_point(&dd, None, None, None).unwrap();
        assert_eq!(dd_kind, "overlay");
        assert_eq!(dd_pt, (520, 380));
    }
}

#[test]
fn browser_focus_filters_drag_helpers_and_process_substrings() {
    let mut main = WindowInfo {
        hwnd: 1, title: "Main: Repo".into(), process_name: "Dia".into(),
        rect: buadive_uia::Rect { left: 0, top: 0, right: 1200, bottom: 800 },
        ..Default::default()
    };
    let helper = WindowInfo { title: "Dia New Window Drag Destination".into(),
        hwnd: 2, is_foreground: true, ..main.clone() };
    let other = WindowInfo { process_name: "Obsidian".into(), ..main.clone() };
    assert!(best_browser_window(vec![other, helper.clone()]).is_none());
    main.is_minimized = true;
    assert_eq!(best_browser_window(vec![helper, main]).unwrap().hwnd, 1);
}

#[test]
fn window_matches_query_handles_open_list_process_suffixes() {
    let paint = WindowInfo {
        hwnd: 10,
        title: "Untitled - Paint".into(),
        process_name: "mspaint.exe".into(),
        ..Default::default()
    };
    let rdp = WindowInfo {
        hwnd: 11,
        title: "Remote Desktop Connection".into(),
        process_name: "mstsc.exe".into(),
        ..Default::default()
    };
    assert!(window_matches_query(&paint, "untitled - paint (mspaint)"));
    assert!(window_matches_query(&paint, "paint (mspaint.exe)"));
    assert!(window_matches_query(&paint, "paint"));
    assert!(!window_matches_query(&paint, "untitled - paint (chrome)"));
    assert!(window_matches_query(&rdp, "remote desktop connection (mstsc)"));
    assert!(window_matches_query(&rdp, "mstsc"));
}

#[test]
fn studio_rail_is_not_a_popup_and_document_center_avoids_chart() {
    use buadive_uia::{Rect, UiLayer};
    let mut s = UiSnapshot::default();
    s.window.rect = Rect {left:0,top:0,right:3072,bottom:1824};
    s.nodes.push(UiNode { role:"menu".into(), automation_id:"main-menu".into(),
        layer:Some(UiLayer::Menu), rect:Rect {left:500,top:600,right:890,bottom:1416}, ..Default::default() });
    s.nodes.push(UiNode {id:"e16".into(),role:"doc".into(),has_focus:true,
        value:Some("https://studio.youtube.com/video/abc/analytics/hub".into()),
        rect:Rect {left:448,top:104,right:3072,bottom:1800}, ..Default::default() });
    for (id,point) in [(None,None),(Some("e16"),None),(None,Some((1760,952)))] {
        let ((x,_),kind) = resolve_scroll_target_point(&s,id,None,point).unwrap();
        assert_eq!(kind, "document_gutter");
        assert!(x > 2900 && x < 3072);
    }
    assert!(resolve_scroll_target_detailed(&s,None,None,None,true,None).is_err());
}

#[test]
fn scroll_ticks_normalize_pixel_values_and_clamp_overshooting_notches() {
    assert_eq!(normalize_scroll_ticks(0), 3);
    assert_eq!(normalize_scroll_ticks(2), 2);
    assert_eq!(normalize_scroll_ticks(3), 3);
    assert_eq!(normalize_scroll_ticks(6), 6);
    assert_eq!(normalize_scroll_ticks(15), 8);
    // Pixel-style LLM amounts (>= 30) convert smoothly (~150px/notch) instead of scrolling 10 pages!
    assert_eq!(normalize_scroll_ticks(300), 2);
    assert_eq!(normalize_scroll_ticks(500), 3);
    assert_eq!(normalize_scroll_ticks(650), 4);
    assert_eq!(normalize_scroll_ticks(2000), 8);
}

#[test]
fn annotate_screen_parses_rect_arrays_inherits_top_color_and_blocks_wrong_monitor_coords() {
    let mut upper_win = UiSnapshot::default();
    upper_win.window.rect = buadive_uia::Rect {
        left: -381,
        top: -2171,
        right: 3481,
        bottom: -61,
    };

    // Gemini-style `rect: [x1, y1, x2, y2]` with top-level color inheritance
    let tr = ShotTransform {
        orig_left: -381,
        orig_top: -2171,
        orig_width: 3862,
        orig_height: 2110,
        img_width: 854,
        img_height: 467,
    };
    let args = serde_json::json!({
        "color": "#ffaa00",
        "items": [{"label": "Releases (6)", "rect": [2210, -960, 2620, -760]}]
    });
    let parsed = parse_annotation_args(&args, Some(&upper_win), Some(tr)).unwrap();
    assert_eq!(parsed.len(), 1);
    match &parsed[0] {
        AnnotationItem::Box { x, y, width, height, color, label, .. } => {
            assert_eq!((*x, *y, *width, *height), (2210, -960, 410, 200));
            assert_eq!(color.as_deref(), Some("#ffaa00"));
            assert_eq!(label.as_deref(), Some("Releases (6)"));
        }
        other => panic!("expected Box, got {other:?}"),
    }

    // Zero-math `img_rect` converts exact 480p image pixels -> exact upper-monitor screen coords!
    let img_args = serde_json::json!({
        "img_rect": [570, 270, 665, 318],
        "label": "Releases"
    });
    let img_parsed = parse_annotation_args(&img_args, Some(&upper_win), Some(tr)).unwrap();
    match &img_parsed[0] {
        AnnotationItem::Box { x, y, width, height, .. } => {
            assert_eq!((*x, *y, *width, *height), (2197, -951, 429, 217));
        }
        other => panic!("expected Box, got {other:?}"),
    }
    assert_eq!(extract_annotation_uia_keyword("Releases (6)").as_deref(), Some("Releases"));
    assert_eq!(extract_annotation_uia_keyword("Releases section").as_deref(), Some("Releases"));

    // Wrong-monitor unconverted positive coords on upper monitor MUST be rejected
    let oob = serde_json::json!({
        "items": [{"label": "1 star", "x": 608, "y": 55, "width": 61, "height": 17}]
    });
    assert!(parse_annotation_args(&oob, Some(&upper_win), Some(tr)).is_err());
}

/// Computes a clamped square native-pixel crop region (`crop_side x crop_side`) centered on
/// `center` strictly inside `win_rect` (supports negative multi-monitor coordinates cleanly).
fn compute_foveated_crop(
    center: (i32, i32),
    win_rect: (i32, i32, i32, i32),
    crop_side: i32,
) -> (i32, i32, i32, i32) {
    let (wl, wt, wr, wb) = win_rect;
    let ww = (wr - wl).max(1);
    let wh = (wb - wt).max(1);
    let cw = crop_side.clamp(64, ww);
    let ch = crop_side.clamp(64, wh);
    let mut left = center.0 - cw / 2;
    let mut top = center.1 - ch / 2;
    if left < wl {
        left = wl;
    }
    if top < wt {
        top = wt;
    }
    if left + cw > wr {
        left = (wr - cw).max(wl);
    }
    if top + ch > wb {
        top = (wb - ch).max(wt);
    }
    (left, top, left + cw, top + ch)
}

/// Where to search for a visual target: the element named by `"in"`, else the game, video
/// or canvas the page is mostly made of. `None` searches the whole window.
fn visual_area(args: &Value, snap: Option<&UiSnapshot>) -> Option<buadive_uia::Rect> {
    let snap = snap?;
    let within = args.get("in").and_then(Value::as_str).map(str::trim).filter(|s| !s.is_empty());
    within
        .and_then(|key| snap.find_node(Some(key), Some(key)))
        .map(|n| n.rect)
        .filter(|r| r.width() >= 64 && r.height() >= 64)
        .or_else(|| crate::harness::media_region(snap))
}

/// Two-stage foveated local visual grounding via `Dive-Vision-0.8B` (Skydive-style local hands):
/// 1. Stage 1 (Coarse): captures a `480p` frame of `area` (default: the foreground window)
///    and locates coarse `(cx, cy)`.
/// 2. Stage 2 (1:1 Native Zoom): captures a `448x448` native-pixel region centered on `(cx, cy)`
///    when the searched area is large, and refines `(fx, fy)`.
async fn ground_visual_foveated(
    desc: &str,
    area: Option<buadive_uia::Rect>,
) -> Option<((i32, i32), u64, bool)> {
    let scope = area.map_or(ScreenshotScope::Window, |r| ScreenshotScope::Region {
        left: r.left,
        top: r.top,
        width: r.width(),
        height: r.height(),
    });
    let shot = tokio::task::spawn_blocking(move || {
        capture_screenshot(ScreenResolution::P480, scope, &[])
    })
    .await
    .ok()?
    .ok()?;
    let effective_rect = (
        shot.orig_left,
        shot.orig_top,
        shot.orig_left + shot.orig_width,
        shot.orig_top + shot.orig_height,
    );
    let (coarse_pt, ms1) = tokio::time::timeout(
        Duration::from_millis(4000),
        buadive_providers::shared_onejev().locate_visual_point(
            desc,
            &shot.base64_data,
            effective_rect,
        ),
    )
    .await
    .ok()?
    .ok()??;

    // Stage 2: 1:1 native pixel crop refinement on large/high-DPI/4K windows (>1600x1050) where
    // 480p downscales >2x. On standard <=1600x1050 windows, Dive-Vision v2.5's single-stage 480p
    // pass already achieves 90.7% zero-shot ScreenSpot with 2x faster latency!
    let win_w = effective_rect.2 - effective_rect.0;
    let win_h = effective_rect.3 - effective_rect.1;
    if win_w > 1600 || win_h > 1050 {
        let crop_rect = compute_foveated_crop(coarse_pt, effective_rect, 448);
        let scope = ScreenshotScope::Region {
            left: crop_rect.0,
            top: crop_rect.1,
            width: crop_rect.2 - crop_rect.0,
            height: crop_rect.3 - crop_rect.1,
        };
        if let Ok(Ok(zoom_shot)) = tokio::task::spawn_blocking(move || {
            capture_screenshot(ScreenResolution::P480, scope, &[])
        })
        .await
        {
            if let Ok(Ok(Some((fine_pt, ms2)))) = tokio::time::timeout(
                Duration::from_millis(2000),
                buadive_providers::shared_onejev().locate_visual_point(
                    desc,
                    &zoom_shot.base64_data,
                    crop_rect,
                ),
            )
            .await
            {
                return Some((fine_pt, ms1 + ms2, true));
            }
        }
    }
    Some((coarse_pt, ms1, false))
}

#[test]
fn foveated_crop_clamps_to_negative_multi_monitor_and_edge_bounds() {
    // Upper-right negative-Y monitor [1920, -1080 .. 3840, 0]
    let mon = (1920, -1080, 3840, 0);
    // Near top-left corner: must stay strictly inside window bounds
    let tl = compute_foveated_crop((1960, -1050), mon, 448);
    assert_eq!(tl, (1920, -1080, 2368, -632));
    // Near bottom-right corner: must not spill past bottom or right
    let br = compute_foveated_crop((3810, -20), mon, 448);
    assert_eq!(br, (3392, -448, 3840, 0));
    // Center point: exact 448x448 tile around center
    let mid = compute_foveated_crop((2880, -540), mon, 448);
    assert_eq!(mid, (2656, -764, 3104, -316));
}

/// The one enabled, unprotected control named exactly `label`, if there is only one.
fn only_exact_match(found: Vec<UiNode>, label: &str) -> Option<UiNode> {
    let mut exact = found.into_iter().filter(|n| {
        n.is_enabled
            && !n.is_protected
            && !n.rect.is_empty()
            && n.name.trim().eq_ignore_ascii_case(label)
    });
    let first = exact.next()?;
    exact.next().is_none().then_some(first)
}

#[test]
fn a_looked_up_control_must_match_exactly_and_uniquely() {
    let node = |name: &str, is_enabled: bool| UiNode {
        name: name.into(),
        is_enabled,
        rect: buadive_uia::Rect { left: 0, top: 0, right: 10, bottom: 10 },
        ..Default::default()
    };
    let found = |nodes: Vec<UiNode>| only_exact_match(nodes, "Next page").map(|n| n.name);
    assert_eq!(found(vec![node("Next page of orders", true), node("Next Page", true)]).as_deref(), Some("Next Page"));
    assert_eq!(found(vec![node("Next page", true), node("Next page", true)]), None);
    assert_eq!(found(vec![node("Next page", false)]), None);
}

// A scrollable document is interactive in UIA, but its center is unrelated
// to the point located by vision. Preserve that point on custom surfaces.
fn visual_control_at(nodes: &[UiNode], pt: (i32, i32)) -> Result<Option<&UiNode>> {
    let mut hit = None;
    for node in nodes.iter().filter(|n| n.rect.contains_point(pt.0, pt.1)) {
        anyhow::ensure!(!node.is_protected, "Protected visual target");
        if !node.is_interactive() || matches!(node.role.as_str(), "doc" | "pane" | "window" | "group") {
            continue;
        }
        if hit.is_none_or(|prev: &UiNode| node.rect.area() < prev.rect.area()) {
            hit = Some(node);
        }
    }
    anyhow::ensure!(hit.is_none_or(|n| n.is_enabled), "Disabled visual target");
    Ok(hit)
}

#[test]
fn visual_points_do_not_snap_to_page_centers() {
    let mut nodes = vec![UiNode {
        role: "doc".into(), actions: vec![buadive_uia::UiAction::Scroll], is_enabled: true,
        rect: buadive_uia::Rect { left: 0, top: 0, right: 800, bottom: 600 },
        ..Default::default()
    }];
    assert!(visual_control_at(&nodes, (30, 40)).unwrap().is_none());
    nodes.push(UiNode {
        role: "btn".into(), is_enabled: true,
        rect: buadive_uia::Rect { left: 20, top: 30, right: 60, bottom: 50 },
        ..Default::default()
    });
    assert_eq!(visual_control_at(&nodes, (30, 40)).unwrap().unwrap().role, "btn");
    nodes[1].is_enabled = false;
    assert!(visual_control_at(&nodes, (30, 40)).is_err());
    nodes[1].is_protected = true;
    assert!(visual_control_at(&nodes, (30, 40)).is_err());
}

#[cfg(any(windows, target_os = "linux"))]
fn independent_target(nodes: &[UiNode], x: i32, y: i32) -> Result<Option<&UiNode>> {
    use buadive_uia::UiAction;
    let mut candidates = nodes.iter().filter(|node| node.rect.contains_point(x, y)
        && (node.is_protected || node.role == "edit" || node.actions.iter().any(|a|
            matches!(a, UiAction::Invoke | UiAction::Select | UiAction::Toggle))));
    anyhow::ensure!(!candidates.clone().any(|n| !n.is_enabled || n.is_protected),
        "Protected or disabled target");
    let Some(target) = candidates.clone().min_by_key(|n| n.rect.area()) else { return Ok(None) };
    anyhow::ensure!(!candidates.any(|n| n.id != target.id && n.rect.area() == target.rect.area()),
        "Ambiguous controls under the agent cursor");
    Ok(Some(target))
}

#[test]
#[cfg(any(windows, target_os = "linux"))]
fn independent_click_respects_hit_bounds_and_protection() {
    let button = UiNode {
        id: "button".into(), actions: vec![buadive_uia::UiAction::Invoke],
        is_enabled: true, rect: buadive_uia::Rect { left: 10, top: 20, right: 90, bottom: 60 },
        ..Default::default()
    };
    let mut nodes = vec![button.clone()];
    assert_eq!(independent_target(&nodes, 20, 30).unwrap().unwrap().id, "button");
    assert!(independent_target(&nodes, 9, 30).unwrap().is_none());
    nodes.push(UiNode { id: "other".into(), ..button });
    assert!(independent_target(&nodes, 20, 30).is_err());
    nodes[1].rect.right = 40;
    nodes[1].is_protected = true;
    assert!(independent_target(&nodes, 20, 30).is_err());
}

#[cfg(target_os = "macos")]
#[test]
fn open_app_mac_owner() {
    for (query, owner, title, hwnd, expected) in [
        ("Dia", "BUAMediaProbe", "Blender Manual", 1, false),
        ("Blender", "BUAMediaProbe", "Blender Manual", 1, false),
        ("Slack", "BUAMediaProbe", "Blender Manual", 1, false),
        ("Dia", "Dia", "Schedule", 1, true),
        ("Files.app", "Files", "", 1, true),
        ("Files.app", "Finder", "", 1, false),
        ("files", "Finder", "", 1, true),
        ("Dia.app", "Dia", "", 1, true),
        ("Dia", "Obsidian", "Dia", 1, false),
        ("OBS Studio", "OBS", "", 1, true),
        ("VS Code", "Visual Studio Code", "", 1, true),
        ("Dia", "Dia Helper", "Schedule", 1, false),
        ("Dia", "MyDia", "Schedule", 1, false),
        ("Blender", "", "Blender", 1, false),
        ("Slack", "Slack", "", 1, true),
        ("Slack", "Slack", "Schedule", 0, false),
        ("Slack", "Slack", "Schedule", -1, false),
        ("Slack", "Slack", "Schedule", u32::MAX as isize + 1, false),
        ("Slack", "Slack", "BUADive Cursor", 1, false),
        ("Chrome", "Google Chrome", "Schedule", 1, true),
        ("Google Chrome.app", " Google Chrome ", "", 1, true),
        ("vs code", "Code", "Schedule", 1, true),
        ("calc", "Calculator", "Schedule", 1, true),
        ("wt", "Terminal", "Schedule", 1, true),
        ("msedge", "Microsoft Edge", "Schedule", 1, true),
        ("Teams", "Microsoft Teams", "Schedule", 1, true),
        ("OBS", "OBS Studio", "Schedule", 1, true),
        ("Brave", "Brave Browser", "Schedule", 1, true),
    ] {
        let w = WindowInfo {
            hwnd, process_name: owner.into(), title: title.into(), ..Default::default()
        };
        let request = AppCatalog::default().macos_open_app(query).unwrap();
        assert_eq!(mac_app_matches(&w, &request.names().unwrap()), expected, "{query}: {w:?}");
    }
}

#[test]
fn open_app_reuses_running_windows_of_desktop_entry_names() {
    // XDG display name resolved from /usr/share/applications/firefox-esr.desktop.
    let keys = app_window_keys_for("Firefox ESR Web Browser", Some("desktop:firefox-esr.desktop"));
    assert!(keys.contains(&"firefox".to_string()));
    assert!(keys.contains(&"firefox-esr".to_string()));
    assert!(!keys.contains(&"browser".to_string()));
    assert!(!keys.contains(&"web".to_string()));
    assert!(is_reuse_window_app(&keys));

    let minimized = WindowInfo {
        hwnd: 0x4400017,
        title: "Dashboard | Zero-Bot.net — Mozilla Firefox".into(),
        process_name: "firefox-esr".into(),
        is_minimized: true,
        ..Default::default()
    };
    assert!(window_matches_app(&minimized, &keys));

    // Generic words must not make unrelated apps look like the requested one.
    let brave = WindowInfo {
        hwnd: 0x7e00004,
        title: "Web Browser — Brave".into(),
        process_name: "brave".into(),
        ..Default::default()
    };
    assert!(!window_matches_app(&brave, &keys));
    let untitled = WindowInfo {
        hwnd: 1,
        title: String::new(),
        process_name: "firefox-esr".into(),
        ..Default::default()
    };
    assert!(!window_matches_app(&untitled, &keys));
}

#[test]
fn open_app_reuse_keys_cover_short_aliases_and_plain_names() {
    assert!(is_reuse_window_app(&app_window_keys_for("firefox", None)));
    assert!(is_reuse_window_app(&app_window_keys_for("obs", None)));
    assert!(!is_reuse_window_app(&app_window_keys_for("Notepad", None)));

    let obs = WindowInfo {
        hwnd: 2,
        title: "OBS 30.2.3 - Profile: Untitled".into(),
        process_name: "obs64.exe".into(),
        ..Default::default()
    };
    assert!(window_matches_app(&obs, &app_window_keys_for("obs", None)));

    // A three-letter key only matches a whole title word, not a substring.
    let essay = WindowInfo {
        hwnd: 3,
        title: "My essay draft — Writer".into(),
        process_name: "soffice".into(),
        ..Default::default()
    };
    assert!(!window_matches_app(&essay, &["esr".to_string()]));
}

#[test]
fn append_type_text_preserves_focused_caret_and_moves_to_end_when_refocusing() {
    // Already-focused field in the foreground window: skip center click so caret stays put.
    assert!(should_preserve_caret_without_click(false, true, 42, Some(42)));
    assert!(should_preserve_caret_without_click(false, true, 0, None));
    // Clear=true, unfocused field, or different foreground window must focus/click normally.
    assert!(!should_preserve_caret_without_click(true, true, 42, Some(42)));
    assert!(!should_preserve_caret_without_click(false, false, 42, Some(42)));
    assert!(!should_preserve_caret_without_click(false, true, 42, Some(99)));
    // When clicking to refocus a non-empty edit box for append, move caret to end first.
    assert!(should_move_caret_to_end(false, false, Some("Existing draft")));
    assert!(!should_move_caret_to_end(false, true, Some("Existing draft")));
    assert!(!should_move_caret_to_end(true, false, Some("Existing draft")));
    assert!(!should_move_caret_to_end(false, false, Some("   ")));
    assert!(!should_move_caret_to_end(false, false, None));
}

/// Returns `true` when raw coordinate `(cx, cy)` falls far outside `win` (or drops a negative
/// multi-monitor coordinate sign), catching stray desktop clicks.
fn is_off_window_click(win: buadive_uia::Rect, cx: i32, cy: i32) -> bool {
    if win.is_empty() {
        return false;
    }
    let margin = 120;
    let dropped_y_sign = win.bottom < 0 && cy > 0;
    let dropped_x_sign = win.right < 0 && cx > 0;
    let way_outside = cx < win.left - margin
        || cx > win.right + margin
        || cy < win.top - margin
        || cy > win.bottom + margin;
    dropped_y_sign || dropped_x_sign || way_outside
}

/// Blocks off-window raw coordinate clicks unless the point hits a verified system HUD overlay
/// (e.g. macOS `screencaptureui`, `ControlCenter`, `SystemUIServer`, `NotificationCenter`,
/// `Spotlight`).
fn should_block_off_window_click(
    win: buadive_uia::Rect,
    cx: i32,
    cy: i32,
    hits_system_hud: bool,
) -> bool {
    is_off_window_click(win, cx, cy) && !hits_system_hud
}

#[test]
fn off_window_click_guard_allows_verified_system_hud_and_blocks_other_off_window_points() {
    let win = buadive_uia::Rect { left: 186, top: 77, right: 1326, bottom: 797 };
    // Inside window: never blocked.
    assert!(!should_block_off_window_click(win, 910, 532, false));
    // Far outside window (e.g. Cmd+Shift+5 bar at bottom or Control Center at top-right):
    // blocked unless hitting a verified system HUD.
    assert!(should_block_off_window_click(win, 755, 935, false));
    assert!(!should_block_off_window_click(win, 755, 935, true));
    assert!(should_block_off_window_click(win, 1490, 16, false));
    assert!(!should_block_off_window_click(win, 1490, 16, true));

    // Upper-monitor sign drop (active window y < 0, clicked y > 0): still blocked when non-HUD.
    let upper = buadive_uia::Rect { left: 0, top: -1080, right: 1920, bottom: -40 };
    assert!(should_block_off_window_click(upper, 500, 400, false));
    assert!(!should_block_off_window_click(upper, 500, 400, true));
}

#[test]
fn window_matches_truncated_ellipsis_nested_parens_and_snippet_crop_object() {
    let t3 = WindowInfo {
        hwnd: 101,
        title: "BUADive-Computer / Build BUADive-Computer: Pure-Rust Windows Computer-Use Agent".into(),
        process_name: "T3 Code (Beta).exe".into(),
        ..Default::default()
    };
    assert!(window_matches_query(
        &t3,
        "buadive-computer / build buad… (t3 code (beta))"
    ));
    assert!(window_matches_query(
        &t3,
        "buadive-computer / build buadive-computer: pure-rust windows computer…"
    ));

    let dia = WindowInfo {
        hwnd: 102,
        title: "Main: Untitled document - Google Docs".into(),
        process_name: "Dia.exe".into(),
        ..Default::default()
    };
    assert!(window_matches_query(&dia, "main: untitled document - goo… (dia)"));

    let crop_args = serde_json::json!({
        "window": "Main: Video comments - YouTube Studio",
        "crop": { "x": 500, "y": -1500, "width": 700, "height": 800 }
    });
    assert!(matches!(
        parse_region_scope(&crop_args, None),
        Some(ScreenshotScope::Region {
            left: 500,
            top: -1500,
            width: 700,
            height: 800
        })
    ));
}

fn format_list_apps_result(
    list: &[buadive_cursor::InstalledApp],
    total: usize,
) -> (String, String) {
    let shown = list.len();
    let summary = if total > shown {
        format!("Listed {} of {} installed apps", shown, total)
    } else {
        format!("Listed {} installed apps", shown)
    };
    let output = if list.is_empty() {
        "No matching installed apps found.".into()
    } else {
        let mut out = list
            .iter()
            .map(|a| format!("- {} ({})", a.name, a.source))
            .collect::<Vec<_>>()
            .join("\n");
        if total > shown {
            out.push_str(&format!(
                "\n(Showing {} of {} matching apps; pass {{\"query\": \"...\"}} to filter.)",
                shown, total
            ));
        }
        out
    };
    (summary, output)
}

#[test]
fn list_apps_formatting_notes_truncation_only_when_total_exceeds_shown() {
    let app = |name: &str| buadive_cursor::InstalledApp {
        name: name.to_string(),
        launch_target: format!("/Applications/{name}.app"),
        source: "app".to_string(),
    };

    // Empty result
    let (summary, output) = format_list_apps_result(&[], 0);
    assert_eq!(summary, "Listed 0 installed apps");
    assert_eq!(output, "No matching installed apps found.");

    // Non-truncated result keeps exact existing output
    let two = vec![app("Alpha"), app("Beta")];
    let (summary, output) = format_list_apps_result(&two, 2);
    assert_eq!(summary, "Listed 2 installed apps");
    assert_eq!(output, "- Alpha (app)\n- Beta (app)");

    // Exact boundary (24 of 24) is not truncated
    let twenty_four: Vec<_> = (1..=24).map(|i| app(&format!("App {i:02}"))).collect();
    let (summary, output) = format_list_apps_result(&twenty_four, 24);
    assert_eq!(summary, "Listed 24 installed apps");
    assert!(!output.contains("Showing"));

    // Truncated result appends concise filter hint and reports totals
    let (summary, output) = format_list_apps_result(&twenty_four, 94);
    assert_eq!(summary, "Listed 24 of 94 installed apps");
    assert!(output.starts_with("- App 01 (app)\n"));
    assert!(output.ends_with(
        "\n- App 24 (app)\n(Showing 24 of 94 matching apps; pass {\"query\": \"...\"} to filter.)"
    ));
}

#[tokio::test]
async fn list_apps_tool_reports_truncation_and_filters_with_query() {
    let apps: Vec<_> = (1..=30)
        .map(|i| buadive_cursor::InstalledApp {
            name: format!("App {i:02}"),
            launch_target: format!("/Applications/App{i:02}.app"),
            source: "app".to_string(),
        })
        .chain([buadive_cursor::InstalledApp {
            name: "Zed".to_string(),
            launch_target: "/Applications/Zed.app".to_string(),
            source: "app".to_string(),
        }])
        .collect();
    let uia = UiaEngine::start().unwrap();
    let executor = ToolExecutor::new(uia, None, AppCatalog::from_apps(apps));
    let cfg = AppConfig::default();

    let all = executor
        .execute("list_apps", &serde_json::json!({}), None, &cfg)
        .await
        .unwrap();
    assert_eq!(all.summary, "Listed 24 of 31 installed apps");
    assert!(all.output.contains("(Showing 24 of 31 matching apps; pass {\"query\": \"...\"} to filter.)"));
    assert!(!all.output.contains("- Zed (app)"));

    let filtered = executor
        .execute("list_apps", &serde_json::json!({"query": "zed"}), None, &cfg)
        .await
        .unwrap();
    assert_eq!(filtered.summary, "Listed 1 installed apps");
    assert_eq!(filtered.output, "- Zed (app)");
}
