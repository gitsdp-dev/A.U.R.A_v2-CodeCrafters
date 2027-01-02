//! Dive 5 Phase D5.3+ — Continuous Background Observation Ring & Real-Time `Dive-Vision` Eyes.
//!
//! Keeps BOTH the freshest event-driven UIA/AT-SPI snapshot AND a real-time local `Dive-Vision-0.8B`
//! visual scene summary cached in memory while an agent task is active (or mic is listening), so
//! post-action turns and ANY main cloud LLM see live visual context in `0 ms` with **zero idle
//! CPU/GPU spin** (pure `watch::Receiver::changed()` / `tokio::sync::Notify` wakeups).
//!
//! Freshness rules (general, not task specific):
//! * Eyes frames are captured at a reduced resolution (fewer vision tokens → faster prefill).
//! * An observation is only handed to the planner while younger than [`eyes_max_age`] and while
//!   the goal / focused window / page route are the same as when the frame was captured.
//! * The observer also fires on pixel deltas when the UIA tree is static (canvas-like scenes) and
//!   keeps working when the run is pinned to a specific window.

use crate::stream_shadow::{self, ShotFrame};
use buadive_core::SteeringHub;
use buadive_cursor::screenshot::{capture_observed_window, ObservedScreenshot};
use buadive_uia::{UiSnapshot, UiaChangeSignal, UiaEngine, WindowInfo};
use parking_lot::{Mutex, RwLock};
use std::sync::atomic::{AtomicBool, AtomicI64, AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

/// Eyes older than this are dropped instead of being injected into the planner prompt.
pub const DEFAULT_EYES_MAX_AGE_MS: u64 = 1500;
/// An older read is still used while the window looks exactly as it did.
const EYES_UNCHANGED_MAX_AGE: Duration = Duration::from_secs(10);

pub fn eyes_max_age() -> Duration {
    let ms = std::env::var("BUADIVE_LIVE_EYES_MAX_AGE_MS")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(DEFAULT_EYES_MAX_AGE_MS);
    Duration::from_millis(ms.clamp(200, 10_000))
}

/// Supply a near-training-width image (854 px at 16:9) for small UI details.
/// Lower capture sizes remain available on slower machines.
pub fn live_eyes_resolution() -> buadive_cursor::ScreenResolution {
    match std::env::var("BUADIVE_LIVE_EYES_RES").ok().as_deref().map(str::trim) {
        Some("240p") => buadive_cursor::ScreenResolution::P240,
        Some("360p") => buadive_cursor::ScreenResolution::P360,
        _ => buadive_cursor::ScreenResolution::P480,
    }
}

/// Focus the local reader on a compact visual change. Preserve a full window
/// for scene transitions, distant changes and two-frame shadow predictions.
fn detail_region(
    delta: &buadive_cursor::cv_watch::FrameDelta,
    bounds: (i32, i32, i32, i32),
) -> Option<(i32, i32, i32, i32)> {
    if delta.is_widespread() || delta.changed_tiles == 0 {
        return None;
    }
    let pad = (bounds.3 / 24).clamp(24, 96);
    let rect = delta.dirty_bbox_screen(bounds, pad, None)?;
    let area = |w: i32, h: i32| i64::from(w) * i64::from(h);
    (area(rect.2, rect.3) * 2 <= area(bounds.2, bounds.3)).then_some(rect)
}

#[derive(Debug, Clone)]
pub struct LiveVisualEyes {
    pub hwnd: isize,
    pub win_title: String,
    pub summary: String,
    pub infer_ms: u64,
    /// Instant the source frame was captured (age is measured from here).
    pub captured_at: Instant,
    /// Goal/focus epoch when the frame was captured.
    pub epoch: u64,
    /// Downscaled copy of the source frame, to tell whether the screen moved since.
    pub source: Option<buadive_cursor::cv_watch::LumaFrame>,
    resolution: buadive_cursor::ScreenResolution,
}

/// Why an observation was (not) handed to the planner.
#[derive(Debug, Clone)]
pub enum EyesVerdict {
    Fresh(LiveVisualEyes),
    None,
    Stale { age_ms: u64 },
    EpochChanged,
    WindowChanged,
}

/// Percentile snapshot of Live Eyes timing (for smoke tests and observability).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct EyesStats {
    pub samples: usize,
    pub infer_p50_ms: u64,
    pub infer_p95_ms: u64,
    pub age_p50_ms: u64,
    pub age_p95_ms: u64,
    pub injected: u64,
    pub dropped_stale: u64,
    pub dropped_context: u64,
}

