//! A single, verified game target can keep receiving independent contacts while
//! it responds. The planner still chooses the point and the harness owns consent.
use crate::ToolExecutor;
use buadive_uia::UiSnapshot;
use anyhow::{Result, ensure};
use buadive_core::{SteerEvent, SteerSignal, SteeringHub};
use serde_json::Value;
use std::time::{Duration, Instant};
use tokio::sync::broadcast::{Receiver, error::TryRecvError};

/// Deliberately match whole requests. A bounded request ("five times", "for
/// ten seconds"), quoted speech or a second clause must stay with the planner.
pub(crate) fn repeat_game_requested(goal: &str) -> bool {
    let lower = goal.trim().trim_end_matches(['.', '!', '?']).to_lowercase();
    let mut text = lower.split_whitespace().collect::<Vec<_>>().join(" ");
    for prefix in [
        "hey dive, ",
        "hey dive ",
        "dive, ",
        "dive ",
        "hey skydive, ",
        "skydive, ",
        "please ",
        "could you ",
        "can you ",
        "go ",
    ] {
        if let Some(tail) = text.strip_prefix(prefix) {
            text = tail.to_owned();
        }
    }
    let text = text.trim_end_matches(" please");
    if matches!(
        text,
        "use an auto-clicker on the cookie"
            | "use an autoclicker on the cookie"
            | "use an auto clicker on the cookie"
            | "use the auto clicker on the big cookie"
            | "play cookie clicker on another tab"
            | "play cookie clicker in a new tab"
    ) {
        return true;
    }
    let bare = [
        " until i say stop",
        " until i tell you to stop",
        " until i stop you",
        " until stopped",
        " as fast as you can",
        " as fast as possible",
        " repeatedly",
        " continuously",
        " nonstop",
    ]
    .into_iter()
    .find_map(|s| text.strip_suffix(s))
    .unwrap_or(text);
    if matches!(
        bare,
        "play cookie clicker"
            | "play some cookie clicker"
            | "play cookieclicker"
            | "keep playing cookie clicker"
            | "start playing cookie clicker"
            | "spil cookie clicker"
            | "spil lidt cookie clicker"
            | "bliv ved med at klikke på kagen"
    ) {
        return true;
    }
    let target = bare
        .strip_prefix("keep clicking ")
        .or_else(|| bare.strip_prefix("spam click "))
        .or_else(|| bare.strip_prefix("spam-click "))
        .or_else(|| bare.strip_prefix("auto click "))
        .or_else(|| bare.strip_prefix("autoclick "))
        .or_else(|| bare.strip_prefix("keep on clicking "))
        .or_else(|| {
            (text != bare)
                .then(|| bare.strip_prefix("click "))
                .flatten()
        });
    target.is_some_and(|s| {
        matches!(
            s.trim_start_matches("on "),
            "the cookie"
                | "the big cookie"
                | "the giant cookie"
                | "the cookie in cookie clicker"
                | "the big cookie in cookie clicker"
        )
    })
}

pub(crate) fn game_window(snap: &UiSnapshot) -> bool {
    let window = &snap.window;
    let Some((score, title)) = window.title.split_once(' ') else {
        return false;
    };
    let Some(suffix) = title
        .strip_prefix("cookies - Cookie Clicker")
        .or_else(|| title.strip_prefix("cookie - Cookie Clicker"))
    else {
        return false;
    };
    buadive_uia::is_browser_process(&window.process_name)
        && !score.is_empty()
        && score.bytes().all(|c| c.is_ascii_digit() || c == b',')
        && (suffix.is_empty() || suffix.starts_with(" — ") || suffix.starts_with(" - "))
}

pub(crate) fn repeat_game_target(args: &Value, snap: &UiSnapshot) -> bool {
    game_window(snap) && game_point(args, snap).is_ok()
}

fn game_point(args: &Value, snap: &UiSnapshot) -> Result<(i32, i32)> {
    let window = &snap.window;
    ensure!(
        window.hwnd != 0
            && window.is_foreground
            && !window.is_minimized
            && !snap.is_excluded_window
            && !window.rect.is_empty(),
        "Game window is unavailable"
    );
    ensure!(
        args.as_object()
            .is_some_and(|o| o.iter().all(|(k, v)| match k.as_str() {
                "x" | "y" => v.is_i64(),
                "right" | "double" => v == false,
                _ => false,
            })),
        "Repeat needs a single visible game point"
    );
    let coord = |v: &Value| v.as_i64().and_then(|n| i32::try_from(n).ok());
    let (Some(x), Some(y)) = (coord(&args["x"]), coord(&args["y"])) else {
        anyhow::bail!("Missing game coordinates")
    };
    let r = window.rect;
    ensure!(
        r.contains_point(x, y)
            && (r.width() / 12..r.width() / 4).contains(&(x - r.left))
            && (r.height() / 4..r.height() * 3 / 4).contains(&(y - r.top)),
        "Point outside game playfield"
    );
    // Never turn a cookie banner, overlay, shop button or password field into
    // a repeat target. The visual path is only for an otherwise blank canvas.
    ensure!(
        !snap.nodes.iter().any(|n| n.dialog_title.is_some()
            || n.layer.is_some()
            || (n.rect.contains_point(x, y) && (n.is_protected || n.is_interactive()))),
        "A control or dialog is covering the playfield"
    );
    Ok((x, y))
}

