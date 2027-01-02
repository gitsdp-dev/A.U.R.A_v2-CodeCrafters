//! Closed-loop input for a focused browser game. No planner text is interpreted as input.
use crate::{
    executor::ToolExecutor,
    gate::{ActionKey, DispatchCheck, ExecutionGate, GateVerdict, WindowBinding},
    linux_blocks::{Controller, Step},
};
use anyhow::{Result, ensure};
use buadive_core::{AppConfig, SteerEvent, SteerSource, SteeringHub};
use buadive_cursor::{ScreenResolution, ScreenshotScope, capture_raw_bgra_frame};
use buadive_uia::{UiSnapshot, WindowInfo};
use std::time::{Duration, Instant};

pub fn blocks_requested(input: &SteerEvent) -> bool {
    if !input.is_final
        || !matches!(
            input.source,
            SteerSource::TextFinal | SteerSource::VoiceFinal
        )
    {
        return false;
    }
    let text = input
        .text
        .trim()
        .trim_end_matches(['.', '!', '?'])
        .to_lowercase();
    let mut goal = text.trim();
    for prefix in [
        "hey dive, ",
        "hey dive ",
        "dive, ",
        "dive ",
        "hey skydive, ",
        "skydive, ",
        "hey skydive ",
        "skydive ",
        "please ",
        "could you ",
        "can you ",
        "go ",
        "keep ",
    ] {
        goal = goal.strip_prefix(prefix).unwrap_or(goal);
    }
    for suffix in [
        " please",
        " until i say stop",
        " until i tell you to stop",
        " until stopped",
        " as fast as possible",
        " for me",
    ] {
        goal = goal.strip_suffix(suffix).unwrap_or(goal);
    }
    // Speech recognition occasionally hears "Tetros". This only enables
    // controls when both the real game title and a moving board agree.
    let corrected;
    if input.source == SteerSource::VoiceFinal
        && let Some(prefix) = goal.strip_suffix(" tetros")
    {
        corrected = format!("{prefix} tetris");
        goal = &corrected;
    }
    matches!(
        goal,
        "play tetris"
            | "play some tetris"
            | "play a game of tetris"
            | "play tetrio"
            | "play tetr.io"
            | "playing tetris"
            | "play this game of tetris"
            | "start playing tetris"
            | "spil tetris"
            | "spil lidt tetris"
            | "spil noget tetris"
            | "spil videre på tetris"
    )
}

pub fn eligible(snap: &UiSnapshot, cfg: &AppConfig) -> bool {
    let win = &snap.window;
    win.is_foreground
        && !win.is_minimized
        && win.hwnd != 0
        && !win.rect.is_empty()
        && !snap.is_excluded_window
        && !cfg.is_app_excluded(&win.process_name, &win.title)
        && !buadive_uia::is_self_window(win)
        && buadive_uia::is_browser_process(&win.process_name)
        && win
            .title
            .to_lowercase()
            .split(|c: char| !c.is_alphanumeric())
            .any(|x| matches!(x, "tetris" | "tetrio"))
        && !snap.nodes.iter().any(|n| {
            n.dialog_title.is_some()
                || n.layer.is_some()
                || n.has_focus
                    && (n.is_protected || matches!(n.role.as_str(), "edit" | "combo" | "password"))
        })
}

pub fn same_window(expected: &WindowInfo, actual: &WindowInfo) -> bool {
    actual.is_foreground
        && !actual.is_minimized
        && actual.hwnd == expected.hwnd
        && actual.title == expected.title
        && actual.rect == expected.rect
        && actual.process_name == expected.process_name
}

pub fn track_origin(
    opened: &mut bool,
    tool: &str,
    args: &serde_json::Value,
    opened_fallback: bool,
) {
    match tool {
        "switch_tab" if opened_fallback => {
            *opened = args["fallback_url"].as_str().is_some_and(cookie_url)
        }
        "open_url" => *opened = args["url"].as_str().is_some_and(cookie_url),
        "open_app" | "open_path" | "focus_window" | "window_control" | "switch_tab" | "hotkey" => {
            *opened = false
        }
        _ => {}
    }
}