#[derive(Default)]
struct StatsInner {
    infer: Vec<u64>,
    age: Vec<u64>,
    injected: u64,
    dropped_stale: u64,
    dropped_context: u64,
}

fn stats() -> &'static Mutex<StatsInner> {
    static S: OnceLock<Mutex<StatsInner>> = OnceLock::new();
    S.get_or_init(|| Mutex::new(StatsInner::default()))
}

pub fn percentile(values: &[u64], p: f64) -> u64 {
    if values.is_empty() {
        return 0;
    }
    let mut v = values.to_vec();
    v.sort_unstable();
    let rank = ((p / 100.0) * v.len() as f64).ceil() as usize;
    v[rank.clamp(1, v.len()) - 1]
}

pub fn eyes_stats() -> EyesStats {
    let s = stats().lock();
    EyesStats {
        samples: s.infer.len(),
        infer_p50_ms: percentile(&s.infer, 50.0),
        infer_p95_ms: percentile(&s.infer, 95.0),
        age_p50_ms: percentile(&s.age, 50.0),
        age_p95_ms: percentile(&s.age, 95.0),
        injected: s.injected,
        dropped_stale: s.dropped_stale,
        dropped_context: s.dropped_context,
    }
}

pub fn reset_eyes_stats() {
    *stats().lock() = StatsInner::default();
}

