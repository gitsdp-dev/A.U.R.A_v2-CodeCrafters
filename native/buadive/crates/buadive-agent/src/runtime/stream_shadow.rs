//! Shadow-mode runtime for Dive-Vision's two-frame stream reflex (`infer_stream_ril`).
//!
//! The stream model compares two timestamped frames and predicts what a fast reflex *would* do.
//! In shadow mode that prediction is only **logged** (never executed), together with everything
//! needed to judge it later: frame age, window identity, queue time, predicted action, veto reason
//! and the visible effect observed on the next sampled frame.
//!
//! General safety rules (no site/task selectors):
//! * A frame pair is rejected when its frames belong to different windows/routes, when the goal
//!   changed between them, when they are too far apart, or when the newest frame is stale.
//! * A "pending" observation (nothing to do *yet*) is a different outcome from a speech no-op.
//! * A stream prediction alone can never authorize an irreversible action, and in shadow mode it
//!   never authorizes anything.

use buadive_providers::{ReflexDecision, StreamedAction};
use serde::Serialize;
use std::collections::VecDeque;
use std::io::Write;
use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

/// Maximum spacing between the two frames of a pair.
pub const MAX_PAIR_GAP: Duration = Duration::from_millis(1200);
/// Maximum age of the newest frame when inference starts.
pub const MAX_FRAME_AGE: Duration = Duration::from_millis(1500);

/// `BUADIVE_STREAM_SHADOW=1` turns the shadow runtime on (off by default: it costs one extra
/// local inference per sampled pair on the single-slot server).
pub fn shadow_enabled() -> bool {
    std::env::var("BUADIVE_STREAM_SHADOW")
        .map(|v| matches!(v.trim(), "1" | "true" | "on" | "yes"))
        .unwrap_or(false)
}

#[derive(Debug, Clone)]
pub struct ShotFrame {
    pub b64: String,
    pub captured_at: Instant,
    pub hwnd: isize,
    pub title: String,
    /// Goal/focus epoch at capture time (see `ObservationRing::epoch`).
    pub epoch: u64,
    pub rect: (i32, i32, i32, i32),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum PairVeto {
    WindowChanged,
    RouteChanged,
    GoalChanged,
    PairGapTooLong,
    StaleFrame,
    OutOfOrder,
}

impl PairVeto {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::WindowChanged => "window_changed",
            Self::RouteChanged => "route_changed",
            Self::GoalChanged => "goal_changed",
            Self::PairGapTooLong => "pair_gap_too_long",
            Self::StaleFrame => "stale_frame",
            Self::OutOfOrder => "out_of_order",
        }
    }
}

/// Decides whether two frames may be fed to the stream model.
pub fn gate_pair(
    prev: &ShotFrame,
    curr: &ShotFrame,
    now: Instant,
    current_epoch: u64,
    current_hwnd: isize,
) -> Result<(), PairVeto> {
    if curr.captured_at < prev.captured_at {
        return Err(PairVeto::OutOfOrder);
    }
    if prev.epoch != curr.epoch || curr.epoch != current_epoch {
        return Err(PairVeto::GoalChanged);
    }
    if prev.hwnd != curr.hwnd || (current_hwnd != 0 && curr.hwnd != 0 && curr.hwnd != current_hwnd) {
        return Err(PairVeto::WindowChanged);
    }
    if prev.title != curr.title {
        return Err(PairVeto::RouteChanged);
    }
    if curr.captured_at.duration_since(prev.captured_at) > MAX_PAIR_GAP {
        return Err(PairVeto::PairGapTooLong);
    }
    if now.saturating_duration_since(curr.captured_at) > MAX_FRAME_AGE {
        return Err(PairVeto::StaleFrame);
    }
    Ok(())
}

/// What the stream model predicted. `Pending` (a live condition is not yet observed, keep
/// watching) is deliberately separate from `SpeechNoop` (an aside / incomplete utterance).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Prediction {
    Action { tools: Vec<String>, reversible: bool },
    Pending,
    SpeechNoop,
    Stop,
    Done,
    NeedsConfirm { tool: String },
    NeedsVisual,
    Escalate,
}

