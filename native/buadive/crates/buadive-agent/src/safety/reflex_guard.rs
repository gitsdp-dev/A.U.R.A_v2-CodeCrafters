//! Deterministic Pre-Filter & Grounded Verification Gate for Tier 0.5 `Dive-Reflex-0.6B`.
//!
//! A tiny 0.6B local model must NEVER hijack complex, conversational, or out-of-distribution turns
//! or click ungrounded UIA IDs (`win`, `doc`, `text`, or unrelated controls). Every `LocalReflex`
//! output passes two strict deterministic gates:
//! 1. `should_attempt_local_reflex` (`< 0.01 ms`): bypasses immediately to the configured Cloud LLM
//!    for self-window focus, multi-step/conversational/possessive goals, corrections, or questions.
//! 2. `validate_reflex_decision`: proves every target ID, typed string, URL, tab, window, scroll,
//!    hotkey, stop, or noop is strictly grounded in BOTH the user's words AND the live UIA snapshot.
//!    Any mismatch silently rejects the local guess and falls straight through to the Cloud LLM!

use buadive_providers::stream_parser::StreamedAction;
use buadive_providers::ReflexDecision;
use buadive_uia::{is_self_process, is_self_window, UiNode, UiSnapshot};
use std::collections::HashSet;

const INTERACTIVE_ROLES: &[&str] = &[
    "btn", "link", "tab", "item", "chk", "rad", "edit", "combo", "menu", "slider",
];

const STOPWORDS: &[&str] = &[
    "a", "an", "the", "to", "in", "on", "at", "of", "for", "by", "with", "from", "into",
    "this", "that", "these", "those", "it", "me", "my", "your", "our", "his", "her", "their",
    "i", "you", "we", "they", "he", "she", "is", "are", "was", "were", "be", "been",
    "can", "could", "would", "should", "will", "do", "does", "did", "please", "pls",
    "uh", "um", "oh", "ah", "hey", "ok", "okay", "bro", "man", "dude", "just", "now", "like",
    "click", "press", "hit", "tap", "push", "open", "go", "switch", "select", "toggle",
    "turn", "enable", "disable", "focus", "show", "check", "uncheck", "double", "right",
    "button", "link", "tab", "icon", "box", "field", "input", "menu", "item", "option",
    "and", "or", "then", "no", "not", "said", "meant",
];