/// Check for a textured golden-brown disk with a cooler surround. Validate the
/// whole patch on every contact, allowing particles, glow and click animation.
fn cookie_patch(bgra: &[u8]) -> bool {
    if bgra.len() != 144 * 144 * 4 {
        return false;
    }
    let (mut center, mut warm, mut dark, mut light, mut outer, mut blue) = (0, 0, 0, 0, 0, 0);
    for (i, p) in bgra.chunks_exact(4).enumerate() {
        let d2 = (i as i32 % 144 - 72).pow(2) + (i as i32 / 144 - 72).pow(2);
        let (b, g, r) = (i32::from(p[0]), i32::from(p[1]), i32::from(p[2]));
        if d2 <= 31 * 31 {
            center += 1;
            if r > g + 14 && g > b + 8 {
                warm += 1;
                if r > 154 {
                    light += 1;
                }
            }
            if r < 130 && g < 95 && b < 80 && r > b + 10 {
                dark += 1;
            }
        } else if d2 >= 65 * 65 {
            outer += 1;
            if b > r + 18 && b > g {
                blue += 1;
            }
        }
    }
    warm * 2 > center && light * 4 > center && dark * 40 > center && blue * 10 > outer
}

/// The title updates less often than clicks arrive. Start with one probe, then
/// increase the burst on confirmed score updates. Never spend the next burst on
/// an unchanged title. Slow or missed contacts reduce the next burst.
#[derive(Default)]
struct Pace {
    seen: Option<(u64, Instant)>,
    burst: usize,
    left: usize,
}

#[derive(Debug, PartialEq, Eq)]
enum Decision {
    Tap,
    Wait,
    Stalled,
}

impl Pace {
    fn permit(&mut self, score: u64, now: Instant) -> Result<Decision> {
        if let Some((last, since)) = self.seen {
            let elapsed = now.duration_since(since);
            ensure!(score >= last, "Game score dropped or tab changed");
            if score == last && elapsed >= Duration::from_secs(3) {
                return Ok(Decision::Stalled);
            }
            let delayed = elapsed >= Duration::from_millis(1500);
            if score == last {
                if self.left == 0 || delayed {
                    return Ok(Decision::Wait);
                }
                self.left -= 1;
                return Ok(Decision::Tap);
            }
            let sent = self.burst - self.left;
            self.burst = if delayed {
                1
            } else if score - last < (sent as u64).div_ceil(2) {
                // The score can increase from passive gameplay. A small gain
                // despite many taps is not a reason to accelerate.
                (sent / 2).max(1)
            } else {
                (self.burst * 2).min(64)
            };
        } else {
            self.burst = 1;
        }
        self.seen = Some((score, now));
        self.left = self.burst - 1;
        Ok(Decision::Tap)
    }
}

struct Interrupt {
    events: Receiver<SteerEvent>,
    epoch: u64,
    intent: u64,
}

impl Interrupt {
    fn new(hub: &SteeringHub) -> Self {
        Self {
            events: hub.subscribe(),
            epoch: hub.cancel_epoch(),
            intent: hub.intent_generation(),
        }
    }

    fn check(&mut self, hub: &SteeringHub) -> Result<()> {
        ensure!(
            !hub.is_cancelled()
                && !hub.is_paused()
                && self.epoch == hub.cancel_epoch()
                && self.intent == hub.intent_generation(),
            "Game taps interrupted"
        );
        loop {
            match self.events.try_recv() {
                Ok(e)
                    if matches!(e.signal, SteerSignal::Stop | SteerSignal::Hold)
                        || (e.is_user_intent()
                            && e.text_changed
                            && !matches!(
                                e.signal,
                                SteerSignal::PrepareSession | SteerSignal::UtteranceEnd
                            )) =>
                {
                    anyhow::bail!("Game taps interrupted by a new instruction");
                }
                Ok(_) => {}
                Err(TryRecvError::Empty) => return Ok(()),
                Err(_) => anyhow::bail!("Lost game steering updates"),
            }
        }
    }
}