fn action_is_reversible(a: &StreamedAction) -> bool {
    !a.is_consequential
        && !buadive_providers::is_consequential_step(&a.step.tool, &a.step.args)
        && !irreversible_key(&a.step.tool, &a.step.args)
}

/// Keys/typing that commit state (submit, delete, close) even when the label looks harmless.
fn irreversible_key(tool: &str, args: &serde_json::Value) -> bool {
    match tool {
        "hotkey" | "press" | "key" => {
            let keys = args.get("keys").and_then(|v| v.as_str()).unwrap_or("").to_ascii_lowercase();
            matches!(
                keys.as_str(),
                "enter" | "return" | "delete" | "ctrl+w" | "alt+f4" | "ctrl+enter" | "ctrl+s" | "ctrl+shift+delete"
            )
        }
        "type_text" => args.get("press_enter").and_then(|v| v.as_bool()).unwrap_or(false),
        _ => false,
    }
}

pub fn classify(decision: &ReflexDecision) -> Prediction {
    match decision {
        ReflexDecision::Actions { steps, .. } => Prediction::Action {
            tools: steps.iter().map(|s| s.step.tool.clone()).collect(),
            reversible: steps.iter().all(action_is_reversible),
        },
        // No new event observed on the frame pair: keep watching.
        ReflexDecision::Noop => Prediction::Pending,
        // A stream has no speech: this output is a protocol mismatch, tracked separately.
        ReflexDecision::WaitSpeech => Prediction::SpeechNoop,
        ReflexDecision::Stop => Prediction::Stop,
        ReflexDecision::Confirm(a) => Prediction::NeedsConfirm { tool: a.step.tool.clone() },
        ReflexDecision::FindVisual(_) => Prediction::NeedsVisual,
        ReflexDecision::Escalate { .. } => Prediction::Escalate,
        ReflexDecision::Done(_) => Prediction::Done,
    }
}

/// Why a prediction was not allowed to act. `None` never occurs in shadow mode.
pub fn veto_reason(pred: &Prediction, shadow: bool) -> Option<&'static str> {
    match pred {
        Prediction::Action { reversible: false, .. } => Some("irreversible_needs_planner"),
        Prediction::NeedsConfirm { .. } => Some("needs_user_confirmation"),
        Prediction::Done => Some("done_needs_verification"),
        Prediction::NeedsVisual | Prediction::Escalate => Some("deferred_to_planner"),
        Prediction::SpeechNoop => Some("speech_noop_not_a_stream_signal"),
        Prediction::Pending => Some("pending_observation"),
        Prediction::Stop => Some("stop_needs_user"),
        Prediction::Action { reversible: true, .. } if shadow => Some("shadow_mode"),
        Prediction::Action { .. } => None,
    }
}

/// A stream prediction alone may only authorize a *reversible* action, and never in shadow mode.
pub fn may_authorize(pred: &Prediction, shadow: bool) -> bool {
    veto_reason(pred, shadow).is_none()
}

#[derive(Debug, Clone, Serialize)]
pub struct ShadowRecord {
    pub unix_ms: u64,
    pub frame_age_ms: u64,
    pub pair_gap_ms: u64,
    pub window_hwnd: isize,
    pub window_title: String,
    pub queue_ms: u64,
    pub infer_ms: u64,
    pub raw_ril: String,
    pub prediction: Option<Prediction>,
    /// Pair rejection (`stale_frame`, ...) or prediction veto (`shadow_mode`, ...).
    pub veto: Option<String>,
    pub authorized: bool,
    /// Pixel change observed on the next sampled frame after this prediction.
    pub visible_effect: Option<String>,
}

fn unix_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn log_path() -> PathBuf {
    let base = std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    base.join("BUADive-Computer").join("logs").join("stream-shadow.jsonl")
}

fn recent() -> &'static Mutex<VecDeque<ShadowRecord>> {
    static RECENT: OnceLock<Mutex<VecDeque<ShadowRecord>>> = OnceLock::new();
    RECENT.get_or_init(|| Mutex::new(VecDeque::new()))
}