/// Fast pre-filter (`< 0.01 ms`) deciding whether a turn is a clean, simple reflex candidate
/// or should bypass Tier 0.5 immediately and go straight to the Cloud LLM (`Codex`/`Claude`/etc.).
pub fn should_attempt_local_reflex(
    speech: &str,
    is_final: bool,
    snap: &UiSnapshot,
    steps_taken_in_turn: usize,
) -> Result<(), &'static str> {
    // Only act as an instant first-step reflex; multi-step continuations belong to the Cloud LLM.
    if steps_taken_in_turn > 0 {
        return Err("multi-step continuation -> Cloud LLM");
    }
    // Never let a 0.6B model click inside BUA Dive's own companion/notch window!
    if is_self_process(&snap.window.process_name) || is_self_window(&snap.window) {
        return Err("foreground window is BUA Dive itself -> Cloud LLM");
    }
    let trimmed = speech.trim();
    if trimmed.is_empty() {
        return Err("empty speech");
    }
    let low = trimmed.to_ascii_lowercase();
    let words: Vec<&str> = low.split_whitespace().collect();

    // Long utterances (> 9 words) are multi-step or conversational -> Cloud LLM.
    if words.len() > 9 {
        return Err("long utterance (>9 words) -> Cloud LLM");
    }

    // Conversational questions, complaints, corrections, negations, or explanations -> ALWAYS Cloud LLM!
    const ESCALATE_PREFIXES: &[&str] = &[
        "why ", "how ", "what ", "who ", "where ", "when ", "which ", "did you ", "are you ",
        "do you ", "no,", "no ", "not ", "actually", "i meant", "i said", "bro,", "bro ",
        "wait,", "wait ", "explain ", "tell me ", "summarize ", "analyze ", "write a ",
        "create a ", "make a ", "draw ", "build ", "fix ", "help ", "man,", "man ", "my mind",
    ];
    if ESCALATE_PREFIXES.iter().any(|p| low.starts_with(p))
        || low.contains("i meant")
        || low.contains("i said")
        || low.contains("why did")
        || low.contains("bro?")
        || low.contains(" bro")
        || low.contains(" not ")
        || low.contains("don't ")
        || low.contains("doesn't ")
        || low.contains("didn't ")
        || low.contains("never ")
        || low.contains("instead")
        || low.contains("somewhere else")
        || low.contains("over here")
        || low.contains("over there")
        || buadive_core::hebrew::is_negated(&low)
    {
        return Err("conversational/negation/correction -> Cloud LLM");
    }

    // Free-form typing, dictation, or messaging ("write ...", "send ...", "reply ...") belongs
    // to the Cloud LLM so a 0.8B reflex never types garbled partial speech into a search bar!
    // (Explicit `"search <query>"` on a visible search box remains eligible.)
    const DICTATION_VERBS: &[&str] = &[
        "write ", "type ", "send ", "reply ", "message ", "text ", "say ", "tell ",
    ];
    if DICTATION_VERBS.iter().any(|v| low.starts_with(v) || low.contains(&format!(" {v}"))) {
        return Err("dictation/messaging -> Cloud LLM");
    }

    // Questions asking "how many ..." or "where can i ..." need Cloud LLM reading/vision!
    if low.contains("how many") || low.contains("where can i") || low.contains("where do i") {
        return Err("count/location question -> Cloud LLM");
    }

    // Require an explicit imperative reflex verb so statements/fragments ("My mind could",
    // "The repo is going great.", "GitHub is going") bypass in 0.01ms instead of burning 750ms!
    const REFLEX_VERBS: &[&str] = &[
        "open", "launch", "start", "click", "tap", "press", "hit", "scroll", "close",
        "switch", "focus", "go", "minimize", "maximize", "refresh", "reload", "back",
        "forward", "pause", "play", "mute", "unmute", "copy", "paste", "undo", "redo",
        "save", "highlight", "annotate", "search", "find", "stop", "cancel", "toggle",
        "select", "check", "uncheck",
    ];
    let has_verb = words.iter().any(|w| {
        let clean: String = w.chars().filter(|c| c.is_alphanumeric()).collect();
        REFLEX_VERBS.contains(&clean.as_str())
    });
    if !has_verb {
        return Err("no imperative reflex verb -> Cloud LLM");
    }

    // Live non-final partials: `local.rs` already handles deterministic <5ms early launches.
    // Only allow a tiny 0.8B CPU reflex (~850ms) on super-crisp early-launch partials like
    // `"open reddit and"` or `"scroll down"` — NEVER burn 950ms x 3 on conversational partial
    // chunks (`"Uh, can you go to this channel's creator store?"`, `"Uh, can you switch a car?"`)!
    if !is_final {
        let crisp_early_open = (low.starts_with("open ") || low.starts_with("launch "))
            && words.len() <= 4
            && words.last().is_some_and(|w| *w == "and");
        let crisp_early_scroll = low.starts_with("scroll ") && words.len() <= 3;
        if !crisp_early_open && !crisp_early_scroll {
            return Err("partial speech -> let local fast-path or Cloud LLM handle");
        }
    }

    // Possessive / semantic concepts that require reasoning or multi-step navigation -> Cloud LLM.
    const SEMANTIC_CONCEPTS: &[&str] = &[
        "youtube studio",
        "creator studio",
        "split screen",
        "my profile",
        "my browser",
        "my github",
        "my youtube",
        "my account",
        "my channel",
        "my downloads",
        "my inbox",
        "my email",
        "my chat",
        "my messages",
        "my screen",
        "my monitor",
        "my laptop",
        "my t3",
        "my t three",
        "screenshot crop",
        "screenshots crop",
        "show me",
        "find me",
        "look at",
        "what's on",
    ];
    if SEMANTIC_CONCEPTS.iter().any(|c| low.contains(c)) {
        return Err("context-dependent semantic concept -> Cloud LLM");
    }

    // Final multi-clause goals ("open X and do Y", "click X then Y") -> Cloud LLM.
    // (Partials ending in " and" like "open youtube and" ARE allowed for early launch!)
    if is_final && (low.contains(" and ") || low.contains(" then ") || low.contains(" after ")) {
        return Err("multi-clause final goal -> Cloud LLM");
    }

    Ok(())
}

/// Builds a tight, interactive-only compact DOM (max `max_nodes` controls, stripping giant URLs)
/// matching `Dive-Reflex-0.6B`'s training distribution and cutting CPU prefill latency ~4x.
pub fn build_reflex_dom(snap: &UiSnapshot, speech: &str, max_nodes: usize) -> String {
    let mut out = String::with_capacity(1024);
    out.push_str(&format!(
        "WIN: \"{}\" ({}) [{},{}..{},{}]\n",
        truncate_str(&snap.window.title, 48),
        snap.window.process_name,
        snap.window.rect.left,
        snap.window.rect.top,
        snap.window.rect.right,
        snap.window.rect.bottom
    ));
    if !snap.browser_tabs.is_empty() {
        let tabs: Vec<String> = snap
            .browser_tabs
            .iter()
            .take(8)
            .map(|t| {
                let prefix = if t.is_selected { "*ACTIVE* " } else { "" };
                format!("\"{prefix}{}\"", truncate_str(&t.title, 36))
            })
            .collect();
        out.push_str(&format!("TABS: [{}]\n", tabs.join(", ")));
    }
    if !snap.open_windows.is_empty() {
        let wins: Vec<String> = snap
            .open_windows
            .iter()
            .filter(|w| !is_self_process(&w.process_name) && !is_self_window(w))
            .take(6)
            .map(|w| format!("\"{}\"", truncate_str(&w.title, 36)))
            .collect();
        if !wins.is_empty() {
            out.push_str(&format!("OPEN: [{}]\n", wins.join(", ")));
        }
    }

    let query_tokens = content_tokens(speech);
    let mut interactive: Vec<(usize, &UiNode)> = snap
        .nodes
        .iter()
        .filter(|n| {
            n.is_enabled
                && INTERACTIVE_ROLES.contains(&n.role.as_str())
                && !n.name.trim().is_empty()
        })
        .map(|n| {
            let score = lexical_overlap_score(&query_tokens, &n.name);
            (score, n)
        })
        .collect();

    // Put speech-matching controls FIRST so they never get truncated!
    interactive.sort_by(|a, b| b.0.cmp(&a.0));
    interactive.truncate(max_nodes);

    out.push_str(&format!(
        "UI ({} interactive, {}ms):\n",
        interactive.len(),
        snap.captured_ms
    ));
    for (_, n) in interactive {
        let (cx, cy) = n.center();
        let name = truncate_str(n.name.trim(), 48);
        let state = n
            .state
            .as_deref()
            .filter(|s| !s.is_empty())
            .map(|s| format!(" ({s})"))
            .unwrap_or_default();
        let focus = if n.has_focus { " *FOCUS*" } else { "" };
        out.push_str(&format!(
            "{} {} \"{name}\"{state}{focus} @({cx},{cy})\n",
            n.id, n.role
        ));
    }
    out
}