fn note_ready(eyes: &LiveVisualEyes) {
    tracing::info!(
        infer_ms = eyes.infer_ms,
        ready_age_ms = eyes.captured_at.elapsed().as_millis() as u64,
        "Live Eyes inference completed"
    );
    let mut s = stats().lock();
    s.infer.push(eyes.infer_ms);
    s.age.push(eyes.captured_at.elapsed().as_millis() as u64);
    if s.infer.len() > 512 {
        s.infer.remove(0);
        s.age.remove(0);
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) struct ObservationTicket {
    lifetime: u64,
    intent: u64,
}

#[derive(Default)]
struct VisualCache {
    lifetime: u64,
    changed_at: Option<Instant>,
    latest: Option<(ObservationTicket, LiveVisualEyes)>,
}

#[derive(Clone)]
pub struct ObservationRing {
    /// Latest bound snapshot (its `eN` element IDs are valid in `UiaEngine`).
    latest: Arc<RwLock<Option<UiSnapshot>>>,
    /// Latest read-only event-driven snapshot (never overwrites `UiaEngine`'s `eN` map).
    latest_observed: Arc<RwLock<Option<UiSnapshot>>>,
    /// Latest continuous local `Dive-Vision-0.8B` visual observation for the foreground window.
    visual: Arc<RwLock<VisualCache>>,
    hub: SteeringHub,
    active: Arc<AtomicBool>,
    visual_enabled: Arc<AtomicBool>,
    visual_spawned: Arc<AtomicBool>,
    goal_hint: Arc<RwLock<String>>,
    wake_visual: Arc<tokio::sync::Notify>,
    /// Bumped whenever the goal, focused window or page route changes: older frames are void.
    epoch: Arc<AtomicU64>,
    /// Window the run is pinned to (`-1` = follow the foreground window).
    target_hwnd: Arc<AtomicI64>,
}

impl ObservationRing {
    pub fn new(hub: SteeringHub) -> Self {
        Self {
            latest: Arc::new(RwLock::new(None)),
            latest_observed: Arc::new(RwLock::new(None)),
            visual: Arc::new(RwLock::new(VisualCache::default())),
            hub,
            active: Arc::new(AtomicBool::new(false)),
            visual_enabled: Arc::new(AtomicBool::new(false)),
            visual_spawned: Arc::new(AtomicBool::new(false)),
            goal_hint: Arc::new(RwLock::new(String::new())),
            wake_visual: Arc::new(tokio::sync::Notify::new()),
            epoch: Arc::new(AtomicU64::new(1)),
            target_hwnd: Arc::new(AtomicI64::new(-1)),
        }
    }
}

fn screen_unchanged(eyes: &LiveVisualEyes) -> bool {
    eyes.source.as_ref().is_some_and(|then| {
        capture_observed_window(eyes.resolution, Some(eyes.hwnd)).is_ok_and(|now| {
            now.captured_at > eyes.captured_at && now.captured_at.elapsed() <= eyes_max_age()
                && now.window.title == eyes.win_title
                && now.source.is_some_and(|now| now.bounds == then.bounds && !then.diff(&now).is_visual_change())
        })
    })
}

fn identity(snap: &UiSnapshot) -> (isize, &str, &str) {
    (snap.window.hwnd, &snap.window.title, &snap.window.process_name)
}

fn newer_snapshot(snap: &UiSnapshot, old: Option<&UiSnapshot>) -> bool {
    snap.captured_at.is_some_and(|at| old.and_then(|s| s.captured_at).is_none_or(|old| old < at))
}

impl ObservationRing {
    pub fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    fn bump_epoch(&self, cache: &mut VisualCache) {
        cache.changed_at = Some(Instant::now());
        self.epoch.fetch_add(1, Ordering::AcqRel);
    }

    pub fn record(&self, snap: UiSnapshot) {
        let mut cache = self.visual.write();
        self.record_observed(&mut cache, snap.clone());
        let mut latest = self.latest.write();
        if newer_snapshot(&snap, latest.as_ref()) {
            *latest = Some(snap);
        }
    }

    fn record_observed(&self, cache: &mut VisualCache, snap: UiSnapshot) {
        let mut latest = self.latest_observed.write();
        if newer_snapshot(&snap, latest.as_ref()) {
            if latest.as_ref().is_some_and(|old| identity(old) != identity(&snap)) {
                self.bump_epoch(cache);
            }
            *latest = Some(snap);
        }
    }

    pub(crate) fn ticket(&self) -> ObservationTicket {
        self.ticket_for(&self.visual.read())
    }

    fn ticket_for(&self, cache: &VisualCache) -> ObservationTicket {
        ObservationTicket {
            lifetime: cache.lifetime,
            intent: self.hub.intent_generation(),
        }
    }

    pub(crate) fn accepts(&self, ticket: ObservationTicket) -> bool {
        self.is_current(&self.visual.read(), ticket)
    }

    fn is_current(&self, cache: &VisualCache, ticket: ObservationTicket) -> bool {
        ticket.lifetime == cache.lifetime
            && ticket.intent == self.hub.intent_generation()
            && !self.hub.is_cancelled()
    }

    fn can_publish(&self, cache: &VisualCache, ticket: ObservationTicket, epoch: u64, at: Instant) -> bool {
        self.is_current(cache, ticket)
            && epoch == self.epoch()
            && cache.changed_at.is_none_or(|changed| at >= changed)
            && cache.latest.as_ref().is_none_or(|(previous, eyes)| {
                *previous != ticket || eyes.captured_at < at
            })
    }

    fn should_describe(&self, ticket: ObservationTicket, epoch: u64, shot: &ObservedScreenshot) -> bool {
        shot.captured_at.elapsed() <= Duration::from_secs(5)
            && self.can_publish(&self.visual.read(), ticket, epoch, shot.captured_at)
    }

    fn record_visual_eyes(&self, ticket: ObservationTicket, eyes: LiveVisualEyes) {
        let mut cache = self.visual.write();
        if self.can_publish(&cache, ticket, eyes.epoch, eyes.captured_at) {
            note_ready(&eyes);
            cache.latest = Some((ticket, eyes));
        }
    }

    /// Returns a bound snapshot within the capture-age budget.
    pub fn fresh(&self, max_age: Duration) -> Option<UiSnapshot> {
        let latest = self.latest.read();
        let snap = latest.as_ref()?;
        (snap.captured_at?.elapsed() <= max_age).then(|| snap.clone())
    }

    /// Returns a background snapshot within the capture-age budget.
    pub fn fresh_observed(&self, max_age: Duration) -> Option<UiSnapshot> {
        let latest = self.latest_observed.read();
        let snap = latest.as_ref()?;
        (snap.captured_at?.elapsed() <= max_age).then(|| snap.clone())
    }

    /// Classifies the cached observation for `hwnd` without touching counters.
    pub fn eyes_verdict(&self, hwnd: isize, max_age: Duration) -> EyesVerdict {
        self.eyes_verdict_with(hwnd, max_age, buadive_uia::foreground_window)
    }

    fn eyes_verdict_with(&self, hwnd: isize, max_age: Duration,
        foreground: impl FnOnce() -> Option<WindowInfo>) -> EyesVerdict {
        let (ticket, eyes) = {
            let guard = self.visual.read();
            let Some((ticket, eyes)) = guard.latest.as_ref() else {
                return EyesVerdict::None;
            };
            if !self.is_current(&guard, *ticket) || eyes.epoch != self.epoch() {
                return EyesVerdict::EpochChanged;
            }
            (*ticket, eyes.clone())
        };
        if hwnd == 0 || eyes.hwnd != hwnd || !foreground().is_some_and(|live|
            live.hwnd == hwnd && live.title == eyes.win_title && !live.is_minimized
        ) {
            return EyesVerdict::WindowChanged;
        }
        let guard = self.visual.read();
        if !self.is_current(&guard, ticket) || eyes.epoch != self.epoch() {
            return EyesVerdict::EpochChanged;
        }
        if !guard.latest.as_ref().is_some_and(|(_, latest)| latest.captured_at == eyes.captured_at) {
            return EyesVerdict::None;
        }
        let age = eyes.captured_at.elapsed();
        if age > max_age {
            return EyesVerdict::Stale { age_ms: age.as_millis() as u64 };
        }
        EyesVerdict::Fresh(eyes.clone())
    }

    /// Returns the latest local `Dive-Vision` scene summary if fresh, same-context and matching `hwnd`.
    pub fn fresh_visual_eyes(&self, hwnd: isize, max_age: Duration) -> Option<LiveVisualEyes> {
        match self.eyes_verdict(hwnd, max_age) {
            EyesVerdict::Fresh(e) => Some(e),
            _ => None,
        }
    }

    /// Prompt-injection entry point: applies the freshness threshold, counts the outcome and
    /// explains drops so the trace shows *why* nothing was injected.
    pub fn eyes_for_prompt(&self, hwnd: isize) -> EyesVerdict {
        let mut verdict = self.eyes_verdict(hwnd, eyes_max_age());
        // A slow GPU reads frames slower than the age limit; keep a read the screen still matches.
        if matches!(verdict, EyesVerdict::Stale { .. }) {
            if let Some(eyes) = self.fresh_visual_eyes(hwnd, EYES_UNCHANGED_MAX_AGE).filter(screen_unchanged) {
                verdict = match self.eyes_verdict(hwnd, EYES_UNCHANGED_MAX_AGE) {
                    EyesVerdict::Fresh(current) if current.captured_at != eyes.captured_at => self.eyes_verdict(hwnd, eyes_max_age()),
                    other => other,
                };
            }
        }
        let mut s = stats().lock();
        match &verdict {
            EyesVerdict::Fresh(_) => s.injected += 1,
            EyesVerdict::Stale { .. } => s.dropped_stale += 1,
            EyesVerdict::EpochChanged | EyesVerdict::WindowChanged => s.dropped_context += 1,
            EyesVerdict::None => {}
        }
        verdict
    }

    /// Marks whether an active desktop task is running (pauses background captures when idle = 0% CPU).
    pub fn set_active(&self, on: bool) {
        self.active.store(on, Ordering::SeqCst);
        if on {
            self.wake_visual.notify_one();
        } else {
            self.visual_enabled.store(false, Ordering::SeqCst);
            let mut cache = self.visual.write();
            cache.lifetime += 1;
            self.target_hwnd.store(-1, Ordering::Release);
            self.bump_epoch(&mut cache);
            cache.latest = None;
            *self.latest.write() = None;
            *self.latest_observed.write() = None;
        }
    }

    /// Pins the observer to one window (`None` follows the foreground window again).
    pub fn set_target_hwnd(&self, hwnd: Option<isize>) {
        let mut cache = self.visual.write();
        let target = hwnd.map_or(-1, |h| h as i64);
        if self.target_hwnd.swap(target, Ordering::SeqCst) != target {
            self.bump_epoch(&mut cache);
        }
    }

    fn target(&self) -> Option<isize> {
        let v = self.target_hwnd.load(Ordering::Acquire);
        (v >= 0).then_some(v as isize)
    }

    /// Enables or disables the continuous background `Dive-Vision` Eyes stream for the active task.
    pub fn set_visual_eyes_active(&self, enabled: bool, goal: &str) {
        self.update_visual_goal(goal);
        self.visual_enabled.store(enabled, Ordering::SeqCst);
        if enabled {
            self.ensure_visual_eyes_stream();
            self.wake_visual.notify_one();
        }
    }

    pub fn update_visual_goal(&self, goal: &str) {
        if !goal.trim().is_empty() {
            let new_goal = goal.trim().to_owned();
            let mut slot = self.goal_hint.write();
            if *slot != new_goal {
                *slot = new_goal;
                drop(slot);
                self.bump_epoch(&mut self.visual.write());
            }
        }
    }

    /// Spawns a single zero-idle-spin background visual stream that watches Luma tile diffs while
    /// a task is active and feeds frames to local `Dive-Vision-0.8B` only when pixels meaningfully
    /// change, even when the UIA tree is static (Skydive-style concurrent perception).
    pub fn ensure_visual_eyes_stream(&self) {
        if self.visual_spawned.swap(true, Ordering::SeqCst) {
            return;
        }
        let ring = self.clone();
        tokio::spawn(async move {
            let mut last_luma: Option<buadive_cursor::cv_watch::LumaFrame> = None;
            let mut last_infer_at: Option<Instant> = None;
            let mut last_epoch = None;
            let mut last_ticket = None;
            let mut prev_frame: Option<ShotFrame> = None;
            let mut pending_effect: Option<(stream_shadow::ShadowRecord, buadive_cursor::cv_watch::LumaFrame, Instant)> =
                None;
            loop {
                if !ring.active.load(Ordering::Acquire) || !ring.visual_enabled.load(Ordering::Acquire) {
                    last_luma = None;
                    prev_frame = None;
                    if let Some((rec, _, _)) = pending_effect.take() {
                        stream_shadow::commit(rec);
                    }
                    ring.wake_visual.notified().await;
                    continue;
                }
                if !buadive_providers::discover_dive_vision().has_vision() {
                    ring.visual_enabled.store(false, Ordering::SeqCst);
                    continue;
                }
                let (ticket, epoch, target) = {
                    let cache = ring.visual.read();
                    (ring.ticket_for(&cache), ring.epoch(), ring.target())
                };
                if !ring.accepts(ticket) {
                    tokio::time::sleep(Duration::from_millis(250)).await;
                    continue;
                }
                if last_ticket != Some(ticket) || last_epoch != Some(epoch) {
                    last_luma = None;
                    last_infer_at = None;
                    prev_frame = None;
                    if let Some((rec, _, _)) = pending_effect.take() {
                        stream_shadow::commit(rec);
                    }
                    last_ticket = Some(ticket);
                    last_epoch = Some(epoch);
                }
                let luma_res = tokio::task::spawn_blocking(move || {
                    buadive_cursor::cv_watch::capture_cv_frame(target)
                })
                .await
                .ok()
                .and_then(Result::ok);

                if let Some(curr) = luma_res.filter(|f| f.hwnd != 0 && target.is_none_or(|w| w == f.hwnd)) {
                    // Close the loop on the previous shadow prediction: what changed on screen?
                    if let Some((_, base, at)) = pending_effect.as_ref() {
                        if at.elapsed() >= Duration::from_millis(250) {
                            let effect = stream_shadow::describe_effect(&base.diff(&curr));
                            if let Some((mut rec, _, _)) = pending_effect.take() {
                                rec.visible_effect = Some(effect);
                                stream_shadow::commit(rec);
                            }
                        }
                    }
                    let delta = last_luma.as_ref()
                        .filter(|prev| prev.bounds == curr.bounds && last_epoch == Some(epoch))
                        .map(|prev| prev.diff(&curr));
                    let detail = delta.as_ref()
                        .filter(|_| !stream_shadow::shadow_enabled())
                        .and_then(|d| detail_region(d, curr.bounds));
                    let changed = detail.is_some() || delta.is_none_or(|d| d.is_visual_change());
                    // Inference is serial on the single-slot server, so these gaps are floors.
                    let min_gap_elapsed =
                        last_infer_at.is_none_or(|t| t.elapsed() >= Duration::from_millis(700));
                    let stale = last_infer_at.is_none_or(|t| t.elapsed() >= Duration::from_millis(2500));
                    let fg_busy = buadive_providers::shared_onejev().is_foreground_busy();
                    if !fg_busy
                        && ((changed && min_gap_elapsed) || stale)
                        && ring.active.load(Ordering::Acquire)
                        && ring.visual_enabled.load(Ordering::Acquire)
                    {
                        let goal: String = ring.goal_hint.read().chars().take(96).collect();
                        let expected = (curr.hwnd, curr.bounds);
                        let mut res = live_eyes_resolution();
                        if detail.is_some() && res.max_dims().1 > 360 {
                            res = buadive_cursor::ScreenResolution::P360;
                        }
                        let shot = tokio::task::spawn_blocking(move || {
                            buadive_cursor::screenshot::capture_observed_crop(res, expected, detail)
                        }).await.ok().and_then(Result::ok);
                        // Attempt counts even on failure so a dead server cannot cause a hot retry loop.
                        last_epoch = Some(epoch);
                        last_luma = Some(curr.clone());
                        last_infer_at = Some(Instant::now());

                        if let Some(shot) = shot.filter(|shot| ring.should_describe(ticket, epoch, shot)) {
                            let captured_at = shot.captured_at;
                            let win_title = shot.window.title;
                            let source = shot.source;
                            let shot = shot.image;
                            let frame = ShotFrame {
                                b64: shot.base64_data.clone(),
                                captured_at,
                                hwnd: curr.hwnd,
                                title: win_title.clone(),
                                epoch,
                                rect: (
                                    shot.orig_left,
                                    shot.orig_top,
                                    shot.orig_left + shot.orig_width,
                                    shot.orig_top + shot.orig_height,
                                ),
                            };
                            // Shadow mode: log what the two-frame stream model would do, never act.
                            if stream_shadow::shadow_enabled() {
                                if let Some(prev) = prev_frame.as_ref().filter(|prev| prev.captured_at < frame.captured_at) {
                                    let rec =
                                        stream_shadow::run_pair(prev, &frame, &goal, ring.epoch(), frame.hwnd).await;
                                    if let Some((old, _, _)) = pending_effect.take() {
                                        stream_shadow::commit(old);
                                    }
                                    pending_effect = Some((rec, curr.clone(), Instant::now()));
                                }
                            }
                            prev_frame = Some(frame);
                            if ring.accepts(ticket) && epoch == ring.epoch() && !buadive_providers::shared_onejev().is_foreground_busy() {
                                if let Ok(Ok(eye)) = tokio::time::timeout(
                                    Duration::from_millis(4500),
                                    buadive_providers::shared_onejev().describe_screen_live(
                                        &win_title,
                                        &goal,
                                        &shot.base64_data,
                                    ),
                                )
                                .await
                                {
                                    let summary = match detail {
                                        Some((x, y, w, h)) => format!(
                                            "Changed region only ({x},{y} {w}x{h}): {}", eye.summary
                                        ),
                                        None => eye.summary,
                                    };
                                    tracing::info!(detail = detail.is_some(), width = shot.img_width,
                                        height = shot.img_height, "Live Eyes input");
                                    ring.record_visual_eyes(ticket, LiveVisualEyes {
                                        hwnd: curr.hwnd,
                                        win_title,
                                        summary,
                                        infer_ms: eye.elapsed_ms,
                                        captured_at,
                                        epoch,
                                        source,
                                        resolution: res,
                                    });
                                }
                            }
                        }
                    }
                }
                tokio::time::sleep(Duration::from_millis(250)).await;
            }
        });
    }

    /// Triggers one fast non-blocking `Dive-Vision` scene read on mic activation so `[LIVE EYES]`
    /// is already warm before the user finishes speaking!
    pub(crate) fn prewarm_visual_eyes_once(&self, ticket: ObservationTicket, snap: Option<&UiSnapshot>) {
        if !buadive_providers::discover_dive_vision().has_vision() {
            return;
        }
        if snap.is_some_and(|s| buadive_uia::is_self_window(&s.window)) {
            return;
        }
        let ring = self.clone();
        let hwnd = self.target().or_else(|| snap.map(|s| s.window.hwnd).filter(|h| *h != 0));
        let epoch = self.epoch();
        tokio::spawn(async move {
            if !ring.accepts(ticket) { return; }
            let res = live_eyes_resolution();
            let shot = tokio::task::spawn_blocking(move || {
                capture_observed_window(res, hwnd)
            })
            .await
            .ok()
            .and_then(Result::ok);
            let Some(shot) = shot.filter(|shot| ring.should_describe(ticket, epoch, shot)) else { return };
            if let Ok(Ok(eye)) = tokio::time::timeout(
                Duration::from_millis(4500),
                buadive_providers::shared_onejev().describe_screen_live(&shot.window.title, "", &shot.image.base64_data),
            )
            .await
            {
                ring.record_visual_eyes(ticket, LiveVisualEyes {
                    hwnd: shot.window.hwnd,
                    win_title: shot.window.title,
                    summary: eye.summary,
                    infer_ms: eye.elapsed_ms,
                    captured_at: shot.captured_at,
                    epoch,
                    source: shot.source,
                    resolution: res,
                });
            }
        });
    }

    /// Spawns a pure event-driven background listener (`watch::Receiver::changed`) that refreshes
    /// `latest_observed` on UIA change events ONLY while `active` is true (zero idle CPU!).
    pub fn spawn_event_refresher(&self, uia: UiaEngine, signal: UiaChangeSignal) {
        let ring = self.clone();
        tokio::spawn(async move {
            let mut rx = signal.subscribe();
            while rx.changed().await.is_ok() {
                if !ring.active.load(Ordering::Acquire) {
                    continue;
                }
                // Brief coalesce so rapid focus bursts collapse into one lightweight capture.
                tokio::time::sleep(Duration::from_millis(45)).await;
                if !ring.active.load(Ordering::Acquire) {
                    continue;
                }
                let ticket = ring.ticket();
                if let Ok(snap) = uia.observe_foreground(60).await {
                    let mut cache = ring.visual.write();
                    if ring.active.load(Ordering::Acquire) && ring.is_current(&cache, ticket) {
                        ring.record_observed(&mut cache, snap);
                        ring.wake_visual.notify_one();
                    }
                }
            }
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn stamped(mut snap: UiSnapshot) -> UiSnapshot {
        snap.captured_at = Some(Instant::now());
        snap
    }

    fn verdict(ring: &ObservationRing, hwnd: isize, max_age: Duration) -> EyesVerdict {
        ring.eyes_verdict_with(hwnd, max_age, || Some(WindowInfo {
            hwnd,
            title: "GitHub".into(),
            ..WindowInfo::default()
        }))
    }

    #[test]
    fn late_or_cancelled_results_cannot_publish() {
        let ring = ObservationRing::new(SteeringHub::new());
        let ticket = ring.ticket();
        let current = eyes(&ring, 7, Duration::ZERO);
        ring.record_visual_eyes(ticket, current.clone());
        ring.record_visual_eyes(ticket, eyes(&ring, 7, Duration::from_secs(1)));
        ring.record_visual_eyes(ticket, current.clone()); // Duplicate compositor frame.
        assert_eq!(ring.visual.read().latest.as_ref().unwrap().1.captured_at, current.captured_at);
        ring.hub.request_cancel();
        ring.set_active(false);
        ring.hub.reset_for_run();
        ring.record_visual_eyes(ticket, eyes(&ring, 7, Duration::ZERO));
        assert!(ring.visual.read().latest.is_none());
    }


    fn eyes(ring: &ObservationRing, hwnd: isize, age: Duration) -> LiveVisualEyes {
        LiveVisualEyes {
            hwnd,
            win_title: "GitHub".into(),
            summary: "VIEW: GitHub repo | VISIBLE: 120 stars badge | STATE: ready".into(),
            infer_ms: 145,
            captured_at: Instant::now() - age,
            epoch: ring.epoch(),
            source: None,
            resolution: live_eyes_resolution(),
        }
    }

    #[test]
    fn returns_fresh_snapshot_within_budget_and_expires_stale_one() {
        let ring = ObservationRing::new(SteeringHub::new());
        assert!(ring.fresh(Duration::from_millis(200)).is_none());
        let mut snap = UiSnapshot::default();
        snap.window.title = "YouTube".into();
        ring.record(stamped(snap));
        let got = ring.fresh(Duration::from_secs(5)).expect("fresh snapshot");
        assert_eq!(got.window.title, "YouTube");
        assert_eq!(
            ring.fresh_observed(Duration::from_secs(5)).unwrap().window.title,
            "YouTube"
        );
        assert!(ring.fresh(Duration::ZERO).is_none());
    }

    #[test]
    fn observed_update_never_clobbers_bound_snapshot() {
        let ring = ObservationRing::new(SteeringHub::new());
        let mut bound = UiSnapshot::default();
        bound.window.title = "Bound Tab".into();
        ring.record(stamped(bound));

        let mut obs = UiSnapshot::default();
        obs.window.title = "Observed Popup".into();
        ring.record_observed(&mut ring.visual.write(), stamped(obs));

        assert_eq!(ring.fresh(Duration::from_secs(5)).unwrap().window.title, "Bound Tab");
        assert_eq!(
            ring.fresh_observed(Duration::from_secs(5)).unwrap().window.title,
            "Observed Popup"
        );
    }

    #[test]
    fn visual_eyes_match_active_window_and_expire_cleanly() {
        let ring = ObservationRing::new(SteeringHub::new());
        ring.record_visual_eyes(ring.ticket(), eyes(&ring, 42, Duration::ZERO));
        assert!(matches!(verdict(&ring, 42, Duration::from_secs(4)), EyesVerdict::Fresh(_)));
        assert!(matches!(verdict(&ring, 0, Duration::from_secs(4)), EyesVerdict::WindowChanged));
        assert!(matches!(verdict(&ring, 99, Duration::from_secs(4)), EyesVerdict::WindowChanged));
        assert!(matches!(verdict(&ring, 42, Duration::ZERO), EyesVerdict::Stale { .. }));
    }

    #[test]
    fn local_reader_zooms_only_on_contained_changes() {
        use buadive_cursor::cv_watch::FrameDelta;
        let bounds = (-1600, -900, 1600, 900);
        let mut d = FrameDelta { changed_tiles: 1, dirty_mask: 1, ..Default::default() };
        let (x, y, w, h) = detail_region(&d, bounds).unwrap();
        assert_eq!((x, y), (-1600, -900));
        assert!(w >= 200 && h >= 150 && w < 640 && h < 360);
        d.window_switched = true;
        assert!(detail_region(&d, bounds).is_none());
        d.window_switched = false;
        d.dirty_mask |= 1 << 47;
        d.changed_tiles = 2;
        assert!(detail_region(&d, bounds).is_none());
        assert!(detail_region(&FrameDelta::default(), bounds).is_none());
    }

    #[test]
    fn prompt_requires_bound_window_and_full_goal_match() {
        let ring = ObservationRing::new(SteeringHub::new());
        let prefix = "a".repeat(96);
        ring.update_visual_goal(&format!("{prefix} left"));
        ring.record_visual_eyes(ring.ticket(), eyes(&ring, 7, Duration::ZERO));
        assert!(matches!(verdict(&ring, 0, Duration::from_secs(1)), EyesVerdict::WindowChanged));
        assert!(matches!(verdict(&ring, 7, Duration::from_secs(1)), EyesVerdict::Fresh(_)));
        ring.update_visual_goal(&format!("{prefix} right"));
        assert!(matches!(verdict(&ring, 7, Duration::from_secs(1)), EyesVerdict::EpochChanged));
        ring.record_visual_eyes(ring.ticket(), eyes(&ring, 8, Duration::ZERO));
        assert!(matches!(verdict(&ring, 7, Duration::from_secs(1)), EyesVerdict::WindowChanged));
    }

    #[test]
    fn stale_eyes_are_dropped_instead_of_injected() {
        let ring = ObservationRing::new(SteeringHub::new());
        ring.record_visual_eyes(ring.ticket(), eyes(&ring, 7, Duration::from_millis(3600)));
        match verdict(&ring, 7, Duration::from_secs(1)) {
            EyesVerdict::Stale { age_ms } => assert!(age_ms >= 3600),
            other => panic!("expected stale, got {other:?}"),
        }
        ring.record_visual_eyes(ring.ticket(), eyes(&ring, 7, Duration::from_millis(200)));
        assert!(matches!(verdict(&ring, 7, Duration::from_secs(1)), EyesVerdict::Fresh(_)));
    }

    #[test]
    fn goal_or_focus_or_route_change_voids_earlier_observation() {
        let ring = ObservationRing::new(SteeringHub::new());
        let mut a = UiSnapshot::default();
        a.window.hwnd = 7;
        a.window.title = "Form - step 1".into();
        ring.record_observed(&mut ring.visual.write(), stamped(a.clone()));
        ring.record_visual_eyes(ring.ticket(), eyes(&ring, 7, Duration::ZERO));
        assert!(matches!(verdict(&ring, 7, Duration::from_secs(1)), EyesVerdict::Fresh(_)));

        // Same window, same title: still valid.
        ring.record_observed(&mut ring.visual.write(), stamped(a.clone()));
        assert!(matches!(verdict(&ring, 7, Duration::from_secs(1)), EyesVerdict::Fresh(_)));

        // Route (title) change.
        let mut b = a.clone();
        b.window.title = "Form - step 2".into();
        ring.record_observed(&mut ring.visual.write(), stamped(b.clone()));
        assert!(matches!(verdict(&ring, 7, Duration::from_secs(1)), EyesVerdict::EpochChanged));

        // Focus change.
        ring.record_visual_eyes(ring.ticket(), eyes(&ring, 7, Duration::ZERO));
        let mut c = b.clone();
        c.window.hwnd = 8;
        ring.record_observed(&mut ring.visual.write(), stamped(c));
        assert!(matches!(verdict(&ring, 8, Duration::from_secs(1)), EyesVerdict::EpochChanged));

        // Goal change.
        ring.record_visual_eyes(ring.ticket(), eyes(&ring, 8, Duration::ZERO));
        assert!(matches!(verdict(&ring, 8, Duration::from_secs(1)), EyesVerdict::Fresh(_)));
        ring.set_visual_eyes_active(false, "a different goal");
        assert!(matches!(verdict(&ring, 8, Duration::from_secs(1)), EyesVerdict::EpochChanged));
    }

    #[test]
    fn percentiles_use_nearest_rank() {
        let v = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100];
        assert_eq!(percentile(&v, 50.0), 50);
        assert_eq!(percentile(&v, 95.0), 100);
        assert_eq!(percentile(&[], 50.0), 0);
        assert_eq!(percentile(&[7], 95.0), 7);
    }
}