pub async fn next_instruction(
    rx: &mut tokio::sync::broadcast::Receiver<SteerEvent>,
) -> Option<SteerEvent> {
    use buadive_core::SteerSignal;
    loop {
        match rx.recv().await {
            Ok(ev)
                if ev.is_user_intent()
                    && ev.text_changed
                    && !matches!(
                        ev.signal,
                        SteerSignal::PrepareSession | SteerSignal::UtteranceEnd
                    ) =>
            {
                return Some(ev);
            }
            Err(tokio::sync::broadcast::error::RecvError::Closed) => return None,
            _ => {}
        }
    }
}

pub fn cookie_url(url: &str) -> bool {
    matches!(
        url.trim().trim_end_matches('/'),
        "https://orteil.dashnet.org/cookieclicker"
    )
}

pub fn cookie_origin(snap: &UiSnapshot, opened: bool) -> bool {
    let mut docs = snap
        .nodes
        .iter()
        .filter(|n| n.role == "doc")
        .filter_map(|n| n.value.as_deref())
        .filter(|s| *s == "about:other" || s.starts_with("https://") || s.starts_with("http://"))
        .peekable();
    if docs.peek().is_some() {
        docs.all(cookie_url)
    } else {
        opened
    }
}

// A frame is useful only while the same playfield is foreground. The blocking
// worker can finish after cancellation, but is incapable of sending input.
async fn observe(win: &WindowInfo, mut controller: Controller) -> Result<(Controller, Step)> {
    let expected = win.clone();
    tokio::task::spawn_blocking(move || {
        ensure!(
            buadive_uia::foreground_window().is_some_and(|w| same_window(&expected, &w)),
            "Game lost focus"
        );
        let r = expected.rect;
        let frame = capture_raw_bgra_frame(
            ScreenResolution::P720,
            ScreenshotScope::Region {
                left: r.left,
                top: r.top,
                width: r.width(),
                height: r.height(),
            },
        )?;
        let step = controller.observe(&frame);
        Ok((controller, step))
    })
    .await?
}