/// The checks below look for a verb anywhere in the speech, and "תעצור" is also in "אל תעצור".
fn reject_negated_hebrew(decision: &ReflexDecision, low: &str) -> Result<(), String> {
    let acts = matches!(decision, ReflexDecision::Stop | ReflexDecision::Confirm(_) | ReflexDecision::Actions { .. });
    if acts && buadive_core::hebrew::is_negated(low) {
        return Err("action rejected: the Hebrew speech says not to".into());
    }
    Ok(())
}

/// Hard deterministic post-validation gate proving a `Dive-Reflex-0.6B` output is 100% grounded.
/// Returns `Err(reason)` whenever the output looks ungrounded/hallucinated so `harness.rs`
/// discards it cleanly and routes directly to the Cloud LLM!
pub fn validate_reflex_decision(
    decision: &ReflexDecision,
    speech: &str,
    is_final: bool,
    snap: &UiSnapshot,
) -> Result<(), String> {
    let low = speech.trim().to_ascii_lowercase();
    reject_negated_hebrew(decision, &low)?;
    match decision {
        ReflexDecision::Escalate { .. } | ReflexDecision::FindVisual(_) => Ok(()),
        ReflexDecision::WaitSpeech => {
            if is_final {
                Err("wait_speech rejected on final utterance".into())
            } else {
                Ok(())
            }
        }
        ReflexDecision::Done(_) => {
            // Never allow a 0.6B reflex to terminate a turn with a text claim without acting.
            Err("done! without action escalated to Cloud LLM".into())
        }
        ReflexDecision::Noop => {
            const COURTESY: &[&str] = &[
                "thanks", "thank you", "thx", "okay", "ok", "cool", "nice", "got it",
                "never mind", "nevermind", "all good", "that's fine", "leave it",
            ];
            if COURTESY.iter().any(|c| low == *c || low.starts_with(&format!("{c} "))) {
                Ok(())
            } else {
                Err("noop! rejected for non-courtesy speech".into())
            }
        }
        ReflexDecision::Stop => {
            const STOP_WORDS: &[&str] = &[
                "stop", "cancel", "abort", "halt", "freeze", "رکو", "روک", "بند کرو",
                "توقف", "стоп", "отмена", "berhenti",
                "עצור", "עצרי", "תפסיק", "הפסק", "ביטול", "סטופ",
            ];
            if STOP_WORDS.iter().any(|w| low.contains(w)) {
                Ok(())
            } else {
                Err("stop! rejected without explicit stop word".into())
            }
        }
        ReflexDecision::Confirm(sa) => validate_step(sa, &low, is_final, snap),
        ReflexDecision::Actions { steps, .. } => {
            if steps.is_empty() {
                return Err("empty reflex action batch".into());
            }
            for sa in steps {
                validate_step(sa, &low, is_final, snap)?;
            }
            Ok(())
        }
    }
}