impl ToolExecutor {
    /// Called only after normal approval and the harness's game origin check.
    /// None delegates unrelated clicks to ordinary dispatch. Never retry a failed
    /// game check as a plain coordinate click.
    pub(crate) async fn repeat_game_click(
        &self,
        goal: &str,
        args: &Value,
        last_snap: Option<&UiSnapshot>,
        hub: &SteeringHub,
    ) -> Option<Result<usize>> {
        let snap = last_snap?;
        if !repeat_game_requested(goal) || !repeat_game_target(args, snap) {
            return None;
        }
        Some(self.run_game_clicks(args, snap, hub).await)
    }

    async fn run_game_clicks(
        &self,
        args: &Value,
        snap: &UiSnapshot,
        hub: &SteeringHub,
    ) -> Result<usize> {
        let mut interrupt = Interrupt::new(hub);
        let (x, y) = game_point(args, snap)?;
        ensure!(
            matches!(
                self.approval_label("click", args, Some(snap)).as_deref(),
                None | Some("unlabeled control")
            ),
            "Cannot repeat a consequential action"
        );
        let mut address = String::new();
        let mut pace = Pace::default();
        let mut count = 0usize;
        loop {
            interrupt.check(hub)?;
            let mut stalled = false;
            let tap = buadive_cursor::input::independent_score_tap(
                &snap.window,
                x,
                y,
                &address,
                pace.seen
                    .and_then(|(score, _)| (pace.left == 0).then_some(score)),
                |score, pixels| {
                    let allow = pace.permit(score, Instant::now())?;
                    interrupt.check(hub)?;
                    if allow == Decision::Tap {
                        ensure!(cookie_patch(pixels), "Game target changed or obscured");
                    }
                    stalled = allow == Decision::Stalled;
                    Ok(allow == Decision::Tap)
                },
            );
            let (pinned, sent) = tokio::select! {
                biased;
                _ = hub.cancelled() => anyhow::bail!("Game taps cancelled"),
                outcome = tap => outcome?,
            };
            address = pinned;
            if stalled {
                ensure!(count > 1, "Game did not acknowledge the first tap");
                return Ok(count);
            }
            if sent {
                count += 1;
            } else {
                // Back off only when waiting for the game to acknowledge a burst.
                tokio::time::sleep(Duration::from_millis(40)).await;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_uia::{Rect, UiNode, WindowInfo};
    use serde_json::json;

    fn game() -> UiSnapshot {
        UiSnapshot {
            window: WindowInfo {
                title: "0 cookies - Cookie Clicker — Zen Browser".into(),
                process_name: "zen".into(),
                hwnd: -1234,
                is_foreground: true,
                rect: Rect {
                    left: 21,
                    top: 71,
                    right: 2559,
                    bottom: 1059,
                },
                ..Default::default()
            },
            ..Default::default()
        }
    }

    #[test]
    fn only_a_direct_unbounded_request_can_start_repeating() {
        for text in [
            "Go play some cookie clicker.",
            "Use an auto-clicker on the cookie.",
            "Play Cookie Clicker on another tab.",
            "Hey Dive, spam click the big cookie.",
            "Play Cookie Clicker!",
            "Keep clicking the big cookie",
            "Click the cookie until I say stop.",
            "Please click the cookie as fast as you can",
        ] {
            assert!(repeat_game_requested(text), "{text}");
        }
        for text in [
            "Click the cookie",
            "Spam click the cookie for 10 seconds",
            "Use an auto-clicker on the cookie five times",
            "Do not play Cookie Clicker",
            "I said play some cookie clicker",
            "Keep clicking the big cookie ten times",
            "Play cookie clicker for 2 minutes",
            "Play cookie clicker and buy a grandma",
            "Click accept cookies repeatedly",
            "Click the cookie 5 times",
            "Click until I say stop",
            "Keep clicking the cookie at 2 clicks a second",
        ] {
            assert!(!repeat_game_requested(text), "{text}");
        }
    }

    #[test]
    fn only_one_unobstructed_playfield_point_is_eligible() {
        let mut s = game();
        let click = json!({"x":407,"y":488});
        assert!(repeat_game_target(&click, &s));
        assert_eq!(game_point(&click, &s).unwrap(), (407, 488));
        for other in [
            json!({"x":2330,"y":474}),
            json!({"x":407,"y":988}),
            json!({"x":407,"y":488,"id":"e7"}),
            json!({"x":407,"y":488,"double":true}),
        ] {
            assert!(game_point(&other, &s).is_err());
        }
        s.window.is_foreground = false;
        assert!(game_point(&click, &s).is_err());
        s.window.is_foreground = true;
        s.nodes.push(UiNode {
            role: "btn".into(),
            name: "Accept cookies".into(),
            is_enabled: true,
            rect: s.window.rect,
            ..Default::default()
        });
        assert!(game_point(&click, &s).is_err());
        s.window.title = "Cookie Clicker store — Zen Browser".into();
        assert!(!game_window(&s));
        s.window.title = "2 cookies - Cookie Clicker — Zen Browser".into();
        s.window.process_name = "editor".into();
        assert!(!game_window(&s));
    }

    #[test]
    fn local_patch_needs_texture_and_silhouette() {
        let mut patch = vec![0u8; 144 * 144 * 4];
        assert!(!cookie_patch(&patch));
        for (i, p) in patch.chunks_exact_mut(4).enumerate() {
            let d2 = (i as i32 % 144 - 72).pow(2) + (i as i32 / 144 - 72).pow(2);
            p.copy_from_slice(if d2 > 51 * 51 {
                &[161, 94, 46, 255]
            } else if (i / 144 / 8 + i % 144 / 8) % 6 == 0 {
                &[24, 37, 77, 255]
            } else {
                &[58, 116, 203, 255]
            });
        }
        assert!(cookie_patch(&patch));
        for p in patch.chunks_exact_mut(4) {
            p.copy_from_slice(&[58, 116, 203, 255]);
        }
        assert!(!cookie_patch(&patch));
    }

    #[test]
    fn adapts_to_progress_waits_on_misses_and_never_blindly_repeats() {
        use Decision::*;
        let mut pace = Pace::default();
        let t = Instant::now();
        let mut decide = |n, ms| pace.permit(n, t + Duration::from_millis(ms));
        assert_eq!(decide(0, 0).unwrap(), Tap);
        assert_eq!(decide(0, 300).unwrap(), Wait);
        assert_eq!(decide(1, 600).unwrap(), Tap);
        assert_eq!(decide(1, 650).unwrap(), Tap);
        assert_eq!(decide(1, 700).unwrap(), Wait);
        assert_eq!(decide(3, 1200).unwrap(), Tap);
        assert_eq!(decide(3, 1300).unwrap(), Tap);
        assert_eq!(decide(3, 1400).unwrap(), Tap);
        assert_eq!(decide(3, 2800).unwrap(), Wait);
        assert_eq!(decide(4, 3000).unwrap(), Tap);
        assert_eq!(decide(4, 3100).unwrap(), Wait);
        assert_eq!(decide(4, 3200).unwrap(), Wait);
        assert!(decide(1, 3300).is_err());
        assert_eq!(decide(4, 6200).unwrap(), Stalled);
    }

    #[test]
    fn score_update_at_the_deadline_restarts_cautiously() {
        let mut pace = Pace::default();
        let t = Instant::now();
        pace.permit(2, t).unwrap();
        assert_eq!(
            pace.permit(3, t + Duration::from_secs(3)).unwrap(),
            Decision::Tap
        );
        assert_eq!(pace.burst, 1);
    }

    #[test]
    fn weak_response_reduces_the_next_burst() {
        let mut pace = Pace::default();
        let t = Instant::now();
        for n in [0, 1, 1, 3, 3, 3, 3] {
            assert_eq!(pace.permit(n, t).unwrap(), Decision::Tap);
        }
        assert_eq!(pace.burst, 4);
        assert_eq!(pace.permit(4, t).unwrap(), Decision::Tap);
        assert_eq!(pace.burst, 2);
    }

    #[test]
    fn no_fixed_session_cutoff_while_receiving_score_updates() {
        let mut pace = Pace::default();
        let t = Instant::now();
        for n in 0..5000 {
            assert_eq!(
                pace.permit(n, t + Duration::from_millis(n * 300)).unwrap(),
                Decision::Tap
            );
        }
    }

    #[test]
    fn stop_pause_revisions_and_followups_interrupt_even_between_prepare_and_commit() {
        let hub = SteeringHub::new();
        let mut normal = hub.subscribe();
        let mut watch = Interrupt::new(&hub);
        hub.send(SteerEvent::dom_change("score"));
        assert!(watch.check(&hub).is_ok());
        hub.send(SteerEvent::voice_final("wait, go back", 3));
        assert!(watch.check(&hub).is_err());
        normal.try_recv().unwrap();
        assert_eq!(normal.try_recv().unwrap().text, "wait, go back");
        let mut watch = Interrupt::new(&hub);
        hub.request_cancel();
        hub.reset_for_run();
        assert!(watch.check(&hub).is_err());
        let mut watch = Interrupt::new(&hub);
        hub.bump_intent_generation();
        assert!(watch.check(&hub).is_err());
        let mut watch = Interrupt::new(&hub);
        hub.set_paused(true);
        assert!(watch.check(&hub).is_err());
    }
}