/// Most recent shadow records (newest last) for the observability UI and tests.
pub fn recent_records() -> Vec<ShadowRecord> {
    recent().lock().map(|g| g.iter().cloned().collect()).unwrap_or_default()
}

pub fn commit(rec: ShadowRecord) {
    if let Ok(line) = serde_json::to_string(&rec) {
        let path = log_path();
        if let Some(dir) = path.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
            let _ = writeln!(f, "{line}");
        }
    }
    tracing::info!(
        frame_age_ms = rec.frame_age_ms,
        queue_ms = rec.queue_ms,
        infer_ms = rec.infer_ms,
        veto = rec.veto.as_deref().unwrap_or(""),
        raw = %rec.raw_ril,
        effect = rec.visible_effect.as_deref().unwrap_or(""),
        "stream shadow"
    );
    if let Ok(mut g) = recent().lock() {
        g.push_back(rec);
        while g.len() > 200 {
            g.pop_front();
        }
    }
}

/// Runs shadow inference on a timestamped pair and returns the record (not yet committed; the
/// caller attaches `visible_effect` from the next frame, then calls `commit`).
pub async fn run_pair(
    prev: &ShotFrame,
    curr: &ShotFrame,
    goal: &str,
    current_epoch: u64,
    current_hwnd: isize,
) -> ShadowRecord {
    let call_started = Instant::now();
    let base = ShadowRecord {
        unix_ms: unix_ms(),
        frame_age_ms: call_started.saturating_duration_since(curr.captured_at).as_millis() as u64,
        pair_gap_ms: curr.captured_at.saturating_duration_since(prev.captured_at).as_millis() as u64,
        window_hwnd: curr.hwnd,
        window_title: curr.title.chars().take(80).collect(),
        queue_ms: 0,
        infer_ms: 0,
        raw_ril: String::new(),
        prediction: None,
        veto: None,
        authorized: false,
        visible_effect: None,
    };
    if let Err(v) = gate_pair(prev, curr, call_started, current_epoch, current_hwnd) {
        return ShadowRecord { veto: Some(v.as_str().into()), ..base };
    }
    let reply = tokio::time::timeout(
        Duration::from_millis(4000),
        buadive_providers::shared_onejev().infer_stream_ril(goal, &prev.b64, &curr.b64, curr.rect),
    )
    .await;
    let total_ms = call_started.elapsed().as_millis() as u64;
    match reply {
        Ok(Ok(r)) => {
            let prediction = classify(&r.decision);
            // Re-check after inference: focus/goal may have changed while the model ran.
            let post = gate_pair(prev, curr, Instant::now(), current_epoch, current_hwnd);
            let veto = match post {
                Err(PairVeto::StaleFrame) => Some("stale_after_inference".to_string()),
                Err(v) => Some(v.as_str().to_string()),
                Ok(()) => veto_reason(&prediction, true).map(str::to_string),
            };
            ShadowRecord {
                queue_ms: total_ms.saturating_sub(r.elapsed_ms),
                infer_ms: r.elapsed_ms,
                raw_ril: r.raw_ril,
                prediction: Some(prediction),
                veto,
                ..base
            }
        }
        Ok(Err(e)) => ShadowRecord {
            queue_ms: total_ms,
            veto: Some(format!("inference_error: {e}")),
            ..base
        },
        Err(_) => ShadowRecord { queue_ms: total_ms, veto: Some("inference_timeout".into()), ..base },
    }
}