/// Let the selected planner handle menus and unrecognized boards. While a board
/// is tracked, never make a second move until the game acknowledges the first.
pub async fn play(
    executor: &ToolExecutor,
    hub: &SteeringHub,
    cfg: &AppConfig,
    snap: &UiSnapshot,
    ready: bool,
    gate: &mut ExecutionGate,
    run_id: &str,
    on_first_move: impl FnOnce(),
) -> Result<usize> {
    if !ready || !eligible(snap, cfg) {
        return Ok(0);
    }
    let mut notify = Some(on_first_move);
    let intent = hub.intent_generation();
    let epoch = hub.cancel_epoch();
    let window = &snap.window;
    let bound = WindowBinding {
        hwnd: window.hwnd,
        process_name: window.process_name.clone(),
        title: window.title.clone(),
    };
    let mut controller = Controller::default();
    let mut last_input = Instant::now();
    let mut count = 0;
    let mut misses = 0;
    if let Some(cursor) = &executor.cursor {
        cursor.hide();
    }
    while last_input.elapsed() < Duration::from_secs(2) {
        ensure!(
            !hub.is_cancelled()
                && !hub.is_paused()
                && hub.intent_generation() == intent
                && hub.cancel_epoch() == epoch,
            "Game interrupted"
        );
        let (next, step) = observe(window, controller).await?;
        controller = next;
        if step != Step::Missing {
            misses = 0;
        }
        match step {
            Step::Missing => {
                // Spawn and clear animations can hide the piece for a few frames.
                misses += 1;
                if misses >= if count == 0 { 2 } else { 5 } {
                    return Ok(count);
                }
                tokio::time::sleep(Duration::from_millis(24)).await;
            }
            Step::Waiting => tokio::time::sleep(Duration::from_millis(12)).await,
            Step::Keys(keys) => {
                gate.note_dom_refreshed();
                let revision = gate.next_plan_revision();
                for (i, key) in keys.into_iter().enumerate() {
                    let live = executor.uia.foreground_window_info().await?;
                    ensure!(
                        same_window(window, &live)
                            && buadive_cursor::confirm_dialog_hwnd() == 0
                            && !hub.is_cancelled()
                            && !hub.is_paused()
                            && hub.intent_generation() == intent,
                        "Game focus or request changed"
                    );
                    let args = serde_json::json!({"keys":key});
                    let actual = WindowBinding {
                        hwnd: live.hwnd,
                        process_name: live.process_name,
                        title: live.title,
                    };
                    ensure!(
                        matches!(key, "left" | "right" | "up" | "space")
                            && executor
                                .approval_label("hotkey", &args, Some(snap))
                                .is_none()
                            && gate.check_and_commit(&DispatchCheck {
                                key: ActionKey {
                                    run_id: run_id.into(),
                                    plan_revision: revision,
                                    seq: i as u64 + 1
                                },
                                action_cancel_generation: epoch,
                                current_cancel_generation: hub.cancel_epoch(),
                                action_dom_generation: gate.dom_generation(),
                                provider_ready: ready,
                                tool: "hotkey",
                                args: &args,
                                bound_window: Some(&bound),
                                current_window: Some(&actual),
                                consequential_authorized: false,
                            }) == GateVerdict::Allow,
                        "Game action blocked"
                    );
                    if let Some(f) = notify.take() {
                        f();
                    }
                    let action = executor
                        .execute_batch_step(
                            "hotkey",
                            &args,
                            Some(snap),
                            cfg,
                            false,
                            Some(hub.clone()),
                            true,
                            true,
                        )
                        .await?;
                    ensure!(!action.aborted_by_user, "Game interrupted");
                    count += 1;
                    last_input = Instant::now();
                }
                tokio::time::sleep(Duration::from_millis(8)).await;
            }
        }
    }
    Ok(count)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_a_full_play_request_enables_autonomous_moves() {
        for s in [
            "Go play some Tetris.",
            "Hey Dive, play some Tetros.",
            "play tetris until I say stop",
            "Spil Tetris",
        ] {
            assert!(blocks_requested(&SteerEvent::voice_final(s, 4)));
            assert!(!blocks_requested(&SteerEvent::voice_partial(s, s, 4)));
        }
        for s in [
            "don't play tetris",
            "show how to play tetris",
            "open tetris",
            "play tetris then go back",
            "play tetris for 3 seconds",
            "what was it doing in tetris",
        ] {
            assert!(!blocks_requested(&SteerEvent::text_final(s, 4)));
        }
    }
    #[test]
    fn current_document_overrides_navigation_history() {
        let mut snap = UiSnapshot::default();
        let mut opened = false;
        assert!(!cookie_origin(&snap, opened));
        let url = "https://orteil.dashnet.org/cookieclicker/";
        track_origin(
            &mut opened,
            "open_url",
            &serde_json::json!({"url":url}),
            false,
        );
        assert!(cookie_origin(&snap, opened));
        snap.nodes.push(buadive_uia::UiNode {
            role: "doc".into(),
            value: Some("about:other".into()),
            ..Default::default()
        });
        assert!(!cookie_origin(&snap, opened));
        track_origin(&mut opened, "switch_tab", &serde_json::json!({}), false);
        snap.nodes[0].value = Some(url.into());
        assert!(cookie_origin(&snap, opened));
        snap.nodes.clear();
        assert!(!cookie_origin(&snap, opened));
        let args = serde_json::json!({"fallback_url":url});
        track_origin(&mut opened, "switch_tab", &args, false);
        assert!(!opened);
        track_origin(&mut opened, "switch_tab", &args, true);
        assert!(opened);
    }

    #[test]
    fn reject_lookalike_cookie_origins() {
        assert!(cookie_url("https://orteil.dashnet.org/cookieclicker/"));
        for url in [
            "https://example.org/cookieclicker/",
            "http://orteil.dashnet.org/cookieclicker/",
            "https://orteil.dashnet.org/cookieclicker/phishing",
            "https://orteil.dashnet.org.example/cookieclicker/",
        ] {
            assert!(!cookie_url(url));
        }
    }
}