fn validate_step(sa: &StreamedAction, low_speech: &str, is_final: bool, snap: &UiSnapshot) -> Result<(), String> {
    let tool = sa.step.tool.as_str();
    let args = &sa.step.args;
    let query_tokens = content_tokens(low_speech);

    match tool {
        "click" | "click_element" | "double_click_element" | "right_click_element" | "toggle" | "select" => {
            if let Some(block_msg) = crate::plan_guard::blocks_click_for_highlight_goal(low_speech, &sa.step, Some(snap)) {
                return Err(block_msg);
            }
            // Text-only 0.6B must never invent raw screen coordinates without visual grounding!
            if args.get("x").is_some() || args.get("y").is_some() {
                return Err(format!("text-only reflex cannot invent raw {tool} coordinates"));
            }
            let id = args
                .get("id")
                .and_then(|v| v.as_str())
                .ok_or_else(|| format!("{tool} missing element id"))?;
            let node = snap
                .nodes
                .iter()
                .find(|n| n.id == id)
                .ok_or_else(|| format!("{tool} target {id} not in live snapshot"))?;
            if !INTERACTIVE_ROLES.contains(&node.role.as_str()) {
                return Err(format!(
                    "{tool} target {id} has non-interactive role '{}'",
                    node.role
                ));
            }
            if !node.is_enabled {
                return Err(format!("{tool} target {id} is disabled"));
            }
            // Reject clicking elements whose label has ZERO lexical overlap with user speech!
            // Exception: clicking a Search box right before a grounded type_text is ONLY allowed
            // when the user explicitly said `"search ..."` or `"find ..."` (NEVER `"write ..."`!).
            let is_search_edit = matches!(node.role.as_str(), "edit" | "combo")
                && (low_speech.contains("search") || low_speech.contains("find") || low_speech.contains("look up"))
                && (node.name.to_ascii_lowercase().contains("search")
                    || node.name.to_ascii_lowercase().contains("find"));
            if !is_search_edit && lexical_overlap_score(&query_tokens, &node.name) == 0 {
                return Err(format!(
                    "{tool} target {id} (\"{}\") has zero lexical match with speech",
                    truncate_str(&node.name, 40)
                ));
            }
            Ok(())
        }
        "click_xy" | "double_click_xy" | "right_click_xy" => {
            Err(format!("text-only reflex cannot invent raw {tool} coordinates"))
        }
        "type_text" => {
            let text = args
                .get("text")
                .and_then(|v| v.as_str())
                .map(str::trim)
                .unwrap_or("");
            if text.is_empty() {
                return Err("empty type_text".into());
            }
            if !has_typing_verb(low_speech) {
                return Err(format!(
                    "type_text(\"{}\") rejected without explicit type/search verb",
                    truncate_str(text, 24)
                ));
            }
            // Typed text must actually appear (modulo whitespace/case) in what the user said!
            let norm_text = text.to_ascii_lowercase();
            let norm_speech = low_speech
                .chars()
                .map(|c| if c.is_alphanumeric() || c.is_whitespace() { c } else { ' ' })
                .collect::<String>();
            let norm_t_clean = norm_text
                .chars()
                .map(|c| if c.is_alphanumeric() || c.is_whitespace() { c } else { ' ' })
                .collect::<String>();
            if !norm_speech.contains(norm_t_clean.trim()) {
                return Err(format!(
                    "type_text(\"{}\") not grounded in user utterance",
                    truncate_str(text, 24)
                ));
            }
            Ok(())
        }
        "open_url" => {
            let url = args
                .get("url")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim();
            let low_url = url.to_ascii_lowercase();
            if !low_url.starts_with("https://") && !low_url.starts_with("http://") {
                return Err(format!("invalid open_url: {url}"));
            }
            // Never allow hallucinated YouTube `@Handle` paths unless speech clearly matches a channel!
            if low_url.contains("youtube.com/@") {
                if low_speech.contains("studio") || low_speech.contains("profile") {
                    return Err(format!("rejected guessed YouTube handle URL {url}"));
                }
                let handle = low_url
                    .split("youtube.com/@")
                    .nth(1)
                    .unwrap_or("")
                    .split('/')
                    .next()
                    .unwrap_or("");
                let compact_speech: String = low_speech.chars().filter(|c| c.is_alphanumeric()).collect();
                if handle.len() < 3 || !compact_speech.contains(handle) {
                    return Err(format!("YouTube handle @{handle} not spoken by user"));
                }
            }
            // Host root word must appear in speech (e.g. "youtube" in "youtube.com", "reddit" in "reddit.com").
            if low_speech.contains(" tab") {
                return Err(format!("open_url '{url}' rejected when user explicitly asked for a tab"));
            }
            let host = low_url
                .trim_start_matches("https://")
                .trim_start_matches("http://")
                .split('/')
                .next()
                .unwrap_or("")
                .trim_start_matches("www.");
            // Reject known wrong-TLD guesses from tiny 0.8B models (e.g. huggingface.com -> huggingface.co)
            if matches!(
                host,
                "huggingface.com" | "claude.com" | "notion.com" | "krillion.com" | "krea.com"
            ) {
                return Err(format!("open_url guessed wrong TLD host '{host}'"));
            }
            let site_key = host.split('.').next().unwrap_or("");
            let compact_speech: String = low_speech.chars().filter(|c| c.is_alphanumeric()).collect();
            if site_key.len() < 2 || !compact_speech.contains(site_key) {
                return Err(format!("open_url host '{host}' not mentioned in speech"));
            }
            Ok(())
        }
        "switch_tab" => {
            let target = args
                .get("target")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            if target.is_empty() {
                return Err("empty switch_tab target".into());
            }
            let matched = snap
                .browser_tabs
                .iter()
                .find(|t| t.title.to_ascii_lowercase().contains(&target));
            let Some(tab) = matched else {
                return Err(format!("switch_tab target '{target}' not in live browser tabs"));
            };
            if lexical_overlap_score(&query_tokens, &target) == 0
                && lexical_overlap_score(&query_tokens, &tab.title) == 0
            {
                return Err(format!("switch_tab target '{target}' not mentioned in speech"));
            }
            Ok(())
        }
        "focus_window" | "window_control" => {
            let target = args
                .get("title")
                .or_else(|| args.get("target"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            if target.is_empty() {
                return Err("empty focus_window target".into());
            }
            let matched = snap.open_windows.iter().find(|w| {
                !is_self_process(&w.process_name)
                    && (w.title.to_ascii_lowercase().contains(&target)
                        || w.process_name.to_ascii_lowercase().contains(&target))
            });
            let Some(win) = matched else {
                return Err(format!("focus_window target '{target}' not in open windows"));
            };
            let proc_stem = win.process_name.trim_end_matches(".exe");
            let speech_mentions_browser = low_speech.contains("browser")
                && buadive_uia::is_browser_process(&win.process_name);
            let speech_mentions_files = (low_speech.contains("files") || low_speech.contains("explorer"))
                && proc_stem.eq_ignore_ascii_case("explorer");
            if !speech_mentions_browser
                && !speech_mentions_files
                && lexical_overlap_score(&query_tokens, &target) == 0
                && lexical_overlap_score(&query_tokens, &win.title) == 0
                && lexical_overlap_score(&query_tokens, proc_stem) == 0
            {
                return Err(format!(
                    "focus_window target '{target}' (\"{}\") not mentioned in speech",
                    truncate_str(&win.title, 36)
                ));
            }
            Ok(())
        }
        "open_app" => {
            let app = args
                .get("app")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            if app.is_empty() {
                return Err("empty open_app".into());
            }
            if !low_speech.contains("open")
                && !low_speech.contains("launch")
                && !low_speech.contains("start")
                && !low_speech.contains("run")
                && !low_speech.contains("کھولو")
                && !low_speech.contains("افتح")
                && !low_speech.contains("открой")
                && !low_speech.contains("פתח")
                && !low_speech.contains("לפתוח")
                && !low_speech.contains("תפעיל")
                && !low_speech.contains("buka")
            {
                return Err(format!("open_app('{app}') rejected without launch verb"));
            }
            Ok(())
        }
        "scroll" => {
            const SCROLL_WORDS: &[&str] = &[
                "scroll", "down", "up", "left", "right", "page", "bottom", "top", "more",
                "نیچے", "اوپر", "вниз", "вверх", "أسفل", "أعلى", "bawah", "atas",
                "למטה", "למעלה", "גלול", "גללי",
            ];
            if SCROLL_WORDS.iter().any(|w| low_speech.contains(w)) {
                Ok(())
            } else {
                Err("scroll rejected without scroll intent word".into())
            }
        }
        "hotkey" => {
            let keys = args
                .get("keys")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_ascii_lowercase();
            // Enter right after a search/type is allowed; otherwise require explicit shortcut/action word.
            if keys == "return" || keys == "enter" {
                if has_typing_verb(low_speech) || low_speech.contains("enter") || low_speech.contains("submit") {
                    return Ok(());
                }
                return Err("key!return rejected without typing/enter intent".into());
            }
            const KEY_HINTS: &[&str] = &[
                "copy", "paste", "undo", "redo", "save", "close", "back", "forward",
                "refresh", "reload", "escape", "esc", "tab", "find", "zoom", "fullscreen",
                "mute", "pause", "play", "ctrl", "alt", "shift", "select all", "new tab",
            ];
            if KEY_HINTS.iter().any(|h| low_speech.contains(h)) {
                Ok(())
            } else {
                Err(format!("hotkey('{keys}') rejected without shortcut intent"))
            }
        }
        "annotate_screen" => {
            if !is_final {
                return Err("annotate_screen rejected on partial speech".into());
            }
            if !is_highlight_speech(low_speech) {
                return Err("annotate_screen rejected without highlight/show/point intent".into());
            }
            let id = args
                .get("id")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "DOM reflex annotate_screen missing element id".to_string())?;
            let node = snap
                .nodes
                .iter()
                .find(|n| n.id == id)
                .ok_or_else(|| format!("annotate_screen target {id} not in live snapshot"))?;
            if lexical_overlap_score(&query_tokens, &node.name) == 0 {
                return Err(format!(
                    "annotate_screen target {id} (\"{}\") has zero lexical match with speech",
                    truncate_str(&node.name, 40)
                ));
            }
            Ok(())
        }
        "app_control" => Ok(()),
        _ => Err(format!("unsupported reflex tool '{tool}'")),
    }
}

/// True when the foreground window exposes almost no interactive UIA controls (e.g., games,
/// mobile emulators like BlueStacks/Clash of Clans, Paint canvases, WebGL/custom apps) so
/// `Dive-Vision-0.8B` Mode B pixel grounding should engage directly on a 360p frame.
pub fn is_uia_blind_window(snap: &UiSnapshot) -> bool {
    let interactive_count = snap
        .nodes
        .iter()
        .filter(|n| {
            n.is_enabled
                && INTERACTIVE_ROLES.contains(&n.role.as_str())
                && !n.name.trim().is_empty()
        })
        .count();
    interactive_count <= 2
}

/// Hard deterministic validation gate for `Dive-Vision-0.8B` Mode B visual pixel grounding.
/// Permits visually grounded `(x, y)` coordinates strictly within `target_rect` while still
/// blocking highlight-click violations and ungrounded actions.
pub fn validate_vision_reflex_decision(
    decision: &ReflexDecision,
    speech: &str,
    is_final: bool,
    target_rect: (i32, i32, i32, i32),
) -> Result<(), String> {
    let low = speech.trim().to_ascii_lowercase();
    reject_negated_hebrew(decision, &low)?;
    match decision {
        ReflexDecision::Escalate { .. } | ReflexDecision::FindVisual(_) => Ok(()),
        ReflexDecision::WaitSpeech => {
            if is_final {
                Err("wait_speech rejected on final utterance".into())
            } else {
                Ok(())
            }
        }
        ReflexDecision::Done(_) => Err("done! without action escalated to Cloud LLM".into()),
        ReflexDecision::Noop => {
            const COURTESY: &[&str] = &[
                "thanks", "thank you", "thx", "okay", "ok", "cool", "nice", "got it",
                "never mind", "nevermind", "all good", "that's fine", "leave it",
            ];
            if COURTESY.iter().any(|c| low == *c || low.starts_with(&format!("{c} "))) {
                Ok(())
            } else {
                Err("noop! rejected for non-courtesy speech".into())
            }
        }
        ReflexDecision::Stop => {
            const STOP_WORDS: &[&str] = &[
                "stop", "cancel", "abort", "halt", "freeze", "رکو", "روک", "بند کرو",
                "توقف", "стоп", "отмена", "berhenti",
                "עצור", "עצרי", "תפסיק", "הפסק", "ביטול", "סטופ",
            ];
            if STOP_WORDS.iter().any(|w| low.contains(w)) {
                Ok(())
            } else {
                Err("stop! rejected without explicit stop word".into())
            }
        }
        ReflexDecision::Confirm(sa) => validate_vision_step(sa, &low, target_rect),
        ReflexDecision::Actions { steps, .. } => {
            if steps.is_empty() {
                return Err("empty visual reflex action batch".into());
            }
            for sa in steps {
                validate_vision_step(sa, &low, target_rect)?;
            }
            Ok(())
        }
    }
}

fn validate_vision_step(
    sa: &StreamedAction,
    low_speech: &str,
    target_rect: (i32, i32, i32, i32),
) -> Result<(), String> {
    let (left, top, right, bottom) = target_rect;
    let in_rect = |x: i64, y: i64| -> bool {
        x >= left as i64 && x <= right as i64 && y >= top as i64 && y <= bottom as i64
    };
    let tool = sa.step.tool.as_str();
    let args = &sa.step.args;
    match tool {
        "click" => {
            // Dive-Vision-0.8B v1 raw 384px zero-DOM click hit-rate is 38.1% (frozen ViT);
            // escalate blind pixel clicks cleanly to the Cloud LLM until v2 reaches >=80%.
            Err("blind 384px visual click escalated to Cloud LLM for accuracy".into())
        }
        "annotate_screen" => {
            if !is_highlight_speech(low_speech) {
                return Err("visual annotate_screen rejected without highlight/show/point intent".into());
            }
            let items = args
                .get("items")
                .and_then(|v| v.as_array())
                .ok_or_else(|| "visual annotate_screen missing items".to_string())?;
            if items.is_empty() {
                return Err("visual annotate_screen empty items".into());
            }
            for item in items {
                let (Some(cx), Some(cy)) = (
                    item.get("cx").and_then(|v| v.as_i64()),
                    item.get("cy").and_then(|v| v.as_i64()),
                ) else {
                    return Err("visual annotate_screen item missing cx,cy".into());
                };
                if !in_rect(cx, cy) {
                    return Err(format!("visual annotate ({cx},{cy}) outside target window rect"));
                }
            }
            Ok(())
        }
        "scroll" => {
            const SCROLL_WORDS: &[&str] = &[
                "scroll", "down", "up", "left", "right", "page", "bottom", "top", "more",
            ];
            if SCROLL_WORDS.iter().any(|w| low_speech.contains(w)) {
                Ok(())
            } else {
                Err("visual scroll rejected without scroll intent".into())
            }
        }
        "hotkey" | "type_text" | "open_url" | "open_app" => {
            // Re-use strict lexical rules on non-coordinate actions.
            let empty_snap = UiSnapshot::default();
            validate_step(sa, low_speech, true, &empty_snap)
        }
        _ => Err(format!("unsupported visual reflex tool '{tool}'")),
    }
}

fn is_highlight_speech(low: &str) -> bool {
    const WORDS: &[&str] = &[
        "highlight", "annotate", "point", "circle", "box", "mark", "show me", "where is",
        "where are", "stars", "indicate",
    ];
    WORDS.iter().any(|w| low.contains(w))
}

fn has_typing_verb(low: &str) -> bool {
    const VERBS: &[&str] = &[
        "type", "write", "search", "enter", "say", "fill", "input", "put", "query", "look up",
    ];
    VERBS.iter().any(|v| low.contains(v))
}

fn content_tokens(s: &str) -> HashSet<String> {
    let stops: HashSet<&str> = STOPWORDS.iter().copied().collect();
    s.to_ascii_lowercase()
        .split(|c: char| !c.is_alphanumeric())
        .filter(|tok| tok.len() >= 2 && !stops.contains(*tok))
        .map(str::to_string)
        .collect()
}

fn lexical_overlap_score(query_tokens: &HashSet<String>, label: &str) -> usize {
    if query_tokens.is_empty() {
        return 0;
    }
    let low_label = label.to_ascii_lowercase();
    let label_tokens: HashSet<String> = low_label
        .split(|c: char| !c.is_alphanumeric())
        .filter(|t| t.len() >= 2)
        .map(str::to_string)
        .collect();
    let mut score = 0usize;
    for qt in query_tokens {
        if label_tokens.contains(qt) {
            score += 2;
        } else if qt.len() >= 4 && low_label.contains(qt.as_str()) {
            score += 1;
        }
    }
    score
}

fn truncate_str(s: &str, max_chars: usize) -> String {
    let mut out = String::new();
    for (i, ch) in s.chars().enumerate() {
        if i >= max_chars {
            out.push('…');
            break;
        }
        out.push(ch);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_providers::parse_reflex_ril;
    use buadive_uia::{BrowserTab, Rect, WindowInfo};

    fn youtube_snap() -> UiSnapshot {
        UiSnapshot {
            window: WindowInfo {
                title: "Main: (2) YouTube".into(),
                process_name: "Dia.exe".into(),
                rect: Rect { left: 0, top: 0, right: 1920, bottom: 1080 },
                ..Default::default()
            },
            browser_tabs: vec![
                BrowserTab { title: "(2) YouTube".into(), is_selected: true, ..Default::default() },
                BrowserTab { title: "AliSharjeell (Ali Sharjeel)".into(), is_selected: false, ..Default::default() },
            ],
            nodes: vec![
                UiNode { id: "e1".into(), role: "win".into(), name: "Main: YouTube".into(), is_enabled: true, ..Default::default() },
                UiNode { id: "e16".into(), role: "doc".into(), name: "Satyavan Sharma - YouTube".into(), is_enabled: true, ..Default::default() },
                UiNode { id: "e19".into(), role: "text".into(), name: "PK".into(), is_enabled: true, ..Default::default() },
                UiNode { id: "e20".into(), role: "combo".into(), name: "Search".into(), is_enabled: true, ..Default::default() },
                UiNode { id: "e24".into(), role: "btn".into(), name: "Notifications".into(), is_enabled: true, ..Default::default() },
                UiNode { id: "e57".into(), role: "btn".into(), name: "Subscribe".into(), is_enabled: true, ..Default::default() },
            ],
            ..Default::default()
        }
    }

    #[test]
    fn hebrew_negation_never_reaches_or_passes_a_local_model() {
        let yt = youtube_snap();
        let stop = parse_reflex_ril("«stop!»").unwrap();
        let open = parse_reflex_ril("«app!\"chrome\"»").unwrap();
        let rect = (0, 0, 1920, 1080);
        let mut wrong = vec![];
        // The English verb lets mixed speech through the filter for local models.
        for text in ["אל תפתח Google Search", "אל תעצור את ה-stop watch", "לא לפתוח את Search", "תפתח search אבל אל תעצור"] {
            if should_attempt_local_reflex(text, true, &yt, 0).is_ok() {
                wrong.push(format!("filter: {text}"));
            }
        }
        for (text, decision) in [("אל תעצור", &stop), ("אל תפתח את המחשבון", &open), ("אל תפתח Google Search", &open)] {
            if validate_reflex_decision(decision, text, true, &yt).is_ok() {
                wrong.push(format!("guard: {text}"));
            }
            if validate_vision_reflex_decision(decision, text, true, rect).is_ok() {
                wrong.push(format!("vision guard: {text}"));
            }
        }
        assert!(wrong.is_empty(), "{wrong:#?}");
        for (text, decision) in [("תעצור", &stop), ("תפתח את Chrome", &open)] {
            validate_reflex_decision(decision, text, true, &yt).unwrap();
            validate_vision_reflex_decision(decision, text, true, rect).unwrap();
        }
        assert!(should_attempt_local_reflex("תפתח Google Search", true, &yt, 0).is_ok());
    }

    #[test]
    fn blocks_every_real_failure_case_from_live_user_trace() {
        let yt = youtube_snap();

        // 1. Self window BUA Dive MUST bypass immediately
        let mut self_snap = yt.clone();
        self_snap.window.process_name = "buadive.exe".into();
        self_snap.window.title = "BUA Dive".into();
        assert!(should_attempt_local_reflex("Can you focus my browser?", true, &self_snap, 0).is_err());

        // 2. Conversational / correction / possessive concepts MUST bypass to Cloud LLM
        for goal in [
            "Why did you close it, bro?",
            "No, I meant YouTube Studio.",
            "Uh, go to YouTube Studio.",
            "Uh, open my profile.",
            "Uh, can you go to my GitHub profile?",
            "Profile I said.",
            "Bro, go to my kitchen.",
            "Uh, can you open YouTube? and show me my YouTube studio.",
        ] {
            assert!(
                should_attempt_local_reflex(goal, true, &yt, 0).is_err(),
                "expected bypass for '{goal}'"
            );
        }
        // Multi-step continuation (steps_taken > 0) MUST bypass to Cloud LLM
        assert!(should_attempt_local_reflex("click notifications", true, &yt, 1).is_err());

        // 3. Even if post-validator runs directly, ungrounded actions MUST be rejected!
        let click_win = parse_reflex_ril("«click!e1»").unwrap();
        assert!(validate_reflex_decision(&click_win, "open youtube", true, &yt).is_err());

        let click_doc = parse_reflex_ril("«click!e16»").unwrap();
        assert!(validate_reflex_decision(&click_doc, "youtube studio", true, &yt).is_err());

        let click_pk = parse_reflex_ril("«click!e19»").unwrap();
        assert!(validate_reflex_decision(&click_pk, "profile", true, &yt).is_err());

        let bad_type = parse_reflex_ril("«type!\"I said.\"»").unwrap();
        assert!(validate_reflex_decision(&bad_type, "Profile I said.", true, &yt).is_err());

        let bad_yt_handle =
            parse_reflex_ril("«open!\"https://www.youtube.com/@YouTubeStudio/videos\"»").unwrap();
        assert!(validate_reflex_decision(&bad_yt_handle, "go to youtube studio", true, &yt).is_err());

        let wrong_btn = parse_reflex_ril("«click!e24»").unwrap();
        assert!(validate_reflex_decision(&wrong_btn, "click subscribe", true, &yt).is_err());

        // 4. Regression tests for 2026-12-29 live trace failures (Steps 7, 67, 78, wait_speech!):
        // Negation ("not hugging face"), dictation ("Write how many, you know."), vague/no-verb
        // fragments, and incomplete partial tails MUST bypass in 0ms!
        for bypass_goal in [
            "My mind keeps have not hugging face.",
            "Write how many, you know.",
            "Fo search focus, can you tap somewhere else?",
            "The repo is going great.",
            "GitHub is going great.",
            "Man, you're thinking.",
        ] {
            assert!(
                should_attempt_local_reflex(bypass_goal, true, &yt, 0).is_err(),
                "expected bypass for '{bypass_goal}'"
            );
        }
        for partial in ["Can you show", "Yeah, click on my first", "Ja, klick auf."] {
            assert!(
                should_attempt_local_reflex(partial, false, &yt, 0).is_err(),
                "expected partial bypass for '{partial}'"
            );
        }
        // Hallucinated focus!"explorer" when user never mentioned explorer/files MUST be rejected!
        let mut with_explorer = yt.clone();
        with_explorer.open_windows.push(WindowInfo {
            title: "webcamtotext - File Explorer".into(),
            process_name: "explorer.exe".into(),
            ..Default::default()
        });
        let bad_focus = parse_reflex_ril("«focus!\"explorer\"»").unwrap();
        assert!(
            validate_reflex_decision(&bad_focus, "can you tap somewhere else?", true, &with_explorer)
                .is_err()
        );
        assert!(
            validate_reflex_decision(&bad_focus, "focus file explorer", true, &with_explorer)
                .is_ok()
        );
    }

    #[test]
    fn allows_clean_grounded_reflex_actions() {
        let yt = youtube_snap();
        assert!(should_attempt_local_reflex("click notifications", true, &yt, 0).is_ok());
        assert!(should_attempt_local_reflex("scroll down", true, &yt, 0).is_ok());
        assert!(should_attempt_local_reflex("open reddit and", false, &yt, 0).is_ok());

        let click_notif = parse_reflex_ril("«click!e24»").unwrap();
        assert!(validate_reflex_decision(&click_notif, "click notifications", true, &yt).is_ok());

        let scroll = parse_reflex_ril("«scroll!down,5»").unwrap();
        assert!(validate_reflex_decision(&scroll, "scroll down", true, &yt).is_ok());

        let open_reddit = parse_reflex_ril("«open!\"https://www.reddit.com\"»").unwrap();
        assert!(validate_reflex_decision(&open_reddit, "open reddit and", false, &yt).is_ok());

        let search = parse_reflex_ril("«click!e20>type!\"mrbeast\">key!return»").unwrap();
        assert!(validate_reflex_decision(&search, "search mrbeast", true, &yt).is_ok());
    }

    #[test]
    fn validates_dive_vision_annotate_and_blocks_highlight_clicks() {
        use buadive_providers::scale_normalized_vision_decision;

        let yt = youtube_snap();
        // DOM mode: annotate!e24 allowed for highlight goal; click!e24 BLOCKED for highlight goal!
        let ann_dom = parse_reflex_ril("«annotate!e24»").unwrap();
        assert!(validate_reflex_decision(&ann_dom, "highlight notifications", true, &yt).is_ok());
        let click_dom = parse_reflex_ril("«click!e24»").unwrap();
        assert!(validate_reflex_decision(&click_dom, "highlight notifications", true, &yt).is_err());

        // Vision mode (0..1000 -> desktop rect): safe non-destructive highlights inside rect pass;
        // raw blind clicks escalate to Cloud LLM until v2 vision grounding >=80%.
        let rect = (100, 50, 1100, 850);
        let mut vis_click = parse_reflex_ril("«click!500,500»").unwrap();
        scale_normalized_vision_decision(&mut vis_click, rect);
        assert!(validate_vision_reflex_decision(&vis_click, "click play button", true, rect).is_err());
        assert!(validate_vision_reflex_decision(&vis_click, "highlight the star count", true, rect).is_err());

        let mut vis_ann = parse_reflex_ril("«annotate!740,195»").unwrap();
        scale_normalized_vision_decision(&mut vis_ann, rect);
        assert!(validate_vision_reflex_decision(&vis_ann, "highlight how many stars it has", true, rect).is_ok());

        let oob_ann = parse_reflex_ril("«annotate!5,5»").unwrap();
        assert!(validate_vision_reflex_decision(&oob_ann, "highlight stars", true, rect).is_err());

        // UIA-blind detection on empty canvas/game window vs rich browser window.
        let blind = UiSnapshot::default();
        assert!(is_uia_blind_window(&blind));
        assert!(!is_uia_blind_window(&yt));

        // Regression tests from live Gemini Helium voice trace (Steps 13, 17, 40-42, 87):
        // 1. Noisy partial speech and "how many" count queries bypass Local Reflex immediately!
        assert!(should_attempt_local_reflex("Uh, can you highlight where can I see?", false, &yt, 0).is_err());
        assert!(should_attempt_local_reflex("Uh, can you go to this channel's Creator Studio?", false, &yt, 0).is_err());
        assert!(should_attempt_local_reflex("Uh, can you highlight how many forks it has?", true, &yt, 0).is_err());
        // 2. Partial annotate_screen or zero-overlap annotate_screen ("e24 Notifications" for "where can I see?") MUST be rejected!
        assert!(validate_reflex_decision(&ann_dom, "highlight notifications", false, &yt).is_err());
        assert!(validate_reflex_decision(&ann_dom, "highlight where can I see?", true, &yt).is_err());
        // 3. Wrong-TLD open_url ("huggingface.com") and open_url when user asked for a "tab" MUST be rejected!
        let bad_hf = parse_reflex_ril("«open!\"https://huggingface.com\"»").unwrap();
        assert!(validate_reflex_decision(&bad_hf, "open hugging face", true, &yt).is_err());
        let tab_open = parse_reflex_ril("«open!\"https://huggingface.co\"»").unwrap();
        assert!(validate_reflex_decision(&tab_open, "open the hugging face tab", true, &yt).is_err());
    }
}