/// One-line description of pixel change between two luma frames.
pub fn describe_effect(delta: &buadive_cursor::cv_watch::FrameDelta) -> String {
    format!(
        "changed_tiles={} global_mad={:.1} max_tile_mad={:.1} window_switched={}",
        delta.changed_tiles, delta.global_mad, delta.max_tile_mad, delta.window_switched
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn frame(at: Instant, hwnd: isize, title: &str, epoch: u64) -> ShotFrame {
        ShotFrame { b64: String::new(), captured_at: at, hwnd, title: title.into(), epoch, rect: (0, 0, 100, 100) }
    }

    #[test]
    fn rejects_pairs_after_window_route_or_goal_changes() {
        let t0 = Instant::now();
        let t1 = t0 + Duration::from_millis(400);
        let now = t1 + Duration::from_millis(100);
        let a = frame(t0, 5, "Page", 1);
        let b = frame(t1, 5, "Page", 1);
        assert_eq!(gate_pair(&a, &b, now, 1, 5), Ok(()));
        assert_eq!(gate_pair(&a, &b, now, 2, 5), Err(PairVeto::GoalChanged));
        assert_eq!(gate_pair(&a, &frame(t1, 5, "Page", 2), now, 2, 5), Err(PairVeto::GoalChanged));
        assert_eq!(gate_pair(&a, &frame(t1, 6, "Page", 1), now, 1, 6), Err(PairVeto::WindowChanged));
        assert_eq!(gate_pair(&a, &b, now, 1, 9), Err(PairVeto::WindowChanged));
        assert_eq!(gate_pair(&a, &frame(t1, 5, "Other route", 1), now, 1, 5), Err(PairVeto::RouteChanged));
        assert_eq!(gate_pair(&b, &a, now, 1, 5), Err(PairVeto::OutOfOrder));
    }

    #[test]
    fn rejects_stale_or_widely_spaced_frames() {
        let t0 = Instant::now();
        let a = frame(t0, 5, "P", 1);
        let far = frame(t0 + Duration::from_millis(1300), 5, "P", 1);
        let later = far.captured_at + Duration::from_millis(50);
        assert_eq!(gate_pair(&a, &far, later, 1, 5), Err(PairVeto::PairGapTooLong));
        let b = frame(t0 + Duration::from_millis(300), 5, "P", 1);
        let stale_now = b.captured_at + Duration::from_millis(1600);
        assert_eq!(gate_pair(&a, &b, stale_now, 1, 5), Err(PairVeto::StaleFrame));
    }

    #[test]
    fn pending_observation_is_distinct_from_speech_noop() {
        assert_eq!(classify(&ReflexDecision::Noop), Prediction::Pending);
        assert_eq!(classify(&ReflexDecision::WaitSpeech), Prediction::SpeechNoop);
        assert_ne!(classify(&ReflexDecision::Noop), classify(&ReflexDecision::WaitSpeech));
        assert_eq!(veto_reason(&Prediction::Pending, true), Some("pending_observation"));
        assert_eq!(veto_reason(&Prediction::SpeechNoop, true), Some("speech_noop_not_a_stream_signal"));
    }

    #[test]
    fn stream_prediction_alone_never_authorizes_irreversible_or_shadow_actions() {
        let safe = Prediction::Action { tools: vec!["hotkey".into()], reversible: true };
        let risky = Prediction::Action { tools: vec!["click".into()], reversible: false };
        assert!(!may_authorize(&safe, true), "shadow mode never acts");
        assert!(may_authorize(&safe, false));
        assert!(!may_authorize(&risky, false));
        assert!(!may_authorize(&Prediction::Done, false));
        assert!(!may_authorize(&Prediction::NeedsConfirm { tool: "click".into() }, false));
        assert!(irreversible_key("hotkey", &json!({"keys": "Enter"})));
        assert!(irreversible_key("type_text", &json!({"press_enter": true})));
        assert!(!irreversible_key("hotkey", &json!({"keys": "left"})));
    }

    #[test]
    fn record_serializes_with_all_required_fields() {
        let rec = ShadowRecord {
            unix_ms: 1,
            frame_age_ms: 300,
            pair_gap_ms: 400,
            window_hwnd: 7,
            window_title: "W".into(),
            queue_ms: 12,
            infer_ms: 90,
            raw_ril: "«noop!»".into(),
            prediction: Some(Prediction::Pending),
            veto: Some("pending_observation".into()),
            authorized: false,
            visible_effect: Some("changed_tiles=0".into()),
        };
        let v = serde_json::to_value(&rec).unwrap();
        for k in ["frame_age_ms", "window_hwnd", "window_title", "queue_ms", "raw_ril", "prediction", "veto", "visible_effect"] {
            assert!(v.get(k).is_some(), "missing {k}");
        }
    }
}
