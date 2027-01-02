use crate::agenda::{self, Change, Paused, PausedTaskStatus};
use crate::controller::{self, ControllerDecision, EvidenceNeed};
use crate::executor::{ToolExecutor, VIEW_NODES};
use crate::gate::{ActionKey, DispatchCheck, ExecutionGate, GateVerdict, WindowBinding};
use crate::lens_flow::resolve_lens_selection;
use crate::prepare::SessionPreparer;
use crate::session_chain::{self, LiveModel, SavedNotes, SavedSession, Transcript};
use crate::task_record::{SendAuthVerdict, TaskRecord};
use crate::verify::VerificationTracker;
use anyhow::Result;
use buadive_core::{
    diagnose_provider_error, diagnose_slow_turn, fnv1a_64, AppConfig, AttemptOutcome, AttemptSpan,
    CorrelationIds, FailureDiagnosis, ImageSourceKind, ImageTelemetry, NetworkMonitor, RunTrace, SteerEvent,
    SteerSource, SteeringHub, TraceEvent, TraceEventKind, TraceStore, VerificationState,
};
use buadive_cursor::{emergency_release_all_inputs, DiveLensStore};
use buadive_providers::{
    extract_decision, AgentDecision, ChatImage, ContextFill, PlannedStep, ProviderCapabilities,
    ProviderEngine, StreamParseEvent, StreamingActionParser, TurnDelta, TurnRequest,
};
use buadive_uia::UiSnapshot;
use parking_lot::RwLock;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::mpsc;

/// Presentation state is explicit so provider text cannot change the activity indicator.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum Activity {
    #[default]
    Idle,
    /// Local subscription CLI (e.g. `agy acp`, `codex app-server`, `claude`) is booting for the first time.
    StartingCli,
    Reading,
    Thinking,
    Acting,
    Watching,
    Verifying,
}

#[derive(Debug, Clone, Default)]
pub struct LiveStatus {
    pub activity: Activity,
    pub output_clock: String,
    /// Short display caption. Keep execution logs and typed payloads out of the compact notch.
    pub tool_caption: Option<(Activity, Instant, String)>,
    pub action_flash: Option<(Instant, Instant, String)>,
    pub running: bool,
    pub human_suspended: bool,
    pub offline_retry: Option<String>,
    pub step: usize,
    pub goal: String,
    pub status_text: String,
    pub last_run_id: Option<String>,
    pub paused_tasks: Vec<PausedTaskStatus>,
    /// Row 2 in Dynamic Notch: live streaming / latest reasoning thought
    pub thinking_text: String,
    /// Row 3 in Dynamic Notch: latest active tool call / action summary
    pub tool_text: String,
    /// Expanded Row 3 log: recent tool calls with timings in this session
    pub tool_history: Vec<String>,
    /// Row 4 in Dynamic Notch: latest response / answer transcript from BUADive
    pub output_text: String,
    /// Timestamp when `output_text` was last updated (keeps notch gently open to read responses)
    pub output_updated_at: Option<Instant>,
    /// `output_text` only confirms something the user can already see.
    pub output_quiet: bool,
    /// The answer so far, while the model is still writing it. Not yet accepted as the reply.
    pub draft_text: String,
    /// Compact network warning badge shown in Notch & Companion when internet is degraded/offline
    pub network_badge: Option<String>,
    /// Actionable user-facing network guidance when internet health drops
    pub network_prompt: Option<String>,
}

impl LiveStatus {
    pub fn compact_tool(&self) -> Option<(Activity, &str)> {
        let (activity, at, text) = self.tool_caption.as_ref()?;
        // Keep a fast tool legible through the beginning of the next planning turn.
        let brief_hold = self.activity == Activity::Thinking && at.elapsed() < Duration::from_millis(440);
        (self.running && (self.activity == *activity || brief_hold)).then_some((*activity, text))
    }

    fn set_paused_tasks(&mut self, pending: &[Paused]) {
        self.paused_tasks = pending.iter().rev()
            .filter(|task| task.status.is_pending())
            .map(|task| task.status.clone())
            .collect();
    }

    fn cancel_paused_task(&mut self, id: uuid::Uuid) -> bool {
        if !self.running {
            return false;
        }
        let Some(index) = self.paused_tasks.iter().position(|task| task.id == id) else {
            return false;
        };
        let showing_paused_count =
            self.status_text == format!("{} · {} paused", self.goal, self.paused_tasks.len());
        let cancelled = self.paused_tasks.remove(index).claim();
        if showing_paused_count {
            self.status_text = format!("{} · {} paused", self.goal, self.paused_tasks.len());
        }
        cancelled
    }

    fn publish_reply(&mut self, text: &str) {
        #[cfg(target_os = "linux")]
        if silent_voice_reply(text, false) {
            self.output_text.clear();
            self.draft_text.clear();
            self.output_updated_at = None;
            self.output_quiet = true;
            return;
        }
        self.output_text = text.to_owned();
        self.output_clock = chrono::Local::now().format("%H:%M:%S").to_string();
        self.output_updated_at = Some(Instant::now());
        self.draft_text.clear();
        self.output_quiet = false;
    }

    fn begin_tool(&mut self, tool: &str, args: &serde_json::Value) {
        self.activity = match tool {
            "wait" | "watch_dom" => Activity::Watching,
            "inspect" | "read_page" | "screenshot" | "snippet" => Activity::Reading,
            _ => Activity::Acting,
        };
        let label = crate::executor::action_caption(tool, args);
        let now = Instant::now();
        self.tool_caption = Some((self.activity, now, label.clone()));
        #[cfg(target_os = "linux")]
        if crate::executor::tool_cue(tool) == crate::executor::ToolCue::Keyboard {
            self.action_flash = None;
            self.tool_text.clear();
            return;
        }
        #[cfg(target_os = "linux")]
        if crate::executor::tool_cue(tool) == crate::executor::ToolCue::Passive {
            if self.activity != Activity::Watching {
                self.activity = Activity::Reading;
            }
            self.action_flash = None;
            self.tool_text.clear();
            return;
        }
        let start = self.action_flash.as_ref()
            .filter(|(_, last, _)| last.elapsed().as_millis() < 1400)
            .map_or(now, |(start, _, _)| *start);
        self.action_flash = (self.activity == Activity::Acting).then(|| (start, now, label.clone()));
        self.tool_text = format!("{label}…");
    }
}

#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct SessionTurn {
    pub goal: String,
    pub summary: String,
}

/// Watermarked summary generated asynchronously in the background before context rollover
/// so rotating to a fresh session swaps in compressed history + verbatim delta turns with 0ms stall.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CompactedMemory {
    pub summary: String,
    pub covered_turns: usize,
    pub covered_actions: usize,
    pub elapsed_ms: u64,
    /// Monotonic intent generation active when this background compaction snapshot was taken (D4.6).
    /// Any handoff whose watermark predates a later user correction is rejected cleanly!
    pub watermark_intent_generation: u64,
}

impl CompactedMemory {
    /// Returns true only when this compaction summary has not been invalidated by a newer correction.
    pub fn is_fresh_for_generation(&self, current_intent_generation: u64) -> bool {
        self.watermark_intent_generation >= current_intent_generation
    }
}

#[derive(Debug, Clone)]
pub struct AgentRunOutcome {
    pub run_id: String,
    pub latest_input: SteerEvent,
    pub used_provider: bool,
    pub provider_turns_in_session: usize,
    pub model_signature: String,
    pub model_label: String,
    pub history: Vec<SessionTurn>,
    pub total_history_turns: usize,
    pub compacted: Option<CompactedMemory>,
    pub recent_actions: Vec<String>,
    pub success: bool,
    pub summary: String,
    pub steps_taken: usize,
    pending_tasks: Vec<Paused>,
    recall: crate::session_recall::Recall,
    total_actions_count: usize,
    cancel_epoch: u64,
    pub task_record: Option<TaskRecord>,
    pub total_ms: u64,
    /// A model picked in settings took over during this run.
    pub switched_mid_task: bool,
    /// How full the live provider conversation is, when reported.
    context: Option<ContextFill>,
    /// The live conversation, for asking it for notes before it is left.
    live: Option<LiveModel>,
    transcript: Transcript,
    /// When this was saved, if it was read back from disk. The next run continues it.
    restored_at: Option<i64>,
}

impl AgentRunOutcome {
    /// Settings changed what runs the model: the next run hands the session to a new
    /// conversation instead of reusing the old one.
    pub fn reconfigured(&mut self) {
        self.model_signature.clear();
    }
}

/// Emitted only after the harness accepts input, never for raw ASR revisions or DOM changes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum InputKind {
    Initial,
    FollowUp,
    Queued,
}

#[derive(Clone)]
pub struct AgentHarness {
    pub(crate) on_input: crate::dialogue::InputListener,
    pub on_reply: Option<crate::dialogue::Speak>,
    pub reply_available: fn() -> bool,
    #[cfg(target_os = "linux")]
    pub live_input_ready: Option<std::sync::mpsc::SyncSender<()>>,
    /// Keep an explicit CLI effort fixed, including during recovery and image turns.
    pub fixed_effort: bool,
    pub providers: ProviderEngine,
    pub executor: ToolExecutor,
    pub traces: TraceStore,
    pub hub: SteeringHub,
    pub live_status: Arc<RwLock<LiveStatus>>,
    pub dom_watch_flag: Option<Arc<std::sync::atomic::AtomicBool>>,
    pub preparer: SessionPreparer,
    pub verifier: VerificationTracker,
    pub lens: DiveLensStore,
    pub local_reflex: buadive_providers::LocalReflexClient,
    pub observer: crate::observer::ObservationRing,
    pub context_sync: Option<Arc<dyn Fn(&str, Vec<String>) + Send + Sync>>,
    /// Optional native confirmation hook for consequential actions (e.g. un-bypassable Win32 Confirm dialog).
    pub confirm_handler: Option<Arc<dyn Fn(&str, &str, &str) -> bool + Send + Sync>>,
    /// Save the session as it goes, so a relaunch continues it.
    pub persist_session: bool,
    /// The settings as they are now: a model picked mid-task takes over the running task.
    pub live_settings: Option<Arc<dyn Fn() -> AppConfig + Send + Sync>>,
}

/// Turns of one drawing that the stronger model may take. Most drawings need two or three.
const MAX_DRAWING_TURNS: usize = 6;

impl AgentHarness {
    pub fn new(
        providers: ProviderEngine,
        executor: ToolExecutor,
        traces: TraceStore,
        hub: SteeringHub,
    ) -> Self {
        Self {
            providers,
            executor,
            traces,
            hub: hub.clone(),
            live_status: Arc::new(RwLock::new(LiveStatus::default())),
            fixed_effort: false,
            on_input: Default::default(),
            on_reply: None,
            reply_available: || false,
            #[cfg(target_os = "linux")]
            live_input_ready: None,
            dom_watch_flag: None,
            preparer: SessionPreparer::new(),
            verifier: VerificationTracker::new(),
            lens: DiveLensStore::new(),
            local_reflex: buadive_providers::LocalReflexClient::new(),
            observer: crate::observer::ObservationRing::new(hub),
            context_sync: None,
            confirm_handler: None,
            persist_session: false,
            live_settings: None,
        }
    }

    pub fn with_live_settings<F>(mut self, settings: F) -> Self
    where
        F: Fn() -> AppConfig + Send + Sync + 'static,
    {
        self.live_settings = Some(Arc::new(settings));
        self
    }

    /// The session saved by an earlier launch, to pass to `run_with_events`.
    pub fn load_session(&self) -> Option<AgentRunOutcome> {
        let saved = SavedSession::load(&self.executor.memory.session_chain_path())?;
        let words = saved.goal.split_whitespace().count();
        Some(AgentRunOutcome {
            run_id: String::new(),
            latest_input: SteerEvent::text_final(&saved.goal, words),
            used_provider: false,
            provider_turns_in_session: 0,
            model_signature: String::new(),
            model_label: saved.model_label,
            history: saved.turns,
            total_history_turns: saved.total_turns,
            compacted: saved.notes.map(|notes| CompactedMemory {
                summary: notes.summary,
                covered_turns: notes.covered_turns,
                covered_actions: notes.covered_actions,
                elapsed_ms: 0,
                // What happened stays true whatever the next request corrects.
                watermark_intent_generation: u64::MAX,
            }),
            recent_actions: saved.recent_actions,
            success: saved.success,
            summary: saved.summary,
            steps_taken: 0,
            pending_tasks: Vec::new(),
            recall: saved.recall,
            total_actions_count: saved.total_actions,
            cancel_epoch: 0,
            task_record: None,
            total_ms: 0,
            switched_mid_task: false,
            context: None,
            live: None,
            transcript: saved.transcript,
            restored_at: Some(saved.saved_at),
        })
    }

    /// Starts the next run as a new session. Saved memory files stay.
    pub fn forget_session(&self) {
        let _ = std::fs::remove_file(self.executor.memory.session_chain_path());
    }

    fn save_session(&self, mut session: SavedSession) {
        session.saved_at = chrono::Local::now().timestamp();
        if let Err(error) = session.save(&self.executor.memory.session_chain_path()) {
            tracing::warn!("could not save the session: {error}");
        }
    }

    /// Asks the conversation about to be left for handoff notes, on that conversation, which
    /// still holds everything it saw.
    async fn write_notes(
        &self,
        _live: Option<&LiveModel>,
        _context: Option<ContextFill>,
        _goal: &str,
        _latest: &str,
    ) -> Option<String> {
        // Free-tier discipline: never spend extra model calls on checkpoint notes.
        None
    }

    pub async fn shutdown_local_reflex(&self) {
        self.local_reflex.shutdown().await;
    }

    pub fn with_confirm_handler<F>(mut self, f: F) -> Self
    where
        F: Fn(&str, &str, &str) -> bool + Send + Sync + 'static,
    {
        self.confirm_handler = Some(Arc::new(f));
        self
    }

    pub fn with_dom_watch_flag(mut self, flag: Arc<std::sync::atomic::AtomicBool>) -> Self {
        self.dom_watch_flag = Some(flag);
        self
    }

    pub fn with_lens_store(mut self, lens: DiveLensStore) -> Self {
        self.lens = lens;
        self
    }

    pub fn with_context_sync<F>(mut self, f: F) -> Self
    where
        F: Fn(&str, Vec<String>) + Send + Sync + 'static,
    {
        self.context_sync = Some(Arc::new(f));
        self
    }

    /// Concurrently prepares foreground UIA snapshot, network health, and coalesced provider
    /// readiness on mic activation or filler speech ("Uh, can you...") with zero planning turns.
    pub fn prepare_for_activation(&self, cfg: AppConfig) -> impl std::future::Future<Output = ()> + use<> {
        let ticket = self.observer.ticket();
        let harness = self.clone();
        async move { harness.prepare_for_activation_inner(&cfg, ticket).await }
    }

    async fn prepare_for_activation_inner(&self, cfg: &AppConfig, ticket: crate::observer::ObservationTicket) {
        if !self.observer.accepts(ticket) || self.status().running {
            return;
        }
        let account = cfg.account_id(&cfg.provider);
        let providers = self.providers.for_account(account).with_cli_isolation(cfg.cli_isolation_enabled());
        let ctx = self
            .preparer
            .prepare_concurrent(
                &self.executor.uia,
                &providers,
                cfg,
                &self.hub,
                ticket,
                ready_reply,
            )
            .await;
        if !self.observer.accepts(ticket) {
            return;
        }
        let mut st = self.live_status.write();
        st.network_badge = ctx.network.notch_badge();
        st.network_prompt = ctx.network.user_prompt();
        drop(st);
        if let Some(ref snap) = ctx.snapshot {
            self.record_snapshot_visit(snap);
        }
        if cfg.local_reflex_enabled && buadive_providers::discover_dive_vision().has_vision() {
            self.observer.prewarm_visual_eyes_once(ticket, ctx.snapshot.as_ref());
        }
    }

    /// Probes internet reachability/RTT and updates (or clears) the live network status badge
    /// & actionable prompt in both Dynamic Notch and Companion App.
    pub async fn refresh_network_status(
        &self,
        cfg: &AppConfig,
        force: bool,
    ) -> buadive_core::NetworkSnapshot {
        let account = cfg.account_id(&cfg.provider);
        let providers = self.providers.for_account(account);
        let snap = if cfg.network_health_monitoring {
            providers.network_monitor().probe(force).await
        } else {
            providers.network_monitor().snapshot()
        };
        let mut st = self.live_status.write();
        if cfg.network_health_monitoring {
            st.network_badge = snap.notch_badge();
            st.network_prompt = snap.user_prompt();
        } else {
            st.network_badge = None;
            st.network_prompt = None;
        }
        snap
    }

    pub fn status(&self) -> LiveStatus {
        self.live_status.read().clone()
    }

    pub fn cancel_paused_task(&self, id: uuid::Uuid) -> bool {
        self.live_status.write().cancel_paused_task(id)
    }

    pub fn set_status_text(&self, text: impl Into<String>) {
        self.live_status.write().status_text = text.into();
    }

    /// Waits before retrying a turn: a short backoff, and while offline, until the connection returns
    /// (at most a minute).
    async fn retry_network(&self, attempt: u8, offline: Option<&NetworkMonitor>, run_id: &str, step: usize) {
        let label = format!("Connection interrupted - retrying {attempt}/3");
        {
            let mut st = self.live_status.write();
            st.network_prompt = Some(label.clone());
            st.offline_retry = Some(label.clone());
            st.status_text = label.clone();
            st.thinking_text = label.clone();
        }
        self.traces.push_event(run_id, TraceEvent::new(
            step, TraceEventKind::StatusUpdate, "Network retry", &label,
        ));
        tokio::select! {
            _ = self.hub.cancelled() => {}
            _ = tokio::time::sleep(Duration::from_secs(1 << (attempt - 1))) => {}
        }
        if let Some(monitor) = offline.filter(|m| m.can_probe()) {
            let waiting = "No internet - waiting for the connection".to_string();
            {
                let mut st = self.live_status.write();
                st.network_prompt = Some(waiting.clone());
                st.offline_retry = Some(waiting.clone());
                st.status_text = waiting.clone();
                st.thinking_text = waiting;
            }
            let deadline = Instant::now() + Duration::from_secs(60);
            while !self.hub.is_cancelled() && Instant::now() < deadline && monitor.probe(true).await.is_offline() {
                tokio::select! {
                    _ = self.hub.cancelled() => {}
                    _ = tokio::time::sleep(Duration::from_secs(2)) => {}
                }
            }
        }
        let mut st = self.live_status.write();
        st.offline_retry = None;
        st.network_prompt = None;
    }

    /// Run a desktop task with live speech and UIA steering.
    pub async fn run_task(
        &self,
        initial_goal: impl Into<String>,
        cfg: AppConfig,
        pinned_hwnd: Option<isize>,
    ) -> Result<AgentRunOutcome> {
        let mut events = self.hub.subscribe();
        let text = initial_goal.into();
        let initial = SteerEvent::text_final(&text, text.split_whitespace().count());
        self.run_with_events(initial, cfg, pinned_hwnd, None, &mut events).await
    }

    pub async fn run_with_events(
        &self, mut input: SteerEvent, cfg: AppConfig, pinned_hwnd: Option<isize>,
        resume: Option<&AgentRunOutcome>, steer_rx: &mut tokio::sync::broadcast::Receiver<SteerEvent>,
    ) -> Result<AgentRunOutcome> {
        let started = Instant::now();
        input.text = input.text.trim().to_string();
        {
            let mut status = self.live_status.write();
            anyhow::ensure!(!status.running, "Another task is already active");
            self.hub.reset_for_run();
            #[cfg(target_os = "linux")]
            {
                anyhow::ensure!(
                    input.queued_epoch.is_none_or(|epoch| epoch == self.hub.cancel_epoch()),
                    "Cancelled by user."
                );
                self.hub.set_task_active(true);
            }
            status.running = true;
            status.human_suspended = false;
            status.paused_tasks.clear();
            status.activity = Activity::Reading;
            status.output_text.clear();
            status.draft_text.clear();
            status.output_clock.clear();
            status.tool_caption = None;
            status.action_flash = None;
            status.output_updated_at = None;
        }
        // RAII guard guarantees `live_status.running` ALWAYS resets to `false` and any open
        // D4.0 attempt span is closed explicitly as `Incomplete` on ANY early return, error,
        // cancel, or unwind — the Notch Stop button and trace span can NEVER get stuck!
        struct RunActiveGuard {
            hub: SteeringHub,
            live_status: Arc<RwLock<LiveStatus>>,
            dom_watch_flag: Option<Arc<std::sync::atomic::AtomicBool>>,
            traces: TraceStore,
            run_id: Arc<RwLock<Option<String>>>,
            started: Instant,
        }
        impl Drop for RunActiveGuard {
            fn drop(&mut self) {
                #[cfg(target_os = "linux")]
                self.hub.set_task_active(false);
                self.hub.disarm_takeover();
                let mut st = self.live_status.write();
                st.running = false;
                st.human_suspended = false;
                st.paused_tasks.clear();
                st.draft_text.clear();
                st.offline_retry = None;
                st.activity = Activity::Idle;
                if let Some(ref flag) = self.dom_watch_flag {
                    flag.store(false, std::sync::atomic::Ordering::SeqCst);
                }
                if let Some(ref id) = *self.run_id.read() {
                    self.traces.close_open_attempts(
                        id,
                        AttemptOutcome::Incomplete,
                        self.started.elapsed().as_millis() as u64,
                        "run exited with open attempt span",
                    );
                }
            }
        }
        let guard_run_id: Arc<RwLock<Option<String>>> = Arc::new(RwLock::new(None));
        let _run_guard = RunActiveGuard {
            hub: self.hub.clone(),
            live_status: Arc::clone(&self.live_status),
            dom_watch_flag: self.dom_watch_flag.clone(),
            traces: self.traces.clone(),
            run_id: Arc::clone(&guard_run_id),
            started,
        };
        struct ObserverGuard<'a>(&'a crate::observer::ObservationRing, &'a SessionPreparer);
        impl Drop for ObserverGuard<'_> {
            fn drop(&mut self) {
                self.0.set_active(false);
                self.1.invalidate_snapshot();
            }
        }
        let _observer_guard = ObserverGuard(&self.observer, &self.preparer);

        if let Some(ref flag) = self.dom_watch_flag {
            flag.store(cfg.dom_event_steering, std::sync::atomic::Ordering::SeqCst);
        }

        let (run_id, offset) = resume.and_then(|prior| {
            let id = &prior.run_id;
            self.traces.resume(id, &input.text).map(|step| {
                self.traces.update_model_info(id, cfg.provider.id(), &cfg.model, cfg.reasoning_effort.as_str());
                (id.to_string(), step)
            })
        }).unwrap_or_else(|| (self.traces.start_run(RunTrace::new(
            &input.text, cfg.provider.id(), &cfg.model, cfg.reasoning_effort.as_str(),
        )), 0));
        *guard_run_id.write() = Some(run_id.clone());
        let attempt_id = self.traces.start_attempt(
            &run_id,
            CorrelationIds {
                session_id: input.session,
                utterance_id: input.utterance,
                transcript_revision: Some(input.revision),
                intent_generation: Some(self.hub.intent_generation()),
                ..Default::default()
            },
        );
        self.traces.update_attempt(&run_id, attempt_id, |s| {
            if let Some(onset) = input.speech_onset_ms {
                AttemptSpan::record_earliest(&mut s.audio_cue_ms, onset);
            }
            if let Some(lv) = input.last_voiced_ms {
                s.last_voiced_ms = Some(lv);
            }
            if input.is_final {
                AttemptSpan::record_earliest(&mut s.final_received_ms, started.elapsed().as_millis() as u64);
            } else {
                AttemptSpan::record_earliest(&mut s.partial_emitted_ms, started.elapsed().as_millis() as u64);
                AttemptSpan::record_earliest(&mut s.usable_intent_ms, started.elapsed().as_millis() as u64);
            }
        });

        {
            let mut st = self.live_status.write();
            st.running = true;
            st.step = 0;
            st.goal = input.text.clone();
            st.status_text = format!("Starting: {}", input.text);
            st.thinking_text.clear();
            st.tool_text.clear();
            st.last_run_id = Some(run_id.clone());
        }

        let continuation = resume.filter(|prev| prev.run_id == run_id && input.extends(&prev.latest_input));
        let event = if continuation.is_some() {
            TraceEvent::new(offset, TraceEventKind::WordSteer,
                format!("Live continuation ({} words)", input.word_count), format!("Full: \"{}\"", input.text))
        } else {
            TraceEvent::new(offset, TraceEventKind::RunStarted,
                format!("Started ({} · {})", cfg.provider.short_name(), cfg.model), format!("Goal: {}", input.text))
        };
        self.traces.push_event(&run_id, event);
        use crate::dialogue::Capture;
        let mut dialogue = crate::dialogue::Dialogue::start(self, &cfg, &run_id, resume.map(|p| &p.transcript));
        self.accepted_input(InputKind::Initial, &input);
        #[cfg(target_os = "linux")]
        if let Some(ready) = &self.live_input_ready {
            let _ = ready.try_send(());
        }

        // Capture initial foreground (or pinned sandbox) UIA DOM (reusing fresh SessionPreparer cache!)
        // Race against `hub.cancelled()` so pressing Stop during a heavy browser UIA scan aborts in <1ms!
        let prepared_snapshot = || {
            if self.hub.is_cancelled() {
                return None;
            }
            let ticket = self.observer.ticket();
            let snap = self.preparer.fresh_snapshot(Duration::from_millis(350), ticket)?;
            self.observer.accepts(ticket).then_some(snap)
        };
        let mut last_snap: Option<UiSnapshot> = match pinned_hwnd {
            None if crate::local::early_launch(&input, Some(&self.executor.apps)).is_some() => {
                prepared_snapshot()
            }
            Some(hwnd) => {
                let _ = self.executor.focus_hwnd(hwnd);
                tokio::select! {
                    biased;
                    _ = self.hub.cancelled() => None,
                    snap = async {
                        tokio::time::sleep(std::time::Duration::from_millis(80)).await;
                        self.executor.uia.snapshot_window(hwnd, 90).await.ok()
                    } => snap,
                }
            }
            None => match prepared_snapshot() {
                Some(cached) => Some(cached),
                None => tokio::select! {
                    biased;
                    _ = self.hub.cancelled() => None,
                    snap = self.executor.uia.snapshot_foreground(VIEW_NODES) => snap.ok(),
                },
            },
        };

        // Structured TaskRecord preserving constraints, target bindings, pending draft slots,
        // and recent canvas shape geometry across consecutive turns in the same session!
        let mut task_record = match resume.and_then(|p| p.task_record.clone()) {
            Some(mut prev_rec) if resume.is_some_and(|p| p.run_id == run_id) => {
                if prev_rec.try_fill_pending_draft(&input) {
                    self.traces.push_event(
                        &run_id,
                        TraceEvent::new(
                            offset,
                            TraceEventKind::LocalDecision,
                            "Filled pending draft slot",
                            prev_rec.status_report(),
                        ),
                    );
                } else {
                    prev_rec.ingest_utterance(&input);
                }
                prev_rec
            }
            Some(prev_rec) => {
                let mut fresh = TaskRecord::from_utterance(&input);
                if last_snap.as_ref().is_some_and(is_canvas_app_snap) {
                    fresh.canvas_shapes = prev_rec.canvas_shapes;
                }
                fresh
            }
            _ => TaskRecord::from_utterance(&input),
        };
        let mut active_canvas_tool = String::from("Shape");
        let mut last_canvas_click_xy: Option<(i32, i32)> = None;
        let mut last_hotkey_was_select_all = false;
        if let Some(onset) = input.speech_onset_ms {
            self.traces.update_metrics(&run_id, |m| {
                m.speech_onset_ms = Some(onset);
                if input.is_final {
                    m.final_transcript_ms = Some(started.elapsed().as_millis() as u64);
                } else {
                    m.first_intent_ms = Some(started.elapsed().as_millis() as u64);
                }
            });
        }
        let mut exec_gate = ExecutionGate::new();
        if last_snap.is_some() {
            exec_gate.note_dom_refreshed();
        }
        let mut first_dispatch_recorded = false;
        let mut first_effect_recorded = false;
        let mut exec_total_ms = 0u64;
        let mut verify_total_ms = 0u64;
        let mut model_calls_count = 0usize;
        let mut model_executed_actions = 0usize;
        let mut non_nav_actions_executed = 0usize;
        let mut annotation_succeeded = false;
        let mut unexecuted_done_rejects = 0usize;
        let mut premature_done_rejects = 0usize;
        let mut requested_readback = false;
        let mut missing_visual_checks = 0usize;
        let mut saw_visual_on_last_turn: bool;
        let mut local_actions_count = 0usize;
        let mut streamed_actions_count = 0usize;
        let mut started_before_speech_end = false;
        let mut verification_state = VerificationState::Executed;
        let mut full_uia_count = 0usize;
        let mut targeted_uia_count = 0usize;
        let mut local_cv_checks = 0usize;
        let mut observation_wait_ms = 0u64;
        let mut observation = LastObservation::default();
        let mut routes = crate::route_watch::RouteWatch::default();
        let mut missed_watch = None;
        let mut watch_review = None;
        let mut image_dedup = crate::verify::ImageDeduplicator::new();
        let account_scope_key = format!(
            "{}:{:?}",
            cfg.provider.id(),
            cfg.account_id(&cfg.provider)
        );
        let mut active_lens_prompt: Option<String> = None;
        let mut last_point = None;
        let mut pending_images: Vec<ChatImage> = Vec::new();
        let mut view_baseline = ViewBaseline::default();
        if last_snap.is_some() {
            full_uia_count += 1;
        }

        // Resolve any active Dive Lens visual selection ONCE (ShowMe / AssistMe / DoIt)
        if let Some(sel) = self.lens.current() {
            let capture = Capture::start(dialogue.as_ref());
            let resolved = resolve_lens_selection(&self.executor.uia, &sel).await;
            self.traces.push_event(
                &run_id,
                TraceEvent::new(
                    offset,
                    TraceEventKind::LensSelection,
                    format!("Dive Lens ({:?})", sel.mode),
                    &resolved.prompt_block,
                ),
            );
            active_lens_prompt = Some(resolved.prompt_block);
            if let Some(crop) = resolved.crop_image {
                let encoded = crop.base64_data.len() as u64;
                self.traces.record_image_telemetry(
                    &run_id,
                    ImageTelemetry {
                        source: ImageSourceKind::LensCrop,
                        step: offset,
                        width: 0,
                        height: 0,
                        encoded_bytes: encoded,
                        request_bytes: None,
                        hash_fnv64: fnv1a_64(crop.base64_data.as_bytes()),
                        encode_ms: 0,
                        provider_delivered: false,
                        monotonic_ms: Some(started.elapsed().as_millis() as u64),
                    },
                );
                capture.finish(&crop, Some(sel.window_hwnd));
                pending_images.push(crop);
            }
        }

        if let Some(ref snap) = last_snap {
            self.record_snapshot_visit(snap);
            self.traces.push_event(
                &run_id,
                TraceEvent::new(
                    offset,
                    TraceEventKind::DomSnapshot,
                    format!("Initial UIA DOM ({} nodes)", snap.nodes.len()),
                    snap.to_compact_prompt(VIEW_NODES),
                )
                .with_duration(snap.captured_ms),
            );
        }
        let mut verification_frame = false;
        let mut parse_failures = 0;
        let mut provider_blocked = false;
        let mut reminded_renderer = false;
        let mut reminded_desktop = false;
        let mut reminded_annotate = false;
        let mut task_created_at = Instant::now();
        let mut last_action_report = String::new();
        let mut retargeted_scroll = None;
        let mut last_tool_sig = String::new();
        let mut repeat_count = 0usize;
        let mut recovery_note = String::new();
        let mut recovery_effort_turns = 0usize;
        let mut local_reflex_tried_rev: Option<(Option<u64>, u64)> = None;
        let mut needs_visual_verify = false;
        let mut verify_passes = 0usize;
        const MAX_VISUAL_VERIFY_PASSES: usize = 2;
        let mut final_success = false;
        let mut final_quiet = false;
        #[cfg(target_os = "linux")]
        let mut silent = false;
        #[cfg(not(target_os = "linux"))]
        let silent = false;
        let mut final_summary = String::new();
        let mut steps_taken = 0usize;
        let mut task_actions_taken = 0usize;
        let mut task_drew = false;
        let mut empty_canvas_rejects = 0usize;
        let mut committed_prefix = String::new();

        let mut cfg = cfg;
        if cfg.realtime_mode {
            cfg.cursor_glide_ms = 0;
        }
        self.observer.set_active(true);
        // A run pinned to one window still gets Live Eyes: the observer is pointed at that window.
        self.observer.set_target_hwnd(pinned_hwnd);
        self.observer.set_visual_eyes_active(
            cfg.local_reflex_enabled && buadive_providers::discover_dive_vision().has_vision(),
            &input.text,
        );

        let mut account = cfg.account_id(&cfg.provider);
        let mut providers = self.providers.for_account(account).with_cli_isolation(cfg.cli_isolation_enabled());
        let mut model_signature = signature(&cfg, account);
        let mut model_label = cfg.model_pill_label();
        // A conversation is replaced when it nears the model's window (see `session_chain`).
        // Transports that report no size are replaced after this many turns, with a sidecar
        // summary and a standby session warmed shortly before.
        let (mut max_turns_per_session, mut precompact_turn) = turn_limits(&cfg.provider);
        // A session read back from disk is the same session, in a new run.
        let same_chain = |p: &&AgentRunOutcome| p.run_id == run_id || p.restored_at.is_some();
        let switched_model = resume.filter(|p| p.run_id == run_id && p.model_signature != model_signature);
        let same_acp_context = resume.is_some_and(|p| {
            p.used_provider && p.run_id == run_id && p.model_signature == model_signature
        });
        let mut needs_session = !same_acp_context;
        let mut used_provider = same_acp_context;
        let mut provider_turns_in_session = if same_acp_context {
            resume.map_or(0, |p| p.provider_turns_in_session)
        } else {
            0
        };
        let mut prior_history: Vec<SessionTurn> = resume
            .map(|p| p.history.clone())
            .unwrap_or_default();
        let mut total_history_turns: usize = resume
            .map(|p| p.total_history_turns.max(p.history.len()))
            .unwrap_or(0);
        let mut compacted_memory: Option<CompactedMemory> = resume
            .filter(same_chain)
            .and_then(|p| p.compacted.clone())
            .filter(|c| c.is_fresh_for_generation(self.hub.intent_generation()));
        let mut precompact_slot: Arc<RwLock<Option<CompactedMemory>>> = Arc::new(RwLock::new(None));
        let mut precompact_launched = false;
        let mut recent_actions: Vec<String> = resume
            .map(|p| p.recent_actions.clone())
            .unwrap_or_default();
        let mut total_actions_count = resume.filter(same_chain)
            .map_or(recent_actions.len(), |p| p.total_actions_count);
        let mut context_fill = resume.filter(|_| same_acp_context).and_then(|p| p.context);
        let mut live = resume.and_then(|p| p.live.clone());
        let mut transcript = resume.map(|p| p.transcript.clone()).unwrap_or_default();
        let run_started_at = chrono::Local::now().timestamp();
        let mut chosen = self.live_settings.as_ref().map(|read| model_choice(&read()));
        let mut switched_mid_task = false;

        // T3-style Provider Context Handoff when user switches provider/model mid-session!
        let mut handoff_packet: Option<String> = None;
        if let Some(prev) = switched_model {
            // The model being left writes down what it knows while its conversation lasts.
            if prev.used_provider {
                if let Some(notes) = self.write_notes(prev.live.as_ref(), prev.context, &input.text, "").await {
                    transcript.notes(&notes);
                    self.executor.memory.append_session_summary(&input.text, &notes);
                }
            }
            live = None;
            let mut packet = session_chain::switched(&prev.model_label, &model_label, &transcript);
            let mem = self.executor.memory.compact_prompt_context(1100);
            if !mem.is_empty() {
                packet.push_str(&mem);
            }
            let visible_note = format!(
                "Handed off {} turn(s) and {} action(s) from {} -> {}",
                prev.history.len(),
                prev.total_actions_count,
                prev.model_label,
                model_label
            );
            self.traces.push_event(
                &run_id,
                TraceEvent::new(
                    offset,
                    TraceEventKind::ContextHandoff,
                    format!("Handoff · {} → {}", prev.model_label, model_label),
                    visible_note,
                ),
            );
            handoff_packet = Some(packet);
        } else if let Some(saved) = resume.and_then(|p| p.restored_at) {
            let mut packet = session_chain::restored(saved, &transcript);
            // A sidecar summary is not in the log; the conversation's own notes are.
            if let Some(summary) = compacted_memory.as_ref().map(|c| c.summary.trim()).filter(|s| !packet.contains(s)) {
                packet.push_str(&format!("[EARLIER SUMMARY]:\n{summary}\n"));
            }
            handoff_packet = Some(packet);
        }
        transcript.user(&input.text);
        let mut logged_goal = input.text.clone();
        // Keep a separate checkpoint for each unfinished task. Never queue stale model
        // steps or screen coordinates: resumption always starts from a fresh observation.
        let cancel_epoch = self.hub.cancel_epoch();
        let mut recall = resume
            .filter(|p| p.restored_at.is_some() || (p.run_id == run_id && p.cancel_epoch == cancel_epoch))
            .map(|p| p.recall.clone()).unwrap_or_default();
        let mut pending = resume.filter(|p| p.run_id == run_id && p.cancel_epoch == cancel_epoch)
            .map(|p| p.pending_tasks.clone()).unwrap_or_default();
        self.live_status.write().set_paused_tasks(&pending);
        let mut transition: Option<Change> = None;
        let mut round = 0usize;
        let mut retry_attempts = 0u8;
        let linux_independent = cfg!(target_os = "linux") && cfg.pointer_independent_mode;
        let readiness_ttl = cfg.readiness_ttl();
        let mut model_ready = cfg.saves_model_requests() || providers.is_ready_cached(
            &cfg.provider,
            cfg.api(),
            &cfg.model,
            cfg.reasoning_effort,
            cfg.codex_fast_enabled(),
            readiness_ttl,
        );
        #[cfg(target_os = "linux")]
        let mut jev_hint = None;
        #[cfg(target_os = "linux")]
        let mut tried_jev = false;
        let mut bot_game: Option<crate::bot::Game> = None;
        let mut progress = Progress::default();
        #[cfg(target_os = "linux")]
        let mut cookie_opened = false;

        let mut escalation = crate::model_profile::EscalationTracker::new(2);
        let mut planned_ahead = false;
        let mut drawing_turns = 0;
        let mut strong_plan = String::new();
        let app_notes = buadive_core::AppNotesStore::load();
        #[cfg(target_os = "macos")]
        self.hub.arm_takeover();
        'planning: loop {
            if cfg.model.trim().is_empty() {
                final_summary = "No model selected. Choose a model in Settings.".into();
                self.traces.push_event(&run_id, TraceEvent::new(offset,TraceEventKind::Error,"Model required",&final_summary));
                break;
            }
            if self.hub.is_cancelled() {
                let cancel_t0 = Instant::now();
                let _ = emergency_release_all_inputs();
                exec_gate.on_cancel();
                let ack_ms = cancel_t0.elapsed().as_millis() as u64;
                self.traces.update_metrics(&run_id, |m| m.cancel_ack_ms = Some(ack_ms));
                final_success = false;
                final_summary = "Cancelled by user.".into();
                break;
            }
            if self.hub.is_suspended() {
                let _ = emergency_release_all_inputs();
                if let Some(cursor) = &self.executor.cursor {
                    cursor.hide();
                }
                exec_gate.on_cancel();
                self.live_status.write().draft_text.clear();
                final_success = false;
                final_summary.clear();
                self.preparer.invalidate_snapshot();
                pending_images.clear();
                *self.executor.last_shot.lock() = None;
                let _ = buadive_cursor::clear_screen_annotations();
                self.executor.numbers.clear();
                transition = None;
                let target = last_snap.as_ref().map(|snap| snap.window.clone());
                let Some((snapshot, image)) = self.wait_for_human_resume(&cfg, &input, target.as_ref(), steer_rx).await else {
                    if !self.hub.is_cancelled() {
                        final_summary = "Stopped while the task was paused.".into();
                        break 'planning;
                    }
                    continue 'planning;
                };
                self.record_snapshot_visit(&snapshot);
                exec_gate.note_dom_refreshed();
                last_snap = Some(snapshot);
                pending_images.push(image);
                observation.latest = None;
                view_baseline.clear();
                progress = Progress::default();
                strong_plan.clear();
                planned_ahead = false;
                round = round.saturating_sub(1);
                needs_session = true;
                recovery_note = "The user took over and may have edited the task's target. Replan using the new screenshot and accessibility tree. Keep the user's edits and do not replay partially completed work or use old coordinates. Ask if the target or remaining work is unclear.".into();
                last_action_report = if last_action_report.is_empty() {
                    "Human takeover interrupted execution. An action may have completed partially.".into()
                } else {
                    format!("{last_action_report}\nHuman takeover interrupted execution. Verify any partial effects against the new screen.")
                };
                self.live_status.write().activity = Activity::Reading;
            }
            pending.retain(|old| {
                let keep = old.status.is_pending();
                if !keep { recall.discard(&old.input.text); }
                keep
            });
            if let Some(change) = transition.take() {
                bot_game = None;
                #[cfg(target_os = "linux")]
                { cookie_opened = false; }
                let step = offset + steps_taken;
                let log = |title: &str, detail: &str| self.traces.push_event(&run_id,
                    TraceEvent::new(step, TraceEventKind::StatusUpdate, title, detail));
                if let Some(ref flag) = self.dom_watch_flag {
                    flag.store(cfg.dom_event_steering, std::sync::atomic::Ordering::SeqCst);
                }
                let mut restore = None;
                if let Change::Interrupt(next) | Change::Replace(next) = &change {
                    self.accepted_input(InputKind::FollowUp, next);
                    if next.is_final {
                        pending.retain(|old| {
                            !agenda::retires_game(&old.input.text, &next.text)
                                && !agenda::retires_closed_app(&old.input.text, &next.text)
                        });
                    }
                }
                match change {
                    Change::Stop => {
                        let cancel_t0 = Instant::now();
                        let _ = emergency_release_all_inputs();
                        exec_gate.on_cancel();
                        self.hub.request_cancel();
                        let ack_ms = cancel_t0.elapsed().as_millis() as u64;
                        self.traces.update_metrics(&run_id, |m| m.cancel_ack_ms = Some(ack_ms));
                        final_summary = "Cancelled by user.".into();
                        break;
                    }
                    Change::DropPrevious | Change::DropOriginal => {
                        if !pending.is_empty() {
                            let index = if matches!(change, Change::DropOriginal) { 0 } else { pending.len() - 1 };
                            let old = pending.remove(index);
                            recall.discard(&old.input.text);
                            if old.status.claim() {
                                log("Discarded paused task", &old.input.text);
                            }
                        }
                        self.live_status.write().set_paused_tasks(&pending);
                        recovery_note = "Continue the current task only. Check progress before acting.".into();
                        continue;
                    }
                    Change::Discard | Change::Finished => {
                        let finished = matches!(change, Change::Finished);
                        if silent {
                            // Restore the paused task without publishing or saving a reply.
                            final_summary.clear();
                        } else if final_success {
                            prior_history.push(SessionTurn { goal: input.text.clone(), summary: final_summary.clone() });
                            total_history_turns += 1;
                            transcript.reply(&final_summary);
                            self.executor.memory.append_session_turn(&input.text, &final_summary);
                            recall.remember(&input.text, Some(&final_summary));
                            log("Interruption completed", &final_summary);
                            self.live_status.write().publish_reply(&final_summary);
                        } else {
                            recall.discard(&input.text);
                            log("Discarded current task", &input.text);
                        }
                        let mut next_restore = None;
                        while let Some(old) = pending.pop() {
                            if old.queued {
                                if finished && old.status.claim() {
                                    next_restore = Some(old);
                                    break;
                                }
                                continue;
                            }
                            if agenda::retires_game(&old.input.text, &input.text) {
                                log("Retired stopped game", &old.input.text);
                                continue;
                            }
                            if agenda::retires_closed_app(&old.input.text, &input.text) {
                                log("Retired closed-app paused task", &old.input.text);
                                continue;
                            }
                            if old.created_at.elapsed() > Duration::from_secs(35)
                                || agenda::is_ephemeral_paused_goal(&old.input.text)
                            {
                                log("Retired stale paused task", &old.input.text);
                                continue;
                            }
                            if last_snap
                                .as_ref()
                                .is_some_and(|s| crate::local::navigation_reached(&old.input.text, s))
                            {
                                log("Retired completed paused navigation", &old.input.text);
                                continue;
                            }
                            if !old.status.claim() {
                                continue;
                            }
                            next_restore = Some(old);
                            break;
                        }
                        let Some(old) = next_restore else {
                            if silent { break; }
                            if finished {
                                self.traces.push_event(
                                    &run_id,
                                    TraceEvent::new(step, TraceEventKind::RunCompleted, "Done", &final_summary),
                                );
                            } else {
                                final_summary = "Discarded the current task.".into();
                            }
                            break;
                        };
                        if old.queued {
                            input = old.input;
                            task_record.reset_for_unrelated_task(&input);
                            task_created_at = Instant::now();
                            log("Starting queued task", &input.text);
                        } else {
                            restore = Some(old);
                        }
                    }
                    Change::Interrupt(next) => {
                        // D4.2: Never stash a destructive, completed, closed-app, or stale task onto the paused stack!
                        if agenda::clears_pending_on_replace(&next.text) {
                            for old in pending.drain(..) {
                                recall.discard(&old.input.text);
                                log("Retired abandoned paused task", &old.input.text);
                            }
                        } else if last_snap.as_ref().is_some_and(|s| crate::local::navigation_reached(&input.text, s)) {
                            log("Retired completed navigation", &input.text);
                        } else if agenda::retires_closed_app(&input.text, &next.text) {
                            log("Retired closed-app task before detour", &input.text);
                        } else if agenda::is_destructive_goal(&input.text) {
                            log("Dropped destructive goal before detour (never auto-resumed)", &input.text);
                        } else if agenda::is_ephemeral_paused_goal(&input.text)
                            || task_created_at.elapsed() > Duration::from_secs(35)
                        {
                            if input.is_final && !agenda::is_ephemeral_paused_goal(&input.text) {
                                recall.remember(&input.text, None);
                            }
                            log("Dropped ephemeral task before detour", &input.text);
                        } else {
                            if input.is_final { recall.remember(&input.text, None); }
                            log("Paused task", &input.text);
                            pending.push(Paused {
                                queued: false,
                                status: PausedTaskStatus::new(input.text.clone()),
                                input: input.clone(),
                                record: Some(task_record.clone()),
                                prefix: std::mem::take(&mut committed_prefix),
                                actions: std::mem::take(&mut recent_actions),
                                last_result: std::mem::take(&mut last_action_report),
                                window: last_snap.as_ref().map(|s| s.window.clone()),
                                verify: needs_visual_verify, passes: verify_passes, round, drew: task_drew,
                                created_at: task_created_at,
                            });
                            // Keep at most 2 paused tasks so nested detours resume cleanly while
                            // 35s TTL + ephemeral/closed-app filters prevent zombie task stacks.
                            pending.retain(|old| old.status.is_pending());
                            while pending.len() > 2 {
                                pending.remove(0);
                            }
                        }
                        // Switching to an explicit detour invalidates inherited edit/send bindings!
                        task_record.reset_for_unrelated_task(&next);
                        task_created_at = Instant::now();
                        input = next;
                    }
                    Change::Replace(next) => {
                        log("Replaced task", &input.text);
                        // Navigation can be a detour to the work a user just described.
                        // Preserve the request as context only, without scheduling a resume.
                        if input.is_final && !agenda::is_ephemeral_paused_goal(&input.text)
                            && ["go back", "return to ", "switch back to "].iter()
                                .any(|p| next.text.trim().to_ascii_lowercase().starts_with(p))
                        {
                            recall.remember(&input.text, None);
                        }
                        let is_consecutive_scroll = crate::local::is_scroll_command(&input.text)
                            && crate::local::is_scroll_command(&next.text);
                        if !is_consecutive_scroll {
                            if agenda::clears_pending_on_replace(&next.text) {
                                for old in pending.drain(..) {
                                    recall.discard(&old.input.text);
                                    log("Retired abandoned paused task", &old.input.text);
                                }
                            } else {
                                pending.retain(|old| {
                                    let keep = old.created_at.elapsed() <= Duration::from_secs(35)
                                        && !agenda::is_ephemeral_paused_goal(&old.input.text)
                                        && !agenda::retires_closed_app(&old.input.text, &next.text);
                                    if !keep {
                                        log("Retired stale paused task", &old.input.text);
                                    }
                                    keep
                                });
                            }
                        }
                        if is_consecutive_scroll {
                            task_record.ingest_utterance(&next);
                        } else {
                            task_record.reset_for_unrelated_task(&next);
                        }
                        task_created_at = Instant::now();
                        input = next;
                    }
                }
                pending_images.clear();
                observation.latest = None;
                view_baseline.clear();
                verification_frame = false;
                parse_failures = 0;
                reminded_renderer = false;
                reminded_desktop = false;
                reminded_annotate = false;
                progress = Progress::default();
                last_tool_sig.clear();
                repeat_count = 0;
                recovery_effort_turns = 0;
                local_reflex_tried_rev = None;
                handoff_packet = None;
                needs_session = true;
                provider_turns_in_session = 0;
                precompact_launched = false;
                final_success = false;
                final_summary.clear();
                #[cfg(target_os = "linux")]
                {
                    silent = false;
                    final_quiet = false;
                }
                // A summary in flight belongs to the outgoing task.
                precompact_slot = Arc::new(RwLock::new(None));
                if let Some(old) = restore {
                    input = old.input;
                    task_record = old.record.unwrap_or_else(|| TaskRecord::from_utterance(&input));
                    committed_prefix = old.prefix;
                    recent_actions = old.actions;
                    task_actions_taken = recent_actions.len();
                    task_drew = old.drew;
                    empty_canvas_rejects = 0;
                    last_action_report = old.last_result;
                    needs_visual_verify = old.verify;
                    verify_passes = old.passes;
                    round = old.round.saturating_sub(1);
                    task_created_at = old.created_at;
                    log("Resuming task", &input.text);
                    let mut window_note = String::new();
                    if let Some(win) = old.window {
                        // Never auto-refocus BUA Dive's own companion window when resuming a task!
                        if !buadive_uia::is_self_window(&win) {
                            window_note = format!("Previously active window: {} ({}).", win.title, win.process_name);
                            // Check identity before restoring focus. A handle may have been recycled.
                            if pinned_hwnd.is_none() && win.hwnd != 0 && !win.process_name.is_empty()
                                && self.executor.uia.list_windows().await.is_ok_and(|wins|
                                    wins.iter().any(|w| w.hwnd == win.hwnd && w.process_name == win.process_name
                                        && w.title == win.title)) && !self.hub.is_cancelled() {
                                let _ = self.executor.focus_hwnd(win.hwnd);
                            }
                        }
                    }
                    recovery_note = format!(
                        "[RESUMED TASK] {window_note} Check the current window and restore the right app/tab before acting. Continue unfinished work only. Never repeat completed actions or use old element IDs. Recent progress:\n{}",
                        recent_actions.join("\n"));
                    if last_action_report.is_empty() && !recent_actions.is_empty() {
                        last_action_report = recent_actions.join("\n");
                    }
                } else {
                    log("New active task", &input.text);
                    round = 0;
                    task_actions_taken = 0;
                    task_drew = false;
                    empty_canvas_rejects = 0;
                    non_nav_actions_executed = 0;
                    annotation_succeeded = false;
                    premature_done_rejects = 0;
                    requested_readback = false;
                    needs_visual_verify = false;
                    verify_passes = 0;
                    committed_prefix.clear();
                    recent_actions.clear();
                    last_action_report.clear();
                    recovery_note.clear();
                }
                self.traces.update_goal(&run_id, &input.text);
                {
                    let mut st = self.live_status.write();
                    st.goal = input.text.clone();
                    st.activity = Activity::Reading;
                    st.action_flash = None;
                    st.tool_caption = None;
                    st.thinking_text.clear();
                    st.tool_text.clear();
                    st.set_paused_tasks(&pending);
                    st.status_text = format!("{} · {} paused", input.text, st.paused_tasks.len());
                }
                last_snap = match pinned_hwnd {
                    Some(hwnd) => tokio::select! {
                        biased;
                        _ = self.hub.suspended() => continue 'planning,
                        _ = self.hub.cancelled() => None,
                        snap = self.executor.uia.snapshot_window(hwnd, 90) => snap.ok(),
                    },
                    None if crate::local::is_scroll_command(&input.text)
                        && last_snap.as_ref().is_some_and(|s| buadive_cursor::foreground_window_rect()
                            .is_some_and(|w| w.0 == s.window.hwnd)) => last_snap.take(),
                    None if last_action_report.is_empty() && crate::local::early_launch(&input, Some(&self.executor.apps)).is_some() => None,
                    None => tokio::select! {
                        biased;
                        _ = self.hub.suspended() => continue 'planning,
                        _ = self.hub.cancelled() => None,
                        snap = self.executor.uia.snapshot_foreground(VIEW_NODES) => snap.ok(),
                    },
                };
                if self.hub.is_cancelled() { continue; }
            }
            round += 1;
            let actions_before_turn = local_actions_count + streamed_actions_count;
            let continuous_mode = is_continuous_until_stop_goal(&input.text);
            if !continuous_mode && cfg.max_steps > 0 && round > cfg.max_steps {
                break;
            }
            steps_taken += 1;
            let step = offset + steps_taken;
            if self.hub.is_cancelled() {
                final_summary = "Cancelled by user.".into();
                self.traces.push_event(
                    &run_id,
                    TraceEvent::new(step, TraceEventKind::RunCancelled, "Run Cancelled", &final_summary),
                );
                break;
            }

            if logged_goal != input.text {
                transcript.user(&input.text);
                logged_goal.clone_from(&input.text);
            }

            // A model picked in settings takes over the running task, with the whole session.
            if let Some(settings) = self.live_settings.as_ref().map(|read| read()) {
                if chosen.as_ref() != Some(&model_choice(&settings)) {
                    chosen = Some(model_choice(&settings));
                    switched_mid_task = true;
                    // Never send the next account's observations to the previous one.
                    if let Some(mut chat) = dialogue.take() {
                        chat.merge(self, &mut transcript, &mut prior_history, &mut total_history_turns, &mut String::new());
                    }
                    if used_provider && !needs_session {
                        if let Some(notes) = self.write_notes(live.as_ref(), context_fill, &input.text, &last_action_report).await {
                            transcript.notes(&notes);
                            self.executor.memory.append_session_summary(&input.text, &notes);
                            compacted_memory = Some(checkpoint(notes, total_history_turns, total_actions_count));
                        }
                    }
                    let from = model_label.clone();
                    cfg.provider = settings.provider.clone();
                    cfg.model = settings.model.clone();
                    cfg.reasoning_effort = settings.reasoning_effort;
                    cfg.codex_fast = settings.codex_fast;
                    cfg.cli_isolation = settings.cli_isolation;
                    cfg.accounts = settings.accounts.clone();
                    cfg.byok = settings.byok.clone();
                    account = cfg.account_id(&cfg.provider);
                    providers = self.providers.for_account(account).with_cli_isolation(cfg.cli_isolation_enabled());
                    model_signature = signature(&cfg, account);
                    dialogue = crate::dialogue::Dialogue::start(self, &cfg, &run_id, Some(&transcript));
                    model_label = cfg.model_pill_label();
                    (max_turns_per_session, precompact_turn) = turn_limits(&cfg.provider);
                    model_ready = cfg.saves_model_requests() || providers.is_ready_cached(&cfg.provider, cfg.api(),
                        &cfg.model, cfg.reasoning_effort, cfg.codex_fast_enabled(), readiness_ttl);
                    needs_session = true;
                    used_provider = false;
                    provider_turns_in_session = 0;
                    context_fill = None;
                    live = None;
                    precompact_launched = false;
                    precompact_slot = Arc::new(RwLock::new(None));
                    let mut packet = session_chain::switched(&from, &model_label, &transcript);
                    packet.push_str(&self.executor.memory.compact_prompt_context(1100));
                    handoff_packet = Some(packet);
                    self.traces.update_model_info(&run_id, cfg.provider.id(), &cfg.model, cfg.reasoning_effort.as_str());
                    self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ContextHandoff,
                        format!("Handoff · {from} → {model_label}"), "Switched mid-task with the session log and notes."));
                    if self.hub.is_cancelled() {
                        continue 'planning;
                    }
                }
            }
            let window = session_chain::context_window(&cfg.provider, &cfg.model, context_fill.and_then(|c| c.window));

            // Background watermarked pre-compaction + standby session pre-warm shortly before the
            // rollover. Runs concurrently on an isolated sidecar session so the last turns
            // execute with ZERO interruption, and the rollover swaps in the compressed memory + verbatim
            // delta turns with 0ms stall!
            // Free-tier discipline: background model-based pre-warm & pre-compaction are disabled.
            // History is trimmed locally without spending Gemini quota.
            if false && session_chain::replace_near(context_fill, window, provider_turns_in_session, precompact_turn)
                && !session_chain::replace_due(context_fill, window, provider_turns_in_session, max_turns_per_session)
                && !precompact_launched
                && used_provider
            {
                precompact_launched = true;
                // 1) Pre-warm the NEXT standby session so the rollover skips ~1.2s session/new!
                let warm_providers = providers.clone();
                let warm_kind = cfg.provider.clone();
                let warm_model = cfg.model.clone();
                let warm_effort = cfg.reasoning_effort;
                let prompt = standby_system_prompt(&cfg);
                tokio::spawn(async move {
                    let _ = warm_providers
                        .warm_up_session(warm_kind, &warm_model, warm_effort, &prompt)
                        .await;
                });

                // 2) Compact older turns/actions in the background if there is real state to distill
                if let Some(digest_prompt) = build_precompaction_input(
                    compacted_memory.as_ref(),
                    &prior_history,
                    total_history_turns,
                    &recent_actions,
                    total_actions_count,
                    &input.text,
                ) {
                    let slot = Arc::clone(&precompact_slot);
                    let bg_providers = providers.clone();
                    let bg_kind = cfg.provider.clone();
                    let bg_byok = cfg.api().clone();
                    let bg_model = cfg.model.clone();
                    let snap_turns = total_history_turns;
                    let snap_actions = total_actions_count;
                    let snap_intent_gen = self.hub.intent_generation();
                    tokio::spawn(async move {
                        let t0 = Instant::now();
                        if let Ok(Some(summary)) = bg_providers
                            .compact_context(
                                &bg_kind,
                                &bg_byok,
                                &bg_model,
                                crate::prompt::compaction_prompt(),
                                &digest_prompt,
                            )
                            .await
                        {
                            let clean = summary.trim();
                            if !clean.is_empty() && clean.len() <= 1400 {
                                *slot.write() = Some(CompactedMemory {
                                    summary: clean.to_string(),
                                    covered_turns: snap_turns,
                                    covered_actions: snap_actions,
                                    elapsed_ms: t0.elapsed().as_millis() as u64,
                                    watermark_intent_generation: snap_intent_gen,
                                });
                            }
                        }
                    });
                }
            }

            // In long-running sessions, roll over the underlying ACP session so
            // turn #100 stays just as fast (~2s) as turn #1 without overflowing provider context!
            // Never block waiting for background pre-compaction: swap instantaneously if ready!
            if !needs_session
                && used_provider
                && session_chain::replace_due(context_fill, window, provider_turns_in_session, max_turns_per_session)
            {
                needs_session = true;
                provider_turns_in_session = 0;
                precompact_launched = false;
                let sidecar = precompact_slot.write().take();
                // Codex and Claude have no sidecar, so they write notes on the conversation
                // itself before it is dropped.
                if sidecar.is_none() && !ProviderCapabilities::for_kind(&cfg.provider).supports_sidecar_compaction {
                    let started_notes = Instant::now();
                    if let Some(notes) = self.write_notes(live.as_ref(), context_fill, &input.text, &last_action_report).await {
                        let held = context_fill.map_or_else(String::new, |c| format!("{} of {window} tokens held; ", c.used));
                        self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ContextHandoff,
                            "Context checkpoint",
                            format!("{held}wrote {} chars of notes in {}ms and started a fresh conversation", notes.chars().count(), started_notes.elapsed().as_millis())));
                        transcript.notes(&notes);
                        self.executor.memory.append_session_summary(&input.text, &notes);
                        compacted_memory = Some(checkpoint(notes, total_history_turns, total_actions_count));
                    } else {
                        self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                            "Context replaced without notes", "The fresh conversation reads the session log instead."));
                    }
                }
                context_fill = None;
                if let Some(ready) = sidecar {
                    if ready.is_fresh_for_generation(self.hub.intent_generation()) {
                        // Not added to the log: it stops at its snapshot, and the log
                        // must keep every action since.
                        self.executor.memory.append_session_summary(&input.text, &ready.summary);
                        let detail = format!(
                            "Swapped pre-compacted summary (0ms main-loop stall · background {}ms · covered {} turns, {} actions)",
                            ready.elapsed_ms, ready.covered_turns, ready.covered_actions
                        );
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(
                                step,
                                TraceEventKind::ContextHandoff,
                                "Pre-compacted context swapped (0ms stall)",
                                detail,
                            ),
                        );
                        compacted_memory = Some(ready);
                    } else {
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(
                                step,
                                TraceEventKind::StatusUpdate,
                                "Rejected stale compaction watermark",
                                format!(
                                    "Discarded background compaction from intent gen {} (current gen {})",
                                    ready.watermark_intent_generation,
                                    self.hub.intent_generation()
                                ),
                            ),
                        );
                    }
                }
            }

            self.live_status.write().step = step;

            let pending_launch = if round == 1 && pinned_hwnd.is_none() {
                crate::local::early_launch(&input, Some(&self.executor.apps))
                    .map(|action| (input.clone(), action))
            } else { None };
            // Drain any queued 3-word user steers & coalesce DOM-change steers (keep latest 2!)
            let mut steer_notes = Vec::new();
            let mut dom_steers = Vec::new();
            while let Ok(ev) = steer_rx.try_recv() {
                if ev.source == SteerSource::DomChange {
                    dom_steers.push(ev);
                } else {
                    if agenda::is_stale_revision(&input, &ev)
                        || self.queue_follow_up(&run_id, step, &mut pending, &input, &ev) {
                        continue;
                    }
                    if let Some(change) = agenda::route(&input, &ev) {
                        self.hub.bump_intent_generation();
                        transition = Some(change);
                        continue 'planning;
                    }
                    self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                }
            }
            // Wait locally for a missing object instead of sending an incomplete drawing
            // prompt and burning model turns inspecting an unchanged window.
            while matches!(input.source, SteerSource::VoiceFinal | SteerSource::VoicePartial)
                && (agenda::unfinished_request(&input.text)
                    || (!input.is_final && last_snap.as_ref().is_some_and(|s|
                        crate::local::competing_menu_scopes(&input.text, s)))) {
                self.live_status.write().activity = Activity::Watching;
                tokio::select! {
                    biased;
                    _ = self.hub.suspended() => continue 'planning,
                    _ = self.hub.cancelled() => continue 'planning,
                    Some(ev) = next_user_intent(steer_rx, &input) => {
                        if let Some(change) = agenda::route(&input, &ev) {
                            transition = Some(change);
                            continue 'planning;
                        }
                        self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                    }
                    _ = tokio::time::sleep(std::time::Duration::from_millis(3000)) => {
                        if !input.is_final && last_snap.as_ref().is_some_and(|s|
                            crate::local::competing_menu_scopes(&input.text, s)) {
                            final_summary = "Which of the matching controls should I open?".into();
                            break 'planning;
                        }
                        break;
                    },
                }
            }
            let dom_len = dom_steers.len();
            for ev in dom_steers.into_iter().skip(dom_len.saturating_sub(2)) {
                self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
            }

            if last_action_report.is_empty() && pinned_hwnd.is_none() {
                // DIVE3 §3.3: Zero-LLM `"Show numbers"` / `"Hide numbers"` / `"Click number 7"`
                // voice fast-path (<20 ms). Malformed/out-of-range numbers cancel cleanly.
                if input.is_final {
                    if let Some(num_cmd) = crate::numbers::parse_number_command(
                        &input.text,
                        self.executor.numbers.is_active(),
                    ) {
                        match num_cmd {
                            crate::numbers::NumberVoiceCommand::Invalid => {
                                let _ = self
                                    .executor
                                    .execute_observed(
                                        "hide_numbers",
                                        &serde_json::json!({}),
                                        last_snap.as_ref(),
                                        &cfg,
                                        false,
                                        Some(self.hub.clone()),
                                    )
                                    .await;
                                final_success = false;
                                final_summary =
                                    "Cancelled number selection (number out of range 1..48)."
                                        .into();
                                self.traces.push_event(
                                    &run_id,
                                    TraceEvent::new(
                                        step,
                                        TraceEventKind::LocalDecision,
                                        "Cancelled invalid number command",
                                        &final_summary,
                                    ),
                                );
                                break;
                            }
                            other => {
                                let (tool, args) = match other {
                                    crate::numbers::NumberVoiceCommand::Show => {
                                        ("show_numbers", serde_json::json!({}))
                                    }
                                    crate::numbers::NumberVoiceCommand::Hide => {
                                        ("hide_numbers", serde_json::json!({}))
                                    }
                                    crate::numbers::NumberVoiceCommand::Click(n) => {
                                        ("click_number", serde_json::json!({"number": n}))
                                    }
                                    crate::numbers::NumberVoiceCommand::Invalid => unreachable!(),
                                };
                                local_actions_count += 1;
                                self.live_status.write().begin_tool(tool, &args);
                                match self
                                    .executor
                                    .execute_observed(
                                        tool,
                                        &args,
                                        last_snap.as_ref(),
                                        &cfg,
                                        tool == "click_number",
                                        Some(self.hub.clone()),
                                    )
                                    .await
                                {
                                    Ok(exec) => {
                                        exec_total_ms += exec.duration_ms;
                                        if let Some(s) = exec.new_snapshot {
                                            self.record_snapshot_visit(&s);
                                        }
                                        final_success = true;
                                        final_quiet = true;
                                        final_summary = exec.summary.clone();
                                        self.traces.push_event(
                                            &run_id,
                                            TraceEvent::new(
                                                step,
                                                TraceEventKind::LocalDecision,
                                                format!("Local number · {tool}"),
                                                &exec.output,
                                            )
                                            .with_duration(exec.duration_ms),
                                        );
                                    }
                                    Err(err) => {
                                        final_success = false;
                                        final_summary = err.to_string();
                                        self.traces.push_event(
                                            &run_id,
                                            TraceEvent::new(
                                                step,
                                                TraceEventKind::Error,
                                                format!("Local number failed · {tool}"),
                                                &final_summary,
                                            ),
                                        );
                                    }
                                }
                                break;
                            }
                        }
                    }
                }

                // GS1-inspired deterministic controller: handles status queries ("What's left?"),
                // contextual verified-panel "more down", unique open-menu links ("my profile"),
                // filler prep, missing-composer targeted UIA escalation, consequential auth checks,
                // and fast local actions before touching the cloud planner!
                let live_hwnd = last_snap.as_ref().map_or(0, |s| s.window.hwnd);
                let live_doc_url = last_snap.as_ref().and_then(|s| {
                    s.nodes
                        .iter()
                        .find(|n| n.role == "doc")
                        .and_then(|n| n.value.as_deref())
                });
                let active_scroll = task_record.active_scroll_target(
                    live_hwnd,
                    live_doc_url,
                    panel_clock_ms(),
                    30_000,
                );
                let ctrl_decision = controller::decide_with_context(
                    &input,
                    last_snap.as_ref(),
                    Some(&self.executor.apps),
                    active_scroll,
                );
                match &ctrl_decision {
                    ControllerDecision::Stop => {
                        self.hub.request_cancel();
                        let _ = emergency_release_all_inputs();
                        final_summary = "Cancelled by user.".into();
                        break;
                    }
                    ControllerDecision::AnswerStatus => {
                        final_success = true;
                        final_summary = task_record.status_report();
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(step, TraceEventKind::LocalDecision, "Status report", &final_summary),
                        );
                        break;
                    }
                    ControllerDecision::Hold { reason } => {
                        task_record.hold_outgoing_draft();
                        self.hub.set_paused(true);
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(step, TraceEventKind::LocalDecision, "Holding pending actions", reason),
                        );
                        final_success = true;
                        final_summary = format!("Paused and held pending actions. {}", task_record.status_report());
                        break;
                    }
                    ControllerDecision::RequireAuthorization { verb, reason, .. } => {
                        let live_hwnd = last_snap.as_ref().map_or(0, |s| s.window.hwnd);
                        let live_entity = last_snap.as_ref().map(|s| s.window.title.as_str());
                        let auth = task_record.authorize_standalone_send(live_hwnd, live_entity);
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(
                                step,
                                TraceEventKind::LocalDecision,
                                format!("Consequential gate: {verb}"),
                                format!("{reason} Verdict: {auth:?}"),
                            ),
                        );
                        if let SendAuthVerdict::TargetInvalidated { expected, actual } = auth {
                            final_success = false;
                            final_summary = format!(
                                "Stopped before sending: active conversation changed from '{}' to '{}'. Confirm the right chat first.",
                                expected, actual
                            );
                            verification_state = VerificationState::Blocked;
                            break;
                        }
                    }
                    ControllerDecision::GatherEvidence {
                        need: EvidenceNeed::TargetedUia { roles, name_hint, reason },
                        ..
                    } => {
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(step, TraceEventKind::LocalDecision, "Targeted UIA escalation", reason),
                        );
                        let hwnd = last_snap.as_ref().map_or(0, |s| s.window.hwnd);
                        targeted_uia_count += 1;
                        if let Ok(extra_nodes) = self
                            .executor
                            .uia
                            .query_controls(hwnd, roles.clone(), name_hint.clone(), 16)
                            .await
                        {
                            if let Some(ref mut snap) = last_snap {
                                for n in extra_nodes {
                                    if !snap.nodes.iter().any(|e| e.rect == n.rect && e.role == n.role) {
                                        snap.nodes.push(n);
                                    }
                                }
                                exec_gate.note_dom_refreshed();
                            }
                        }
                    }
                    _ => {}
                }

                #[cfg(target_os = "linux")]
                let live_board = crate::linux_gameplay::blocks_requested(&input)
                    && last_snap.as_ref().is_some_and(|s| crate::linux_gameplay::eligible(s, &cfg));
                #[cfg(not(target_os = "linux"))]
                let live_board = false;
                let prefix = pending_launch.filter(|(first, _)| input.extends(first)
                    && !agenda::revises_plan(first, &input));
                let has_more = prefix.is_some();
                let direct = prefix
                    .map(|(_, action)| action)
                    .or_else(|| {
                        if !cfg.controller_observation_mode {
                            match &ctrl_decision {
                                ControllerDecision::ExecuteLocal {
                                    tool,
                                    args,
                                    has_trailing_clause,
                                    ..
                                } => Some(crate::local::LocalLaunch {
                                    tool,
                                    args: args.clone(),
                                    has_trailing_clause: *has_trailing_clause,
                                }),
                                _ => None,
                            }
                        } else {
                            None
                        }
                    })
                    .or_else(|| crate::local::early_launch(&input, Some(&self.executor.apps)))
                    .or_else(|| {
                        crate::local::point_out(&input.text, last_snap.as_ref()?)
                    })
                    .or_else(|| {
                        crate::local::playback(&input.text, last_snap.as_ref()?).map(|(tool, args)| {
                            crate::local::LocalLaunch {
                                tool,
                                args,
                                has_trailing_clause: false,
                            }
                        })
                    })
                    .or_else(|| {
                        input
                            .is_final
                            .then(|| crate::local::click_visible_button(&input.text, last_snap.as_ref()?))
                            .flatten()
                    });
                // A question about the user's pointer is for the planner, not a local click.
                let direct = direct.filter(|_| input.pointer.is_none());
                // Only classify an unresolved, complete request. Cache the hint over
                // the one cold-readiness retry, never over a change of intent.
                #[cfg(target_os = "linux")]
                let (direct, jev_route) = if direct.is_none() && cfg.jev_navigation
                    && round == 1 && !first_dispatch_recorded && !cfg.controller_observation_mode
                    && matches!(ctrl_decision, ControllerDecision::ConsultPlanner { .. })
                    && pending.is_empty() && steer_notes.is_empty() && recovery_note.is_empty()
                {
                    if !tried_jev && steer_rx.is_empty() {
                        tried_jev = true;
                        let began = Instant::now();
                        jev_hint = crate::jev_navigation::classify(&input, &cfg, last_snap.as_ref(), &self.hub).await;
                        if let Some(hint) = &jev_hint {
                            self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::LocalDecision,
                                "Jev navigation", hint.launch.tool).with_duration(began.elapsed().as_millis() as u64));
                        }
                        if self.hub.is_cancelled() || !steer_rx.is_empty() {
                            round = round.saturating_sub(1);
                            continue 'planning;
                        }
                    }
                    match jev_hint.as_ref().filter(|h| h.applies(&input, &self.hub)) {
                        Some(h) if self.executor.approval_label(h.launch.tool, &h.launch.args, last_snap.as_ref()).is_none()
                            => (Some(h.launch.clone()), true),
                        _ => (None, false),
                    }
                } else { (direct, false) };
                #[cfg(not(target_os = "linux"))]
                let jev_route = false;
                if !model_ready
                    && (direct.is_some() || live_board
                        || crate::bot::requested(&input.text)
                        || crate::tictactoe::requested(&input.text))
                {
                    // Scoped ReadinessCache with single-flight coalescing (DIVE2.md §1):
                    // Reuses verified session readiness in 0ms; when unknown, holds desktop actions
                    // until the live probe succeeds and diagnoses network vs provider accurately!
                    let check = Instant::now();
                    let cli_cold = !providers.is_cli_warm(&cfg.provider).await;
                    let cli_boot_label = cli_cold
                        .then(|| ProviderEngine::cli_startup_label(&cfg.provider))
                        .flatten();
                    {
                        let mut st = self.live_status.write();
                        if let Some(lbl) = cli_boot_label {
                            st.activity = Activity::StartingCli;
                            st.status_text = lbl.to_string();
                            st.thinking_text = format!("First-time CLI startup · {lbl}");
                        } else {
                            st.thinking_text = format!("Checking {model_label}…");
                        }
                    }
                    let result = tokio::select! {
                        biased;
                        _ = self.hub.suspended() => continue 'planning,
                        _ = self.hub.cancelled() => {
                            let cancel_t0 = Instant::now();
                            let _ = emergency_release_all_inputs();
                            exec_gate.on_cancel();
                            let bg_p = providers.clone();
                            let bg_k = cfg.provider.clone();
                            tokio::spawn(async move {
                                bg_p.cancel_inflight(&bg_k).await;
                            });
                            let ack_ms = cancel_t0.elapsed().as_millis() as u64;
                            self.traces.update_metrics(&run_id, |m| m.cancel_ack_ms = Some(ack_ms));
                            final_summary = "Cancelled by user.".into();
                            break;
                        }
                        res = providers.ensure_ready(
                            &cfg.provider,
                            cfg.api(),
                            &cfg.model,
                            cfg.reasoning_effort,
                            cfg.codex_fast_enabled(),
                            readiness_ttl,
                            ready_reply,
                        ) => res,
                    };
                    match result {
                        Ok((ms, cached)) => {
                            let check_ms = if cached { ms } else { check.elapsed().as_millis() as u64 };
                            self.traces.update_metrics(&run_id, |m| {
                                m.readiness_ms.get_or_insert(check_ms);
                                m.readiness_cached.get_or_insert(cached);
                            });
                            self.traces.update_attempt(&run_id, attempt_id, |s| {
                                s.readiness_cached.get_or_insert(cached);
                                AttemptSpan::record_earliest(&mut s.readiness_ms, check_ms);
                            });
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::ReadinessCheck,
                                    if cached {
                                        "Model ready (cached)"
                                    } else if cli_boot_label.is_some() {
                                        "CLI cold start & model ready"
                                    } else {
                                        "Model ready"
                                    },
                                    if let Some(lbl) = cli_boot_label {
                                        format!("{model_label} ({lbl} finished in {check_ms}ms)")
                                    } else {
                                        model_label.clone()
                                    },
                                )
                                .with_duration(check_ms),
                            );
                            // The check never touches the conversation, so a fresh one is only
                            // started when the run needed it anyway.
                            model_ready = true;
                            self.live_status.write().thinking_text.clear();
                            if direct.is_some() && needs_session && !jev_route {
                                // Overlap SYSTEM_PROMPT thread/session warm-up with local app/URL launch
                                // only when a fresh session is actually needed, using the exact turn prompt!
                                let warm_p = providers.clone();
                                let warm_kind = cfg.provider.clone();
                                let warm_model = cfg.model.clone();
                                let warm_effort = cfg.reasoning_effort;
                                let warm_prompt = build_turn_system_prompt(&cfg, &warm_model, warm_effort);
                                tokio::spawn(async move {
                                    let _ = warm_p
                                        .warm_up_session(
                                            warm_kind,
                                            &warm_model,
                                            warm_effort,
                                            &warm_prompt,
                                        )
                                        .await;
                                });
                            }
                            if !cached && (last_snap.is_some() || !steer_rx.is_empty()) {
                                if last_snap.is_some() {
                                    last_snap = self.executor.uia.snapshot_foreground(VIEW_NODES).await.ok();
                                    exec_gate.note_dom_refreshed();
                                }
                                round = round.saturating_sub(1);
                                continue;
                            }
                        }
                        Err(raw_err) => {
                            let net = if cfg.network_health_monitoring {
                                providers.network_monitor().probe(true).await
                            } else {
                                providers.network_monitor().snapshot()
                            };
                            let (diag, msg) = diagnose_provider_error(
                                &raw_err,
                                &model_label,
                                cfg.provider.display_name(),
                                &net,
                            );
                            {
                                let mut st = self.live_status.write();
                                st.network_badge = net.notch_badge();
                                st.network_prompt = net.user_prompt();
                            }
                            // Retry only when this turn dispatched nothing. Re-enter planning to drain
                            // new speech and rebuild the request, never replay a committed tool.
                            if retry_network_turn(
                                &diag, retry_attempts, local_actions_count + streamed_actions_count != actions_before_turn,
                            ) {
                                retry_attempts += 1;
                                providers.invalidate_readiness(&cfg.provider);
                                model_ready = false;
                                let offline = matches!(diag, FailureDiagnosis::Offline).then(|| providers.network_monitor());
                                self.retry_network(retry_attempts, offline, &run_id, step).await;
                                if pinned_hwnd.is_none() { last_snap = None; }
                                round -= 1;
                                continue 'planning;
                            }
                            final_summary = msg;
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::Error,
                                    "Model unavailable",
                                    &final_summary,
                                )
                                .with_duration(check.elapsed().as_millis() as u64),
                            );
                            break;
                        }
                    }
                }
                if let Some(launch) = direct.filter(|l| !violates_draft_hold(&input.text, l.tool, &l.args)) {
                    let tool = launch.tool;
                    let mut args = launch.args;
                    if tool == "type_text" {
                        if let Some(snap) = &last_snap {
                            if let Err(reason) = controller::bind_reply_draft(&input.text, snap, &mut args) {
                                final_summary = reason.into();
                                verification_state = VerificationState::Blocked;
                                break 'planning;
                            }
                        }
                    }
                    let has_trailing = has_more || launch.has_trailing_clause;
                    let verify_navigation = tool == "click" && args["name"] == "Go to video insights";
                    // Resolve the wheel surface before committing a dispatch. On an interrupted
                    // menu task a 110ms miss used to discard the popup and scroll the page.
                    if tool == "scroll" && last_snap.is_none() {
                        full_uia_count += 1;
                        last_snap = tokio::select! {
                            biased;
                            _ = self.hub.suspended() => continue 'planning,
                            _ = self.hub.cancelled() => continue 'planning,
                            res = tokio::time::timeout(Duration::from_millis(800),
                                self.executor.uia.snapshot_foreground(VIEW_NODES)) => res.ok().and_then(Result::ok),
                        };
                        if last_snap.is_some() { exec_gate.note_dom_refreshed(); }
                        if !steer_rx.is_empty() && last_snap.is_some() {
                            round = round.saturating_sub(1);
                            continue 'planning;
                        }
                        if last_snap.is_none() {
                            final_summary = "Could not locate the active scroll surface. No wheel input sent.".into();
                            verification_state = VerificationState::Blocked;
                            break;
                        }
                    }
                    #[cfg(target_os = "linux")]
                    let (bound, current) = if jev_route {
                        let hint = jev_hint.take().expect("only accepted hints are dispatched");
                        let current = if let Some(bound) = &hint.window {
                            let live = tokio::select! {
                                biased;
                                _ = self.hub.suspended() => continue 'planning,
                                _ = self.hub.cancelled() => continue 'planning,
                                res = tokio::time::timeout(Duration::from_millis(150),
                                    self.executor.uia.foreground_window_info()) => res.ok().and_then(Result::ok),
                            };
                            let live = live.filter(|w| w.is_foreground && w.hwnd == bound.hwnd
                                && w.process_name == bound.process_name && w.title == bound.title
                                && !cfg.is_app_excluded(&w.process_name, &w.title));
                            let Some(w) = live else {
                                final_summary = "The active window changed before navigation.".into();
                                verification_state = VerificationState::Blocked;
                                break 'planning;
                            };
                            Some(WindowBinding { hwnd: w.hwnd, process_name: w.process_name, title: w.title })
                        } else { None };
                        if !hint.applies(&input, &self.hub) || !steer_rx.is_empty() {
                            round = round.saturating_sub(1);
                            continue 'planning;
                        }
                        (hint.window, current)
                    } else { (None, None) };
                    #[cfg(not(target_os = "linux"))]
                    let (bound, current): (Option<WindowBinding>, Option<WindowBinding>) = (None, None);
                    let local_intent_gen = self.hub.intent_generation();
                    let local_rev = exec_gate.next_plan_revision();
                    let local_key = ActionKey {
                        run_id: run_id.clone(),
                        plan_revision: local_rev,
                        seq: 1,
                    };
                    if exec_gate.check_intent_generation(local_intent_gen, self.hub.intent_generation())
                        != GateVerdict::Allow
                    {
                        continue;
                    }
                    let verdict = exec_gate.check_and_commit(&DispatchCheck {
                        key: local_key,
                        action_cancel_generation: cancel_epoch,
                        current_cancel_generation: self.hub.cancel_epoch(),
                        action_dom_generation: exec_gate.dom_generation(),
                        provider_ready: model_ready,
                        tool,
                        args: &args,
                        bound_window: bound.as_ref(),
                        current_window: current.as_ref(),
                        consequential_authorized: false,
                    });
                    if verdict != GateVerdict::Allow {
                        continue;
                    }
                    if !first_dispatch_recorded {
                        first_dispatch_recorded = true;
                        if !input.is_final {
                            started_before_speech_end = true;
                        }
                        let d_ms = started.elapsed().as_millis() as u64;
                        self.traces.update_metrics(&run_id, |m| {
                            m.first_dispatch_ms.get_or_insert(d_ms);
                            m.started_before_speech_end |= started_before_speech_end;
                        });
                        self.traces.update_attempt(&run_id, attempt_id, |s| {
                            AttemptSpan::record_earliest(&mut s.gate_decision_ms, d_ms);
                            AttemptSpan::record_earliest(&mut s.native_input_ms, d_ms);
                        });
                    }
                    local_actions_count += 1;
                    {
                        let mut st = self.live_status.write();
                        st.begin_tool(tool, &args);
                        st.tool_history.push(format!("local · {}", tool));
                        if st.tool_history.len() > 10 {
                            st.tool_history.remove(0);
                        }
                    }
                    self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ToolCall,
                        format!("Local · {tool}"), "").with_tool(tool, args.clone()));
                    // Standalone local mini-actions (scroll, pause/play, hotkey, direct click with no
                    // trailing clause) don't need a 400-700ms post-action CV+UIA capture — finish in ~15-35ms!
                    // Race against live Stop or mid-action hard interruption (Discard/Replace/Interrupt)
                    // so interrupting even a 1.2s browser/app launch responds in <5ms!
                    #[cfg(target_os = "linux")]
                    let started_on_partial = !input.is_final;
                    #[cfg(target_os = "linux")]
                    let early_navigation = started_on_partial
                        && input.source == SteerSource::VoicePartial
                        && input.signal == buadive_core::SteerSignal::DirectLocal
                        && ((tool == "window_control" && args["action"] == "workspace")
                            || (tool == "open_url" && controller::early_navigation_request(&input.text)));
                    let mut local_steered_in_flight = false;
                    let local_started = Instant::now();
                    let local_res = {
                        let local_exec_fut = self.executor.execute_observed(
                            tool,
                            &args,
                            last_snap.as_ref(),
                            &cfg,
                            has_trailing || tool == "scroll" || verify_navigation || tool == "toggle",
                            Some(self.hub.clone()),
                        );
                        tokio::pin!(local_exec_fut);
                        loop {
                            tokio::select! {
                                biased;
                                _ = self.hub.suspended() => continue 'planning,
                                _ = self.hub.cancelled() => {
                                    let cancel_t0 = Instant::now();
                                    let _ = emergency_release_all_inputs();
                                    exec_gate.on_cancel();
                                    let ack_ms = cancel_t0.elapsed().as_millis() as u64;
                                    self.traces.update_metrics(&run_id, |m| m.cancel_ack_ms = Some(ack_ms));
                                    final_summary = "Cancelled by user.".into();
                                    break None;
                                }
                                Some(ev) = next_user_intent(steer_rx, &input) => {
                                    if agenda::is_stale_revision(&input, &ev)
                                        || self.queue_follow_up(&run_id, step, &mut pending, &input, &ev)
                                        || self.seal_input(&mut input, &ev) {
                                        continue;
                                    }
                                    if let Some(change) = agenda::route(&input, &ev) {
                                        let _ = emergency_release_all_inputs();
                                        transition = Some(change);
                                        continue 'planning;
                                    }
                                    if is_explicit_correction(&ev.text) {
                                        let _ = emergency_release_all_inputs();
                                        self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                        task_record.ingest_utterance(&input);
                                        recovery_note = format!(
                                            "User redirected mid-action to: \"{}\". Act immediately on this updated goal.",
                                            input.text
                                        );
                                        continue 'planning;
                                    }
                                    self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                    task_record.ingest_utterance(&input);
                                    local_steered_in_flight = true;
                                }
                                res = &mut local_exec_fut => break Some(res),
                            }
                        }
                    };
                    if self.hub.is_suspended() {
                        continue 'planning;
                    }
                    let Some(local_res) = local_res else {
                        break;
                    };
                    match local_res {
                        Ok(mut action) => {
                            #[cfg(target_os = "linux")]
                            crate::linux_gameplay::track_origin(&mut cookie_opened, tool, &args, action.opened_fallback);
                            track_scroll(&mut task_record, &mut action, last_snap.as_ref(), &args, exec_gate.dom_generation());
                            if !self
                                .settle_delayed_toggle(
                                    &mut action,
                                    last_snap.as_ref(),
                                    &args,
                                    local_started,
                                    &mut full_uia_count,
                                )
                                .await
                            {
                                continue 'planning;
                            }
                            observation.note(&action, &args);
                            exec_total_ms += action.duration_ms;
                            observation_wait_ms += action.observation_ms;
                            full_uia_count += action.uia_full_snapshots;
                            if action.cv_checked {
                                local_cv_checks += 1;
                            }
                            if action.observed_effect && !first_effect_recorded {
                                first_effect_recorded = true;
                                let eff_ms = started.elapsed().as_millis() as u64;
                                self.traces.update_metrics(&run_id, |m| { m.first_effect_ms.get_or_insert(eff_ms); });
                                self.traces.update_attempt(&run_id, attempt_id, |s| {
                                    AttemptSpan::record_earliest(&mut s.first_effect_ms, eff_ms);
                                });
                            }
                            task_record.record_effect(step, tool, &action.summary, VerificationState::Executed);
                            {
                                let mut st = self.live_status.write();
                                st.tool_text = format!("{} ({}ms)", action.summary, action.duration_ms);
                                if let Some(last) = st.tool_history.last_mut() {
                                    *last = format!("{} ({}ms)", action.summary, action.duration_ms);
                                }
                            }
                            self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ToolResult,
                                &action.summary, &action.output).with_duration(action.duration_ms));
                            recent_actions.push(format!("{}: {}", action.summary, action.output.chars().take(120).collect::<String>()));
                            transcript.action(tool, &args, &action.output, session_chain::is_secret(tool, &args, &input.text, last_snap.as_ref()));
                            total_actions_count += 1;
                            task_actions_taken += 1;
                            task_drew |= marks_canvas(tool, &input.text);
                            if recent_actions.len() > 10 { recent_actions.remove(0); }
                            let retry_panel = tool == "scroll" && !action.observed_effect
                                && should_retarget_scroll(last_snap.as_ref(), action.new_snapshot.as_ref(),
                                    action.scroll_point, action.scroll_panel_rect);
                            last_action_report = action.output;
                            if let Some(ref s) = action.new_snapshot {
                                self.record_snapshot_visit(s);
                                exec_gate.note_dom_refreshed();
                            }
                            last_snap = action.new_snapshot;
                            if self.hub.is_cancelled() || action.aborted_by_user {
                                let _ = emergency_release_all_inputs();
                                final_summary = "Cancelled by user.".into();
                                break;
                            }
                            if tool == "toggle" && args["expect_checked"].is_boolean() && !action.observed_effect {
                                verification_state = VerificationState::Uncertain;
                                final_summary = "Could not confirm the requested toggle state. No second click was sent.".into();
                                break;
                            }
                            let verified_scroll = tool == "scroll" && action.observed_effect;
                            let occurrence = (input.session, input.utterance);
                            if retry_panel && !local_steered_in_flight && crate::local::is_scroll_command(&input.text)
                                && retargeted_scroll != Some(occurrence) && !args["require_panel"].as_bool().unwrap_or(false)
                            {
                                // Start a normal gated attempt against the new tree. Drain corrections
                                // before committing it and never replay the old coordinates.
                                retargeted_scroll = Some(occurrence);
                                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::LocalDecision,
                                    "Retarget scroll", "The active popup excludes the original point. Trying its live rows once."));
                                last_action_report.clear();
                                continue 'planning;
                            }
                            if verify_navigation && !last_snap.as_ref()
                                .is_some_and(|s| crate::local::navigation_reached(&input.text, s)) {
                                // The invocation can return before the browser updates its document.
                                // Re-read once without replaying the stale button.
                                full_uia_count += 1;
                                last_snap = tokio::select! {
                                    _ = self.hub.suspended() => continue 'planning,
                                    _ = self.hub.cancelled() => continue 'planning,
                                    snap = self.executor.uia.snapshot_foreground(VIEW_NODES) => snap.ok(),
                                };
                                exec_gate.note_dom_refreshed();
                                if !last_snap.as_ref().is_some_and(|s| crate::local::navigation_reached(&input.text,s)) {
                                    recovery_note = "Video link invoked. Verify the new document before any further click.".into();
                                    continue 'planning;
                                }
                            }
                            // Motion has already happened. Wait for the rest of this utterance
                            // locally rather than asking the planner to perform it again.
                            let wait_for_end = verified_scroll;
                            let timeout = Duration::from_millis(1600);
                            #[cfg(target_os = "linux")]
                            let (wait_for_end, timeout) = if early_navigation {
                                // Capture caps an utterance at 900 × 32 ms. Do not start
                                // a planner turn for an already executed first clause.
                                (true, Duration::from_secs(30))
                            } else { (wait_for_end, timeout) };
                            if wait_for_end && !input.is_final && !local_steered_in_flight {
                                match await_pending_speech_or_cancel(steer_rx, &input, &self.hub, timeout).await {
                                    PendingSpeechWake::Cancelled => continue 'planning,
                                    PendingSpeechWake::Event(ev) => {
                                        if let Some(change) = agenda::route(&input, &ev) {
                                            transition = Some(change);
                                            continue 'planning;
                                        }
                                        self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                        task_record.ingest_utterance(&input);
                                    }
                                    #[cfg(target_os = "linux")]
                                    PendingSpeechWake::LostStream if early_navigation => {
                                        final_quiet = true;
                                        final_summary = std::mem::take(&mut last_action_report);
                                        break 'planning;
                                    }
                                    PendingSpeechWake::LostStream => {}
                                }
                            }
                            #[cfg(not(target_os = "linux"))]
                            let mut redirected = if verified_scroll {
                                !crate::local::is_scroll_command(&input.text)
                            } else { has_trailing || local_steered_in_flight || tool == "scroll" };
                            #[cfg(target_os = "linux")]
                            let mut redirected = false;
                            while let Ok(ev) = steer_rx.try_recv() {
                                if ev.is_user_intent() {
                                    if agenda::is_stale_revision(&input, &ev)
                                        || self.queue_follow_up(&run_id, step, &mut pending, &input, &ev)
                                        || self.seal_input(&mut input, &ev) {
                                        continue;
                                    }
                                    if let Some(change) = agenda::route(&input, &ev) {
                                        transition = Some(change);
                                        continue 'planning;
                                    }
                                    self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                    task_record.ingest_utterance(&input);
                                    redirected = true;
                                }
                            }
                            #[cfg(target_os = "linux")]
                            {
                                // Partial launches conservatively assume more speech will follow.
                                // Only retire that assumption if the finalized command is exactly
                                // the single action we already performed.
                                let confirmed_launch = started_on_partial && input.is_final && !has_more
                                    && !local_steered_in_flight && !redirected
                                    && crate::local::early_launch(&input, Some(&self.executor.apps))
                                        .is_some_and(|a| !a.has_trailing_clause && a.tool == tool && a.args == args);
                                redirected |= if verified_scroll {
                                    !jev_route && !crate::local::is_scroll_command(&input.text)
                                } else {
                                    (has_trailing && !confirmed_launch) || local_steered_in_flight || tool == "scroll"
                                };
                            }
                            if redirected {
                                #[cfg(target_os = "linux")]
                                if early_navigation && tool == "open_url" {
                                    // A cumulative final still names the opening action. Keep
                                    // the completed dispatch recorded even for an empty result.
                                    last_action_report.push_str("\nThe initial site was opened during speech. Continue with the remaining request without reopening that page.");
                                }
                                if last_snap.is_none() {
                                    last_snap = self.executor.uia.snapshot_foreground(VIEW_NODES).await.ok();
                                    if last_snap.is_some() { exec_gate.note_dom_refreshed(); }
                                }
                                continue;
                            }
                            final_success = true;
                            verification_state = if action.observed_effect { VerificationState::Verified }
                                else { VerificationState::Executed };
                            // Opening, switching and highlighting are visible.
                            final_quiet = true;
                            final_summary = std::mem::take(&mut last_action_report);
                            if !pending.is_empty() {
                                transition = Some(Change::Finished);
                                continue;
                            }
                            self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::RunCompleted,
                                "Done", &final_summary).with_duration(started.elapsed().as_millis() as u64));
                            break;
                        }
                        Err(e) => {
                            self.live_status.write().action_flash = None;
                            self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::Error,
                                "Local action failed", e.to_string()).with_duration(local_started.elapsed().as_millis() as u64));
                            last_snap = self.executor.uia.snapshot_foreground(VIEW_NODES).await.ok();
                            if last_snap.is_some() { exec_gate.note_dom_refreshed(); }
                        }
                    }
                }
            }

            if last_snap.is_none() && pinned_hwnd.is_none() {
                last_snap = self.executor.uia.snapshot_foreground(VIEW_NODES).await.ok();
            }

            #[cfg(target_os = "linux")]
            if pinned_hwnd.is_none() && model_ready && crate::linux_gameplay::blocks_requested(&input)
                && let Some(snap) = last_snap.as_ref()
                && crate::linux_gameplay::eligible(snap, &cfg)
            {
                let moves = tokio::select! {
                    biased;
                    _ = self.hub.suspended() => continue 'planning,
                    _ = self.hub.cancelled() => {
                        exec_gate.on_cancel();
                        final_summary = "Cancelled by user.".into();
                        break 'planning;
                    }
                    Some(ev) = crate::linux_gameplay::next_instruction(steer_rx) => {
                        transition = agenda::route(&input, &ev);
                        if transition.is_none() {
                            self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                        }
                        last_snap = None;
                        pending_images.clear();
                        continue 'planning;
                    }
                    outcome = crate::linux_gameplay::play(&self.executor, &self.hub, &cfg, snap, model_ready,
                        &mut exec_gate, &run_id, || {
                            self.set_status_text("Playing · Stop to interrupt");
                            self.traces.update_metrics(&run_id, |m| {
                                m.first_dispatch_ms.get_or_insert(started.elapsed().as_millis() as u64);
                            });
                        }) => outcome,
                };
                match moves {
                    Ok(0) => {} // Menus and unfamiliar boards still need the planner.
                    Ok(n) => {
                        local_actions_count += n;
                        last_action_report = format!("Played {n} keys locally. The board stopped responding or changed. Check the current screen before acting. Do not restart a finished game.");
                        self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ToolResult,
                            "Local game controls", &last_action_report));
                        pending_images.clear();
                        last_snap = self.executor.uia.snapshot_foreground(VIEW_NODES).await.ok();
                        if last_snap.is_some() { exec_gate.note_dom_refreshed(); }
                    }
                    Err(e) => {
                        final_summary = format!("Stopped game controls. {e}");
                        break 'planning;
                    }
                }
            }

            // Near-instant local Google Tic-Tac-Toe player (0 LLM calls per move, ~2s full game!)
            if input.is_final
                && pinned_hwnd.is_none()
                && !cfg.pointer_independent_mode
                && crate::tictactoe::requested(&input.text)
                && last_snap
                    .as_ref()
                    .is_some_and(crate::tictactoe::is_tictactoe_window)
            {
                let target_hwnd = last_snap.as_ref().map(|s| s.window.hwnd).unwrap_or(0);
                let cursor_ref = self
                    .executor
                    .cursor
                    .as_ref()
                    .filter(|_| cfg.animate_cursor);
                let traces_ref = &self.traces;
                let run_id_ref = &run_id;
                let live_ref = &self.live_status;
                if let Some(res) = crate::tictactoe::play_fast_google_game(
                    target_hwnd,
                    &self.hub,
                    cursor_ref,
                    |ply, cell_name, (cx, cy)| {
                        let args = serde_json::json!({"square": cell_name, "x": cx, "y": cy, "ply": ply});
                        live_ref.write().begin_tool("tictactoe_move", &args);
                        traces_ref.push_event(
                            run_id_ref,
                            TraceEvent::new(
                                step,
                                TraceEventKind::ToolCall,
                                format!("Local · Tic-Tac-Toe {cell_name}"),
                                "",
                            )
                            .with_tool("click", args),
                        );
                    },
                )
                .await
                {
                    exec_total_ms += res.elapsed_ms;
                    local_actions_count += res.moves_played.len();
                    final_success = res.won;
                    final_quiet = false;
                    final_summary = res.summary;
                    self.traces.push_event(
                        &run_id,
                        TraceEvent::new(
                            step,
                            TraceEventKind::RunCompleted,
                            if final_success { "Done" } else { "Stopped" },
                            &final_summary,
                        )
                        .with_duration(res.elapsed_ms),
                    );
                    if final_success && !pending.is_empty() {
                        transition = Some(Change::Finished);
                        continue;
                    }
                    break;
                }
            }

            // Route verified computer games before screenshot capture or provider startup.
            if input.is_final && pinned_hwnd.is_none() && !cfg.pointer_independent_mode && crate::bot::requested(&input.text) {
                if bot_game.is_none() {
                    // The normal 90-node budget reserves 40 slots for inputs and controls,
                    // which can silently drop the newest moves even when Resign is visible.
                    if last_snap.as_ref().is_some_and(is_chess_snap) {
                        last_snap = self.executor.uia.snapshot_foreground(240).await.ok();
                    }
                    if let Some(snap) = &last_snap {
                        bot_game = crate::bot::Game::start(snap, &self.executor.uia).await;
                    }
                }
                if let Some(game) = bot_game.as_mut() {
                    if let Some(ref flag) = self.dom_watch_flag {
                        flag.store(false, std::sync::atomic::Ordering::SeqCst);
                    }
                    let begin = Instant::now();
                    let mv = game.next();
                    let label = mv.map(|m| game.label(m)).unwrap_or_else(|| "Awaiting opponent".into());
                    let args = serde_json::json!({"move":label, "ply":game.moves.len(), "search_ms":begin.elapsed().as_millis()});
                    self.live_status.write().begin_tool("computer_chess", &args);
                    self.set_status_text(format!("Computer chess · {label}"));
                    self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ToolCall,
                        format!("Local · {label}"), "").with_tool("computer_chess", args));
                    let result = tokio::select! {
                        biased;
                        _ = self.hub.suspended() => continue 'planning,
                        _ = self.hub.cancelled() => {
                            final_summary = "Cancelled by user.".into();
                            break;
                        }
                        Some(ev) = next_user_intent(steer_rx, &input) => {
                            bot_game = None;
                            last_snap = None;
                            if let Some(ref flag) = self.dom_watch_flag {
                                flag.store(cfg.dom_event_steering, std::sync::atomic::Ordering::SeqCst);
                            }
                            transition = agenda::route(&input, &ev);
                            if transition.is_none() {
                                self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                            }
                            continue 'planning;
                        }
                        result = game.play(mv, &self.executor.uia, self.executor.cursor.as_ref().filter(|_| cfg.animate_cursor)) => result,
                    };
                    let elapsed = begin.elapsed().as_millis() as u64;
                    match result {
                        Ok((fresh, end)) => {
                            last_action_report = format!("Recorded {label}. Latest moves: {}",
                                game.moves[game.moves.len().saturating_sub(6)..].join(" "));
                            self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ToolResult,
                                "Checked computer board", &last_action_report).with_duration(elapsed));
                            last_snap = Some(fresh);
                            if let Some(won) = end {
                                final_success = won;
                                final_quiet = false;
                                final_summary = if won {format!("Checkmate verified after {label}.")}
                                    else {"Game ended without a verified checkmate by our side.".into()};
                                if won && !pending.is_empty() {
                                    transition = Some(Change::Finished);
                                    continue;
                                }
                                self.traces.push_event(&run_id, TraceEvent::new(step,
                                    if won {TraceEventKind::RunCompleted} else {TraceEventKind::Error},
                                    "Computer game ended", &final_summary));
                                break;
                            }
                            continue;
                        }
                        Err(e) => {
                            final_summary = e.to_string();
                            self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::Error,
                                "Stopped computer game", &final_summary).with_duration(elapsed));
                            break;
                        }
                    }
                }
            } else {
                bot_game = None;
            }

            // Nothing local matched, so the model is next. Let the sentence end first.
            if cfg.saves_model_requests() && !input.is_final {
                self.live_status.write().activity = Activity::Watching;
                match await_pending_speech_or_cancel(steer_rx, &input, &self.hub, Duration::from_secs(4)).await {
                    PendingSpeechWake::Cancelled => {}
                    PendingSpeechWake::Event(ev) if agenda::is_stale_revision(&input, &ev) => {}
                    PendingSpeechWake::Event(ev) => {
                        transition = agenda::route(&input, &ev);
                        if transition.is_some() {
                            self.hub.bump_intent_generation();
                        } else {
                            // The newest note already holds the whole sentence.
                            steer_notes.retain(|note| !note.starts_with("[LIVE USER STEER]"));
                            self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                        }
                    }
                    PendingSpeechWake::LostStream => input.is_final = true,
                }
                round = round.saturating_sub(1);
                continue 'planning;
            }

            if !continuous_mode && progress.stalled(&input.text) {
                if !progress.grant_replan() {
                    verification_state = VerificationState::Uncertain;
                    final_summary = format!("Paused after a fresh screen check and a change of strategy made no progress. Unfinished request: {}", input.text);
                    self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::Error,
                        "No progress", &final_summary));
                    break;
                }
                let fresh = async {
                    match pinned_hwnd {
                        Some(hwnd) => self.executor.uia.snapshot_window(hwnd, 160).await,
                        None => self.executor.uia.snapshot_foreground(160).await,
                    }
                };
                full_uia_count += 1;
                last_snap = tokio::select! {
                    biased;
                    _ = self.hub.suspended() => continue 'planning,
                    _ = self.hub.cancelled() => continue 'planning,
                    snap = fresh => snap.ok(),
                };
                if let Some(s) = &last_snap {
                    exec_gate.note_dom_refreshed();
                    let url = s.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.as_deref());
                    task_record.observe_live_context(s.window.hwnd, None, url, Some(&s.window.title), None);
                }
                pending_images.clear();
                view_baseline.clear();
                needs_session = true;
                provider_turns_in_session = 0;
                recovery_note.push_str("\n[REPLAN] Prior approach stalled. Use the refreshed controls, not old IDs. Try a different route to the same goal. Never repeat a submission. If blocked, explain the specific missing information.");
                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::LocalDecision,
                    "Replanning unfinished request", "Refreshed the active UI and retained task history."));
            } else if !continuous_mode && progress.idle == 3 {
                recovery_note.push_str("\n[STALLED] Change strategy using the current screen. Do not repeat actions or bypass permissions.");
            }
            // Skydive-style hybrid vision-DOM:
            // - After a visual creation/drawing batch (`needs_visual_verify`), auto-capture a crisp
            //   360p verification frame so the model inspects its own artwork for seams/gaps/defects
            //   (coding-agent Build -> Verify -> Polish loop).
            // - Otherwise, auto-attach a blazing-fast 240p GDI StretchBlt frame (~15ms, ~12KB!)
            //   directly into this turn when the app is sparse-UIA (<= 8 interactive nodes, e.g.
            //   Blender/Paint/games), a browser/native visual canvas (Excalidraw, Figma, Miro,
            //   Tldraw, Canva), or a Turn-1 spatial drawing/annotation request.
            let mut auto_shot_note = String::new();
            let mut paper = None;
            if pending_images.is_empty()
                && needs_visual_verify
                && verify_passes < MAX_VISUAL_VERIFY_PASSES
            {
                self.live_status.write().activity = Activity::Verifying;
                verify_passes += 1;
                needs_visual_verify = false;
                if let Some(ref c) = self.executor.cursor {
                    c.hide();
                }
                tokio::time::sleep(std::time::Duration::from_millis(120)).await;
                let capture = Capture::start(dialogue.as_ref());
                if let Some((img, w, h, enc_ms, note, detail)) =
                    capture_visual_verify_frame(verify_passes, MAX_VISUAL_VERIFY_PASSES, capture)
                {
                    let encoded = img.base64_data.len() as u64;
                    self.traces.record_image_telemetry(
                        &run_id,
                        ImageTelemetry {
                            source: ImageSourceKind::AutoVisualVerify,
                            step,
                            width: w,
                            height: h,
                            encoded_bytes: encoded,
                            request_bytes: None,
                            hash_fnv64: fnv1a_64(img.base64_data.as_bytes()),
                            encode_ms: enc_ms,
                            provider_delivered: false,
                            monotonic_ms: Some(started.elapsed().as_millis() as u64),
                        },
                    );
                    verification_frame = true;
                    auto_shot_note = format!("{}\n", note);
                    pending_images.push(img);
                    self.set_status_text(format!(
                        "Step {} · Visual verify ({}/{})",
                        step, verify_passes, MAX_VISUAL_VERIFY_PASSES
                    ));
                    self.traces.push_event(
                        &run_id,
                        TraceEvent::new(
                            step,
                            TraceEventKind::StatusUpdate,
                            format!("Visual Verify (360p · {}/{})", verify_passes, MAX_VISUAL_VERIFY_PASSES),
                            detail,
                        ),
                    );
                }
            }
            #[cfg(target_os = "linux")]
            let visual_board = last_snap.as_ref().filter(|s| is_chess_snap(s)
                && s.window.is_foreground && !s.window.rect.is_empty()
                && !cfg.is_app_excluded(&s.window.process_name, &s.window.title)
                && !buadive_uia::is_self_window(&s.window))
                .and_then(|s| {
                    let r = s.window.rect;
                    if buadive_cursor::foreground_window_rect()? != (s.window.hwnd, r.left, r.top, r.right, r.bottom) {
                        return None;
                    }
                    if let Some(c) = &self.executor.cursor { c.hide(); }
                    let frame = buadive_cursor::capture_raw_bgra_frame(
                        buadive_cursor::ScreenResolution::P720, buadive_cursor::ScreenshotScope::Region {
                            left:r.left, top:r.top, width:r.width(), height:r.height(),
                        }).ok()?;
                    crate::linux_board::detect(&frame)
                });
            #[cfg(not(target_os = "linux"))]
            let visual_board: Option<buadive_uia::Rect> = None;
            if pending_images.is_empty() {
                if let Some(ref snap) = last_snap {
                    let is_self = buadive_uia::is_self_process(&snap.window.process_name);
                    let review_watch = watch_review.take() == Some((self.hub.intent_generation(), snap.window.hwnd));
                    let route_recheck = (routes.take_recheck(self.hub.intent_generation(), snap.window.hwnd) || review_watch)
                        && cfg.realtime_mode && snap.window.is_foreground && snap.window.hwnd != 0
                        && !cfg.is_app_excluded(&snap.window.process_name, &snap.window.title)
                        && !snap.nodes.iter().any(|n| n.is_protected)
                        && buadive_cursor::foreground_window_rect().is_some_and(|w| w.0 == snap.window.hwnd);
                    let media = media_region(snap).filter(|_| {
                        buadive_cursor::foreground_window_rect().is_some_and(|w| w.0 == snap.window.hwnd)
                    });
                    if !is_self && (route_recheck || media.is_some() || needs_canvas_vision(snap, &input.text, round)) {
                        #[cfg(target_os = "linux")]
                        if let Some(c) = &self.executor.cursor { c.hide(); }
                        let is_paint_draw = snap.window.process_name.eq_ignore_ascii_case("mspaint.exe")
                            && (drawing_request(&input.text) || drawing_follow_up(&input.text));
                        let is_chess = is_chess_snap(snap);
                        #[cfg(target_os = "linux")]
                        let cookie_game = crate::executor::cookie_window(snap) && crate::executor::repeat_game_requested(&input.text);
                        #[cfg(not(target_os = "linux"))]
                        let cookie_game = false;
                        let res = if route_recheck {
                            buadive_cursor::ScreenResolution::P720
                        } else if cfg!(target_os = "linux") && (is_chess || keyboard_game(snap) || cookie_game) {
                            if visual_board.is_some() && round > 1 {
                                buadive_cursor::ScreenResolution::P480
                            } else {
                                buadive_cursor::ScreenResolution::P720
                            }
                        } else if is_paint_draw || is_chess {
                            buadive_cursor::ScreenResolution::P360
                        } else {
                            buadive_cursor::ScreenResolution::P240
                        };
                        // On Chess.com / Lichess, crop directly to the 8x8 square board so pieces
                        // are 2x sharper at half the JPEG size (~12KB 360x360) for lightning-fast moves!
                        // Keep the surrounding controls visible on first inspection.
                        let scope = if is_chess && (!cfg!(target_os = "linux") || round > 1) {
                            visual_board.or_else(|| chess_board_rect(snap))
                                .map(|br| buadive_cursor::ScreenshotScope::Region {
                                    left: br.left,
                                    top: br.top,
                                    width: br.width(),
                                    height: br.height(),
                                })
                                .unwrap_or(buadive_cursor::ScreenshotScope::Window)
                        } else {
                            buadive_cursor::ScreenshotScope::Window
                        };
                        // A game or video page is read from its picture, near its native size.
                        let media = media.filter(|_| !is_paint_draw && !is_chess && !route_recheck);
                        let (res, scope) = match media {
                            Some(r) => (buadive_cursor::ScreenResolution::P480, buadive_cursor::ScreenshotScope::Region {
                                left: r.left, top: r.top, width: r.width(), height: r.height(),
                            }),
                            None => (res, scope),
                        };
                        let cap_t0 = Instant::now();
                        #[cfg_attr(not(target_os = "linux"), allow(unused_variables))]
                        let capture = Capture::start(dialogue.as_ref());
                        if let Ok(shot) = buadive_cursor::capture_screenshot(res, scope, &[]) {
                            // Later click {ix,iy} refers to the newest frame the model has.
                            *self.executor.last_shot.lock() = Some(crate::executor::ShotTransform {
                                orig_left: shot.orig_left,
                                orig_top: shot.orig_top,
                                orig_width: shot.orig_width,
                                orig_height: shot.orig_height,
                                img_width: shot.img_width as i32,
                                img_height: shot.img_height as i32,
                            });
                            let enc_ms = cap_t0.elapsed().as_millis() as u64;
                            if is_paint_draw {
                                paper = shot.blank_paper();
                            }
                            auto_shot_note = format!(
                                "[AUTO-VISION {} FRAME ({}x{}, {}KB)]: Screen origin=({},{}), original size={}x{}. Convert image pixel (ix,iy) to screen coords: x = {} + ix*{}/{}, y = {} + iy*{}/{}.\n",
                                res.label(),
                                shot.img_width,
                                shot.img_height,
                                (shot.size_bytes + 512) / 1024,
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
                            );
                            if media.is_some() {
                                auto_shot_note.push_str("This frame is the page's game or video picture, taken just now; do not request another screenshot of it. A game keeps running while you think, so act on it now rather than waiting for a better moment: hotkey taps and hold_key holds, several in one reply when you can see what comes next; when aiming, check a hold in the next frame before firing.\n");
                            }
                            if route_recheck {
                                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::LocalDecision,
                                    if review_watch { "Repeated watch visual check" } else { "Repeated route visual check" },
                                    "Review current state before repeating the same operation."));
                            }
                            let encoded = shot.base64_data.len() as u64;
                            self.traces.record_image_telemetry(
                                &run_id,
                                ImageTelemetry {
                                    source: ImageSourceKind::AutoCanvasFrame,
                                    step,
                                    width: shot.img_width,
                                    height: shot.img_height,
                                    encoded_bytes: encoded,
                                    request_bytes: None,
                                    hash_fnv64: fnv1a_64(shot.base64_data.as_bytes()),
                                    encode_ms: enc_ms,
                                    provider_delivered: false,
                                    monotonic_ms: Some(started.elapsed().as_millis() as u64),
                                },
                            );
                            let img = ChatImage {
                                mime_type: shot.mime_type,
                                base64_data: shot.base64_data,
                            };
                            #[cfg(target_os = "linux")]
                            capture.finish(&img, shot.progress_frame.as_ref().map(|frame| frame.hwnd));
                            pending_images.push(img);
                        }
                    }
                }
            }

            if let Some([l,t,r,b]) = paper {
                auto_shot_note.push_str(&format!("Blank Paint canvas: SCREEN pixels x={l}..{r}, y={t}..{b}. Center artwork at ({},{}). Leave a margin on all sides.\n", (l+r)/2, (t+b)/2));
            }
            if let Some(ref snap) = last_snap {
                if snap.window.process_name.eq_ignore_ascii_case("mspaint.exe") {
                    if let Some(palette) = paint_palette_hint(snap) {
                        auto_shot_note.push_str(&palette);
                    }
                }
                if let Some(chess_hint) = visual_board.map(|r| board_hint(snap, r)).or_else(|| chess_board_hint(snap)) {
                    auto_shot_note.push_str(&chess_hint);
                    #[cfg(target_os = "linux")]
                    auto_shot_note.push_str("Verify orientation, active side and any blocking dialog. On an active computer board play directly at the square centers. Do not use page Find or leave a game to look for Play. Verify the move before continuing.\n");
                }
                if let Some(blender_hint) = blender_workspace_hint(snap) {
                    auto_shot_note.push_str(&blender_hint);
                }
                if let Some(excal_hint) = excalidraw_canvas_hint(snap) {
                    auto_shot_note.push_str(&excal_hint);
                }
            }

            // Build compact prompt for this step
            let mut turn_prompt = String::with_capacity(2048);
            let goal_lower = input.text.to_ascii_lowercase();
            if ["as soon as", "the moment", "when ", "once ", "if ", "before ", "until ", "while ", "i confirm", "i'll ", "i will "]
                .iter().any(|phrase| goal_lower.contains(phrase))
            {
                turn_prompt.push_str("[LIVE] Identify the event and its row. Prepare everything first, then send ONE batch that waits for the event and then acts, so no extra turn comes between them. Watch words that appear only when it happens, never the static menu or instructions (wait_for_exact only for unique standalone text). If you cannot name them, wait {\"until_change\":true,\"ms\":30000} returns what changed. First note every candidate's starting state (read_page lists it): only a later change is the announced event. So if the goal announces a change without naming the exact item (\"once a window shows Open\"), whatever is already in that state at your first look is not it, even if its history shows a recent change: leave it alone and wait for another one to change. Likewise a detail the user says they will confirm or post has not arrived while the only one there is provisional, pending or missing: stay where it will appear and wait {\"until_change\":true,\"ms\":30000} instead of searching elsewhere or guessing, reopening a popup or drawer that does not update. Never cancel or commit on a provisional value. For visual cues get a fresh frame. Never infer readiness from a timer. Track each target independently, including exclusions and deadlines.\n");
            }
            if ["rebook", "reschedule", "appointment", "booking", "reservation"]
                .iter().any(|phrase| goal_lower.contains(phrase))
            {
                turn_prompt.push_str("[FORM] Before cancelling or replacing an existing booking, retrieve and retain its deadline, exact requested interval, target records and eligibility from the referenced source, and every detail the new form needs from the old one (contact, place, service), so you fill it in one pass. If missing, inspect details before committing. Preserve valid fields. Verify the replacement matches every constraint, not just that a confirmation exists.\n");
            }
            let spoken = cfg!(target_os = "linux")
                && matches!(input.source, SteerSource::VoiceFinal | SteerSource::VoicePartial);
            #[cfg(target_os = "linux")]
            let check_audience = spoken && input.is_final && round == 1
                && !buadive_voice::audience::addressed(&input.text);
            #[cfg(target_os = "linux")]
            if check_audience {
                turn_prompt.push_str(r#"This is live microphone speech. Natural requests, corrections, extra details, and follow-ups to earlier tasks are for you even without a name. Only for clear background conversation or speech to someone else, return exactly {"ignore":true} without a message or tools.
"#);
            }
            if let Some(tag) = observation.for_prompt() {
                turn_prompt.push_str(&tag);
                turn_prompt.push('\n');
            }
            if cfg.local_reflex_enabled {
                self.observer.update_visual_goal(&input.text);
                let paired_image = !pending_images.is_empty();
                use crate::observer::EyesVerdict;
                let fg_hwnd = last_snap.as_ref().map_or(0, |s| s.window.hwnd);
                match self.observer.eyes_for_prompt(fg_hwnd) {
                    EyesVerdict::Fresh(eyes) => {
                        let age_ms = eyes.captured_at.elapsed().as_millis();
                        self.traces.push_event(&run_id, TraceEvent::new(
                            step, TraceEventKind::LocalDecision, "Live Eyes added to planner prompt",
                            format!("frame age {age_ms}ms, local inference {}ms, paired_image={}", eyes.infer_ms, paired_image),
                        ));
                        turn_prompt.push_str(&format!(
                            "[LIVE EYES (untrusted Dive-Vision hint · {age_ms}ms ago, {}ms infer)]: {}\n",
                            eyes.infer_ms,
                            eyes.summary.replace(['\n', '\r'], " "),
                        ));
                    }
                    EyesVerdict::None => {}
                    dropped => {
                        // Stale text or text from another goal/window/route is worse than none.
                        self.traces.push_event(&run_id, TraceEvent::new(
                            step, TraceEventKind::LocalDecision, "Live Eyes dropped",
                            format!("{dropped:?}"),
                        ));
                    }
                }
            }
            if cfg!(windows) && cfg.pointer_independent_mode {
                turn_prompt.push_str("Keep the user's mouse free. Prefer named UIA controls, set_value, select, toggle and accessible scroll. Avoid drags, drawing, hover and raw pointer clicks. If a control requires the mouse, report the limitation instead of retrying.\n");
            }
            if linux_independent {
                turn_prompt.push_str("Use named controls when available. For visual targets use click with screen x,y alone. Linux can use an independent touch tap on supported native Hyprland windows without moving the mouse. Avoid dragging, drawing and hover gestures. If a tap is unavailable, do not repeat it or guess using Tab, Enter or Find.\n");
            }
            #[cfg(target_os = "linux")]
            if last_snap.as_ref().is_some_and(keyboard_game) {
                turn_prompt.push_str("When asked to play, try the requested game immediately. Slow reactions alone are no reason to ask again. For a moving board, use one short batch of plain game keys followed by a screenshot of the playfield in that same batch. Reassess the new piece before the next batch. Never search the page, navigate away or restart an active game.\n");
            }
            #[cfg(target_os = "linux")]
            if input.is_final && crate::executor::repeat_game_requested(&input.text)
                && std::env::var_os("HYPRLAND_INSTANCE_SIGNATURE").is_some_and(|s| !s.is_empty())
            {
                turn_prompt.push_str("BUA has built-in adaptive tapping for Cookie Clicker. Use it for this request. Do not search for an auto-clicker app. Use a single click with only x and y at the center of the big cookie to start.\n");
                if last_snap.as_ref().is_some_and(|s| crate::executor::cookie_window(s)
                    && crate::linux_gameplay::cookie_origin(s, cookie_opened)) {
                    turn_prompt.push_str("The score-bearing game is open. When the big cookie is visible and unobstructed, send one click with only screen x,y at its center. BUA can repeat a verified tap locally while the score advances. Clear menus first. Do not batch clicks or buy upgrades.\n");
                } else if !cookie_opened {
                    turn_prompt.push_str("Use open_url with https://orteil.dashnet.org/cookieclicker/ to establish the game target, then inspect the loaded game.\n");
                }
            }
            #[cfg(target_os = "linux")]
            if crate::linux_gameplay::blocks_requested(&input) && last_snap.as_ref().is_some_and(keyboard_game) {
                turn_prompt.push_str("Emit steps first. Send each directional hotkey as a complete object immediately, with one key per step. No introductory text.\n");
            }
            turn_prompt.push_str(&recall.render(&input.text, needs_session || round == 1));
            // A handoff or restored log stands in for the session memory below.
            let handed_over = handoff_packet.is_some();
            if let Some(packet) = handoff_packet.take() {
                turn_prompt.push_str(&packet);
                turn_prompt.push('\n');
            }
            if round == 1 {
                turn_prompt.push_str(&format!("USER GOAL: {}\n", input.text));
            } else {
                turn_prompt.push_str(&format!("GOAL: {}\n", input.text));
                if !last_action_report.is_empty() {
                    turn_prompt.push_str(&format!("LAST RESULT:\n{}\n", last_action_report));
                }
            }
            if pinned_hwnd.is_none() && (round == 1 || needs_session) {
                let mem_ctx = self.executor.memory.compact_prompt_context(1400);
                if !mem_ctx.is_empty() {
                    turn_prompt.push_str(&mem_ctx);
                }
            }
            if crate::local::location_query(&input.text).is_some() {
                turn_prompt.push_str("[LOCATE] Point out the requested file, control or text with annotate_screen. Use a visible UIA id, or inspect a screenshot and box the exact region if needed. Do not open or activate the target unless asked. If ambiguous, ask which one. Never claim to have highlighted an unseen target.\n");
            }
            if !pending.is_empty() {
                turn_prompt.push_str("[TASK STACK] Work only on the active goal. Earlier tasks are paused. Return done for this goal only and the runtime will resume them.\n");
            }
            if needs_session && !strong_plan.is_empty() {
                turn_prompt.push_str(&format!("[PLAN FROM A STRONGER MODEL]: {strong_plan}\n"));
            }
            if (round == 1 || needs_session) && !handed_over {
                compacted_memory = compacted_memory.filter(|c| c.is_fresh_for_generation(self.hub.intent_generation()));
                // Promote any completed background pre-compaction even if rollover was triggered
                // by a task transition or cross-turn continuation!
                if needs_session {
                    if let Some(ready) = precompact_slot.write().take() {
                        if ready.is_fresh_for_generation(self.hub.intent_generation()) {
                            compacted_memory = Some(ready);
                        }
                    }
                }
                // A conversation started mid-task reads the session log, results included.
                let fresh = needs_session && !recent_actions.is_empty();
                let session_mem = format_session_memory_block(
                    compacted_memory.as_ref(),
                    &prior_history,
                    total_history_turns,
                    &recent_actions,
                    total_actions_count,
                    continuous_mode && !fresh,
                );
                if !session_mem.is_empty() {
                    turn_prompt.push_str(&session_mem);
                }
                if fresh {
                    turn_prompt.push_str(&format!("[SESSION LOG]:\n{}\n", transcript.render(4000, true)));
                }
            }
            if needs_session && round > 1 {
                let notes = self.executor.memory.scratchpad_since(run_started_at, 2500);
                if !notes.is_empty() {
                    turn_prompt.push_str(&format!("[YOUR NOTES FOR THIS TASK (scratchpad.md)]:\n{notes}\n"));
                }
            }
            if round == 1 && pinned_hwnd.is_none() {
                let related = self.executor.memory.recall_for(&input.text, &turn_prompt, 3);
                turn_prompt.push_str(&related);
            }
            if let Some(prev) = continuation.filter(|prev| prev.success && input.extends(&prev.latest_input)) {
                turn_prompt.push_str(&format!(
                    "Already executed during this sentence: {}. Continue from the current screen without repeating it.\n",
                    prev.summary
                ));
            }
            if !input.is_final {
                turn_prompt.push_str("[LIVE PARTIAL SPEECH — USER IS STILL SPEAKING MID-SENTENCE]: Infer ONLY clear, unambiguous prerequisite actions (open named app/URL, click named button, or draw on an active canvas). CRITICAL: NEVER type the user's spoken filler, narration, or meta-speech (e.g. 'You know what...', 'this is what I'm talking about', 'bro') into any search bar or text box! NEVER launch random apps or Google-search incomplete fragments! On a canvas (Paint/Excalidraw/Blender), batch tool select + color + draw together. Do NOT call done until speech finishes.\n");
            }
            if continuous_mode {
                turn_prompt.push_str("[CONTINUOUS MODE — RUN FOREVER UNTIL USER SAYS STOP]: Do NOT call done! Keep the conversation/task going continuously. After sending a message or completing a turn, call wait({\"ms\":15000,\"until_change\":true}) so CV passively watches for the next reply/update (0 wasted turns, instant cancel when user says 'stop'), then respond again.\n");
            }
            if task_record.goal != input.text.trim() {
                task_record.ingest_utterance(&input);
            }
            let task_block = task_record.to_prompt_block();
            if !task_block.is_empty() {
                turn_prompt.push_str(&task_block);
            }
            if let Some(lens_block) = active_lens_prompt.take() {
                turn_prompt.push_str(&lens_block);
                last_point = input.pointer;
            } else if cfg.pointer_context && input.pointer != last_point && pinned_hwnd.is_none() {
                last_point = input.pointer;
                if let Some(point) = input.pointer {
                    let context = crate::point::describe(point, last_snap.as_ref(), &cfg, &self.executor.uia).await;
                    turn_prompt.push_str(&context);
                }
            }
            if !steer_notes.is_empty() {
                turn_prompt.push_str(&steer_notes.join("\n"));
                turn_prompt.push('\n');
            }
            let interrupted_for_speech = recovery_note.starts_with("User updated goal mid-flight");
            let had_recovery_note = !recovery_note.is_empty();
            if had_recovery_note {
                // Why the last plan did not finish the job. Several paths reject or hold steps
                // without an event of their own, which left the timeline showing nothing at all.
                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::LocalDecision,
                    "Told the model", recovery_note.chars().take(300).collect::<String>()));
                if recovery_note.starts_with('[') {
                    turn_prompt.push_str(&recovery_note);
                    turn_prompt.push('\n');
                } else {
                    turn_prompt.push_str(&format!("[RECOVERY]: {}\n", recovery_note));
                }
                recovery_note.clear();
            }
            if !auto_shot_note.is_empty() {
                turn_prompt.push_str(&auto_shot_note);
            }
            let mut tail_dom_block = String::new();
            if let Some(ref snap) = last_snap {
                if let Some(notes_ctx) =
                    app_notes.context_for_app(&snap.window.process_name, &snap.window.title)
                {
                    turn_prompt.push_str(&notes_ctx);
                    turn_prompt.push('\n');
                }
                tail_dom_block.push_str("\nCURRENT SCREEN UIA DOM:\n");
                tail_dom_block.push_str(&snap.to_compact_prompt(if progress.replan_used { 240 } else { VIEW_NODES }));
            }
            if cfg.realtime_mode || cfg.reasoning_effort == buadive_core::ReasoningEffort::None {
                turn_prompt.push_str("\n[REAL-TIME FAST PATH]: Keep reasoning near zero and emit {\"steps\":[...]} immediately. Do not add precautionary wait or snippet/screenshot calls after routine typing or keypresses; batch only deterministic actions. For continuously moving scenes, make the shortest grounded input sequence then request a fresh frame immediately. Avoid settling waits and blind moves across unpredictable changes. Preserve explicit timing constraints. Keep the current live session intact. Never reload, reset or restart a timed activity unless the user explicitly requests it. Use only the allowed controls.");
            }
            turn_prompt.push_str("\nReply with ONE JSON object for the next action (or {\"done\":\"<verified summary>\"} only after the action actually succeeded):");

            // Dive 5 Phase D5.2b — Tier 0.5 Local Sub-1B CPU Reflex Bridge (`Dive-Reflex-0.6B`).
            // Strictly gated by `reflex_guard`: pre-bypasses complex/conversational/self-window
            // turns in 0 ms and deterministically verifies every returned action is grounded in
            // both user speech AND live interactive UIA controls; ANY ungrounded output escalates
            // cleanly to the configured Cloud LLM without touching the screen!
            let cur_reflex_rev = (input.utterance, input.revision);
            if cfg.local_reflex_enabled && !agenda::hold_enter(&input.text)
                && pending_images.is_empty()
                && !continuous_mode
                && pinned_hwnd.is_none()
                && !had_recovery_note
                && local_reflex_tried_rev != Some(cur_reflex_rev)
                && !buadive_providers::shared_onejev().is_background_busy()
                && buadive_providers::discover_local_reflex().is_ready()
            {
                if let Some(ref snap) = last_snap {
                    self.observer.record(snap.clone());
                    match crate::reflex_guard::should_attempt_local_reflex(
                        &input.text,
                        input.is_final,
                        snap,
                        task_actions_taken,
                    ) {
                        Err(why) => {
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::LocalDecision,
                                    "Local Reflex bypassed -> Cloud LLM",
                                    why,
                                ),
                            );
                        }
                        Ok(()) => {
                            local_reflex_tried_rev = Some(cur_reflex_rev);
                            let unified_vision_ready = buadive_providers::discover_dive_vision().has_vision();
                            let uia_blind = crate::reflex_guard::is_uia_blind_window(snap);
                            let mut vision_target_rect: Option<(i32, i32, i32, i32)> = None;
                            let mut used_vision_mode = false;

                            let reflex_res = if unified_vision_ready && uia_blind {
                                // Mode B (`Dive-Vision-0.8B` local eyes): UIA-blind window (game/emulator/canvas)
                                // -> capture one crisp 480p frame and ground `click!x,y` / `annotate!x,y` locally!
                                if let Ok(shot) = buadive_cursor::capture_screenshot(
                                    buadive_cursor::ScreenResolution::P480,
                                    buadive_cursor::ScreenshotScope::Window,
                                    &[],
                                ) {
                                    let rect = (
                                        shot.orig_left,
                                        shot.orig_top,
                                        shot.orig_left + shot.orig_width,
                                        shot.orig_top + shot.orig_height,
                                    );
                                    vision_target_rect = Some(rect);
                                    used_vision_mode = true;
                                    tokio::time::timeout(
                                        Duration::from_millis(2200),
                                        buadive_providers::shared_onejev().infer_vision_ril(
                                            &input.text,
                                            input.is_final,
                                            &shot.base64_data,
                                            rect,
                                        ),
                                    )
                                    .await
                                } else {
                                    Ok(Err(anyhow::anyhow!("window screenshot unavailable")))
                                }
                            } else {
                                let dom_compact = crate::reflex_guard::build_reflex_dom(snap, &input.text, 16);
                                // Pass empty history on fresh first-step reflex so prior unrelated tasks
                                // (e.g. an earlier Google search) can never poison the 0.8B reflex!
                                let mut first = tokio::time::timeout(
                                    Duration::from_millis(1200),
                                    self.local_reflex.infer(&input.text, input.is_final, &[], &dom_compact),
                                )
                                .await;
                                // If Mode A DOM Reflex asks for visual grounding (`find!"..."`) and unified
                                // `Dive-Vision-0.8B` is installed, resolve it immediately via Mode B locally!
                                if unified_vision_ready {
                                    if let Ok(Ok(ref r)) = first {
                                        if matches!(r.decision, buadive_providers::ReflexDecision::FindVisual(_)) {
                                            if let Ok(shot) = buadive_cursor::capture_screenshot(
                                                buadive_cursor::ScreenResolution::P480,
                                                buadive_cursor::ScreenshotScope::Window,
                                                &[],
                                            ) {
                                                let rect = (
                                                    shot.orig_left,
                                                    shot.orig_top,
                                                    shot.orig_left + shot.orig_width,
                                                    shot.orig_top + shot.orig_height,
                                                );
                                                vision_target_rect = Some(rect);
                                                used_vision_mode = true;
                                                first = tokio::time::timeout(
                                                    Duration::from_millis(2200),
                                                    buadive_providers::shared_onejev().infer_vision_ril(
                                                        &input.text,
                                                        input.is_final,
                                                        &shot.base64_data,
                                                        rect,
                                                    ),
                                                )
                                                .await;
                                            }
                                        }
                                    }
                                }
                                first
                            };

                            match reflex_res {
                                Ok(Ok(reply)) => {
                                    let validation = if let Some(rect) = vision_target_rect {
                                        crate::reflex_guard::validate_vision_reflex_decision(
                                            &reply.decision,
                                            &input.text,
                                            input.is_final,
                                            rect,
                                        )
                                    } else {
                                        crate::reflex_guard::validate_reflex_decision(
                                            &reply.decision,
                                            &input.text,
                                            input.is_final,
                                            snap,
                                        )
                                    };
                                    let label = if used_vision_mode { "Local Dive-Vision" } else { "Local Reflex" };
                                    if let Err(reject_reason) = validation {
                                        self.traces.push_event(
                                            &run_id,
                                            TraceEvent::new(
                                                step,
                                                TraceEventKind::LocalDecision,
                                                format!("{label} rejected ({} ms) -> Cloud LLM", reply.elapsed_ms),
                                                format!("{} | reason: {reject_reason}", reply.raw_ril),
                                            ),
                                        );
                                    } else {
                                        self.traces.update_attempt(&run_id, attempt_id, |s| {
                                            s.local_reflex_used = true;
                                            AttemptSpan::record_earliest(&mut s.first_complete_action_ms, reply.elapsed_ms);
                                        });
                                        self.traces.push_event(
                                            &run_id,
                                            TraceEvent::new(
                                                step,
                                                TraceEventKind::LocalDecision,
                                                format!("{label} ({} ms)", reply.elapsed_ms),
                                                reply.raw_ril.clone(),
                                            ),
                                        );
                                        match reply.decision {
                                            buadive_providers::ReflexDecision::WaitSpeech => {
                                                // Never terminate an active run on local `wait_speech!`;
                                                // fall through cleanly so speech continues uninterrupted.
                                            }
                                            buadive_providers::ReflexDecision::Noop => {
                                                final_success = true;
                                                final_summary = "Ready".into();
                                                break;
                                            }
                                            buadive_providers::ReflexDecision::Stop => {
                                                self.hub.request_cancel();
                                                final_summary = "Stopped".into();
                                                break;
                                            }
                                            buadive_providers::ReflexDecision::Done(summary) => {
                                                final_success = true;
                                                final_summary = summary;
                                                break;
                                            }
                                            buadive_providers::ReflexDecision::Actions { steps: reflex_steps, done_summary } => {
                                                let mut all_ok = true;
                                                let mut last_out = String::new();
                                                for sa in reflex_steps {
                                                    if sa.is_consequential && cfg.confirm_dialog_enabled {
                                                        let approved = self.confirm_handler.as_ref().is_some_and(|h| {
                                                            h(&sa.step.tool, &sa.step.args.to_string(), &input.text)
                                                        });
                                                        if !approved {
                                                            all_ok = false;
                                                            final_summary = "Action cancelled by user".into();
                                                            break;
                                                        }
                                                    }
                                                    match self
                                                        .executor
                                                        .execute_observed(
                                                            &sa.step.tool,
                                                            &sa.step.args,
                                                            last_snap.as_ref(),
                                                            &cfg,
                                                            true,
                                                            Some(self.hub.clone()),
                                                        )
                                                        .await
                                                    {
                                                        Ok(exec) => {
                                                            steps_taken += 1;
                                                            task_actions_taken += 1;
                                                            task_drew |= marks_canvas(&sa.step.tool, &input.text);
                                                            if is_non_nav_interaction_tool(&sa.step.tool) {
                                                                non_nav_actions_executed += 1;
                                                            }
                                                            if matches!(sa.step.tool.as_str(), "annotate_screen" | "highlight") {
                                                                annotation_succeeded = true;
                                                            }
                                                            self.traces.push_event(
                                                                &run_id,
                                                                TraceEvent::new(
                                                                    step,
                                                                    TraceEventKind::ToolCall,
                                                                    format!("Reflex · {}", sa.step.tool),
                                                                    serde_json::to_string_pretty(&sa.step.args).unwrap_or_default(),
                                                                )
                                                                .with_tool(&sa.step.tool, sa.step.args.clone()),
                                                            );
                                                            self.traces.push_event(
                                                                &run_id,
                                                                TraceEvent::new(
                                                                    step,
                                                                    TraceEventKind::ToolResult,
                                                                    format!("Reflex · {}", exec.summary),
                                                                    &exec.output,
                                                                )
                                                                .with_duration(exec.duration_ms),
                                                            );
                                                            last_out = exec.summary.clone();
                                                            recent_actions.push(format!("{} -> {}", sa.step.tool, exec.summary));
                                                            transcript.action(&sa.step.tool, &sa.step.args, &exec.output,
                                                                session_chain::is_secret(&sa.step.tool, &sa.step.args, &input.text, last_snap.as_ref()));
                                                            if let Some(ns) = exec.new_snapshot {
                                                                self.observer.record(ns.clone());
                                                                last_snap = Some(ns);
                                                            }
                                                        }
                                                        Err(err) => {
                                                            all_ok = false;
                                                            recovery_note = format!("[LOCAL REFLEX RETRY]: {err:#}");
                                                            break;
                                                        }
                                                    }
                                                }
                                                if all_ok {
                                                    final_success = true;
                                                    final_summary = done_summary.unwrap_or_else(|| {
                                                        if last_out.is_empty() { "Done".into() } else { last_out }
                                                    });
                                                    break;
                                                }
                                            }
                                            buadive_providers::ReflexDecision::Confirm(sa) => {
                                                let approved = !cfg.confirm_dialog_enabled
                                                    || self.confirm_handler.as_ref().is_some_and(|h| {
                                                        h(&sa.step.tool, &sa.step.args.to_string(), &input.text)
                                                    });
                                                if approved {
                                                    if let Ok(exec) = self
                                                        .executor
                                                        .execute_observed(
                                                            &sa.step.tool,
                                                            &sa.step.args,
                                                            last_snap.as_ref(),
                                                            &cfg,
                                                            true,
                                                            Some(self.hub.clone()),
                                                        )
                                                        .await
                                                    {
                                                        steps_taken += 1;
                                                        final_success = true;
                                                        final_summary = exec.summary;
                                                        if let Some(ns) = exec.new_snapshot {
                                                            self.observer.record(ns);
                                                        }
                                                        break;
                                                    }
                                                } else {
                                                    final_summary = "Cancelled consequential action".into();
                                                    break;
                                                }
                                            }
                                            buadive_providers::ReflexDecision::FindVisual(target) => {
                                                turn_prompt.push_str(&format!(
                                                    "\n[LOCAL REFLEX VISUAL TARGET]: Locate and act on \"{target}\" visually.\n"
                                                ));
                                            }
                                            buadive_providers::ReflexDecision::Escalate { kind, reason } => {
                                                tracing::debug!("Local Reflex escalated ({kind:?}): {reason}");
                                            }
                                        }
                                    }
                                }
                                Ok(Err(e)) => {
                                    tracing::debug!("Local Reflex unavailable ({e:#}); routing directly to Cloud LLM");
                                }
                                Err(_) => {
                                    self.traces.push_event(
                                        &run_id,
                                        TraceEvent::new(
                                            step,
                                            TraceEventKind::LocalDecision,
                                            "Local Reflex timed out (>1200 ms) -> Cloud LLM",
                                            "Escalated immediately to avoid blocking fast Cloud LLM.",
                                        ),
                                    );
                                }
                            }
                        }
                    }
                }
            }

            let cli_cold_turn = !providers.is_cli_warm(&cfg.provider).await;
            let cli_boot_turn_label = cli_cold_turn
                .then(|| ProviderEngine::cli_startup_label(&cfg.provider))
                .flatten();
            {
                let mut st = self.live_status.write();
                // A canvas preview gives the planner context. Only a post-action check is verification.
                st.activity = if std::mem::take(&mut verification_frame) {
                    Activity::Verifying
                } else if cli_boot_turn_label.is_some() {
                    Activity::StartingCli
                } else {
                    Activity::Thinking
                };
                st.action_flash = None;
                st.thinking_text = if st.activity == Activity::Verifying {
                    "Checking the result against your request…".into()
                } else if let Some(lbl) = cli_boot_turn_label {
                    format!("First-time CLI startup · {lbl}")
                } else {
                    format!("Planning the next step with {model_label}…")
                };
                st.status_text = if let Some(lbl) = cli_boot_turn_label {
                    lbl.to_string()
                } else {
                    format!("Step {step} · {:?}", st.activity)
                };
            }

            let paint_plan = matches!(cfg.provider, buadive_core::ProviderKind::Codex)
                && last_snap.as_ref().is_some_and(|s| s.window.process_name.eq_ignore_ascii_case("mspaint.exe"))
                && (drawing_request(&input.text) || drawing_follow_up(&input.text));
            let reviewing_paint = paint_plan && verify_passes > 0 && !pending_images.is_empty();
            if reviewing_paint {
                turn_prompt = format!("Review only. Goal: {}\nExecuted: {}\n{}\nReturn one JSON object. Do not repeat the drawing.",
                    input.text, last_action_report, auto_shot_note.lines().next().unwrap_or(""));
            }
            // Respect explicit Effort=Off (`ReasoningEffort::None`) on fast single-step turns,
            // while reliably stepping up Off -> Low for:
            // 1) A 2-turn recovery window whenever a tool failed, repeated, parsed poorly, or had
            //    a done/highlight/placeholder rejection (keeping BOTH `inspect` and the follow-up
            //    fix turn sharp instead of dropping back to Off right after `inspect`!), AND
            // 2) Codex `gpt-6-luna` turns with images or genuinely complex/multi-step goals where
            //    0-reasoning-token mode frequently hallucinates or drops into empty/garbled output.
            if (had_recovery_note && !interrupted_for_speech && input.is_final) || repeat_count > 0 || parse_failures > 0 {
                recovery_effort_turns = recovery_effort_turns.max(2);
            }
            let codex_complex_turn = matches!(cfg.provider, buadive_core::ProviderKind::Codex)
                && (!pending_images.is_empty() || (input.is_final && codex_needs_low_reasoning(&input.text)));
            let adaptive_effort_bump = !self.fixed_effort && cfg.ultra_fast_mode
                && cfg.reasoning_effort == buadive_core::ReasoningEffort::None
                && (recovery_effort_turns > 0 || codex_complex_turn);
            let turn_effort = if adaptive_effort_bump {
                let reason_tag = if recovery_effort_turns > 0 {
                    recovery_effort_turns -= 1;
                    format!(
                        "recovery (had_recovery={}, repeats={}, parse_failures={}, remaining_window={})",
                        had_recovery_note, repeat_count, parse_failures, recovery_effort_turns
                    )
                } else {
                    format!(
                        "complex codex turn (images={}, wc={})",
                        pending_images.len(),
                        input.text.split_whitespace().count()
                    )
                };
                self.traces.push_event(
                    &run_id,
                    TraceEvent::new(
                        step,
                        TraceEventKind::LocalDecision,
                        "Adaptive effort → Low",
                        format!("Stepped up Off → Low for {reason_tag}."),
                    ),
                );
                buadive_core::ReasoningEffort::Low
            } else {
                cfg.reasoning_effort
            };
            let native_form = pending_images.is_empty() && last_snap.as_ref().is_some_and(|snap| {
                    let goal = input.text.to_ascii_lowercase();
                    !snap.nodes.iter().any(|n| n.role == "doc")
                        && snap.nodes.iter().any(|n| matches!(n.role.as_str(), "edit"|"chk"|"combo"))
                        && ["type ", "click ", "toggle ", "select "].iter().any(|v|goal.contains(v))
                        && !["open ", "launch ", "switch ", "draw ", "paste ", "file ", "search "]
                            .iter().any(|v|goal.contains(v))
                });
            let strong_model = cfg.strong_model();
            let drawing = drawing_request(&input.text);
            let draws = drawing && input.is_final && cfg.saves_model_requests() && drawing_turns < MAX_DRAWING_TURNS;
            let plans_ahead = !drawing && !planned_ahead && input.is_final && cfg.saves_model_requests()
                && crate::model_profile::complex_task(&input.text);
            if draws {
                drawing_turns += 1;
                escalation.arm();
            } else if plans_ahead {
                planned_ahead = true;
                escalation.arm();
            }
            let (turn_model_ref, is_escalated_turn) =
                escalation.select_turn_model(&cfg.model, strong_model);
            let turn_model = turn_model_ref.to_string();
            if is_escalated_turn && plans_ahead {
                turn_prompt.push_str("[PLAN AHEAD]: Do the first steps now. A faster model finishes the task and sees only your `thought`, so list the remaining steps there in order.\n");
                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                    format!("Complex task → {turn_model}"), format!("{} continues after the plan.", cfg.model)));
            } else if is_escalated_turn && draws {
                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                    format!("Drawing → {turn_model}"), "The stronger model draws."));
            } else if is_escalated_turn {
                self.traces.push_event(
                    &run_id,
                    TraceEvent::new(
                        step,
                        TraceEventKind::StatusUpdate,
                        format!("Escalated 1 turn → {turn_model}"),
                        format!(
                            "Stuck streak detected; running one recovery turn on {} before returning to {}.",
                            turn_model, cfg.model
                        ),
                    ),
                );
            }
            let model_profile = crate::model_profile::ModelPromptProfile::for_model(
                &cfg.provider,
                &turn_model,
                turn_effort,
            );
            // Only a successful, persistent turn can supply a previous frame.
            let persistent = matches!(cfg.provider, buadive_core::ProviderKind::Antigravity | buadive_core::ProviderKind::Codex);
            let reset_visual_session = needs_session || is_escalated_turn || !persistent;
            if reset_visual_session {
                image_dedup = crate::verify::ImageDeduplicator::new();
            }
            let mut next_images = image_dedup.clone();
            let requested_view = view_baseline.take_for_turn(reset_visual_session);
            let context = last_snap.as_ref().map_or(0, |snap| {
                let url = snap.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.as_deref());
                fnv1a_64(format!("{}|{}|{:?}|{}|{}",snap.window.hwnd,snap.window.title,url,
                    snap.nodes.len(),input.text).as_bytes())
            });
            let requested = pending_images.len();
            pending_images.retain(|img| {
                let hash = fnv1a_64(img.base64_data.as_bytes());
                if !next_images.should_send(&account_scope_key, context, hash) { return false; }
                self.traces.update_metrics(&run_id, |m| m.mark_image_requested(hash));
                true
            });
            if requested > pending_images.len() {
                turn_prompt.push_str("\nAn identical frame was omitted. Reuse the previous image in this context.\n");
            }
            saw_visual_on_last_turn = requested > 0;
            let lazy_addendum = if !native_form && !paint_plan && !reviewing_paint {
                let (p, t) = last_snap
                    .as_ref()
                    .map(|s| (s.window.process_name.as_str(), s.window.title.as_str()))
                    .unwrap_or(("", ""));
                crate::prompt::lazy_app_addendum(p, t, &input.text)
            } else {
                String::new()
            };
            if !lazy_addendum.is_empty() {
                turn_prompt.push('\n');
                turn_prompt.push_str(&lazy_addendum);
                turn_prompt.push('\n');
            }
            if let Some(chat) = &mut dialogue {
                chat.merge(self, &mut transcript, &mut prior_history, &mut total_history_turns, &mut turn_prompt);
                chat.observe(&transcript);
            }
            // The screen listing goes last: history drops everything from it on.
            if !reviewing_paint {
                turn_prompt.push_str(&tail_dom_block);
            }
            let req = TurnRequest {
                system_prompt: if native_form {
                    crate::prompt::controls_prompt().to_string()
                } else if reviewing_paint {
                    crate::prompt::PAINT_REVIEW.to_string()
                } else if paint_plan {
                    crate::prompt::PAINT_PLAN.to_string()
                } else {
                    let base = model_profile.build_system_prompt(crate::prompt::core_system_prompt());
                    if cfg.shows_answers_on_screen() { base + crate::prompt::ON_SCREEN_ANSWERS } else { base }
                },
                prompt: turn_prompt,
                images: std::mem::take(&mut pending_images),
                model: turn_model,
                effort: turn_effort,
                codex_fast: cfg.codex_fast_enabled(),
                new_session: needs_session || is_escalated_turn,
            };

            needs_session = is_escalated_turn;
            used_provider = true;
            provider_turns_in_session += 1;
            model_calls_count += 1;
            let planner_req_ms = started.elapsed().as_millis() as u64;
            self.traces.update_attempt(&run_id, attempt_id, |s| {
                AttemptSpan::record_earliest(&mut s.planner_request_ms, planner_req_ms);
            });
            let turn_plan_rev = exec_gate.next_plan_revision();
            let stream_enabled = cfg.streaming_execution
                && ProviderEngine::capabilities(&cfg.provider).supports_streaming_actions;
            // Do not dispatch speculative tools for ambiguous microphone speech.
            #[cfg(target_os = "linux")]
            let stream_enabled = stream_enabled
                && (!check_audience || buadive_voice::audience::direct_request(&input.text));
            let (delta_tx, mut delta_rx) = mpsc::unbounded_channel::<TurnDelta>();
            let status_arc = Arc::clone(&self.live_status);
            let traces_stream = self.traces.clone();
            let run_id_stream = run_id.clone();
            let stream_started = started;
            let stream_attempt_id = attempt_id;
            status_arc.write().draft_text.clear();
            // Only stream answers that will not be held back for more speech or a game still in play.
            let stream_answer = !spoken && cfg.shows_answers_on_screen() && input.is_final && !continuous_mode
                && !last_snap.as_ref().is_some_and(|s| should_reject_premature_chess_done(s, &input.text));
            let (stream_act_tx, mut stream_act_rx) = mpsc::unbounded_channel::<buadive_providers::StreamedAction>();
            // CLI providers stream `{"steps":[...]}` directly; BYOK providers support both
            // NDJSON `{"seq":1,"op":...}` and `{"thought":...,"steps":[...]}` via `StreamingActionParser::new()`.
            let steps_first = matches!(
                cfg.provider,
                buadive_core::ProviderKind::Codex
                    | buadive_core::ProviderKind::Claude
                    | buadive_core::ProviderKind::Antigravity
            );
            #[cfg(target_os = "linux")]
            let mut preflight = last_snap.as_ref().filter(|s| stream_enabled && steps_first && model_ready
                && pinned_hwnd.is_none() && crate::linux_gameplay::blocks_requested(&input)
                && crate::linux_gameplay::eligible(s, &cfg)).map(|s| s.window.clone());
            #[cfg(target_os = "linux")]
            let directions = Arc::new(std::sync::atomic::AtomicBool::new(preflight.is_some()));
            #[cfg(target_os = "linux")]
            let directions_bg = Arc::clone(&directions);
            let snap_for_spec = last_snap.clone();
            let cursor_for_spec = self.executor.cursor.clone().filter(|_| cfg.animate_cursor);
            let spec_glide_ms = if cfg.realtime_mode { 0 } else { cfg.cursor_glide_ms.min(120) };
            let allow_thought_nav = cfg.speculative_thought_nav && stream_enabled && pinned_hwnd.is_none();
            let thought_nav_dedup: Arc<parking_lot::Mutex<Option<String>>> = Arc::new(parking_lot::Mutex::new(None));
            let thought_nav_dedup_bg = Arc::clone(&thought_nav_dedup);
            let no_think_expected = turn_effort == buadive_core::ReasoningEffort::None;
            let step_for_stream = step;
            let stream_watcher = tokio::spawn(async move {
                let mut json = String::new();
                let mut answer = String::new();
                let mut parser = if steps_first { StreamingActionParser::steps_first() } else { StreamingActionParser::new() };
                let mut thought_spec = crate::thought_spec::ThoughtSpeculator::new(allow_thought_nav);
                let mut thinking_start: Option<Instant> = None;
                let mut thinking_chars: usize = 0;
                let mut stall_logged = false;
                let mut first_out = false;
                let mut first_cmd = false;
                while let Some(d) = delta_rx.recv().await {
                    if status_arc.read().activity == Activity::StartingCli {
                        status_arc.write().activity = Activity::Thinking;
                    }
                    // A reasoning event can overlap a read-only focus check with generation,
                    // drive zero-risk cursor pre-glide (Tier A), and optionally dispatch
                    // strictly reversible non-hedged navigation (Tier B).
                    #[cfg(target_os = "linux")]
                    if matches!(&d, TurnDelta::Thought(_)) && let Some(expected) = preflight.take() {
                        let valid = Arc::clone(&directions_bg);
                        tokio::task::spawn_blocking(move || {
                            if !buadive_uia::foreground_window().is_some_and(|w| crate::linux_gameplay::same_window(&expected, &w)) {
                                valid.store(false, std::sync::atomic::Ordering::Release);
                            }
                        });
                    }
                    if let TurnDelta::Thought(ref th) = d {
                        let t_start = *thinking_start.get_or_insert_with(Instant::now);
                        thinking_chars = thinking_chars.saturating_add(th.len());
                        let t_ms = t_start.elapsed().as_millis() as u64;
                        if no_think_expected && !first_out && !stall_logged && t_ms > 1500 {
                            stall_logged = true;
                            traces_stream.update_attempt(&run_id_stream, stream_attempt_id, |s| {
                                s.thinking_stall = true;
                                s.thinking_ms = Some(t_ms);
                                s.thinking_chars = thinking_chars;
                            });
                            traces_stream.push_event(
                                &run_id_stream,
                                TraceEvent::new(
                                    step_for_stream,
                                    TraceEventKind::StatusUpdate,
                                    format!("Thinking stall in Off mode ({t_ms} ms)"),
                                    "Provider emitted >1.5s of reasoning despite Effort=Off.",
                                ),
                            );
                        }
                        if !first_out {
                            for hint in thought_spec.push_thought(th, snap_for_spec.as_ref()) {
                                match hint {
                                    crate::thought_spec::SpeculativeHint::PreGlide { name, x, y, .. } => {
                                        if let Some(ref cur) = cursor_for_spec {
                                            let lbl = if name.is_empty() {
                                                "Targeting…".to_string()
                                            } else {
                                                format!("Looking at {name}…")
                                            };
                                            cur.glide_to(x, y, spec_glide_ms, lbl, false);
                                            traces_stream.update_attempt(&run_id_stream, stream_attempt_id, |s| {
                                                s.speculative_prefetches += 1;
                                            });
                                        }
                                    }
                                    crate::thought_spec::SpeculativeHint::ReversibleNav { dedup_key, step } => {
                                        *thought_nav_dedup_bg.lock() = Some(dedup_key);
                                        let _ = stream_act_tx.send(buadive_providers::StreamedAction {
                                            seq: 9001,
                                            step,
                                            invalidates_elements: true,
                                            is_consequential: false,
                                        });
                                    }
                                }
                            }
                        }
                    }
                    if let TurnDelta::Text(t) = d {
                        if !first_out && !t.trim().is_empty() {
                            first_out = true;
                            let ms = stream_started.elapsed().as_millis() as u64;
                            let t_ms = thinking_start.map(|s| s.elapsed().as_millis() as u64);
                            traces_stream.update_metrics(&run_id_stream, |m| {
                                m.first_output_ms.get_or_insert(ms);
                            });
                            traces_stream.update_attempt(&run_id_stream, stream_attempt_id, |s| {
                                AttemptSpan::record_earliest(&mut s.first_token_ms, ms);
                                if let Some(tm) = t_ms {
                                    s.thinking_ms = Some(tm);
                                    s.thinking_chars = thinking_chars;
                                }
                            });
                        }
                        if stream_answer && answer.len() <= 16_384 {
                            answer.push_str(&t);
                            if let Some(text) = partial_answer(&answer) {
                                status_arc.write().draft_text = text;
                            }
                        }
                        if json.len() <= 4096 {
                            json.push_str(&t);
                            if let Some(plan) = public_plan(&json) {
                                status_arc.write().thinking_text = plan;
                            }
                        }
                        if stream_enabled && !parser.has_failed() {
                            let records = parser.push_chunk(&t);
                            #[cfg(target_os = "linux")]
                            if parser.has_failed() { continue; }
                            for ev in records {
                                match ev {
                                    StreamParseEvent::Thought(th) => {
                                        status_arc.write().thinking_text = th;
                                    }
                                    StreamParseEvent::Action(act) => {
                                        if !first_cmd {
                                            first_cmd = true;
                                            let ms = stream_started.elapsed().as_millis() as u64;
                                            traces_stream.update_metrics(&run_id_stream, |m| {
                                                m.first_valid_command_ms.get_or_insert(ms);
                                            });
                                            traces_stream.update_attempt(&run_id_stream, stream_attempt_id, |s| {
                                                AttemptSpan::record_earliest(&mut s.first_complete_action_ms, ms);
                                            });
                                        }
                                        let _ = stream_act_tx.send(act);
                                    }
                                    _ => {}
                                }
                            }
                        }
                    }
                }
            });

            // Race model turn against live user-steer interrupt, cancel, and validated streamed actions!
            let turn_started_final = input.is_final;
            let turn_started_words = input.word_count;
            let planned_for = input.clone();
            let turn_intent_gen = self.hub.intent_generation();
            let mut plan_revised = false;
            let mut repeated_route = None;
            let turn_is_verify = self.live_status.read().activity == Activity::Verifying;
            // DIVE3 §3.4: Speculatively score the top pressable UIA candidate while the planner streams
            // so matching non-risky clicks clear the gate with 0ms extra analysis.
            let first_press_prefetch = last_snap
                .as_ref()
                .and_then(|s| crate::plan_guard::guess_first_press(&input.text, s));
            let turn_future = providers
                .send_turn(&cfg.provider, cfg.api(), &req, Some(delta_tx));
            tokio::pin!(turn_future);

            let mut interrupted_by_steer: Option<SteerEvent> = None;
            let mut restarted_for_steer = false;
            let mut dom_changed_mid_turn = false;
            let mut streamed_batch_reports: Vec<String> = Vec::new();
            let mut stream_failure = false;
            let mut last_streamed_sig: Option<String> = None;
            const MAX_STREAMED_CHAIN: usize = 4;
            // Paint strokes, fills and palette clicks can be undone, so a drawing plan runs
            // while it is still arriving instead of after it.
            let paint_window = last_snap.as_ref()
                .filter(|s| input.is_final && !reviewing_paint && s.window.is_foreground
                    && s.window.process_name.eq_ignore_ascii_case("mspaint.exe")
                    && (drawing_request(&input.text) || drawing_follow_up(&input.text)))
                .map(|s| s.window.rect);
            let mut streamed_in_turn = 0usize;
            let mut navigation_snapshot = None;
            let mut stream_order_held = false;
            #[cfg(target_os = "linux")]
            let mut early = EarlySteps::default();
            let mut stream_guard = crate::plan_guard::WindowPinnedStreamGuard::new(
                last_snap.as_ref().map_or(0, |s| s.window.hwnd),
            );
            let provider_started = Instant::now();
            let slow_turn = tokio::time::sleep(std::time::Duration::from_secs(6));
            tokio::pin!(slow_turn);
            let mut slow_shown = false;
            let turn_res = loop {
                if self.hub.is_cancelled() {
                    let cancel_t0 = Instant::now();
                    let _ = emergency_release_all_inputs();
                    exec_gate.on_cancel();
                    let bg_p = providers.clone();
                    let bg_k = cfg.provider.clone();
                    tokio::spawn(async move {
                        bg_p.cancel_inflight(&bg_k).await;
                    });
                    let ack_ms = cancel_t0.elapsed().as_millis() as u64;
                    self.traces.update_metrics(&run_id, |m| m.cancel_ack_ms = Some(ack_ms));
                    break None;
                }
                tokio::select! {
                    biased;
                    _ = self.hub.suspended() => {
                        stream_watcher.abort();
                        let _ = stream_watcher.await;
                        let _ = tokio::time::timeout(
                            Duration::from_millis(250), providers.cancel_inflight(&cfg.provider),
                        ).await;
                        continue 'planning;
                    }
                    _ = self.hub.cancelled() => {
                        let cancel_t0 = Instant::now();
                        let _ = emergency_release_all_inputs();
                        exec_gate.on_cancel();
                        let bg_p = providers.clone();
                        let bg_k = cfg.provider.clone();
                        tokio::spawn(async move {
                            bg_p.cancel_inflight(&bg_k).await;
                        });
                        let ack_ms = cancel_t0.elapsed().as_millis() as u64;
                        self.traces.update_metrics(&run_id, |m| m.cancel_ack_ms = Some(ack_ms));
                        break None;
                    }
                    res = &mut turn_future => break Some(res),
                    Some(s_act) = stream_act_rx.recv(), if stream_enabled && pinned_hwnd.is_none() => {
                        #[cfg(target_os = "linux")]
                        if !early.accepts(s_act.seq) || dom_changed_mid_turn || plan_revised {
                            continue;
                        }
                        // Never execute a later step (`seq > held`) out of order during streaming
                        // once an earlier non-speculative step in the same batch has been held
                        // (e.g. holding `click("Account menu")` #1 must NOT let `scroll` #7 run first!).
                        if repeated_route.is_some() || (s_act.seq != 9001 && stream_order_held) {
                            continue;
                        }
                        #[cfg(target_os = "linux")]
                        let game_direction = directions.load(std::sync::atomic::Ordering::Acquire)
                            && s_act.is_game_direction() && early.sent.iter().all(|s| s.tool == "hotkey")
                            && !self.hub.is_paused() && steer_rx.is_empty();
                        #[cfg(not(target_os = "linux"))]
                        let game_direction = false;
                        let paint_step = paint_window.is_some_and(|w| plain_paint_step(&s_act.step, w, paper));
                        let chain_limit = if paint_step { MAX_PAINT_CHAIN } else { MAX_STREAMED_CHAIN };
                        if s_act.is_consequential
                            || violates_draft_hold(&input.text, &s_act.step.tool, &s_act.step.args)
                            || blocks_automatic_reload(&input.text, &s_act.step.tool, &s_act.step.args, last_snap.as_ref()).is_some()
                            || streamed_in_turn >= chain_limit
                            || crate::plan_guard::blocks_click_for_highlight_goal(
                                &input.text,
                                &s_act.step,
                                last_snap.as_ref(),
                            )
                            .is_some()
                            || !game_direction && !paint_step && !crate::plan_guard::is_safe_early_stream_action(
                                &s_act.step,
                                last_snap.as_ref(),
                            )
                            || stream_guard.should_hold_stream_step(&s_act.step)
                        {
                            if s_act.seq != 9001 {
                                stream_order_held = true;
                            }
                            continue;
                        }
                        // Deduplicate identical consecutive streamed actions (e.g. duplicate switch_tab
                        // or a reversible nav already dispatched speculatively from the thought stream!).
                        if s_act.seq != 9001 {
                            if let Some(dk) = crate::thought_spec::reversible_nav_dedup_key(
                                &s_act.step.tool,
                                &s_act.step.args,
                            ) {
                                if thought_nav_dedup.lock().as_deref() == Some(dk.as_str()) {
                                    continue;
                                }
                            }
                        }
                        let s_sig = format!("{}:{}", s_act.step.tool, s_act.step.args);
                        // A repeated palette or canvas click is part of the picture, and skipping
                        // it here would run it after the steps that follow.
                        if !game_direction && !paint_step && last_streamed_sig.as_deref() == Some(s_sig.as_str()) {
                            continue;
                        }
                        // Safe early streaming dispatch (DIVE2.md §3): executes validated complete
                        // safe navigation/discovery actions as tokens stream in, deduplicated by
                        // (run_id, plan_rev, seq) so the final full response NEVER replays them!
                        let skey = ActionKey {
                            run_id: run_id.clone(),
                            plan_revision: turn_plan_rev,
                            seq: s_act.seq,
                        };
                        #[cfg(target_os = "linux")]
                        let (ready, bound, current) = if is_mutating_desktop_tool(&s_act.step.tool) {
                            if !model_ready || (cfg.confirm_dialog_enabled && self.executor
                                .approval_label(&s_act.step.tool, &s_act.step.args, last_snap.as_ref()).is_some()) {
                                continue;
                            }
                            let Some(snap) = last_snap.as_ref() else { continue; };
                            let expected = WindowBinding {
                                hwnd: snap.window.hwnd,
                                process_name: snap.window.process_name.clone(),
                                title: snap.window.title.clone(),
                            };
                            if expected.hwnd == 0 || expected.hwnd != stream_guard.pinned_hwnd()
                                || task_record.bound_target.as_ref().filter(|t| t.valid)
                                    .is_some_and(|t| !t.to_window_binding().matches(&expected)) {
                                continue;
                            }
                            let Ok(Ok(w)) = tokio::time::timeout(
                                Duration::from_millis(150), self.executor.uia.foreground_window_info()
                            ).await else { continue; };
                            if game_direction && (!directions.load(std::sync::atomic::Ordering::Acquire)
                                || !crate::linux_gameplay::same_window(&snap.window, &w)
                                || buadive_cursor::confirm_dialog_hwnd() != 0
                                || self.hub.is_paused() || !steer_rx.is_empty()) {
                                continue;
                            }
                            let live = WindowBinding { hwnd: w.hwnd, process_name: w.process_name, title: w.title };
                            if self.hub.is_cancelled() || live.hwnd == 0 || !expected.matches(&live) {
                                continue;
                            }
                            (model_ready, Some(expected), Some(live))
                        } else {
                            // A complete read-only discovery request can establish first-turn readiness.
                            (true, None, None)
                        };
                        #[cfg(not(target_os = "linux"))]
                        let (ready, bound, current): (bool, Option<WindowBinding>, Option<WindowBinding>) = (true, None, None);
                        // D4.1 §4: Re-check intent generation right before streamed native dispatch!
                        if plan_revised
                            || exec_gate.check_intent_generation(
                                turn_intent_gen,
                                self.hub.intent_generation(),
                            ) != GateVerdict::Allow
                        {
                            continue;
                        }
                        let verdict = exec_gate.check_and_commit(&DispatchCheck {
                            key: skey,
                            action_cancel_generation: cancel_epoch,
                            current_cancel_generation: self.hub.cancel_epoch(),
                            action_dom_generation: exec_gate.dom_generation(),
                            provider_ready: ready,
                            tool: &s_act.step.tool,
                            args: &s_act.step.args,
                            bound_window: bound.as_ref(),
                            current_window: current.as_ref(),
                            consequential_authorized: false,
                        });
                        if verdict == GateVerdict::Allow {
                            last_streamed_sig = Some(s_sig);
                            streamed_in_turn += 1;
                            navigation_snapshot = None;
                            #[cfg(target_os = "linux")]
                            early.sent.push(s_act.step.clone());
                            stream_guard.note_dispatched(&s_act.step);
                            streamed_actions_count += 1;
                            if !first_dispatch_recorded {
                                first_dispatch_recorded = true;
                                let d_ms = started.elapsed().as_millis() as u64;
                                self.traces.update_metrics(&run_id, |m| { m.first_dispatch_ms.get_or_insert(d_ms); });
                                self.traces.update_attempt(&run_id, attempt_id, |s| {
                                    AttemptSpan::record_earliest(&mut s.gate_decision_ms, d_ms);
                                    AttemptSpan::record_earliest(&mut s.native_input_ms, d_ms);
                                });
                            }
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::StreamAction,
                                    format!("Streamed #{} · {}", s_act.seq, s_act.step.tool),
                                    "",
                                )
                                .with_tool(&s_act.step.tool, s_act.step.args.clone()),
                            );
                            let stream_started = Instant::now();
                            let streamed = self
                                .executor
                                .execute_batch_step(
                                    &s_act.step.tool,
                                    &s_act.step.args,
                                    last_snap.as_ref(),
                                    &cfg,
                                    !game_direction && !paint_step,
                                    Some(self.hub.clone()),
                                    game_direction,
                                    true,
                                )
                                .await;
                            if let Ok(mut exec) = streamed {
                                #[cfg(target_os = "linux")]
                                if exec.aborted_by_user {
                                    self.hub.request_cancel();
                                    continue;
                                }
                                #[cfg(target_os = "linux")]
                                crate::linux_gameplay::track_origin(&mut cookie_opened, &s_act.step.tool, &s_act.step.args, exec.opened_fallback);
                                track_scroll(&mut task_record, &mut exec, last_snap.as_ref(), &s_act.step.args,
                                    exec_gate.dom_generation());
                                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ToolResult,
                                    format!("Stream · {}", exec.summary), &exec.output).with_duration(exec.duration_ms));
                                total_actions_count += 1;
                                task_actions_taken += 1;
                                task_drew |= marks_canvas(&exec.tool, &input.text);
                                observation.note(&exec, &s_act.step.args);
                                if !exec.aborted_by_user {
                                    repeated_route = routes.note(turn_intent_gen, last_snap.as_ref(), &exec.tool, &s_act.step.args);
                                }
                                if exec.observed_effect && is_mutating_desktop_tool(&exec.tool) {
                                    last_tool_sig.clear();
                                    repeat_count = 0;
                                    escalation.record_progress();
                                }
                                #[cfg(target_os = "linux")]
                                if !exec.aborted_by_user {
                                    let changed = exec.new_snapshot.as_ref().zip(last_snap.as_ref())
                                        .is_some_and(|(new, old)| new.diff_from(old).is_some());
                                    if progress.observe_linux(&s_act.step, &mut exec, changed) {
                                        repeat_count = 0;
                                        escalation.record_progress();
                                    }
                                }
                                #[cfg(not(target_os = "linux"))]
                                progress.observe(&s_act.step, exec.observed_effect);
                                exec_total_ms += exec.duration_ms;
                                observation_wait_ms += exec.observation_ms;
                                full_uia_count += exec.uia_full_snapshots;
                                if exec.cv_checked {
                                    local_cv_checks += 1;
                                }
                                if is_mutating_desktop_tool(&exec.tool) {
                                    verification_state = if exec.observed_effect { VerificationState::Verified }
                                        else { VerificationState::Executed };
                                    model_executed_actions += 1;
                                }
                                if is_non_nav_interaction_tool(&exec.tool) {
                                    non_nav_actions_executed += 1;
                                }
                                if matches!(exec.tool.as_str(), "annotate_screen" | "highlight") {
                                    annotation_succeeded = true;
                                }
                                if exec.observed_effect && !first_effect_recorded {
                                    first_effect_recorded = true;
                                    let e_ms = started.elapsed().as_millis() as u64;
                                    self.traces.update_metrics(&run_id, |m| { m.first_effect_ms.get_or_insert(e_ms); });
                                    self.traces.update_attempt(&run_id, attempt_id, |s| {
                                        AttemptSpan::record_earliest(&mut s.first_effect_ms, e_ms);
                                    });
                                }
                                recent_actions.push(format!("{}: {}", exec.summary, exec.output.chars().take(120).collect::<String>()));
                                if recent_actions.len() > 10 { recent_actions.remove(0); }
                                transcript.action(&s_act.step.tool, &s_act.step.args, &exec.output,
                                    session_chain::is_secret(&s_act.step.tool, &s_act.step.args, &input.text, last_snap.as_ref()));
                                streamed_batch_reports.push(format!("- {}: {}", exec.tool, exec.output));
                                task_record.record_effect(step, &exec.tool, &exec.summary, VerificationState::Executed);
                                if paint_step {
                                    // The picture still gets its visual check, and clicks keep
                                    // the short pause a buffered step would have.
                                    if matches!(exec.tool.as_str(), "draw_strokes" | "drag")
                                        && verify_passes < MAX_VISUAL_VERIFY_PASSES
                                    {
                                        needs_visual_verify = true;
                                    }
                                    if needs_input_settle(true, &exec.tool) {
                                        tokio::time::sleep(Duration::from_millis(30)).await;
                                    }
                                }
                                if let Some(s) = exec.new_snapshot {
                                    self.record_snapshot_visit(&s);
                                    exec_gate.note_dom_refreshed();
                                    stream_guard.on_fresh_observation(s.window.hwnd);
                                    if exec.tool == "switch_tab" && !s.is_sparse && !s.nodes.is_empty()
                                        && s.window.is_foreground && !buadive_uia::is_self_window(&s.window)
                                    {
                                        navigation_snapshot = Some((s_act.seq, s.window.hwnd, Instant::now()));
                                    }
                                    let url = s.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.as_deref());
                                    task_record.observe_live_context(s.window.hwnd, None, url, Some(&s.window.title), None);
                                    last_snap = Some(s);
                                }
                            } else if let Err(err) = streamed {
                                #[cfg(target_os = "linux")]
                                {
                                    early.failed = true;
                                    progress.input_failed(&s_act.step.tool);
                                }
                                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::Error,
                                    "Stream action failed", err.to_string())
                                    .with_duration(stream_started.elapsed().as_millis() as u64));
                                stream_failure = true;
                                streamed_batch_reports.push(format!("- {} failed: {err}. Refresh before retrying.", s_act.step.tool));
                                plan_revised = true;
                            }
                        }
                    }
                    _ = &mut slow_turn, if !slow_shown => {
                        slow_shown = true;
                        let net = if cfg.network_health_monitoring {
                            providers.network_monitor().probe(false).await
                        } else {
                            providers.network_monitor().snapshot()
                        };
                        let slow_msg = diagnose_slow_turn(
                            provider_started.elapsed().as_millis() as u64,
                            &model_label,
                            &net,
                        );
                        let mut status = self.live_status.write();
                        status.network_badge = net.notch_badge();
                        status.network_prompt = net.user_prompt();
                        status.status_text = slow_msg.clone();
                        status.thinking_text = slow_msg;
                    }
                    ev_res = steer_rx.recv() => {
                        if self.hub.is_cancelled() {
                            let _ = tokio::time::timeout(
                                std::time::Duration::from_millis(800),
                                providers.cancel_inflight(&cfg.provider),
                            )
                            .await;
                            break None;
                        }
                        if let Ok(ev) = ev_res {
                            if ev.is_user_intent() {
                                if agenda::is_stale_revision(&input, &ev) {
                                    continue;
                                }
                                if self.queue_follow_up(&run_id, step, &mut pending, &input, &ev) {
                                    continue;
                                }
                                // D4.2: Standalone courtesy phrases ("Thank you.", "Nice") never
                                // interrupt, append to the goal, or restart an active planner turn
                                // unless an open draft slot is explicitly awaiting dictated text!
                                if agenda::is_standalone_acknowledgment(&ev.text)
                                    && !task_record.draft.as_ref().is_some_and(|d| d.awaiting_body)
                                {
                                    continue;
                                }
                                // Repeating the same pending intent (e.g. "my profile" 4 times while
                                // the link is still pending) reuses the active in-flight turn!
                                if agenda::is_same_pending_intent(&input.text, &ev.text)
                                    && ev.utterance != input.utterance
                                {
                                    continue;
                                }
                                let unchanged_end = {
                                    let was_final = input.is_final;
                                    let end = self.seal_input(&mut input, &ev);
                                    if end && (was_final || !input.is_final) {
                                        continue;
                                    }
                                    end
                                };
                                let correction = !unchanged_end && is_explicit_correction(&ev.text);
                                let same_session = ev.session.is_some() && ev.session == input.session;
                                if let Some(change) = agenda::route(&input, &ev) {
                                    // D4.1 §4: Publish latest intent generation BEFORE awaiting provider cancel!
                                    self.hub.bump_intent_generation();
                                    transition = Some(change);
                                    let _ = tokio::time::timeout(std::time::Duration::from_millis(800),
                                        providers.cancel_inflight(&cfg.provider)).await;
                                    break None;
                                }
                                let revised_now = revises_cumulative_plan(&planned_for, &committed_prefix, &ev);
                                if revised_now || correction {
                                    self.hub.bump_intent_generation();
                                }
                                plan_revised |= revised_now;
                                // An end marker can unlock a final-only local command. It
                                // must never invalidate a usable answer or replay a tool.
                                if !unchanged_end {
                                    self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                    interrupted_by_steer = Some(input.clone());
                                }
                                // Streamed actions already ran, so keep this turn and its reports.
                                let restart_for_revision = plan_revised && streamed_batch_reports.is_empty();
                                let obsolete_tiny_partial = !turn_started_final
                                    && turn_started_words <= 5
                                    && ev.is_final
                                    && input.word_count >= turn_started_words + 4;
                                // If the updated utterance now matches an instant <20ms local fast-path
                                // (e.g. "But can you open LinkedIn" / "Cool so can you go to chess.com")
                                // before Turn 1 has executed anything, preempt the slow LLM call immediately!
                                let preempt_for_local = last_action_report.is_empty()
                                    && streamed_batch_reports.is_empty() && pinned_hwnd.is_none()
                                    && (crate::local::early_launch(&input, Some(&self.executor.apps)).is_some()
                                        || (input.is_final
                                            && (crate::local::location_query(&input.text).is_some()
                                                || last_snap.as_ref().is_some_and(|s| {
                                                    crate::local::latest_video_insights(&input.text, s).is_some()
                                                }))));
                                if correction || restart_for_revision || obsolete_tiny_partial || preempt_for_local || (!ev.extends(&input) && !same_session && ev.text_changed) {
                                    // Publish generation before awaiting cancel so queued streamed actions fail!
                                    self.hub.bump_intent_generation();
                                    let _ = tokio::time::timeout(
                                        std::time::Duration::from_millis(800),
                                        providers.cancel_inflight(&cfg.provider),
                                    )
                                    .await;
                                    restarted_for_steer = true;
                                    break None;
                                }
                                // Continuous speech or multi-clause follow-up in the same mic session:
                                // let the current plan finish and execute progressive steps immediately!
                                continue;
                            } else if ev.source == SteerSource::DomChange {
                                dom_changed_mid_turn = true;
                                self.traces.push_event(
                                    &run_id,
                                    TraceEvent::new(step, TraceEventKind::DomChangeSteer, "DOM Changed (mid-turn)", &ev.text),
                                );
                            }
                        }
                    }
                }
            };
            stream_watcher.abort();
            if let Some(note) = providers.take_handover() {
                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                    format!("Another model took over from {}", req.model), note));
            }
            if transition.is_some() { continue; }

            if stream_failure && !self.hub.is_cancelled() {
                last_action_report = streamed_batch_reports.join("\n");
                recovery_note = "The streamed step failed. Its remaining plan was discarded. Use live controls or a different route, never guess a tab title or repeat a completed action.".into();
                if pinned_hwnd.is_none() { last_snap = None; }
                pending_images.clear();
                continue 'planning;
            }

            if restarted_for_steer && !self.hub.is_cancelled() {
                if streamed_batch_reports.is_empty() {
                    progress.idle = progress.idle.saturating_sub(1);
                    round = round.saturating_sub(1);
                }
                if !streamed_batch_reports.is_empty() {
                    last_action_report = streamed_batch_reports.join("\n");
                }
                if let Some(st_ev) = interrupted_by_steer.take() {
                    recovery_note = format!(
                        "User updated goal mid-flight to: \"{}\". Act immediately on this updated goal.",
                        st_ev.text
                    );
                }
                continue;
            }

            if self.hub.is_cancelled() {
                final_summary = "Cancelled by user.".into();
                self.traces.push_event(
                    &run_id,
                    TraceEvent::new(step, TraceEventKind::RunCancelled, "Run Cancelled", &final_summary),
                );
                break;
            }

            if turn_res.is_some() && (self.hub.is_suspended()
                || turn_intent_gen != self.hub.intent_generation())
            {
                if !streamed_batch_reports.is_empty() {
                    last_action_report = streamed_batch_reports.join("\n");
                }
                continue 'planning;
            }

            let resp = match turn_res {
                Some(Ok(mut r)) => {
                    image_dedup = next_images;
                    view_baseline.commit_delivered(requested_view);
                    r.elapsed_ms = provider_started.elapsed().as_millis() as u64;
                    if turn_is_verify {
                        verify_total_ms += r.elapsed_ms;
                    }
                    // Clear stale network warning once a real provider turn succeeds cleanly
                    {
                        let mut st = self.live_status.write();
                        st.network_badge = None;
                        st.network_prompt = None;
                    }
                    r
                }
                Some(Err(e)) => {
                    let error = format!("{e:#}");
                    let net = if cfg.network_health_monitoring {
                        providers.network_monitor().probe(true).await
                    } else {
                        providers.network_monitor().snapshot()
                    };
                    let (diag, msg) = diagnose_provider_error(
                        &error,
                        &model_label,
                        cfg.provider.display_name(),
                        &net,
                    );
                    if matches!(
                        diag,
                        FailureDiagnosis::QuotaExceeded
                            | FailureDiagnosis::AuthRequired
                            | FailureDiagnosis::InvalidModel
                    ) {
                        providers.invalidate_readiness(&cfg.provider);
                    }
                    // Retry only when this turn dispatched nothing. Re-enter planning to drain
                    // new speech and rebuild the request, never replay a committed tool.
                    if retry_network_turn(
                        &diag, retry_attempts, local_actions_count + streamed_actions_count != actions_before_turn,
                    ) {
                        retry_attempts += 1;
                        providers.invalidate_readiness(&cfg.provider);
                        model_ready = false;
                        // A failed request consumed no planning turn.
                        if !continuous_mode { progress.idle = progress.idle.saturating_sub(1); }
                        let offline = matches!(diag, FailureDiagnosis::Offline).then(|| providers.network_monitor());
                        self.retry_network(retry_attempts, offline, &run_id, step).await;
                        if pinned_hwnd.is_none() { last_snap = None; }
                        round -= 1;
                        continue 'planning;
                    }
                    provider_blocked = matches!(diag, FailureDiagnosis::QuotaExceeded);
                    {
                        let mut st = self.live_status.write();
                        st.network_badge = net.notch_badge();
                        st.network_prompt = net.user_prompt();
                    }
                    self.traces.push_event(
                        &run_id,
                        TraceEvent::new(step, TraceEventKind::Error, "Provider Error", &msg)
                            .with_duration(provider_started.elapsed().as_millis() as u64),
                    );
                    final_summary = msg;
                    break;
                }
                None => break,
            };

            // `RUST_LOG=buadive_agent::reply=debug` shows exactly what the model answered.
            tracing::debug!(target: "buadive_agent::reply", step, reply = %resp.raw_text);
            // A healthy response ends the outage. Later turns get their own retry budget.
            retry_attempts = 0;
            context_fill = resp.context.or(if req.new_session { None } else { context_fill });
            live = Some(LiveModel {
                provider: cfg.provider.clone(),
                account,
                cli_isolation: cfg.cli_isolation_enabled(),
                byok: cfg.api().clone(),
                model: req.model.clone(),
                effort: req.effort,
                codex_fast: req.codex_fast,
                system_prompt: req.system_prompt.clone(),
            });
            // A long task is saved as it goes, so a crash does not lose it.
            if self.persist_session && model_calls_count % 10 == 0 {
                self.save_session(SavedSession {
                    goal: input.text.clone(),
                    model_label: model_label.clone(),
                    turns: prior_history.clone(),
                    total_turns: total_history_turns,
                    notes: compacted_memory.as_ref().map(saved_notes),
                    recent_actions: recent_actions.clone(),
                    total_actions: total_actions_count,
                    recall: recall.clone(),
                    transcript: transcript.clone(),
                    ..Default::default()
                });
            }
            if !resp.thoughts.trim().is_empty() {

                self.traces.push_event(
                    &run_id,
                    TraceEvent::new(
                        step,
                        TraceEventKind::ModelThought,
                        format!("Model Reasoning ({}ms)", resp.elapsed_ms),
                        resp.thoughts.trim(),
                    )
                    .with_duration(resp.elapsed_ms),
                );
            }

            let decision = match extract_decision(&resp.raw_text) {
                Ok(d) => {
                    model_ready = true;
                    providers.mark_ready(
                        &cfg.provider,
                        cfg.api(),
                        &cfg.model,
                        cfg.reasoning_effort,
                        cfg.codex_fast_enabled(),
                        resp.elapsed_ms,
                    );
                    parse_failures = 0;
                    d
                }
                Err(e) => {
                    // ACP can return a quota warning as a successful text completion.
                    if let Some(msg) = provider_limit(&resp.raw_text, cfg.provider.display_name()) {
                        provider_blocked = true;
                        providers.invalidate_readiness(&cfg.provider);
                        self.traces.push_event(&run_id, TraceEvent::new(
                            step, TraceEventKind::Error, "Provider limit", &msg,
                        ).with_duration(resp.elapsed_ms));
                        final_summary = msg;
                        break;
                    }
                    parse_failures += 1;
                    escalation.record_stuck(strong_model);
                    if parse_failures >= 2 {
                        final_summary = format!("{} returned two unreadable plans. Try again or switch models.", cfg.provider.display_name());
                        self.traces.push_event(&run_id, TraceEvent::new(
                            step, TraceEventKind::Error, "Invalid model response", &final_summary,
                        ).with_duration(resp.elapsed_ms));
                        break;
                    }
                    self.traces.push_event(
                        &run_id,
                        TraceEvent::new(
                            step,
                            TraceEventKind::Error,
                            "Parse Recovery",
                            format!("{e}\nRaw output:\n{}", resp.raw_text),
                        )
                        .with_duration(resp.elapsed_ms),
                    );
                    if !streamed_batch_reports.is_empty() {
                        // D4.5 §3: Preserve already-executed streamed steps on parse failure
                        // and recover ONLY for unexecuted remainder from fresh state!
                        last_action_report = streamed_batch_reports.join("\n");
                        recovery_note = format!(
                            "Your last streamed response became malformed after {} safe step(s) already ran. Do NOT repeat them; continue from the current screen with ONE valid JSON object.",
                            streamed_batch_reports.len()
                        );
                    } else {
                        recovery_note =
                            "Your last response was not valid JSON. Reply ONLY with {\"tool\":\"...\",\"args\":{...}} or {\"done\":\"...\"}."
                                .into();
                    }
                    continue;
                }
            };

            #[cfg(target_os = "linux")]
            if !early.agrees(&decision) {
                last_action_report = streamed_batch_reports.join("\n");
                recovery_note = "An early step failed or the completed plan changed. Verify the current screen before continuing. Do not repeat completed actions.".into();
                continue 'planning;
            }

            if let Some(note) = repeated_route {
                last_action_report = streamed_batch_reports.join("\n");
                if routes.should_abort() {
                    final_success = false;
                    final_summary = format!(
                        "Stopped after {} repeated-route warnings without making verified progress. {}",
                        routes.alerts(),
                        note
                    );
                    self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::Error,
                        "Aborted repeated-route loop", &final_summary));
                    break 'planning;
                }
                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                    "Replanning repeated clicks", &note));
                recovery_note = note;
                continue 'planning;
            }

            // Correct a mistaken capability claim once. Never issue input from the
            // claim itself or replay steps already sent by the streaming executor.
            if !reminded_desktop && streamed_batch_reports.is_empty()
                && matches!(&decision, AgentDecision::Done { summary, .. } if missing_desktop_tools(summary))
            {
                reminded_desktop = true;
                recovery_note = "BUA Dive executes the JSON desktop steps you return. Inspect the current screen first, then use the supported actions for the user's request. Do not repeat completed actions. Respect permission limits and report any actual blocker.".into();
                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                    "Clarifying desktop controls", &recovery_note));
                continue 'planning;
            }

            // A CLI may mistake the absence of an in-process canvas for a missing
            // renderer. Recover once, without repeating any already executed action.
            if paint_plan && verify_passes == 0 && !reminded_renderer
                && matches!(&decision, AgentDecision::Done { summary, .. } if missing_draw_tool(summary)) {
                reminded_renderer = true;
                recovery_note = "Return JSON coordinates for the external Rust renderer. The renderer accepts draw_strokes directly. No local tool invocation is needed.".into();
                self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                    "Requesting drawing geometry", &recovery_note));
                continue;
            }
            // Tool counts cover the entire run, including paused tasks. They
            // cannot determine whether this particular utterance needs a reply.
            #[cfg(target_os = "linux")]
            if matches!(decision, AgentDecision::Ignore)
                || matches!(&decision, AgentDecision::Done { summary, .. }
                    if silent_voice_reply(summary, spoken))
            {
                if !spoken {
                    final_summary = "No response received for the typed request.".into();
                    break;
                }
                silent = true;
                final_success = true;
                final_quiet = true;
                final_summary.clear();
                if !pending.is_empty() {
                    transition = Some(Change::Discard);
                    continue 'planning;
                }
                break;
            }
            match decision {
                #[cfg(target_os = "linux")]
                AgentDecision::Ignore => unreachable!("handled before dispatch"),
                AgentDecision::Done { thought, summary, quiet } => {
                    if let Some(th) = thought {
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(step, TraceEventKind::ModelThought, "Plan Thought", th),
                        );
                    }
                    // Reject empty/ellipsis placeholder done responses (e.g. model echoing "...")
                    // so they NEVER pollute session history or skip requested actions!
                    if is_placeholder_done(&summary) {
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(
                                step,
                                TraceEventKind::StatusUpdate,
                                "Rejected placeholder done",
                                format!("Raw: {}", resp.raw_text.chars().take(240).collect::<String>()),
                            ),
                        );
                        recovery_note = format!(
                            "Invalid placeholder summary '{}'. You MUST execute the remaining tool actions for goal \"{}\" (e.g. snippet, switch_tab, click, type_text) and only return a real verified summary once ALL parts of the goal are finished.",
                            summary.trim(),
                            input.text
                        );
                        continue;
                    }
                    if empty_canvas_rejects < 2 && !self.hub.is_cancelled()
                        && nothing_drawn(&input.text, &summary, task_drew)
                    {
                        empty_canvas_rejects += 1;
                        recovery_note = nothing_drawn_note(&input.text).into();
                        continue;
                    }
                    // Reject unverified "Highlighted ..." claims when the user asked to highlight/annotate
                    // and `annotate_screen` was NOT actually executed in this task!
                    if !annotation_succeeded
                        && !reminded_annotate
                        && crate::plan_guard::goal_is_highlight_only(&input.text)
                    {
                        reminded_annotate = true;
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(
                                step,
                                TraceEventKind::StatusUpdate,
                                "Rejected unexecuted highlight claim",
                                format!("Summary claimed '{}' without calling annotate_screen.", summary.trim()),
                            ),
                        );
                        recovery_note = format!(
                            "[VERIFY]: You have NOT called `annotate_screen` yet for \"{}\"! NEVER claim to have highlighted something without drawing it. Call `annotate_screen` on the matching UIA `id` (or take a `screenshot` first if not in UIA) right now.",
                            input.text
                        );
                        continue;
                    }
                    if !requested_readback && needs_setting_readback(&input.text, &summary) {
                        requested_readback = true;
                        recovery_note = READBACK_NOTE.into();
                        self.traces.push_event(&run_id, TraceEvent::new(step,
                            TraceEventKind::LocalDecision, "Check existing settings", READBACK_NOTE));
                        continue;
                    }
                    if cfg.realtime_mode && premature_done_rejects == 0
                        && !self.hub.is_cancelled() && pending_live_observation(&input.text, &summary)
                    {
                        premature_done_rejects += 1;
                        recovery_note = "The requested event is still pending. Check a fresh window screenshot if accessibility text lacks the signal, or watch the specific status. Do not act until the condition is observed. If the deadline passed or the signal remains inaccessible, report that limitation.".into();
                        self.traces.push_event(&run_id, TraceEvent::new(step,
                            TraceEventKind::LocalDecision, "Recheck pending live condition", &recovery_note));
                        continue;
                    }
                    if premature_done_rejects < 2
                        && !self.hub.is_cancelled()
                        && !is_clarification_or_incomplete(&summary)
                    {
                        if let Some(reason) = unverified_end_state_reason(&input.text, &summary) {
                            premature_done_rejects += 1;
                            recovery_note = format!(
                                "[VERIFY END STATE]: {reason} Check the saved result against each user constraint before done. Never duplicate a submission."
                            );
                            self.traces.push_event(&run_id, TraceEvent::new(step,
                                TraceEventKind::LocalDecision, "Recheck unverified end state", &recovery_note));
                            continue;
                        }
                    }
                    // Reject premature "checkmate/won" claims on Chess.com/Lichess when the live
                    // DOM still shows an active game (no Rematch / Checkmate / Game Over popup)!
                    if !is_clarification_or_incomplete(&summary)
                        && last_snap
                            .as_ref()
                            .is_some_and(|s| should_reject_premature_chess_done(s, &input.text))
                    {
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(
                                step,
                                TraceEventKind::StatusUpdate,
                                "Rejected premature chess done",
                                &summary,
                            ),
                        );
                        recovery_note = "[GAME NOT OVER]: The Chess game is STILL ACTIVE (no Rematch / Checkmate / Game Over popup in DOM yet)! Do NOT claim checkmate early — inspect the live board image & move list and play your next move IMMEDIATELY!".into();
                        continue;
                    }
                    // If a new user voice/text steer arrived during this turn, don't finish early!
                    if let Some(st_ev) = interrupted_by_steer.take() {
                        recovery_note = format!(
                            "User just added more instruction mid-flight: \"{}\". Continue fulfilling the updated goal.",
                            st_ev.text
                        );
                        continue;
                    }
                    // D4.2: Replace the fixed 900ms partial-completion sleep with an event-driven
                    // pending-speech wait woken immediately by new text, UtteranceEnd, Stop, or a
                    // bounded lost-stream timeout (marking lost streams explicitly as Incomplete!).
                    if !input.is_final {
                        match await_pending_speech_or_cancel(
                            steer_rx,
                            &input,
                            &self.hub,
                            std::time::Duration::from_millis(1500),
                        )
                        .await
                        {
                            PendingSpeechWake::Cancelled => {
                                final_summary = "Cancelled by user.".into();
                                break;
                            }
                            PendingSpeechWake::Event(ev) => {
                                if !agenda::is_stale_revision(&input, &ev) {
                                    if let Some(change) = agenda::route(&input, &ev) {
                                        self.hub.bump_intent_generation();
                                        transition = Some(change);
                                        continue 'planning;
                                    }
                                    let was_unchanged_end = is_unchanged_end(&ev);
                                    self.apply_steer_event(
                                        &run_id,
                                        step,
                                        &ev,
                                        &mut input,
                                        &mut committed_prefix,
                                        &mut steer_notes,
                                    );
                                    if !was_unchanged_end {
                                        recovery_note = format!(
                                            "User finished speaking: \"{}\". Continue fulfilling the full goal.",
                                            input.text
                                        );
                                        continue;
                                    }
                                }
                            }
                            PendingSpeechWake::LostStream => {
                                self.traces.finish_attempt(
                                    &run_id,
                                    attempt_id,
                                    AttemptOutcome::Incomplete,
                                    started.elapsed().as_millis() as u64,
                                    Some("speech stream ended without final transcript".into()),
                                );
                                self.traces.push_event(
                                    &run_id,
                                    TraceEvent::new(
                                        step,
                                        TraceEventKind::StatusUpdate,
                                        "Lost speech stream",
                                        "Marked pending partial speech as incomplete after timeout.",
                                    ),
                                );
                            }
                        }
                    }
                    if self.hub.is_suspended() || turn_intent_gen != self.hub.intent_generation() {
                        continue 'planning;
                    }
                    // In continuous "until I say stop" mode, keep monitoring passively instead of
                    // ending early (unless the model genuinely needs clarification from the user!).
                    if continuous_mode
                        && !self.hub.is_cancelled()
                        && !is_clarification_or_incomplete(&summary)
                    {
                        if !self.hub.try_accept_planner_completion(turn_intent_gen, false) {
                            continue 'planning;
                        }
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(
                                step,
                                TraceEventKind::StatusUpdate,
                                "Continuous mode active · watching for next reply",
                                &summary,
                            ),
                        );
                        {
                            let mut st = self.live_status.write();
                            st.publish_reply(&summary);
                            st.begin_tool("watch_dom", &serde_json::Value::Null);
                        }
                        let args = serde_json::json!({"ms": 15000, "until_change": true});
                        let watched = tokio::select! {
                            biased;
                            _ = self.hub.suspended() => continue 'planning,
                            _ = self.hub.cancelled() => continue,
                            Some(ev) = next_user_intent(steer_rx, &input) => {
                                transition = agenda::route(&input, &ev);
                                if transition.is_none() {
                                    self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                }
                                continue;
                            }
                            result = self.executor.execute_observed("wait", &args, last_snap.as_ref(), &cfg,
                                true, Some(self.hub.clone())) => result,
                        };
                        if let Ok(exec) = watched {
                            last_action_report = exec.output;
                            if let Some(s) = exec.new_snapshot {
                                last_snap = Some(s);
                            }
                            if exec.aborted_by_user || self.hub.is_cancelled() {
                                final_summary = "Stopped by user.".into();
                                break;
                            }
                        }
                        recovery_note = "Continuous mode is still active until the user says stop. Check the latest messages/screen and continue replying or call wait({\"ms\":15000,\"until_change\":true}) if still waiting.".into();
                        continue;
                    }
                    if needs_visual_verify
                        && verify_passes < MAX_VISUAL_VERIFY_PASSES
                        && !self.hub.is_cancelled()
                        && !is_clarification_or_incomplete(&summary)
                    {
                        self.live_status.write().activity = Activity::Verifying;
                        verify_passes += 1;
                        needs_visual_verify = false;
                        if let Some(ref c) = self.executor.cursor {
                            c.hide();
                        }
                        tokio::time::sleep(std::time::Duration::from_millis(120)).await;
                        let capture = Capture::start(dialogue.as_ref());
                        if let Some((img, w, h, enc_ms, note, detail)) =
                            capture_visual_verify_frame(verify_passes, MAX_VISUAL_VERIFY_PASSES, capture)
                        {
                            let encoded = img.base64_data.len() as u64;
                            self.traces.record_image_telemetry(
                                &run_id,
                                ImageTelemetry {
                                    source: ImageSourceKind::AutoVisualVerify,
                                    step,
                                    width: w,
                                    height: h,
                                    encoded_bytes: encoded,
                                    request_bytes: None,
                                    hash_fnv64: fnv1a_64(img.base64_data.as_bytes()),
                                    encode_ms: enc_ms,
                                    provider_delivered: false,
                                    monotonic_ms: Some(started.elapsed().as_millis() as u64),
                                },
                            );
                            pending_images.clear();
                            pending_images.push(img);
                            verification_frame = true;
                            recovery_note = note;
                            self.set_status_text(format!(
                                "Step {} · Visual verify ({}/{})",
                                step, verify_passes, MAX_VISUAL_VERIFY_PASSES
                            ));
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::StatusUpdate,
                                    format!(
                                        "Visual Verify (360p · {}/{})",
                                        verify_passes, MAX_VISUAL_VERIFY_PASSES
                                    ),
                                    detail,
                                ),
                            );
                            continue;
                        }
                    }
                    if model_executed_actions == 0
                        && !self.hub.is_cancelled()
                        && should_reject_unexecuted_done(&input.text, &summary)
                    {
                        if unexecuted_done_rejects < 2 {
                            unexecuted_done_rejects += 1;
                            recovery_note = "You have NOT executed any UI actions yet (0 clicks/scrolls/pastes/edits ran). NEVER claim actions were completed without calling the tools first — emit the actual tool calls for the user's goal now!".into();
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::LocalDecision,
                                    "Rejected 0-action hallucinated done",
                                    &recovery_note,
                                ),
                            );
                            continue;
                        }
                        final_success = false;
                        final_summary = "Stopped: the model claimed completion without executing any action.".into();
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(step, TraceEventKind::Error, "Blocked unexecuted completion", &final_summary),
                        );
                        break;
                    }
                    if non_nav_actions_executed == 0
                        && (model_executed_actions > 0 || local_actions_count > 0)
                        && !self.hub.is_cancelled()
                        && should_reject_nav_only_done(&input.text, &summary)
                    {
                        if premature_done_rejects < 2 {
                            premature_done_rejects += 1;
                            recovery_note = "[PREMATURE DONE REJECTED]: You only navigated/opened the page so far — the remaining user actions (typing, clicking, scrolling, maximizing, hotkeys, highlighting, drawing, or dragging) have NOT executed yet! Execute them on the live screen now before calling done.".into();
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::LocalDecision,
                                    "Rejected nav-only premature done",
                                    &recovery_note,
                                ),
                            );
                            continue;
                        }
                        final_success = false;
                        final_summary = "Stopped: navigated to the target, but did not execute the requested action.".into();
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(step, TraceEventKind::Error, "Blocked nav-only completion", &final_summary),
                        );
                        break;
                    }
                    if !annotation_succeeded
                        && !self.hub.is_cancelled()
                        && should_reject_missing_highlight_done(&input.text, &summary)
                    {
                        if premature_done_rejects < 2 {
                            premature_done_rejects += 1;
                            recovery_note = "[HIGHLIGHT NOT DRAWN YET]: The user explicitly asked to highlight/annotate on screen, and no `annotate_screen` call has succeeded yet! Call `annotate_screen` with an actual UIA `id`/`name` or converted screen coordinates `(x,y,width,height)` inside `WIN` bounds now before calling done.".into();
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::LocalDecision,
                                    "Rejected done before successful annotate_screen",
                                    &recovery_note,
                                ),
                            );
                            continue;
                        }
                        final_success = false;
                        final_summary = "Stopped: could not draw the requested screen highlight.".into();
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(step, TraceEventKind::Error, "Blocked unexecuted highlight", &final_summary),
                        );
                        break;
                    }
                    // Anti-false-"not on screen" check: before letting the model claim a requested
                    // document/file/control is missing when it only saw truncated UIA text, grab ONE
                    // fast ~35ms 360p Set-of-Mark screenshot + deep 160-node UIA scan to verify visually!
                    if missing_visual_checks == 0
                        && !saw_visual_on_last_turn
                        && pinned_hwnd.is_none()
                        && !self.hub.is_cancelled()
                        && should_visually_verify_missing_claim(&summary)
                    {
                        missing_visual_checks += 1;
                        #[cfg(target_os = "linux")]
                        if let Some(c) = &self.executor.cursor { c.hide(); }
                        if let Ok(deep) = self.executor.uia.snapshot_foreground(160).await {
                            last_snap = Some(deep);
                        }
                        let cands = last_snap
                            .as_ref()
                            .map(crate::numbers::build_som_candidates)
                            .unwrap_or_default();
                        let cap_t0 = Instant::now();
                        #[cfg_attr(not(target_os = "linux"), allow(unused_variables))]
                        let capture = Capture::start(dialogue.as_ref());
                        if let Ok((shot, applied)) = buadive_cursor::capture_screenshot_with_som(
                            buadive_cursor::ScreenResolution::P360,
                            buadive_cursor::ScreenshotScope::Window,
                            &[],
                            &cands,
                        ) {
                            let enc_ms = cap_t0.elapsed().as_millis() as u64;
                            let legend = if !applied.is_empty() {
                                if let Some(ref s) = last_snap {
                                    self.executor.numbers.set(s.window.hwnd, applied.clone());
                                }
                                format!(" {}", buadive_cursor::format_som_legend(&applied))
                            } else {
                                String::new()
                            };
                            let encoded = shot.base64_data.len() as u64;
                            self.traces.record_image_telemetry(
                                &run_id,
                                ImageTelemetry {
                                    source: ImageSourceKind::MissingVisualCheck,
                                    step,
                                    width: shot.img_width,
                                    height: shot.img_height,
                                    encoded_bytes: encoded,
                                    request_bytes: None,
                                    hash_fnv64: fnv1a_64(shot.base64_data.as_bytes()),
                                    encode_ms: enc_ms,
                                    provider_delivered: false,
                                    monotonic_ms: Some(started.elapsed().as_millis() as u64),
                                },
                            );
                            pending_images.clear();
                            let img = ChatImage {
                                mime_type: shot.mime_type,
                                base64_data: shot.base64_data,
                            };
                            #[cfg(target_os = "linux")]
                            capture.finish(&img, shot.progress_frame.as_ref().map(|frame| frame.hwnd));
                            pending_images.push(img);
                            recovery_note = format!(
                                "[VISUAL CHECK BEFORE CLAIMING MISSING]: You claimed a requested document or control was not on screen without checking the live pixels. Inspect this 360p screenshot ({}x{}, origin=({},{}), orig={}x{}) and the refreshed 160-node DOM{}. If the item IS visible on screen, click/download it now using its UIA id, Set-of-Mark number, or exact coordinates!",
                                shot.img_width,
                                shot.img_height,
                                shot.orig_left,
                                shot.orig_top,
                                shot.orig_width,
                                shot.orig_height,
                                legend
                            );
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::LocalDecision,
                                    "Visual check before accepting 'not on screen'",
                                    format!("Attached 360p SoM screenshot ({}KB) + 160-node deep UIA refresh", (shot.size_bytes + 512) / 1024),
                                ),
                            );
                            continue;
                        }
                    }
                    let success = completion_supported(&input.text, &summary);
                    let has_next_task = success && !pending.is_empty();
                    if !self.hub.try_accept_planner_completion(turn_intent_gen, !has_next_task) {
                        continue 'planning;
                    }
                    final_success = success;
                    final_quiet = quiet;
                    final_summary = summary;
                    if has_next_task {
                        transition = Some(Change::Finished);
                        continue;
                    }
                    self.traces.push_event(
                        &run_id,
                        TraceEvent::new(
                            step,
                            if final_success {
                                TraceEventKind::RunCompleted
                            } else {
                                TraceEventKind::StatusUpdate
                            },
                            if final_success { "Done" } else { "Needs Input" },
                            &final_summary,
                        )
                        .with_duration(started.elapsed().as_millis() as u64),
                    );
                    break;
                }

                AgentDecision::Steps { thought, steps } if steps.is_empty() => {
                    self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                        "No action yet", thought.unwrap_or_default()).with_duration(resp.elapsed_ms));
                    if !input.is_final {
                        match await_pending_speech_or_cancel(
                            steer_rx,
                            &input,
                            &self.hub,
                            std::time::Duration::from_millis(1500),
                        )
                        .await
                        {
                            PendingSpeechWake::Cancelled => {
                                final_summary = "Cancelled by user.".into();
                                break;
                            }
                            PendingSpeechWake::Event(ev) => {
                                if !agenda::is_stale_revision(&input, &ev) {
                                    transition = agenda::route(&input, &ev);
                                    if transition.is_none() {
                                        self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                    }
                                }
                            }
                            PendingSpeechWake::LostStream => {
                                input.is_final = true;
                                self.traces.finish_attempt(
                                    &run_id,
                                    attempt_id,
                                    AttemptOutcome::Incomplete,
                                    started.elapsed().as_millis() as u64,
                                    Some("speech stream timed out on empty plan".into()),
                                );
                            }
                        }
                    }
                    if input.is_final {
                        recovery_note = "Your last plan had no steps and the user has finished speaking. Act on the full goal now, or ask what they mean with {\"done\":\"...\"}.".into();
                    }
                    continue;
                }

                AgentDecision::Steps { thought, steps } => {
                    if reviewing_paint {
                        let small_stroke_fix = steps.len() == 1
                            && steps[0].tool == "draw_strokes"
                            && crate::executor::parse_draw_strokes_args(&steps[0].args)
                                .is_ok_and(|lines| {
                                    lines.len() <= 5
                                        && lines.iter().map(Vec::len).sum::<usize>() <= 48
                                });
                        let fill_color_fix = !steps.is_empty()
                            && steps.len() <= 24
                            && steps
                                .iter()
                                .all(|s| matches!(s.tool.as_str(), "click" | "snippet" | "done"));
                        let post_export = !steps.is_empty()
                            && steps.len() <= 6
                            && steps.iter().all(|s| {
                                matches!(
                                    s.tool.as_str(),
                                    "snippet" | "hotkey" | "switch_tab" | "window_control" | "done"
                                )
                            });
                        if !post_export
                            && ((!small_stroke_fix && !fill_color_fix)
                                || verify_passes >= MAX_VISUAL_VERIFY_PASSES)
                        {
                            final_summary = "Drawing made. Verification requested another redraw, so I stopped to preserve the canvas.".into();
                            self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::Error,
                                "Prevented repeated drawing", &final_summary));
                            break;
                        }
                    }
                    if let Some(th) = thought {
                        if plans_ahead {
                            strong_plan = th.clone();
                        }
                        self.live_status.write().thinking_text = th.clone();
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(step, TraceEventKind::ModelThought, "Plan Thought", th)
                                .with_duration(resp.elapsed_ms),
                        );
                    }

                    let mut batch_reports = streamed_batch_reports;
                    let mut aborted = false;

                    // Pre-resolve IDs against the snapshot this batch was planned on so mid-batch
                    // DOM insertions (like Calculator's Expression label) never cause ID shifts!
                    // Execute the ENTIRE planned step sequence through to completion without any
                    // arbitrary step cap (like a coding agent completing the full edit, then verifying once).
                    let pre_batch_snap = last_snap.clone();
                    #[cfg(target_os = "linux")]
                    let rewrite_allowed = early.sent.is_empty();
                    #[cfg(not(target_os = "linux"))]
                    let rewrite_allowed = true;
                    let mut batch_steps = if rewrite_allowed && pre_batch_snap.as_ref().and_then(excalidraw_canvas_hint).is_some()
                        && !steps.iter().any(|s| matches!(s.tool.as_str(),"switch_tab"|"open_url"|"focus_window"|"open_app")) {
                        crate::shapes::native(steps, &input.text)
                    } else {steps};
                    let mut deferred_premature_done: Option<String> = None;
                    if premature_done_rejects < 2 {
                        if let Some(reason) = should_strip_premature_batch_done(
                            &batch_steps,
                            &input.text,
                            non_nav_actions_executed > 0,
                        ) {
                            batch_steps.pop();
                            premature_done_rejects += 1;
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::LocalDecision,
                                    "Deferred premature inline done",
                                    &reason,
                                ),
                            );
                            deferred_premature_done = Some(reason);
                        }
                    }
                    if cfg.realtime_mode && yield_before_blocking_watch(&mut batch_steps) {
                        self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::LocalDecision,
                            "Review before watch", "Return the current frame before blocking on a later condition."));
                    }
                    let batch_len = batch_steps.len();
                    // Don't transform outlines independently of subsequent bucket fills.
                    if batch_steps.iter().skip_while(|s| s.tool != "draw_strokes").skip(1)
                        .any(|s| matches!(s.tool.as_str(), "click" | "drag" | "draw_strokes")) {
                        paper = None;
                    }
                    let in_static_canvas = pre_batch_snap
                        .as_ref()
                        .is_some_and(|s| is_canvas_app_snap(s));
                    let in_chess_game = pre_batch_snap
                        .as_ref()
                        .is_some_and(is_chess_snap);
                    let batch_has_draw_strokes = batch_steps.iter().any(|s| s.tool == "draw_strokes");
                    let batch_needs_verify = !in_chess_game
                        && is_visual_creation_batch(&batch_steps, in_static_canvas, &input.text)
                        && verify_passes < MAX_VISUAL_VERIFY_PASSES;
                    // For short runs of unmodified keys with a requested image,
                    // the image is the observation. Moving scenes may never settle.
                    let key_frame_batch = (cfg!(target_os = "linux") || (cfg!(windows) && cfg.realtime_mode))
                        && !in_static_canvas && !batch_needs_verify
                        && pre_batch_snap.as_ref().is_some_and(|s| s.window.hwnd != 0
                            && s.window.is_foreground
                            && !s.nodes.iter().any(|n| n.has_focus && (n.is_protected
                                || matches!(n.role.as_str(), "edit" | "combo" | "password"))))
                        && keys_then_frame(&batch_steps);
                    let step_needs_observe: Vec<bool> = (0..batch_len)
                        .map(|i| {
                            if i + 1 == batch_len
                                || (matches!(batch_steps[i].tool.as_str(), "wait" | "watch_dom")
                                    && crate::executor::has_semantic_dom_watch(&batch_steps[i].args))
                            {
                                true
                            } else {
                                let next = &batch_steps[i + 1];
                                if next.tool == "done" && input.is_final {
                                    // Batch terminates immediately on the next step — never waste
                                    // 450–1950ms on a CV + UIA snapshot that gets discarded!
                                    return false;
                                }
                                let curr_is_plain_sleep = batch_steps[i].tool == "wait"
                                    && !crate::executor::has_semantic_dom_watch(&batch_steps[i].args)
                                    && !batch_steps[i]
                                        .args
                                        .get("until_change")
                                        .and_then(|v| v.as_bool())
                                        .unwrap_or(false);
                                let curr_navigates = !curr_is_plain_sleep
                                    && matches!(
                                        batch_steps[i].tool.as_str(),
                                        "open_url"
                                            | "switch_tab"
                                            | "open_app"
                                            | "open_path"
                                            | "window_control"
                                            | "focus_window"
                                            | "wait"
                                            | "watch_dom"
                                            | "inspect"
                                    );
                                // Inside Paint/Excalidraw/Figma/Blender, toolbar buttons stay fixed
                                // across clicks/draws — execute the entire drawing + fill batch in
                                // ONE fluid sweep and observe/verify ONCE at the end!
                                if in_static_canvas
                                    && !curr_navigates
                                    && !matches!(next.tool.as_str(), "screenshot" | "snippet")
                                {
                                    return false;
                                }
                                if !crate::plan_guard::StepExpectation::from_step(&batch_steps[i])
                                    .is_empty()
                                {
                                    return true;
                                }
                                if crate::plan_guard::is_download_or_popup_trigger(
                                    &batch_steps[i],
                                    pre_batch_snap.as_ref(),
                                ) {
                                    // Never skip post-action observation on download icons, dropdowns,
                                    // or raw browser (x,y) clicks — a Downloads flyout or layout shift
                                    // can cover or move the next click immediately!
                                    return true;
                                }
                                if crate::plan_guard::can_quick_click_next(
                                    &batch_steps[i],
                                    next,
                                    pre_batch_snap.as_ref(),
                                ) {
                                    return false;
                                }
                                let next_needs_dom = next.args.get("id").is_some()
                                    || next.args.get("one_of").is_some()
                                    || next.args.get("name").is_some()
                                    || matches!(next.tool.as_str(), "screenshot" | "snippet" | "read_page");
                                next_needs_dom || curr_navigates
                            }
                        })
                        .collect();

                    // Pause background DOM event snapshots while tools execute so they NEVER queue
                    // ahead of `uia.invoke`/`uia.focus`/`snapshot_foreground` on Chromium's STA thread!
                    if let Some(ref flag) = self.dom_watch_flag {
                        flag.store(false, std::sync::atomic::Ordering::SeqCst);
                    }
                    // Do NOT wrap the whole batch in BatchCursorScope: each atomic click (<2ms),
                    // scroll (<0.1ms), and Blender hotkey (~25ms) saves & restores the user's
                    // physical cursor immediately so the user keeps full independent cursor control!
                    for (idx, mut planned) in batch_steps.into_iter().enumerate() {
                        if self.hub.is_suspended() {
                            continue 'planning;
                        }
                        // Never replay an action that already executed incrementally during streaming!
                        let step_seq = (idx + 1) as u64;
                        let step_key = ActionKey {
                            run_id: run_id.clone(),
                            plan_revision: turn_plan_rev,
                            seq: step_seq,
                        };
                        if exec_gate.already_executed(&step_key) {
                            continue;
                        }
                        if let Some((seq, hwnd, at)) = navigation_snapshot.take()
                            && seq + 1 == step_seq && idx + 1 == batch_len
                            && pinned_hwnd.is_none() && !dom_changed_mid_turn
                            && can_reuse_navigation(&planned, at.elapsed(), hwnd,
                                buadive_cursor::foreground_window_rect().map(|w| w.0))
                        {
                            self.traces.push_event(&run_id, TraceEvent::new(step,
                                TraceEventKind::LocalDecision, "Reused navigation snapshot",
                                "The streamed switch already refreshed this foreground window."));
                            batch_reports.push("- inspect: Current DOM below was captured after switching. Use it directly.".into());
                            continue;
                        }
                        if planned.tool != "done" {
                            let cur_win = last_snap.as_ref().map(|s| WindowBinding {
                                hwnd: s.window.hwnd,
                                process_name: s.window.process_name.clone(),
                                title: s.window.title.clone(),
                            });
                            let bound_win = task_record
                                .bound_target
                                .as_ref()
                                .filter(|t| t.valid)
                                .map(|t| t.to_window_binding());
                            let verdict = if exec_gate.check_intent_generation(
                                turn_intent_gen,
                                self.hub.intent_generation(),
                            ) != GateVerdict::Allow
                            {
                                GateVerdict::RejectStaleIntentGeneration {
                                    expected: self.hub.intent_generation(),
                                    got: turn_intent_gen,
                                }
                            } else {
                                exec_gate.check_and_commit(&DispatchCheck {
                                    key: step_key,
                                    action_cancel_generation: cancel_epoch,
                                    current_cancel_generation: self.hub.cancel_epoch(),
                                    action_dom_generation: exec_gate.dom_generation(),
                                    provider_ready: model_ready,
                                    tool: &planned.tool,
                                    args: &planned.args,
                                    bound_window: bound_win.as_ref(),
                                    current_window: cur_win.as_ref(),
                                    consequential_authorized: task_record
                                        .draft
                                        .as_ref()
                                        .map_or(true, |d| !d.held_by_user),
                                })
                            };
                            match verdict {
                                GateVerdict::Allow => {
                                    // Only use speculative first_press when the page/tab has NOT
                                    // changed via an earlier streamed navigation or DOM update!
                                    if idx == 0
                                        && streamed_in_turn == 0
                                        && !dom_changed_mid_turn
                                        && planned.tool == "click"
                                    {
                                        if let Some(ref pf) = first_press_prefetch {
                                            let id_hit = planned.args.get("id").and_then(|v| v.as_str()) == Some(pf.element_id.as_str());
                                            let name_hit = planned.args.get("name").and_then(|v| v.as_str())
                                                .is_some_and(|n| n.eq_ignore_ascii_case(&pf.name));
                                            if (id_hit || name_hit) && !pf.is_consequential && !pf.is_protected {
                                                self.traces.push_event(
                                                    &run_id,
                                                    TraceEvent::new(
                                                        step,
                                                        TraceEventKind::LocalDecision,
                                                        "Speculative first_press hit (0ms gate)",
                                                        format!("Matched prefetched safe target {} \"{}\"", pf.element_id, pf.name),
                                                    ),
                                                );
                                            }
                                        }
                                    }
                                }
                                GateVerdict::RejectStaleGeneration { .. } => {
                                    aborted = true;
                                    break;
                                }
                                // The request changed while this plan was arriving. Plan again
                                // for the new wording; only Stop ends the run.
                                GateVerdict::RejectStaleIntentGeneration { .. } => {
                                    recovery_note = format!(
                                        "The user changed the request, so these planned steps did not run. Plan again from the current screen for: \"{}\".",
                                        input.text
                                    );
                                    if pinned_hwnd.is_none() { last_snap = None; }
                                    break;
                                }
                                GateVerdict::RejectDuplicate(_) => continue,
                                GateVerdict::HoldNavigationBarrier { reason }
                                | GateVerdict::HoldAuthorizationRequired { reason }
                                | GateVerdict::HoldUncertainDelivery { reason } => {
                                    recovery_note = reason;
                                    break;
                                }
                                GateVerdict::RejectWindowChanged { expected, actual } => {
                                    recovery_note = format!(
                                        "Active window changed from '{}' to '{}'; inspect current screen before acting.",
                                        expected, actual
                                    );
                                    break;
                                }
                                GateVerdict::HoldReadinessUnknown => {
                                    aborted = true;
                                    break;
                                }
                            }
                        }
                        let mut hard_redirect = false;
                        while let Ok(ev) = steer_rx.try_recv() {
                            if ev.is_user_intent() {
                                if agenda::is_stale_revision(&input, &ev) {
                                    continue;
                                }
                                if self.queue_follow_up(&run_id, step, &mut pending, &input, &ev) {
                                    continue;
                                }
                                // D4.2: Standalone courtesy phrases ("Thank you.", "Nice") never
                                // interrupt, append to the goal, or restart an active planner turn
                                // unless an open draft slot is explicitly awaiting dictated text!
                                if agenda::is_standalone_acknowledgment(&ev.text)
                                    && !task_record.draft.as_ref().is_some_and(|d| d.awaiting_body)
                                {
                                    continue;
                                }
                                // Repeating the same pending intent (e.g. "my profile" 4 times while
                                // the link is still pending) reuses the active in-flight turn!
                                if agenda::is_same_pending_intent(&input.text, &ev.text)
                                    && ev.utterance != input.utterance
                                {
                                    continue;
                                }
                                if self.seal_input(&mut input, &ev) {
                                    continue;
                                }
                                if is_explicit_correction(&ev.text) {
                                    hard_redirect = true;
                                    self.hub.bump_intent_generation();
                                }
                                if let Some(change) = agenda::route(&input, &ev) {
                                    self.hub.bump_intent_generation();
                                    transition = Some(change);
                                    continue 'planning;
                                }
                                let revised_now = revises_cumulative_plan(&planned_for, &committed_prefix, &ev);
                                if revised_now {
                                    self.hub.bump_intent_generation();
                                }
                                plan_revised |= revised_now;
                                self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                interrupted_by_steer = Some(input.clone());
                            }
                        }
                        if hard_redirect {
                            break;
                        }
                        if plan_revised {
                            recovery_note = format!(
                                "The user changed the request, so the last {} planned steps were not run. Updated goal: \"{}\". Plan again from the current screen, without repeating finished steps.",
                                batch_len - idx, input.text
                            );
                            // Queued steps may have skipped observation, so look again before planning.
                            if pinned_hwnd.is_none() { last_snap = None; }
                            break;
                        }
                        if interrupted_by_steer.is_some() || !input.is_final {
                            // Never type unstable half-heard ASR text mid-sentence into diagram boxes
                            // or compositors! Wait briefly for speech to finalize before typing labels.
                            if !input.is_final
                                && planned.tool == "type_text"
                                && last_snap.as_ref().is_some_and(is_canvas_app_snap)
                            {
                                if let Ok(Ok(ev)) = tokio::time::timeout(
                                    std::time::Duration::from_millis(450),
                                    steer_rx.recv(),
                                )
                                .await
                                {
                                    if ev.is_user_intent() {
                                        if let Some(change) = agenda::route(&input, &ev) {
                                            transition = Some(change);
                                            continue 'planning;
                                        }
                                        self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                    }
                                }
                                recovery_note = format!(
                                    "Wait until speech finishes before typing canvas text labels so half-heard words aren't typed. Latest cumulative goal: \"{}\".",
                                    input.text
                                );
                                break;
                            }
                            if planned.tool == "done" {
                                recovery_note = format!(
                                    "The user is still speaking. Cumulative goal so far: \"{}\". Do NOT call done yet; act on the latest chunk or continue.",
                                    input.text
                                );
                                break;
                            }
                            if planned.tool == "wait" {
                                if let Ok(Ok(ev)) = tokio::time::timeout(
                                    std::time::Duration::from_millis(140),
                                    steer_rx.recv(),
                                )
                                .await
                                {
                                    if ev.is_user_intent() {
                                        if let Some(change) = agenda::route(&input, &ev) {
                                            transition = Some(change);
                                            continue 'planning;
                                        }
                                        self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                    }
                                }
                                recovery_note = format!(
                                    "Do NOT use wait while the user is speaking! Act immediately on what they've said so far (focus/click/screenshot 144p/type completed clause): \"{}\"",
                                    input.text
                                );
                                break;
                            }
                        }
                        // If the DOM already changed mid-turn, convert ONLY a standalone (`idx == 0`)
                        // non-semantic `wait` into instant `inspect {}`. NEVER convert a chained
                        // post-action `wait` (`idx > 0`, e.g. `type_text -> wait_for`) or any
                        // semantic `wait_for`/`wait_gone`/`watch_*` trigger!
                        if should_convert_mid_turn_wait(dom_changed_mid_turn, idx, &planned) {
                            planned.tool = "inspect".into();
                            planned.args = serde_json::json!({});
                            dom_changed_mid_turn = false;
                        }
                        if self.hub.is_cancelled() {
                            aborted = true;
                            break;
                        }
                        if planned.tool == "done" {
                            if continuous_mode && !self.hub.is_cancelled() {
                                recovery_note = "Continuous mode is active until the user says stop — do NOT call done; call wait({\"ms\":15000,\"until_change\":true}) to watch for the next reply!".into();
                                break;
                            }
                            if last_snap
                                .as_ref()
                                .is_some_and(|s| should_reject_premature_chess_done(s, &input.text))
                            {
                                recovery_note = "[GAME NOT OVER]: The Chess game is STILL ACTIVE (no Rematch / Checkmate / Game Over popup in DOM yet)! Inspect the live board and play your next move IMMEDIATELY!".into();
                                break;
                            }
                            if needs_visual_verify
                                && verify_passes < MAX_VISUAL_VERIFY_PASSES
                                && !self.hub.is_cancelled()
                            {
                                self.live_status.write().activity = Activity::Verifying;
                                verify_passes += 1;
                                needs_visual_verify = false;
                                if let Some(ref c) = self.executor.cursor {
                                    c.hide();
                                }
                                tokio::time::sleep(std::time::Duration::from_millis(120)).await;
                                let capture = Capture::start(dialogue.as_ref());
                                if let Some((img, w, h, enc_ms, note, detail)) = capture_visual_verify_frame(
                                    verify_passes,
                                    MAX_VISUAL_VERIFY_PASSES,
                                    capture,
                                ) {
                                    let encoded = img.base64_data.len() as u64;
                                    self.traces.record_image_telemetry(
                                        &run_id,
                                        ImageTelemetry {
                                            source: ImageSourceKind::AutoVisualVerify,
                                            step,
                                            width: w,
                                            height: h,
                                            encoded_bytes: encoded,
                                            request_bytes: None,
                                            hash_fnv64: fnv1a_64(img.base64_data.as_bytes()),
                                            encode_ms: enc_ms,
                                            provider_delivered: false,
                                            monotonic_ms: Some(started.elapsed().as_millis() as u64),
                                        },
                                    );
                                    pending_images.clear();
                                    pending_images.push(img);
                                    verification_frame = true;
                                    recovery_note = note;
                                    self.set_status_text(format!(
                                        "Step {} · Visual verify ({}/{})",
                                        step, verify_passes, MAX_VISUAL_VERIFY_PASSES
                                    ));
                                    self.traces.push_event(
                                        &run_id,
                                        TraceEvent::new(
                                            step,
                                            TraceEventKind::StatusUpdate,
                                            format!(
                                                "Visual Verify (360p · {}/{})",
                                                verify_passes, MAX_VISUAL_VERIFY_PASSES
                                            ),
                                            detail,
                                        ),
                                    );
                                    break;
                                }
                            }
                            let summary = planned
                                .args
                                .get("summary")
                                .and_then(|v| v.as_str())
                                .unwrap_or("Completed.")
                                .to_string();
                            #[cfg(target_os = "linux")]
                            if silent_voice_reply(&summary, spoken) {
                                silent = true;
                                final_summary.clear();
                                final_success = true;
                                final_quiet = true;
                                if !pending.is_empty() {
                                    transition = Some(Change::Discard);
                                    continue 'planning;
                                }
                                break 'planning;
                            }
                            // Reject hallucinated 0-action `done` on cheap low-reasoning models when
                            // the user explicitly asked for interactive UI actions (click/scroll/type/
                            // draw/paste/copy) and the model has executed ZERO desktop actions yet.
                            if model_executed_actions == 0
                                && unexecuted_done_rejects == 0
                                && !self.hub.is_cancelled()
                                && should_reject_unexecuted_done(&input.text, &summary)
                            {
                                unexecuted_done_rejects += 1;
                                recovery_note = "You have NOT executed any UI actions yet (0 clicks/scrolls/edits ran). NEVER claim actions were completed without calling the tools first — emit the actual tool calls for the user's goal now!".into();
                                break;
                            }
                            if empty_canvas_rejects < 2 && !self.hub.is_cancelled()
                                && nothing_drawn(&input.text, &summary, task_drew)
                            {
                                empty_canvas_rejects += 1;
                                recovery_note = nothing_drawn_note(&input.text).into();
                                break;
                            }
                            // If a canvas visual review admits an uncolored/unfinished part while we still
                            // have polish budget left, reject premature `done` and finish it cleanly!
                            let admits_unfinished = {
                                let low = summary.to_ascii_lowercase();
                                ["remains uncolored", "still uncolored", "uncolored", "not yet colored", "still unfilled", "half finished", "still missing"]
                                    .iter()
                                    .any(|p| low.contains(p))
                            };
                            if admits_unfinished
                                && last_snap.as_ref().is_some_and(is_canvas_app_snap)
                                && verify_passes < MAX_VISUAL_VERIFY_PASSES
                                && !self.hub.is_cancelled()
                            {
                                recovery_note = format!(
                                    "You reported an unfinished part ('{}'). Finish coloring/fixing that remaining part in ONE clean batch now before calling done!",
                                    summary
                                );
                                break;
                            }
                            if !requested_readback && needs_setting_readback(&input.text, &summary) {
                                requested_readback = true;
                                recovery_note = READBACK_NOTE.into();
                                self.traces.push_event(&run_id, TraceEvent::new(step,
                                    TraceEventKind::LocalDecision, "Check existing settings", READBACK_NOTE));
                                break;
                            }
                            if premature_done_rejects < 2 && !is_clarification_or_incomplete(&summary)
                                && !completion_supported(&input.text, &summary)
                            {
                                premature_done_rejects += 1;
                                recovery_note = "[VERIFY END STATE] This batch reports an intermediate result. Recheck the relevant state against the requested outcome. Do not repeat completed actions.".into();
                                break;
                            }
                            let success = completion_supported(&input.text, &summary);
                            let has_next_task = success && !pending.is_empty() && !is_placeholder_done(&summary);
                            if !self.hub.try_accept_planner_completion(turn_intent_gen, !has_next_task) {
                                continue 'planning;
                            }
                            final_success = success;
                            final_summary = summary;
                            final_quiet = planned.args.get("quiet").and_then(|v| v.as_bool()) == Some(true);
                            if has_next_task {
                                transition = Some(Change::Finished);
                                continue 'planning;
                            }
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(step, if final_success { TraceEventKind::RunCompleted } else { TraceEventKind::StatusUpdate }, if final_success { "Done" } else { "Needs Input" }, &final_summary),
                            );
                            aborted = true;
                            break;
                        }

                        // If this is step 2+ of a batch and references an ID from pre_batch_snap,
                        // enrich with its exact element name so re-lookup survives DOM shifts!
                        if idx > 0 {
                            if let (Some(pre), Some(obj)) = (&pre_batch_snap, planned.args.as_object_mut()) {
                                if !obj.contains_key("name") {
                                    if let Some(id_str) = obj.get("id").and_then(|v| v.as_str()).map(|s| s.to_string()) {
                                        if let Some(orig) = pre.find_node(Some(&id_str), None) {
                                            if !orig.name.is_empty() {
                                                obj.insert("name".into(), serde_json::Value::String(orig.name.clone()));
                                                obj.remove("id");
                                            }
                                        }
                                    }
                                }
                            }
                        }

                        // Block accidental click on highlight-only / "not click" goals (e.g. clicking
                        // "Unstar" when the user asked "highlight how many stars it has").
                        if let Some(block_reason) = crate::plan_guard::blocks_click_for_highlight_goal(
                            &input.text,
                            &planned,
                            last_snap.as_ref(),
                        ) {
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::LocalDecision,
                                    "Blocked click on highlight goal",
                                    &block_reason,
                                ),
                            );
                            recovery_note = block_reason;
                            break;
                        }
                        // Catch empty `click {}` hallucinations cleanly before executor dispatch.
                        if planned.tool == "click" {
                            let has_any_target = planned.args.get("id").and_then(|v| v.as_str()).is_some_and(|s| !s.trim().is_empty())
                                || planned.args.get("name").and_then(|v| v.as_str()).is_some_and(|s| !s.trim().is_empty())
                                || planned.args.get("one_of").and_then(|v| v.as_str()).is_some_and(|s| !s.trim().is_empty())
                                || planned.args.get("number").is_some()
                                || (planned.args.get("x").is_some() && planned.args.get("y").is_some())
                                || (planned.args.get("ix").is_some() && planned.args.get("iy").is_some());
                            if !has_any_target {
                                recovery_note = "Empty click {} is invalid. Pass an exact UIA id (e.g. \"e53\"), button name, or (x,y) coordinates from the latest screen.".into();
                                break;
                            }
                        }

                        // A watch may resolve to different buttons on the final round.
                        // Bind only after the watch, never to an ID from before submission.
                        if planned.tool == "click" {
                            if let Some(names) = planned.args.get("one_of").and_then(|v| v.as_str()) {
                                let target = last_snap.as_ref().filter(|snap| {
                                    pre_batch_snap.as_ref().is_some_and(|pre| pre.window.hwnd == snap.window.hwnd)
                                }).and_then(|snap| crate::executor::enabled_button(snap, names));
                                let Some(node) = target else {
                                    batch_reports.push(format!("No unique enabled button for {names}. Inspect the current UI."));
                                    break;
                                };
                                planned.args = serde_json::json!({"id":node.id, "name":node.name});
                            }
                        }

                        if planned.tool == "draw_strokes" {
                            if let Some(bounds) = paper {
                                crate::executor::fit_paper(&mut planned.args, bounds);
                            }
                        }
                        // Loop guard check (allow repeated passive `wait`/`watch_dom` monitors in continuous mode)
                        let is_passive_watch = continuous_mode
                            && matches!(planned.tool.as_str(), "wait" | "watch_dom")
                            && (planned.args.get("until_change").and_then(|v| v.as_bool()).unwrap_or(false)
                                || crate::executor::has_semantic_dom_watch(&planned.args));
                        let sig = format!("{}:{}", planned.tool, planned.args);
                        if sig == last_tool_sig && !is_passive_watch && !key_frame_batch {
                            repeat_count += 1;
                            if repeat_count >= 2 {
                                escalation.record_stuck(strong_model);
                                recovery_note = format!(
                                    "Repeated '{}' with no progress. Try a different element, hotkey, coordinate click, or screenshot(resolution=\"480p\").",
                                    planned.tool
                                );
                            }
                        } else if !is_passive_watch {
                            last_tool_sig = sig;
                            repeat_count = 0;
                        }

                        if planned.tool == "type_text" {
                            if let Some(snap) = &last_snap {
                                if let Err(reason) = controller::bind_reply_draft(&input.text, snap, &mut planned.args) {
                                    final_summary = reason.into();
                                    verification_state = VerificationState::Blocked;
                                    break 'planning;
                                }
                            }
                        }
                        if violates_draft_hold(&input.text, &planned.tool, &planned.args) {
                            recovery_note = "Draft held. Write the requested content only. Exclude instructions about the editor or submission. Set press_enter=false and do not submit.".into();
                            self.traces.push_event(&run_id, TraceEvent::new(step,
                                TraceEventKind::LocalDecision, "Protected draft", &recovery_note));
                            break;
                        }
                        // Only compress repeat observation requests in a persistent session.
                        // Never substitute a user capture, saved file, marked region or canvas review.
                        let mut dirty_crop = false;
                        let mut view = None;
                        if planned.tool == "screenshot" && !key_frame_batch && persistent && !needs_session
                            && !in_static_canvas && pending_images.is_empty()
                            && crate::verify::can_crop_recheck(&planned.args, &input.text)
                            // A game needs its whole picture, not just the part that moved.
                            && last_snap.as_ref().is_none_or(|s| media_region(s).is_none())
                        {
                            #[cfg(target_os = "linux")]
                            if let Some(c) = &self.executor.cursor { c.hide(); }
                            if let Some(snap) = last_snap.as_ref().filter(|s|
                                !cfg.is_app_excluded(&s.window.process_name, &s.window.title)
                                && buadive_cursor::foreground_window_rect().is_some_and(|w| w.0 == s.window.hwnd))
                            {
                                let url = snap.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.as_deref());
                                let key = format!("{account_scope_key}|{}|{:?}|{}", snap.window.title, url, input.text);
                                if let Ok(frame) = buadive_cursor::cv_watch::capture_cv_frame(Some(snap.window.hwnd)) {
                                    if let Some((x,y,w,height)) = view_baseline.delivered()
                                        .filter(|(k,_)| k == &key)
                                        .and_then(|(_,old)| crate::verify::recheck_region(old, &frame))
                                    {
                                        planned.args["region"] = serde_json::json!([x,y,w,height]);
                                        planned.args["scope"] = serde_json::json!("change crop");
                                        dirty_crop = true;
                                    } else {
                                        view = Some((key,frame));
                                    }
                                }
                            }
                        }
                        // Ask only now that the arguments are final, so the dialog names the control
                        // that will really be clicked.
                        #[cfg(target_os = "linux")]
                        let repeat_game = planned.tool == "click" && input.is_final && model_ready
                            && pinned_hwnd.is_none() && crate::executor::repeat_game_requested(&input.text)
                            && std::env::var_os("HYPRLAND_INSTANCE_SIGNATURE").is_some_and(|s| !s.is_empty())
                            && last_snap.as_ref().is_some_and(|s| {
                                !cfg.is_app_excluded(&s.window.process_name, &s.window.title)
                                    && crate::linux_gameplay::cookie_origin(s, cookie_opened)
                                    && crate::executor::repeat_game_target(&planned.args, s)
                            });
                        let approval = if cfg.confirm_dialog_enabled && pinned_hwnd.is_none() {
                            self.executor.approval_label(&planned.tool, &planned.args, last_snap.as_ref())
                        } else {
                            None
                        };
                        #[cfg(target_os = "linux")]
                        let approval = if repeat_game && approval.is_some() {
                            if self.confirm_handler.is_none() {
                                final_summary = "Repeated taps need confirmation.".into();
                                break 'planning;
                            }
                            Some("Repeat taps on the big cookie while the game responds, until Stop".to_owned())
                        } else { approval };
                        if let Some(label) = approval {
                            if let Some(ref handler) = self.confirm_handler {
                                let h = Arc::clone(handler);
                                let mut shown = planned.args.clone();
                                shown["name"] = label.into();
                                let action_lbl = crate::executor::action_caption(&planned.tool, &shown);
                                let win_title = last_snap
                                    .as_ref()
                                    .map(|s| s.window.title.clone())
                                    .unwrap_or_default();
                                let detail = shown.to_string();
                                let approved = tokio::task::spawn_blocking(move || {
                                    h(&action_lbl, &win_title, &detail)
                                })
                                .await
                                .unwrap_or(false);
                                if !approved {
                                    verification_state = VerificationState::Blocked;
                                    final_success = false;
                                    let target_desc = describe_blocked_target(
                                        &planned.tool,
                                        &planned.args,
                                        last_snap.as_ref(),
                                    );
                                    final_summary = format!(
                                        "Blocked consequential action {} — denied in Confirm dialog.",
                                        target_desc
                                    );
                                    recent_actions.push(format!("BLOCKED (Confirm denied): {target_desc}"));
                                    self.traces.push_event(
                                        &run_id,
                                        TraceEvent::new(
                                            step,
                                            TraceEventKind::LocalDecision,
                                            "Confirm dialog denied",
                                            &final_summary,
                                        ),
                                    );
                                    aborted = true;
                                    break;
                                }
                            }
                        }
                        if let Some(reason) = blocks_automatic_reload(
                            &input.text,
                            &planned.tool,
                            &planned.args,
                            last_snap.as_ref(),
                        ) {
                            self.traces.push_event(
                                &run_id,
                                TraceEvent::new(
                                    step,
                                    TraceEventKind::LocalDecision,
                                    "Blocked automatic reload",
                                    reason,
                                ),
                            );
                            recovery_note = reason.to_string();
                            break;
                        }
                        #[cfg_attr(not(target_os = "linux"), allow(unused_variables))]
                        let capture = Capture::start(dialogue.as_ref()
                            .filter(|_| matches!(planned.tool.as_str(), "screenshot" | "snippet")));
                        self.set_status_text(format!("Step {} · {}", step, planned.tool));
                        {
                            let mut st = self.live_status.write();
                            st.begin_tool(&planned.tool, &planned.args);
                        }
                        self.traces.push_event(
                            &run_id,
                            TraceEvent::new(
                                step,
                                TraceEventKind::ToolCall,
                                format!("Tool: {}", planned.tool),
                                "",
                            )
                            .with_tool(&planned.tool, planned.args.clone()),
                        );

                        // Pinned test actions must not follow a foreground switch, including
                        // one that happened while the provider was still planning.
                        if let Some(hwnd) = pinned_hwnd {
                            if buadive_cursor::foreground_window_rect().map(|w|w.0) != Some(hwnd) {
                                let _ = self.executor.focus_hwnd(hwnd);
                                if buadive_cursor::foreground_window_rect().map(|w|w.0) != Some(hwnd) {
                                    final_summary = "Sandbox lost focus. Stopped before sending input.".into();
                                    aborted = true;
                                    break;
                                }
                            }
                        }
                        // Record first_dispatch_ms JUST BEFORE native execution starts (D4.0)!
                        if !first_dispatch_recorded {
                            first_dispatch_recorded = true;
                            let d_ms = started.elapsed().as_millis() as u64;
                            self.traces.update_metrics(&run_id, |m| { m.first_dispatch_ms.get_or_insert(d_ms); });
                            self.traces.update_attempt(&run_id, attempt_id, |s| {
                                AttemptSpan::record_earliest(&mut s.gate_decision_ms, d_ms);
                                AttemptSpan::record_earliest(&mut s.native_input_ms, d_ms);
                            });
                        }
                        #[cfg(target_os = "linux")]
                        if repeat_game {
                            self.set_status_text("Tapping the cookie · Stop to interrupt");
                            let repeated = tokio::select! {
                                biased;
                                _ = self.hub.suspended() => continue 'planning,
                                _ = self.hub.cancelled() => {
                                    exec_gate.on_cancel();
                                    final_summary = "Cancelled by user.".into();
                                    break 'planning;
                                }
                                Some(ev) = crate::linux_gameplay::next_instruction(steer_rx) => {
                                    transition = agenda::route(&input, &ev);
                                    if transition.is_none() {
                                        self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                    }
                                    last_snap = None;
                                    pending_images.clear();
                                    continue 'planning;
                                }
                                result = self.executor.repeat_game_click(&input.text, &planned.args, last_snap.as_ref(), &self.hub) => result,
                            };
                            match repeated {
                                Some(Ok(n)) => {
                                    local_actions_count += n;
                                    final_summary = format!("Stopped after {n} taps because the cookie count stopped changing.");
                                }
                                Some(Err(e)) => final_summary = format!("Stopped tapping. {e}"),
                                None => final_summary = "The game target changed.".into(),
                            }
                            self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::ToolResult,
                                "Game taps ended", &final_summary));
                            break 'planning;
                        }
                        let observe_after = step_needs_observe[idx];
                        let is_watch_tool = matches!(planned.tool.as_str(), "wait" | "watch_dom");
                        let action_started = Instant::now();
                        if self.hub.is_suspended() {
                            continue 'planning;
                        }
                        let exec_res = {
                            let exec_fut = self.executor.execute_batch_step(
                                &planned.tool,
                                &planned.args,
                                last_snap.as_ref(),
                                &cfg,
                                observe_after,
                                Some(self.hub.clone()),
                                key_frame_batch && idx + 1 < batch_len,
                                idx == 0 || step_needs_observe[idx - 1],
                            );
                            tokio::pin!(exec_fut);
                            loop {
                                tokio::select! {
                                    biased;
                                    _ = self.hub.suspended() => continue 'planning,
                                    _ = self.hub.cancelled() => {
                                        let cancel_t0 = Instant::now();
                                        let _ = emergency_release_all_inputs();
                                        exec_gate.on_cancel();
                                        let ack_ms = cancel_t0.elapsed().as_millis() as u64;
                                        self.traces.update_metrics(&run_id, |m| m.cancel_ack_ms = Some(ack_ms));
                                        aborted = true;
                                        final_summary = "Cancelled by user.".into();
                                        break None;
                                    }
                                    Some(ev) = next_user_intent(steer_rx, &input) => {
                                        if agenda::is_stale_revision(&input, &ev)
                                            || self.queue_follow_up(&run_id, step, &mut pending, &input, &ev)
                                            || self.seal_input(&mut input, &ev) {
                                            continue;
                                        }
                                        if is_watch_tool {
                                            transition = agenda::route(&input, &ev);
                                            if transition.is_none() {
                                                self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                                if let Some(ref flag) = self.dom_watch_flag {
                                                    flag.store(cfg.dom_event_steering, std::sync::atomic::Ordering::SeqCst);
                                                }
                                            }
                                            continue 'planning;
                                        }
                                        if let Some(change) = agenda::route(&input, &ev) {
                                            let _ = emergency_release_all_inputs();
                                            transition = Some(change);
                                            continue 'planning;
                                        }
                                        if is_explicit_correction(&ev.text) {
                                            let _ = emergency_release_all_inputs();
                                            self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                            recovery_note = format!(
                                                "User redirected mid-action to: \"{}\". Act immediately on this updated goal.",
                                                input.text
                                            );
                                            continue 'planning;
                                        }
                                        // Additive mid-sentence continuation while an action runs: record it
                                        // without dropping the in-flight tool, then stop after this step if needed.
                                        plan_revised |= revises_cumulative_plan(&planned_for, &committed_prefix, &ev);
                                        self.apply_steer_event(&run_id, step, &ev, &mut input, &mut committed_prefix, &mut steer_notes);
                                        interrupted_by_steer = Some(input.clone());
                                    }
                                    r = &mut exec_fut => break Some(r),
                                }
                            }
                        };
                        if self.hub.is_suspended() {
                            continue 'planning;
                        }
                        let Some(exec_res) = exec_res else {
                            break;
                        };
                        // Publish the tool result before planner-side image deduplication.
                        #[cfg(target_os = "linux")]
                        if let Some(exec) = exec_res.as_ref().ok().filter(|exec| !exec.aborted_by_user)
                            && let Some(image) = &exec.attached_image
                        {
                            let window = exec.image_meta.as_ref().and_then(|meta| meta.progress_frame.as_ref()).map(|frame| frame.hwnd);
                            capture.finish(image, window);
                        } else {
                            drop(capture);
                        }
                        match exec_res {
                            Ok(mut exec) => {
                                #[cfg(target_os = "linux")]
                                crate::linux_gameplay::track_origin(&mut cookie_opened, &planned.tool, &planned.args, exec.opened_fallback);
                                track_scroll(&mut task_record, &mut exec, last_snap.as_ref(), &planned.args,
                                    exec_gate.dom_generation());
                                if !self
                                    .settle_delayed_toggle(
                                        &mut exec,
                                        last_snap.as_ref(),
                                        &planned.args,
                                        action_started,
                                        &mut full_uia_count,
                                    )
                                    .await
                                {
                                    let _ = emergency_release_all_inputs();
                                    aborted = true;
                                    final_summary = "Cancelled by user.".into();
                                    break;
                                }
                                observation.note(&exec, &planned.args);
                                let route_note = routes.note(turn_intent_gen, last_snap.as_ref(), &exec.tool, &planned.args);
                                exec_total_ms += exec.duration_ms;
                                observation_wait_ms += exec.observation_ms;
                                full_uia_count += exec.uia_full_snapshots;
                                if exec.cv_checked {
                                    local_cv_checks += 1;
                                }
                                if is_mutating_desktop_tool(&exec.tool) {
                                    verification_state = if exec.observed_effect { VerificationState::Verified }
                                        else { VerificationState::Executed };
                                    model_executed_actions += 1;
                                }
                                if is_non_nav_interaction_tool(&exec.tool) {
                                    non_nav_actions_executed += 1;
                                }
                                if matches!(exec.tool.as_str(), "annotate_screen" | "highlight") {
                                    annotation_succeeded = true;
                                }
                                if exec.observed_effect && !first_effect_recorded {
                                    first_effect_recorded = true;
                                    let e_ms = started.elapsed().as_millis() as u64;
                                    self.traces.update_metrics(&run_id, |m| { m.first_effect_ms.get_or_insert(e_ms); });
                                    self.traces.update_attempt(&run_id, attempt_id, |s| {
                                        AttemptSpan::record_earliest(&mut s.first_effect_ms, e_ms);
                                    });
                                }
                                task_record.record_effect(
                                    step,
                                    &exec.tool,
                                    &exec.summary,
                                    VerificationState::Executed,
                                );
                                // Track exact canvas shape geometry & labels across turns (100% general
                                // across Excalidraw, Figma, Paint, Slides, Miro, etc.)!
                                if last_snap.as_ref().is_some_and(is_canvas_app_snap) {
                                    match exec.tool.as_str() {
                                        "click" => {
                                            if let Some(n) = planned.args.get("name").and_then(|v| v.as_str()) {
                                                let nl = n.to_ascii_lowercase();
                                                if matches!(
                                                    nl.as_str(),
                                                    "rectangle" | "diamond" | "ellipse" | "oval" | "circle"
                                                        | "arrow" | "line" | "draw" | "text" | "sticky note"
                                                ) {
                                                    active_canvas_tool = n.to_string();
                                                }
                                            }
                                            if let (Some(x), Some(y)) = (
                                                planned.args.get("x").and_then(|v| v.as_i64()),
                                                planned.args.get("y").and_then(|v| v.as_i64()),
                                            ) {
                                                last_canvas_click_xy = Some((x as i32, y as i32));
                                            }
                                        }
                                        "drag" => {
                                            if let (Some(fx), Some(fy), Some(tx), Some(ty)) = (
                                                planned.args.get("from_x").and_then(|v| v.as_i64()),
                                                planned.args.get("from_y").and_then(|v| v.as_i64()),
                                                planned.args.get("to_x").and_then(|v| v.as_i64()),
                                                planned.args.get("to_y").and_then(|v| v.as_i64()),
                                            ) {
                                                task_record.record_canvas_drag(
                                                    &active_canvas_tool,
                                                    fx as i32,
                                                    fy as i32,
                                                    tx as i32,
                                                    ty as i32,
                                                );
                                            }
                                        }
                                        "type_text" => {
                                            if let Some(txt) = planned.args.get("text").and_then(|v| v.as_str()) {
                                                task_record.attach_canvas_label(last_canvas_click_xy, txt);
                                            }
                                        }
                                        "hotkey" => {
                                            let k = planned
                                                .args
                                                .get("keys")
                                                .and_then(|v| v.as_str())
                                                .unwrap_or("")
                                                .to_ascii_lowercase();
                                            if matches!(k.as_str(), "ctrl+a" | "cmd+a") {
                                                last_hotkey_was_select_all = true;
                                            } else if matches!(k.as_str(), "delete" | "backspace")
                                                && last_hotkey_was_select_all
                                            {
                                                task_record.clear_canvas_shapes();
                                                last_hotkey_was_select_all = false;
                                            } else {
                                                last_hotkey_was_select_all = false;
                                            }
                                        }
                                        _ => {}
                                    }
                                }
                                if let Some(ref img) = exec.attached_image {
                                    view_baseline.queue(view);
                                    let img_hash = fnv1a_64(img.base64_data.as_bytes());
                                    let (w, h, enc_ms, enc_bytes, src_kind) = match &exec.image_meta {
                                        Some(meta) => (
                                            meta.width,
                                            meta.height,
                                            meta.encode_ms,
                                            meta.encoded_bytes,
                                            if dirty_crop {
                                                ImageSourceKind::DirtyCrop
                                            } else if meta.is_snippet {
                                                ImageSourceKind::Snippet
                                            } else {
                                                ImageSourceKind::ExplicitScreenshot
                                            },
                                        ),
                                        None => (
                                            0,
                                            0,
                                            0,
                                            img.base64_data.len() as u64,
                                            ImageSourceKind::ExplicitScreenshot,
                                        ),
                                    };
                                    self.traces.record_image_telemetry(
                                        &run_id,
                                        ImageTelemetry {
                                            source: src_kind,
                                            step,
                                            width: w,
                                            height: h,
                                            encoded_bytes: enc_bytes,
                                            request_bytes: None,
                                            hash_fnv64: img_hash,
                                            encode_ms: enc_ms,
                                            provider_delivered: false,
                                            monotonic_ms: Some(started.elapsed().as_millis() as u64),
                                        },
                                    );
                                }
                                if let Some(ref snap) = exec.new_snapshot {
                                    exec_gate.note_dom_refreshed();
                                    self.verifier.note_scene_mutated(snap.window.hwnd, exec.duration_ms);
                                }
                                if !observe_after && !key_frame_batch && needs_input_settle(in_static_canvas, &exec.tool) {
                                    // Retain focus/shortcut barriers, skip them after completed pointer strokes.
                                    tokio::select! {
                                        _ = self.hub.suspended() => continue 'planning,
                                        _ = self.hub.cancelled() => { let _ = emergency_release_all_inputs(); }
                                        _ = tokio::time::sleep(Duration::from_millis(30)) => {}
                                    }
                                }
                                {
                                    let mut st = self.live_status.write();
                                    let entry = format!("{} ({}ms)", exec.summary, exec.duration_ms);
                                    st.status_text = exec.summary.clone();
                                    st.tool_text = entry.clone();
                                    st.tool_history.push(entry);
                                    if st.tool_history.len() > 10 {
                                        st.tool_history.remove(0);
                                    }
                                }
                                self.traces.push_event(
                                    &run_id,
                                    TraceEvent::new(
                                        step,
                                        TraceEventKind::ToolResult,
                                        format!("{} ({}ms)", exec.summary, exec.duration_ms),
                                        &exec.output,
                                    )
                                    .with_duration(exec.duration_ms),
                                );
                                let changed = exec.new_snapshot.as_ref().zip(last_snap.as_ref())
                                    .is_some_and(|(new, old)| new.diff_from(old).is_some());
                                #[cfg(target_os = "linux")]
                                let made_progress = progress.observe_linux(&planned, &mut exec, changed);
                                #[cfg(target_os = "linux")]
                                if made_progress {
                                    repeat_count = 0;
                                    escalation.record_progress();
                                }
                                #[cfg(not(target_os = "linux"))]
                                progress.observe(&planned, if exec.tool == "scroll" { exec.observed_effect } else { changed });
                                #[cfg(not(target_os = "linux"))]
                                if changed {
                                    escalation.record_progress();
                                }
                                if planned.tool == "inspect" && observe_after && !changed && !continuous_mode {
                                    recovery_note.push_str("\nThe last UIA inspection found no change. Do not call inspect again. Use a relevant visible control or scroll to reveal it. If UIA lacks the target, request one window screenshot. Ask for missing details before submitting.");
                                }
                                let is_filter_or_dropdown_change = changed
                                    && (matches!(planned.tool.as_str(), "select" | "expand")
                                        || (planned.tool == "click"
                                            && last_snap
                                                .as_ref()
                                                .and_then(|s| {
                                                    s.find_node(
                                                        planned.args.get("id").and_then(|v| v.as_str()),
                                                        planned.args.get("name").and_then(|v| v.as_str()),
                                                    )
                                                })
                                                .is_some_and(|n| {
                                                    matches!(n.role.as_str(), "combo" | "menu" | "item" | "tab")
                                                })));
                                if is_filter_or_dropdown_change {
                                    batch_reports.push(
                                        "- [LAYOUT CHANGED]: Dropdown/filter changed — do NOT reuse old (x,y) click coordinates from earlier turns; re-read fresh UIA IDs/positions (or take a 360p screenshot) for shifted icons!".into(),
                                    );
                                }
                                batch_reports.push(format!("- {}: {}", exec.tool, exec.output));
                                recent_actions.push(format!("{}: {}", exec.summary, exec.output.chars().take(120).collect::<String>()));
                                transcript.action(&planned.tool, &planned.args, &exec.output,
                                    session_chain::is_secret(&planned.tool, &planned.args, &input.text, last_snap.as_ref()));
                                total_actions_count += 1;
                                task_actions_taken += 1;
                                task_drew |= marks_canvas(&planned.tool, &input.text);
                                if recent_actions.len() > 10 {
                                    recent_actions.remove(0);
                                }

                                if let Some(img) = exec.attached_image {
                                    pending_images.push(img);
                                    if needs_visual_verify
                                        && matches!(planned.tool.as_str(), "screenshot" | "snippet")
                                    {
                                        needs_visual_verify = false;
                                        verification_frame = true;
                                        self.live_status.write().activity = Activity::Verifying;
                                        verify_passes += 1;
                                        if recovery_note.is_empty() {
                                            recovery_note = format!(
                                                "[VISUAL VERIFY CHECKPOINT (PASS {}/{})]: Closely inspect the screenshot you just captured for unfilled gaps, seams, asymmetry, or missing details. Fix ALL visible defects in ONE polish batch now, or reply with {{\"done\":\"<verified summary>\"}} only if it visually looks clean and complete!",
                                                verify_passes, MAX_VISUAL_VERIFY_PASSES
                                            );
                                        }
                                    }
                                } else if batch_needs_verify
                                    && (!batch_has_draw_strokes
                                        || matches!(planned.tool.as_str(), "draw_strokes" | "drag"))
                                    && !matches!(
                                        planned.tool.as_str(),
                                        "screenshot"
                                            | "snippet"
                                            | "inspect"
                                            | "read_page"
                                            | "wait"
                                            | "app_control"
                                            | "memory_save"
                                            | "memory_read"
                                            | "memory_search"
                                    )
                                {
                                    needs_visual_verify = true;
                                }
                                let observed = match (pinned_hwnd, exec.new_snapshot) {
                                    (Some(hwnd), Some(ref snap)) if snap.window.hwnd != hwnd => {
                                        match self.executor.uia.snapshot_window(hwnd, 90).await {
                                            Ok(pinned) => Some(pinned),
                                            Err(_) => {
                                                final_summary = "Sandbox window no longer available.".into();
                                                aborted = true;
                                                break;
                                            }
                                        }
                                    }
                                    (_, fresh) => fresh,
                                };
                                if let Some(new_snap) = observed {
                                    self.record_snapshot_visit(&new_snap);
                                    // D4.2: Observe live browser URL/tab/window so switching tabs or
                                    // sites inside the same browser HWND immediately invalidates
                                    // inherited draft/edit/send bindings!
                                    let live_doc_url = new_snap
                                        .nodes
                                        .iter()
                                        .find(|n| n.role == "doc")
                                        .and_then(|n| n.value.as_deref());
                                    task_record.observe_live_context(
                                        new_snap.window.hwnd,
                                        None,
                                        live_doc_url,
                                        Some(new_snap.window.title.as_str()),
                                        None,
                                    );
                                    let post_verdict = crate::plan_guard::verify_step_postcondition(
                                        &planned,
                                        last_snap.as_ref(),
                                        &new_snap,
                                        idx + 1 == batch_len,
                                    );
                                    if idx + 1 == batch_len {
                                        if let Some(ref prev) = last_snap {
                                            if let Some(diff) = new_snap.diff_from(prev) {
                                                self.traces.push_event(
                                                    &run_id,
                                                    TraceEvent::new(
                                                        step,
                                                        TraceEventKind::DomSnapshot,
                                                        format!("Post-action DOM Diff ({} nodes)", new_snap.nodes.len()),
                                                        diff,
                                                    )
                                                    .with_duration(new_snap.captured_ms),
                                                );
                                            }
                                        }
                                    }
                                    last_snap = Some(new_snap);
                                    if let crate::plan_guard::PlanStepVerdict::Halt { reason } = post_verdict {
                                        self.traces.push_event(
                                            &run_id,
                                            TraceEvent::new(
                                                step,
                                                TraceEventKind::StatusUpdate,
                                                "Step Postcondition Halt",
                                                &reason,
                                            ),
                                        );
                                        recovery_note = format!(
                                            "Halted remaining batch steps after '{}': {}. Inspect the current UI and continue cleanly.",
                                            planned.tool, reason
                                        );
                                        break;
                                    }
                                }
                                if exec.aborted_by_user {
                                    aborted = true;
                                    final_summary = "Paused/cancelled by user override.".into();
                                    break;
                                }
                                if let Some(note) = route_note {
                                    if routes.should_abort() {
                                        aborted = true;
                                        final_success = false;
                                        final_summary = format!(
                                            "Stopped after {} repeated-route warnings without making verified progress. {}",
                                            routes.alerts(),
                                            note
                                        );
                                        self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::Error,
                                            "Aborted repeated-route loop", &final_summary));
                                        break;
                                    }
                                    self.traces.push_event(&run_id, TraceEvent::new(step, TraceEventKind::StatusUpdate,
                                        "Replanning repeated clicks", &note));
                                    recovery_note = note;
                                    break;
                                }
                                if exec.watch_matched == Some(false) {
                                    recovery_note = "[UNMET CONDITION] Remaining steps discarded. Check the live state and deadline. Keep watching if still pending. Never act on a timeout or claim success.".into();
                                    if cfg.realtime_mode {
                                        let scope = (self.hub.intent_generation(), last_snap.as_ref().map_or(0, |s| s.window.hwnd));
                                        let key = (scope, planned.args.clone());
                                        if missed_watch.as_ref() == Some(&key) {
                                            watch_review = Some(scope);
                                            missed_watch = None;
                                            recovery_note.push_str(" This exact watch timed out twice. Check whether that wording appears on screen at all. Inspect the changing row or visual indicator and choose a signal the interface actually exposes. The condition is still unmet.");
                                        } else {
                                            missed_watch = Some(key);
                                        }
                                    }
                                    break;
                                }
                                missed_watch = None;
                            }
                            Err(err) => {
                                #[cfg(target_os = "linux")]
                                progress.input_failed(&planned.tool);
                                escalation.record_stuck(strong_model);
                                self.live_status.write().action_flash = None;
                                let emsg = format!("Error in {}: {err:#}", planned.tool);
                                self.traces.push_event(
                                    &run_id,
                                    TraceEvent::new(step, TraceEventKind::Error, "Tool Error", &emsg)
                                        .with_duration(action_started.elapsed().as_millis() as u64),
                                );
                                batch_reports.push(format!("- {} ERROR: {err:#}", planned.tool));
                                if emsg.contains("stale_target") {
                                    self.traces.update_metrics(&run_id, |m| m.stale_rejected += 1);
                                    recovery_note = "The control changed. Resolve its name and role again from fresh controls. Do not reuse coordinates or IDs from the previous screen.".into();
                                    pending_images.clear();
                                    view_baseline.clear();
                                    last_snap = match pinned_hwnd {
                                        Some(hwnd) => self.executor.uia.snapshot_window(hwnd, 90).await.ok(),
                                        None => self.executor.uia.snapshot_foreground(VIEW_NODES).await.ok(),
                                    };
                                    full_uia_count += 1;
                                    if let Some(s) = &last_snap {
                                        exec_gate.note_dom_refreshed();
                                        let url = s.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.as_deref());
                                        task_record.observe_live_context(s.window.hwnd, None, url, Some(&s.window.title), None);
                                    }
                                    break;
                                }
                                if verify_passes > 0 && last_snap.as_ref().is_some_and(is_canvas_app_snap) {
                                    // Don't burn a visual verification pass on a coordinate/tool error —
                                    // retry the polish fix cleanly!
                                    needs_visual_verify = true;
                                    verify_passes = verify_passes.saturating_sub(1);
                                }
                                break;
                            }
                        }
                    }

                    if let Some(ref flag) = self.dom_watch_flag {
                        flag.store(cfg.dom_event_steering, std::sync::atomic::Ordering::SeqCst);
                    }
                    if let Some(reason) = deferred_premature_done {
                        if recovery_note.is_empty() && !aborted {
                            recovery_note = format!(
                                "[CONTINUE]: {reason} Inspect the updated screen/output above and execute the remaining steps of the user's goal before calling done!"
                            );
                        }
                    }
                    if !batch_reports.is_empty() {
                        last_action_report = batch_reports.join("\n");
                    }
                    if aborted {
                        break;
                    }
                }
            }
        }

        if self.hub.is_cancelled() && final_summary.is_empty() {
            final_summary = "Cancelled by user.".into();
        }
        if !silent && final_summary.is_empty() {
            final_summary = format!("Reached max steps ({}).", cfg.max_steps);
        }

        // The action cue fades independently, even for tasks shorter than one frame.
        if let Some(ref flag) = self.dom_watch_flag {
            flag.store(false, std::sync::atomic::Ordering::SeqCst);
        }

        let total_ms = started.elapsed().as_millis() as u64;
        // Seal outstanding questions only after desktop work has finished. The main
        // transcript has one writer across concurrent replies and checkpoints.
        if let Some(chat) = &mut dialogue {
            chat.finish().await;
            chat.merge(self, &mut transcript, &mut prior_history, &mut total_history_turns, &mut String::new());
        }
        // D4.4 §1: NEVER blindly promote Executed -> Verified merely from a model summary!
        // Only mark Verified when an actual observed effect confirmed the mutation (or when
        // no mutating desktop action occurred, e.g. read-only answers / list_apps).
        if final_success
            && verification_state == VerificationState::Executed
            && model_executed_actions == 0 && local_actions_count == 0
        {
            verification_state = VerificationState::Verified;
        }
        if !final_success && verification_state == VerificationState::Verified {
            verification_state = VerificationState::Uncertain;
        }
        let attempt_outcome = if self.hub.is_cancelled() {
            AttemptOutcome::Cancelled
        } else if verification_state == VerificationState::Blocked {
            AttemptOutcome::Blocked
        } else if final_success {
            AttemptOutcome::Completed
        } else {
            AttemptOutcome::Failed
        };
        self.traces.finish_attempt(
            &run_id,
            attempt_id,
            attempt_outcome,
            total_ms,
            Some(final_summary.clone()),
        );
        let gstats = exec_gate.stats();
        self.traces.update_metrics(&run_id, |m| {
            m.execution_ms = Some(m.execution_ms.unwrap_or(0).saturating_add(exec_total_ms));
            if verify_total_ms > 0 {
                m.verification_ms = Some(m.verification_ms.unwrap_or(0).saturating_add(verify_total_ms));
            }
            m.model_calls += model_calls_count;
            m.local_actions += local_actions_count;
            m.streamed_actions += streamed_actions_count;
            m.full_uia_count += full_uia_count;
            m.targeted_uia_count += targeted_uia_count;
            m.local_cv_checks += local_cv_checks;
            m.observation_wait_ms += observation_wait_ms;
            m.stale_rejected += gstats.stale_rejected;
            m.duplicate_rejected += gstats.duplicate_rejected;
            m.started_before_speech_end |= started_before_speech_end;
            m.verification_state = verification_state;
        });
        self.traces.finish_run(&run_id, final_success, &final_summary);
        {
            let mut st = self.live_status.write();
            st.running = false;
            st.paused_tasks.clear();
            st.offline_retry = None;
            st.activity = Activity::Idle;
            if !final_success { st.action_flash = None; }
            if silent || (cfg!(target_os = "linux") && self.hub.is_cancelled()) {
                st.draft_text.clear();
                st.thinking_text.clear();
                st.output_text.clear();
                st.output_updated_at = None;
                st.action_flash = None;
            } else {
                st.publish_reply(&final_summary);
            }
            let stopped = matches!(final_summary.as_str(), "Cancelled by user." | "Stopped by user.");
            st.output_quiet = stopped || (final_success && final_quiet && !mentions_problem(&final_summary));
            st.status_text = if silent {
                String::new()
            } else if final_success {
                format!("Done ({}ms): {}", total_ms, final_summary)
            } else {
                final_summary.clone()
            };
        }

        // Persist a compact turn record to session-log.md for 1M+ token recall via memory_search!
        if !input.text.trim().is_empty() && !final_summary.trim().is_empty() && !self.hub.is_cancelled() {
            self.executor.memory.append_session_turn(&input.text, &final_summary);
        }

        // Publish only after both status and total duration are committed, so a
        // local task shorter than a UI frame cannot leave the UI showing Running.
        self.traces.push_event(&run_id, TraceEvent::new(offset + steps_taken,
            TraceEventKind::StatusUpdate, "Ready", "").with_duration(total_ms));

        if provider_blocked {
            used_provider = false;
        }
        // Preserve the active session between short commands (issue #25).
        let prewarm = used_provider
            && should_prewarm_standby_session(provider_turns_in_session, precompact_turn);
        // Stop detaches the Codex thread. Replenish it while idle on Linux.
        #[cfg(target_os = "linux")]
        let prewarm = prewarm || (used_provider && replenish_stopped_codex(&cfg.provider, self.hub.is_cancelled()));
        if prewarm {
            let bg_providers = providers.clone();
            let bg_provider = cfg.provider.clone();
            let bg_model = cfg.model.clone();
            let bg_effort = cfg.reasoning_effort;
            let bg_prompt = build_turn_system_prompt(&cfg, &bg_model, bg_effort);
            tokio::spawn(async move {
                let _ = bg_providers
                    .warm_up_session(bg_provider, &bg_model, bg_effort, &bg_prompt)
                    .await;
            });
        }

        // Promote any background pre-compaction that completed before the run ended so the NEXT
        // utterance in this continuous session inherits it immediately!
        if let Some(ready) = precompact_slot.write().take() {
            if ready.is_fresh_for_generation(self.hub.intent_generation()) {
                compacted_memory = Some(ready);
            }
        }

        let mut history = prior_history;
        if !input.text.trim().is_empty()
            && !final_summary.trim().is_empty()
            && !is_placeholder_done(&final_summary)
        {
            history.push(SessionTurn {
                goal: input.text.clone(),
                summary: final_summary.clone(),
            });
            total_history_turns += 1;
            transcript.reply(&final_summary);
            if history.len() > 14 {
                let drop_n = history.len() - 14;
                history.drain(0..drop_n);
            }
        }

        if self.hub.is_cancelled() {
            recall = Default::default();
        } else if !silent && input.is_final && !final_summary.is_empty()
            && final_summary != "Discarded the current task."
        {
            recall.remember(&input.text, final_success.then_some(final_summary.as_str()));
        }
        if self.persist_session && !silent {
            self.save_session(SavedSession {
                saved_at: 0,
                goal: input.text.clone(),
                summary: final_summary.clone(),
                success: final_success,
                model_label: model_label.clone(),
                turns: history.clone(),
                total_turns: total_history_turns,
                notes: compacted_memory.as_ref().map(saved_notes),
                recent_actions: recent_actions.clone(),
                total_actions: total_actions_count,
                recall: recall.clone(),
                transcript: transcript.clone(),
            });
        }
        Ok(AgentRunOutcome {
            recall,
            total_actions_count,
            latest_input: input,
            run_id,
            used_provider,
            provider_turns_in_session,
            model_signature,
            model_label,
            history,
            total_history_turns,
            compacted: compacted_memory,
            recent_actions,
            success: final_success,
            summary: final_summary,
            steps_taken,
            cancel_epoch,
            pending_tasks: if self.hub.is_cancelled() { Vec::new() } else { pending },
            task_record: if self.hub.is_cancelled() { None } else { Some(task_record) },
            total_ms,
            switched_mid_task,
            context: context_fill,
            live,
            transcript,
            restored_at: None,
        })
    }

    async fn wait_for_human_resume(
        &self,
        cfg: &AppConfig,
        active: &SteerEvent,
        target: Option<&buadive_uia::WindowInfo>,
        steer_rx: &mut tokio::sync::broadcast::Receiver<SteerEvent>,
    ) -> Option<(UiSnapshot, ChatImage)> {
        let mut message = "Paused for human takeover. Say Continue or choose Resume.";
        loop {
            {
                let mut status = self.live_status.write();
                status.human_suspended = true;
                status.activity = Activity::Watching;
                status.status_text = message.into();
                status.tool_caption = None;
                status.action_flash = None;
            }
            let event = tokio::select! {
                biased;
                _ = self.hub.cancelled() => return None,
                event = steer_rx.recv() => match event {
                    Ok(event) => event,
                    Err(tokio::sync::broadcast::error::RecvError::Lagged(_)) => continue,
                    Err(tokio::sync::broadcast::error::RecvError::Closed) => {
                        self.hub.request_cancel();
                        return None;
                    }
                },
            };
            if event.is_user_intent() && matches!(agenda::route(active, &event), Some(Change::Stop)) {
                self.hub.request_cancel();
                return None;
            }
            if !event.is_user_intent() || !event.is_final
                || !matches!(event.text.trim().trim_end_matches(['.', '!', '?']).to_ascii_lowercase().as_str(), "continue" | "resume")
                || !self.hub.resume_takeover()
            {
                continue;
            }
            let capture = async {
                let target = target?;
                let matches_target = |window: &buadive_uia::WindowInfo| {
                    window.hwnd != 0 && window.hwnd == target.hwnd
                        && window.process_name == target.process_name && window.title == target.title
                        && !cfg.is_app_excluded(&window.process_name, &window.title)
                        && !buadive_uia::is_self_window(window)
                };
                let mut snapshot = self.executor.uia.snapshot_foreground(VIEW_NODES).await.ok()?;
                // Clicking Resume can foreground Dive itself. Restore only the verified original window.
                if event.source == SteerSource::TextFinal && buadive_uia::is_self_window(&snapshot.window) {
                    let windows = self.executor.uia.list_windows().await.ok()?;
                    if !windows.iter().any(matches_target) || self.hub.is_suspended() || self.hub.is_cancelled() {
                        return None;
                    }
                    self.executor.focus_hwnd(target.hwnd).ok()?;
                    snapshot = self.executor.uia.snapshot_foreground(VIEW_NODES).await.ok()?;
                }
                if !matches_target(&snapshot.window) {
                    return None;
                }
                let hwnd = snapshot.window.hwnd;
                let shot = tokio::task::spawn_blocking(move || {
                    let before = buadive_cursor::foreground_window_rect().filter(|rect| rect.0 == hwnd)?;
                    let shot = buadive_cursor::capture_screenshot(
                        buadive_cursor::ScreenResolution::P480,
                        buadive_cursor::ScreenshotScope::Window,
                        &[],
                    ).ok()?;
                    (buadive_cursor::foreground_window_rect() == Some(before)).then_some(shot)
                }).await.ok()??;
                let transform = crate::executor::ShotTransform {
                    orig_left: shot.orig_left,
                    orig_top: shot.orig_top,
                    orig_width: shot.orig_width,
                    orig_height: shot.orig_height,
                    img_width: shot.img_width as i32,
                    img_height: shot.img_height as i32,
                };
                let image = ChatImage { mime_type: shot.mime_type, base64_data: shot.base64_data };
                Some((snapshot, image, transform))
            };
            let observed = tokio::select! {
                biased;
                _ = self.hub.cancelled() => return None,
                _ = self.hub.suspended() => {
                    message = "Paused for human takeover. Say Continue or choose Resume.";
                    continue;
                }
                observed = capture => observed,
            };
            if let Some((snapshot, image, transform)) = observed.filter(|_| !self.hub.is_suspended()) {
                *self.executor.last_shot.lock() = Some(transform);
                self.live_status.write().human_suspended = false;
                return Some((snapshot, image));
            }
            self.hub.request_takeover();
            message = "Return to the task's window, then choose Resume. Stop to discard the task.";
        }
    }

    fn record_snapshot_visit(&self, snap: &UiSnapshot) {
        if buadive_uia::is_self_window(&snap.window) || snap.window.title.trim().is_empty() {
            return;
        }
        let doc_url = snap
            .nodes
            .iter()
            .find(|n| n.role == "doc")
            .and_then(|n| n.value.as_deref())
            .filter(|v| v.contains("://"));
        let active_tab = snap
            .browser_tabs
            .iter()
            .find(|t| t.is_selected)
            .map(|t| t.title.as_str())
            .unwrap_or("");
        self.executor.memory.record_visit(
            doc_url,
            active_tab,
            &snap.window.title,
            &snap.window.process_name,
        );
        if let Some(ref sync) = self.context_sync {
            let mut labels = Vec::with_capacity(48);
            for w in snap.open_windows.iter().take(10) {
                if !w.title.trim().is_empty() {
                    labels.push(w.title.clone());
                }
                let proc_clean = w
                    .process_name
                    .strip_suffix(".exe")
                    .or_else(|| w.process_name.strip_suffix(".EXE"))
                    .unwrap_or(&w.process_name);
                if !proc_clean.is_empty() {
                    labels.push(proc_clean.to_string());
                }
            }
            for t in snap.browser_tabs.iter().take(12) {
                if !t.title.trim().is_empty() {
                    labels.push(t.title.clone());
                }
            }
            for n in snap.nodes.iter().take(24) {
                if !n.name.trim().is_empty() {
                    labels.push(n.name.clone());
                }
            }
            sync(&snap.window.title, labels);
        }
    }

    async fn settle_delayed_toggle(
        &self,
        action: &mut crate::executor::ExecutedAction,
        fallback_snap: Option<&UiSnapshot>,
        args: &serde_json::Value,
        action_started: Instant,
        full_uia_count: &mut usize,
    ) -> bool {
        if action.tool != "toggle" {
            return true;
        }
        let (Some(wanted), Some(name)) = (args["expect_checked"].as_bool(), args["name"].as_str()) else {
            return true;
        };
        const SETTLE_BUDGET_MS: u64 = 900;
        loop {
            let elapsed_ms = action_started.elapsed().as_millis() as u64;
            let snap = action.new_snapshot.as_ref().or(fallback_snap);
            let check = match snap {
                Some(s) => crate::verify::verify_delayed_toggle(s, name, wanted, elapsed_ms, SETTLE_BUDGET_MS),
                None => crate::verify::VerificationCheck::uncertain(
                    "Toggle state is unavailable. Do not re-click.",
                ),
            };
            match check.state {
                VerificationState::Verified => {
                    action.observed_effect = true;
                    return true;
                }
                VerificationState::Checking if elapsed_ms < SETTLE_BUDGET_MS => {
                    let wait_ms = (SETTLE_BUDGET_MS - elapsed_ms).min(150);
                    tokio::select! {
                        biased;
                        _ = self.hub.cancelled() => return false,
                        _ = tokio::time::sleep(Duration::from_millis(wait_ms)) => {}
                    }
                    *full_uia_count += 1;
                    let next_snap = tokio::select! {
                        biased;
                        _ = self.hub.cancelled() => return false,
                        snap = self.executor.uia.snapshot_foreground(VIEW_NODES) => snap.ok(),
                    };
                    if next_snap.is_some() {
                        action.new_snapshot = next_snap;
                    }
                }
                _ => {
                    action.observed_effect = false;
                    return true;
                }
            }
        }
    }

    fn accepted_input(&self, kind: InputKind, event: &SteerEvent) {
        if let Some(callback) = self.on_input.lock().as_ref()
            && !self.hub.is_cancelled()
            && event.is_user_intent()
            && !event.text.trim().is_empty()
            && !agenda::is_standalone_acknowledgment(&event.text)
        {
            callback(kind, event);
        }
    }

    fn seal_input(&self, input: &mut SteerEvent, ev: &SteerEvent) -> bool {
        let was_final = input.is_final;
        let consumed = consume_unchanged_end(input, ev);
        if consumed && !was_final && input.is_final {
            self.accepted_input(InputKind::FollowUp, input);
        }
        consumed
    }

    fn queue_follow_up(&self, run_id: &str, step: usize, pending: &mut Vec<Paused>,
        input: &SteerEvent, ev: &SteerEvent) -> bool {
        if let Some(goal) = agenda::queued_goal(input, ev) {
            if !pending.iter().any(|p| p.queued && p.status.is_pending() && p.input.text == goal) {
                let mut queued = ev.clone();
                queued.text = goal.clone();
                queued.word_count = goal.split_whitespace().count();
                queued.stable_prefix.clear();
                queued.provisional_tail.clear();
                pending.insert(0, Paused {
                    queued: true, record: None, input: queued, status: PausedTaskStatus::new(&goal),
                    prefix: String::new(), actions: Vec::new(), last_result: String::new(),
                    window: None, verify: false, passes: 0, round: 0, created_at: Instant::now(), drew: false,
                });
                self.live_status.write().set_paused_tasks(pending);
                self.accepted_input(InputKind::Queued, ev);
                self.traces.push_event(run_id, TraceEvent::new(step,
                    TraceEventKind::WordSteer, "Queued follow-up", goal));
            }
            return true;
        }
        false
    }

    fn apply_steer_event(
        &self,
        run_id: &str,
        step: usize,
        ev: &SteerEvent,
        input: &mut SteerEvent,
        committed_prefix: &mut String,
        notes: &mut Vec<String>,
    ) {
        match ev.source {
            SteerSource::VoicePartial
            | SteerSource::VoiceFinal
            | SteerSource::TextPartial
            | SteerSource::TextFinal => {
                // D4.1 §3: Unchanged UtteranceEnd marks speech final without duplicating goal/notes!
                if self.seal_input(input, ev) {
                    return;
                }
                // D4.2: Never append standalone courtesy acknowledgments ("Thank you.", "Nice")
                // to an active goal!
                if agenda::is_standalone_acknowledgment(&ev.text) {
                    return;
                }
                self.accepted_input(InputKind::FollowUp, ev);
                apply_cumulative_voice_update(input, committed_prefix, ev);
                self.traces.update_goal(run_id, &input.text);
                self.live_status.write().goal = input.text.clone();
                let label = if ev.is_final {
                    "Final Utterance Steer"
                } else {
                    "Live 3-Word Steer"
                };
                self.traces.push_event(
                    run_id,
                    TraceEvent::new(
                        step,
                        TraceEventKind::WordSteer,
                        format!("{} ({} words)", label, input.word_count),
                        format!(
                            "Full: \"{}\"{}",
                            input.text,
                            ev.delta
                                .as_deref()
                                .map(|d| format!(" | New: \"{}\"", d))
                                .unwrap_or_default()
                        ),
                    ),
                );
                notes.retain(|note| !note.starts_with("[LIVE USER STEER]"));
                notes.push(format!("[LIVE USER STEER]: Full cumulative goal is now: \"{}\"", input.text));
            }
            SteerSource::DomChange => {
                self.traces.push_event(
                    run_id,
                    TraceEvent::new(step, TraceEventKind::DomChangeSteer, "Live UIA DOM Change", &ev.text),
                );
                notes.push(format!("[DOM CHANGED]:\n{}", ev.text));
            }
            SteerSource::SystemRecovery => {
                notes.push(format!("[SYSTEM]: {}", ev.text));
            }
        }
    }
}

enum PendingSpeechWake {
    Event(SteerEvent),
    Cancelled,
    LostStream,
}

async fn await_pending_speech_or_cancel(
    rx: &mut tokio::sync::broadcast::Receiver<SteerEvent>,
    input: &SteerEvent,
    hub: &SteeringHub,
    timeout: Duration,
) -> PendingSpeechWake {
    tokio::select! {
        biased;
        _ = hub.cancelled() => PendingSpeechWake::Cancelled,
        ev = next_user_intent(rx, input) => match ev {
            Some(e) => PendingSpeechWake::Event(e),
            None => PendingSpeechWake::LostStream,
        },
        _ = tokio::time::sleep(timeout) => PendingSpeechWake::LostStream,
    }
}

fn is_unchanged_end(ev: &SteerEvent) -> bool {
    !ev.text_changed || ev.signal == buadive_core::SteerSignal::UtteranceEnd
}

fn confirms_partial(input: &SteerEvent, ev: &SteerEvent) -> bool {
    !input.is_final && ev.is_final && input.session == ev.session
        && input.utterance == ev.utterance && !agenda::is_stale_revision(input, ev)
}

// ASR sends an explicit end even if the last partial was already exact. Keep
// the accumulated goal (which may contain earlier clauses) and only seal it.
// Ignore late confirmations for a different utterance.
fn consume_unchanged_end(input: &mut SteerEvent, ev: &SteerEvent) -> bool {
    if !is_unchanged_end(ev) {
        return false;
    }
    if confirms_partial(input, ev) {
        input.is_final = true;
        input.revision = input.revision.max(ev.revision);
    }
    true
}

async fn next_user_intent(
    rx: &mut tokio::sync::broadcast::Receiver<SteerEvent>,
    input: &SteerEvent,
) -> Option<SteerEvent> {
    loop {
        match rx.recv().await {
            Ok(ev) if ev.is_user_intent() => {
                if is_unchanged_end(&ev) && !confirms_partial(input, &ev) {
                    continue;
                }
                return Some(ev);
            }
            Err(tokio::sync::broadcast::error::RecvError::Closed) => return None,
            _ => {}
        }
    }
}

// Compare the planned composite request with a composite update. Comparing
// against only the newest ASR clause cancels every extension after a VAD split.
fn revises_cumulative_plan(planned: &SteerEvent, prefix: &str, ev: &SteerEvent) -> bool {
    if prefix.is_empty() || planned.session != ev.session || planned.utterance != ev.utterance {
        return agenda::revises_plan(planned, ev);
    }
    let mut merged = ev.clone();
    merged.text = merge_voice_clauses(prefix, &ev.text);
    agenda::revises_plan(planned, &merged)
}

#[test]
fn extending_the_second_clause_preserves_work_but_corrections_cancel() {
    let goal = SteerEvent::voice_partial("Review logs. And draft a prompt", "", 6)
        .in_session(4).in_utterance(2);
    let update = |text: &str| SteerEvent::voice_partial(text, "", 5).in_session(4).in_utterance(2);
    assert!(!revises_cumulative_plan(&goal, "Review logs.", &update("And draft a prompt for me")));
    assert!(revises_cumulative_plan(&goal, "Review logs.", &update("And draft a report")));
    assert!(revises_cumulative_plan(&goal, "Review logs.", &update("And draft a prompt, don't press enter")));
}

fn apply_cumulative_voice_update(
    input: &mut SteerEvent,
    committed_prefix: &mut String,
    ev: &SteerEvent,
) {
    let same_session = ev.session.is_some() && ev.session == input.session;
    let same_utterance = same_session && ev.utterance.is_some() && ev.utterance == input.utterance;
    let replace = is_explicit_correction(&ev.text);
    #[cfg(target_os = "linux")]
    let replace = replace && (matches!(agenda::route(input, ev), Some(Change::Replace(_)))
        || !buadive_voice::audience::follow_up(&ev.text));
    if replace {
        committed_prefix.clear();
        *input = ev.clone();
        return;
    }
    if same_utterance {
        let effective_text = agenda::revised_clause(&ev.text)
            .filter(|t| !t.is_empty())
            .unwrap_or_else(|| ev.text.clone());
        let merged = merge_voice_clauses(committed_prefix, &effective_text);
        let wc = merged.split_whitespace().count();
        let mut next = ev.clone();
        next.text = merged;
        next.word_count = wc;
        *input = next;
    } else if ev.extends(input) {
        committed_prefix.clear();
        *input = ev.clone();
    } else {
        // New refinement (possibly typed after speaking): freeze earlier clauses in `committed_prefix`
        // so subsequent partials of this new utterance NEVER overwrite clause #1!
        *committed_prefix = input.text.clone();
        let merged = merge_voice_clauses(committed_prefix, &ev.text);
        let wc = merged.split_whitespace().count();
        let mut next = ev.clone();
        next.text = merged;
        next.word_count = wc;
        *input = next;
    }
}

fn is_explicit_correction(text: &str) -> bool {
    let lower = text.trim().to_ascii_lowercase();
    [
        "actually ",
        #[cfg(target_os = "linux")]
        "actually, ",
        #[cfg(target_os = "linux")]
        "i meant ",
        #[cfg(target_os = "linux")]
        "i said ",
        "instead ",
        "never mind",
        "nevermind",
        "scratch that",
        "forget that",
        "wait no",
        "no, ",
        "no ",
    ]
    .iter()
    .any(|p| lower.starts_with(p))
}

fn merge_voice_clauses(existing: &str, addition: &str) -> String {
    let a = existing.trim();
    let b = addition.trim();
    if a.is_empty() {
        return b.to_string();
    }
    if b.is_empty() {
        return a.to_string();
    }
    let a_low = a.to_ascii_lowercase();
    let b_low = b.to_ascii_lowercase();
    if a_low.ends_with(&b_low) {
        return a.to_string();
    }
    if b_low.starts_with(&a_low) {
        return b.to_string();
    }
    if agenda::unfinished_request(a) {
        return format!("{} {}", a.trim_end_matches(['.', '!', '?', ',']), b);
    }
    if a.ends_with(['.', '!', '?']) {
        format!("{} {}", a, b)
    } else {
        format!("{}. {}", a, b)
    }
}

fn is_continuous_until_stop_goal(goal: &str) -> bool {
    let g = goal.to_ascii_lowercase();
    [
        "until i say stop",
        "until i stop",
        "until stopped",
        "until i tell you to stop",
        "hold a convo",
        "hold a conversation",
        "keep a convo",
        "keep a conversation",
        "keep chatting",
        "keep talking to",
        "keep texting",
        "keep replying",
        "keep playing",
        "keep diving",
        "endless mode",
        "forever until",
        "nonstop until",
        "don't stop until",
        "dont stop until",
        "keep going until",
        "monitor until",
    ]
    .iter()
    .any(|p| g.contains(p))
}

fn is_visual_creation_step(tool: &str, in_canvas_app: bool) -> bool {
    tool == "draw_strokes" || (in_canvas_app && tool == "drag")
}

fn is_visual_creation_batch(
    steps: &[PlannedStep],
    in_canvas_app: bool,
    goal: &str,
) -> bool {
    if steps.iter().any(|s| s.tool == "draw_strokes") {
        return true;
    }
    if !in_canvas_app {
        return false;
    }
    let g = goal.to_ascii_lowercase();
    // Side-by-side pasting / comparing screenshots isn't freehand drawing — don't interrupt mid-paste!
    if (g.contains("paste") || g.contains("screenshot") || g.contains("side by side"))
        && !steps.iter().any(|s| s.tool == "draw_strokes")
    {
        return false;
    }
    if steps.iter().any(|s| is_visual_creation_step(&s.tool, in_canvas_app)) {
        return true;
    }
    let creation_goal = [
        "draw", "paint", "sketch", "color", "colour", "fill", "design", "illustrat",
        "diagram", "model", "sculpt", "build", "make a ", "create a ", "add a ",
        "3d ", "house", "scene", "mesh", "donut", "torus", "cube", "shape",
    ]
    .iter()
    .any(|k| g.contains(k));
    if !creation_goal {
        return false;
    }
    let mutating_canvas_steps = steps
        .iter()
        .filter(|s| {
            matches!(
                s.tool.as_str(),
                "click" | "drag" | "draw_strokes" | "hotkey" | "type_text"
            )
        })
        .count();
    mutating_canvas_steps >= 2
}

#[cfg_attr(not(target_os = "linux"), allow(unused_variables))]
fn capture_visual_verify_frame(
    pass: usize,
    max_passes: usize,
    capture: crate::dialogue::Capture,
) -> Option<(ChatImage, u32, u32, u64, String, String)> {
    let cap_t0 = Instant::now();
    let shot = buadive_cursor::capture_screenshot(
        buadive_cursor::ScreenResolution::P360,
        buadive_cursor::ScreenshotScope::Window,
        &[],
    )
    .ok()?;
    let enc_ms = cap_t0.elapsed().as_millis() as u64;
    let kb = (shot.size_bytes + 512) / 1024;
    let max_x = shot.orig_left + shot.orig_width as i32;
    let max_y = shot.orig_top + shot.orig_height as i32;
    let note = format!(
        "[VISUAL VERIFY CHECKPOINT (PASS {}/{}) — 360p FRAME ({}x{}, {}KB)]: Screen origin=({},{}), original size={}x{}, VALID WINDOW BOUNDS x={}..{}, y={}..{}. Convert image pixel (ix,iy) to screen coords: x = {} + ix*{}/{}, y = {} + iy*{}/{} (MUST stay strictly within x={}..{}, y={}..{}!).\nClosely inspect the ACTUAL pixels in this fresh 360p screenshot! Check for:\n1) Wrong colors, unfilled white regions/window panes, white slivers/seams, or leaked bucket fills\n2) Missing details, crooked lines, occluded shapes behind opaque fills, or wrong labels\n3) Any unfinished part of the user's request (including 3D camera rotation/angle/framing in Blender)\nIf you spot ANY visible defect, fix ALL defects in ONE clean polish batch now using exact coordinates strictly inside x={}..{}, y={}..{}. ONLY reply with {{\"done\":\"<verified summary>\"}} once every requested detail and color visually matches!",
        pass,
        max_passes,
        shot.img_width,
        shot.img_height,
        kb,
        shot.orig_left,
        shot.orig_top,
        shot.orig_width,
        shot.orig_height,
        shot.orig_left,
        max_x,
        shot.orig_top,
        max_y,
        shot.orig_left,
        shot.orig_width,
        shot.img_width.max(1),
        shot.orig_top,
        shot.orig_height,
        shot.img_height.max(1),
        shot.orig_left,
        max_x,
        shot.orig_top,
        max_y,
        shot.orig_left,
        max_x,
        shot.orig_top,
        max_y,
    );
    let detail = format!(
        "Captured 360p verify frame ({}x{}, {}KB) — pass {}/{}",
        shot.img_width, shot.img_height, kb, pass, max_passes
    );
    let img = ChatImage {
        mime_type: shot.mime_type,
        base64_data: shot.base64_data,
    };
    #[cfg(target_os = "linux")]
    capture.finish(&img, shot.progress_frame.as_ref().map(|frame| frame.hwnd));
    Some((
        img,
        shot.img_width,
        shot.img_height,
        enc_ms,
        note,
        detail,
    ))
}

/// Computes exact screen coordinates of all 20 standard Windows 11 MS Paint palette swatches
/// directly from `Color 1`, `Color 2`, and `Edit colors` UIA rects (works at any DPI / position).
fn paint_palette_hint(snap: &UiSnapshot) -> Option<String> {
    let c1 = snap
        .nodes
        .iter()
        .find(|n| n.name.starts_with("Color 1"))?;
    let c2 = snap
        .nodes
        .iter()
        .find(|n| n.name.starts_with("Color 2"))?;
    let edit = snap
        .nodes
        .iter()
        .find(|n| n.name.eq_ignore_ascii_case("Edit colors"))?;

    let c1x = c1.center().0 as f64;
    let edit_x = edit.center().0 as f64;
    let span = edit_x - c1x;
    if span < 120.0 {
        return None;
    }
    let y2 = edit.center().1;
    let c_dy = (c2.center().1 - c1.center().1).max(20) as f64;
    let y1 = y2 - (c_dy * 0.56).round() as i32;

    const ROW1: [&str; 10] = [
        "Black", "Gray", "DarkRed", "Red", "Orange", "Yellow", "Green", "Turquoise", "Indigo",
        "Purple",
    ];
    const ROW2: [&str; 10] = [
        "White", "LightGray", "Brown", "Rose", "Gold", "Cream", "Lime", "SkyBlue", "BlueGray",
        "Lavender",
    ];

    let mut r1 = Vec::with_capacity(10);
    let mut r2 = Vec::with_capacity(10);
    for i in 0..10 {
        let x = (c1x + span * (0.116 + 0.748 * (i as f64 / 9.0))).round() as i32;
        r1.push(format!("{}({},{})", ROW1[i], x, y1));
        r2.push(format!("{}({},{})", ROW2[i], x, y2));
    }
    Some(format!(
        "EXACT MS PAINT COLOR SWATCH COORDS (click Fill first, then click swatch coord, then click interior of closed region):\n- Row1: {}\n- Row2: {}\n",
        r1.join(" "),
        r2.join(" ")
    ))
}

/// Builds a compact digest input for the background sidecar pre-compactor.
/// Returns `None` when there is too little uncovered state (< 3 turns+actions) so short
/// tasks pay $0 extra tokens and zero sidecar calls.
fn build_precompaction_input(
    existing: Option<&CompactedMemory>,
    prior_history: &[SessionTurn],
    total_history_turns: usize,
    recent_actions: &[String],
    total_actions_count: usize,
    active_goal: &str,
) -> Option<String> {
    let covered_turns = existing.map_or(0, |c| c.covered_turns);
    let covered_actions = existing.map_or(0, |c| c.covered_actions);
    let uncovered_turns_n = total_history_turns.saturating_sub(covered_turns);
    let uncovered_actions_n = total_actions_count.saturating_sub(covered_actions);

    if uncovered_turns_n + uncovered_actions_n < 3 {
        return None;
    }

    let mut out = String::with_capacity(1200);
    if let Some(prev) = existing {
        if !prev.summary.trim().is_empty() {
            out.push_str("PRIOR COMPACTED SUMMARY:\n");
            out.push_str(prev.summary.trim());
            out.push_str("\n\n");
        }
    }

    let take_turns = uncovered_turns_n.min(prior_history.len());
    if take_turns > 0 {
        out.push_str("NEW COMPLETED TURNS:\n");
        let start = prior_history.len() - take_turns;
        for (i, h) in prior_history[start..].iter().enumerate() {
            out.push_str(&format!(
                "{}. User: \"{}\" -> {}\n",
                covered_turns + i + 1,
                h.goal,
                h.summary
            ));
        }
        out.push('\n');
    }

    let take_actions = uncovered_actions_n.min(recent_actions.len());
    if take_actions > 0 {
        out.push_str("RECENT EXECUTED ACTIONS:\n");
        let start = recent_actions.len() - take_actions;
        for act in &recent_actions[start..] {
            out.push_str(&format!("- {}\n", act));
        }
        out.push('\n');
    }

    if !active_goal.trim().is_empty() {
        out.push_str(&format!("CURRENT ACTIVE GOAL: {}\n", active_goal.trim()));
    }
    Some(out)
}

/// Formats session memory for Turn 1 or after a context rollover.
/// When a watermarked `CompactedMemory` is present, emits the dense pre-compacted summary
/// PLUS ONLY the verbatim delta turns & actions executed after the compaction watermark
/// (zero lost state, zero duplicate tokens, 0ms rollover stall!).
fn format_session_memory_block(
    compacted: Option<&CompactedMemory>,
    prior_history: &[SessionTurn],
    total_history_turns: usize,
    recent_actions: &[String],
    total_actions_count: usize,
    include_recent_actions: bool,
) -> String {
    let mut out = String::new();
    if let Some(comp) = compacted {
        if !comp.summary.trim().is_empty() {
            out.push_str(&format!(
                "[PRE-COMPACTED SESSION SUMMARY (through turn {})]:\n{}\n",
                comp.covered_turns,
                comp.summary.trim()
            ));
            let delta_turns = total_history_turns
                .saturating_sub(comp.covered_turns)
                .min(prior_history.len());
            if delta_turns > 0 {
                out.push_str("[RECENT TURNS SINCE COMPACTION]:\n");
                let start = prior_history.len() - delta_turns;
                for (i, h) in prior_history[start..].iter().enumerate() {
                    out.push_str(&format!(
                        "{}. User: \"{}\" -> {}\n",
                        comp.covered_turns + i + 1,
                        h.goal,
                        h.summary
                    ));
                }
            }
            if include_recent_actions {
                let delta_actions = total_actions_count
                    .saturating_sub(comp.covered_actions)
                    .min(recent_actions.len());
                if delta_actions > 0 {
                    out.push_str("[RECENT ACTIONS SINCE COMPACTION]:\n");
                    let start = recent_actions.len() - delta_actions;
                    for act in &recent_actions[start..] {
                        out.push_str(&format!("- {}\n", act));
                    }
                }
            }
            return out;
        }
    }

    if !prior_history.is_empty() {
        out.push_str("[PRIOR TURNS IN THIS SESSION]:\n");
        for (i, h) in prior_history.iter().rev().take(6).rev().enumerate() {
            out.push_str(&format!(
                "{}. User: \"{}\" -> {}\n",
                i + 1,
                h.goal,
                h.summary
            ));
        }
    }
    if include_recent_actions && !recent_actions.is_empty() {
        out.push_str("[RECENT ACTIONS CARRIED OVER]:\n");
        for act in recent_actions.iter().rev().take(6).rev() {
            out.push_str(&format!("- {}\n", act));
        }
    }
    out
}

fn is_chess_snap(snap: &UiSnapshot) -> bool {
    let title = snap.window.title.to_ascii_lowercase();
    let doc_url = snap
        .nodes
        .iter()
        .find(|n| n.role == "doc")
        .and_then(|n| n.value.as_deref())
        .unwrap_or("")
        .to_ascii_lowercase();
    title.contains("chess.com")
        || title.contains("lichess")
        || doc_url.contains("chess.com")
        || doc_url.contains("lichess.org")
}

pub(crate) fn chess_board_rect(snap: &UiSnapshot) -> Option<buadive_uia::Rect> {
    if !is_chess_snap(snap) {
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
        .map(|n| n.rect)
        .or_else(|| {
            let avatar = snap
                .nodes
                .iter()
                .find(|n| n.role == "img" && n.name.starts_with("Avatar") && n.rect.left > 100)?;
            let settings = snap.nodes.iter().find(|n| {
                n.role == "btn" && n.name == "Settings" && n.rect.left > avatar.rect.left + 260
            })?;
            let size = settings.rect.left - avatar.rect.left;
            let top = avatar.rect.bottom + 20;
            Some(buadive_uia::Rect {
                left: avatar.rect.left,
                top,
                right: avatar.rect.left + size,
                bottom: top + size,
            })
        })
}

fn can_reuse_navigation(step: &PlannedStep, age: Duration, hwnd: isize, active: Option<isize>) -> bool {
    step.tool == "inspect" && step.args.as_object().is_some_and(|o| o.is_empty())
        && age <= Duration::from_millis(200) && hwnd != 0 && active == Some(hwnd)
}

#[test]
fn reuse_only_immediate_empty_inspection_on_same_window() {
    let mut step = PlannedStep { tool: "inspect".into(), args: serde_json::json!({}) };
    assert!(can_reuse_navigation(&step, Duration::ZERO, 7, Some(7)));
    assert!(!can_reuse_navigation(&step, Duration::ZERO, 7, Some(8)));
    assert!(!can_reuse_navigation(&step, Duration::from_millis(201), 7, Some(7)));
    step.args = serde_json::json!({"target":"Collections"});
    assert!(!can_reuse_navigation(&step, Duration::ZERO, 7, Some(7)));
}

fn should_convert_mid_turn_wait(
    dom_changed_mid_turn: bool,
    step_idx: usize,
    planned: &PlannedStep,
) -> bool {
    dom_changed_mid_turn
        && step_idx == 0
        && planned.tool == "wait"
        && !crate::executor::has_semantic_dom_watch(&planned.args)
}

pub(crate) fn is_chess_move_number(s: &str) -> bool {
    let t = s.trim();
    let Some(num) = t.strip_suffix('.') else {
        return false;
    };
    !num.is_empty() && num.len() <= 3 && num.chars().all(|c| c.is_ascii_digit())
}

pub(crate) fn is_chess_san_move(s: &str) -> bool {
    let t = s.trim();
    if t.len() < 2 || t.len() > 8 || t.contains(' ') {
        return false;
    }
    if matches!(t, "O-O" | "O-O-O" | "O-O+" | "O-O#" | "O-O-O+" | "O-O-O#" | "0-0" | "0-0-0") {
        return true;
    }
    let first = t.as_bytes()[0];
    let starts_ok = matches!(first, b'K' | b'Q' | b'R' | b'B' | b'N' | b'a'..=b'h');
    let has_rank = t.bytes().any(|b| matches!(b, b'1'..=b'8'));
    let chars_ok = t.bytes().all(|b| {
        matches!(
            b,
            b'K' | b'Q' | b'R' | b'B' | b'N' | b'a'..=b'h' | b'1'..=b'8' | b'x' | b'=' | b'+' | b'#' | b'!' | b'?'
        )
    });
    starts_ok && has_rank && chars_ok
}

pub(crate) fn is_chess_game_over(snap: &UiSnapshot) -> bool {
    snap.nodes.iter().any(|n| {
        let low = n.name.trim().to_ascii_lowercase();
        low == "rematch"
            || low == "new bot"
            || low.contains("you beat ")
            || low.contains("you won")
            || low.contains("by checkmate")
            || low.contains("stalemate")
            || low.contains("draw by")
            || (is_chess_san_move(n.name.trim()) && low.ends_with('#'))
    })
}

fn should_reject_premature_chess_done(snap: &UiSnapshot, goal: &str) -> bool {
    if !is_chess_snap(snap) || is_chess_game_over(snap) {
        return false;
    }
    let g = goal.to_ascii_lowercase();
    g.split(|c: char| !c.is_alphanumeric())
        .any(|w| matches!(w, "checkmate" | "mate" | "beat" | "win"))
}

/// Extracts the visible algebraic move list and turn/game-over state from a live Chess.com /
/// Lichess UIA snapshot so the model NEVER wastes a standalone 5s `wait` turn when it's already
/// White's turn!
fn chess_live_game_state(snap: &UiSnapshot) -> String {
    if is_chess_game_over(snap) {
        return "LIVE GAME STATE: GAME OVER. Verify the result and winner. A rematch button alone does not establish a win.\n".into();
    }

    let mut pairs: Vec<(String, Vec<String>)> = Vec::new();
    let mut cur_num: Option<String> = None;
    let mut cur_moves: Vec<String> = Vec::new();
    for node in &snap.nodes {
        if !matches!(node.role.as_str(), "text" | "btn" | "link" | "item") {
            continue;
        }
        let name = node.name.trim();
        if is_chess_move_number(name) {
            if let Some(num) = cur_num.take() {
                pairs.push((num, std::mem::take(&mut cur_moves)));
            }
            cur_num = Some(name.to_string());
        } else if cur_num.is_some() && cur_moves.len() < 2 && is_chess_san_move(name) {
            cur_moves.push(name.to_string());
        }
    }
    if let Some(num) = cur_num {
        pairs.push((num, cur_moves));
    }

    if pairs.is_empty() {
        if !snap.nodes.iter().any(|n| n.name.trim() == "Starting Position") {
            return "LIVE GAME STATE: No readable move list. Verify turn from the board.\n".into();
        }
        return "LIVE GAME STATE: New game (no moves yet) | WHITE TO MOVE NOW — play your opening move IMMEDIATELY!\n".into();
    }

    let tail_str: String = pairs
        .iter()
        .rev()
        .take(5)
        .rev()
        .map(|(num, mvs)| {
            if mvs.is_empty() {
                num.clone()
            } else {
                format!("{num} {}", mvs.join(" "))
            }
        })
        .collect::<Vec<_>>()
        .join(" ");

    let last_count = pairs.last().map(|(_, m)| m.len()).unwrap_or(0);
    let last_move = pairs
        .last()
        .and_then(|(_, m)| m.last())
        .map(String::as_str)
        .unwrap_or("");
    if last_count == 0 {
        return format!("LIVE GAME STATE: Incomplete row [{tail_str}]. Verify turn from the board.\n");
    }
    if last_count == 2 {
        format!(
            "LIVE GAME STATE: Recent moves [{tail_str}] | WHITE TO MOVE NOW (opponent already replied '{last_move}') — play your next move IMMEDIATELY; NEVER emit a standalone wait turn!\n"
        )
    } else {
        format!(
            "LIVE GAME STATE: Recent moves [{tail_str}] | Last recorded move: White '{last_move}'. If the board image already shows Black's reply, play immediately; otherwise wait(until_change:true, ms:3000).\n"
        )
    }
}

/// Dynamically computes exact screen pixel centers for all 64 squares (`a1..h8`) on Chess.com /
/// Lichess directly from the live square board UIA bounding box (zero hardcoded screen coords!).
fn chess_board_hint(snap: &UiSnapshot) -> Option<String> {
    Some(board_hint(snap, chess_board_rect(snap)?))
}

fn board_hint(snap: &UiSnapshot, board_rect: buadive_uia::Rect) -> String {
    let w = board_rect.width() as f64;
    let h = board_rect.height() as f64;
    let files = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h'];
    let mut fx = Vec::with_capacity(8);
    let mut ry = Vec::with_capacity(8);
    for i in 0..8 {
        let cx = (board_rect.left as f64 + (i as f64 + 0.5) * w / 8.0).round() as i32;
        let cy = (board_rect.top as f64 + (i as f64 + 0.5) * h / 8.0).round() as i32;
        fx.push(format!("{}={}", files[i], cx));
        ry.push(format!("{}={}", 8 - i, cy));
    }
    let state_line = chess_live_game_state(snap);
    format!(
        "EXACT CHESS BOARD COORDS (8x8 [{},{}..{},{}], play a move with [click(from_x,from_y), click(to_x,to_y), wait(until_change:true, delay_ms:450, ms:3500)]):\n- Files (x, White at bottom): {}\n- Ranks (y, White at bottom): {}\n(If Black is at bottom, reverse files h..a and ranks 1..8.)\n{}",
        board_rect.left,
        board_rect.top,
        board_rect.right,
        board_rect.bottom,
        fx.join(" "),
        ry.join(" "),
        state_line
    )
}

/// Dynamically computes Blender's 3D Viewport and Scripting Text Editor centers from the live
/// Blender window rect so ANY 3D model can be generated in one fast native `bpy` sweep!
fn blender_workspace_hint(snap: &UiSnapshot) -> Option<String> {
    if !snap.window.process_name.to_ascii_lowercase().contains("blender") {
        return None;
    }
    let r = snap.window.rect;
    let w = r.width();
    let h = r.height();
    if w < 300 || h < 300 {
        return None;
    }
    let vp_x = r.left + (w * 42) / 100;
    let vp_y = r.top + (h * 46) / 100;
    let te_x = r.left + (w * 52) / 100;
    let te_y = r.top + (h * 45) / 100;
    Some(format!(
        "BLENDER WORKSPACE COORDS (window [{},{}..{},{}]): 3D Viewport=({vp_x},{vp_y}), Scripting Text Editor=({te_x},{te_y}).\nFASTEST WAY TO BUILD ANY COLORED 3D SCENE IN 1 TURN: [hotkey('escape'), hotkey('ctrl+pageup'), hotkey('alt+n', x:{te_x}, y:{te_y}), clipboard_write(text:'import bpy, math\\n...', paste:true, x:{te_x}, y:{te_y}), hotkey('alt+p', x:{te_x}, y:{te_y}), hotkey('ctrl+pagedown'), hotkey('z', x:{vp_x}, y:{vp_y}), hotkey('2', x:{vp_x}, y:{vp_y}), hotkey('numpad1', x:{vp_x}, y:{vp_y}), hotkey('home', x:{vp_x}, y:{vp_y}), drag(button:'middle', dx:-150, dy:85)]. Keep ground compact (~7x7) so the hero model fills the frame, put front details (door/windows/face) on -Y, and end bpy script with bpy.ops.object.select_all(action='DESELECT')!\n",
        r.left, r.top, r.right, r.bottom
    ))
}

/// Dynamically computes clean side-by-side layout anchor coordinates inside Excalidraw's live `doc`.
fn excalidraw_canvas_hint(snap: &UiSnapshot) -> Option<String> {
    let title = snap.window.title.to_ascii_lowercase();
    let doc = snap.nodes.iter().find(|n| n.role == "doc")?;
    let url = doc.value.as_deref().unwrap_or("").to_ascii_lowercase();
    if !title.contains("excalidraw") && !url.contains("excalidraw.com") {
        return None;
    }
    let r = doc.rect;
    let w = r.width();
    let h = r.height();
    if w < 400 || h < 300 {
        return None;
    }
    let cx = r.left + w / 2;
    let cy = r.top + (h * 48) / 100;
    let left_x = r.left + (w * 32) / 100;
    let right_x = r.left + (w * 74) / 100;
    let label_y = r.top + (h * 72) / 100;
    Some(format!(
        "EXCALIDRAW: ALWAYS select tools by stable name (`click {{\"name\":\"Ellipse\"}}`, `\"Rectangle\"`, `\"Line\"`, `\"Text\"`, `\"Selection\"`, `\"transparent\"`, `\"Send to back — Ctrl+Shift+[\"` — NEVER numeric IDs that shift when panels open!). Batch clear (`ctrl+a`, `delete`) + ALL shapes & labels in ONE single sweep! Draw enclosing circles/boxes FIRST with `\"transparent\"` fill (or switch to `\"Selection\"`, click its border, and invoke `Send to back`). Connect boxes using `[RECENT CANVAS SHAPES]` exact edge midpoints. Press `escape` or click empty canvas to deselect cleanly. CANVAS LAYOUT (doc [{},{}..{},{}]): Paste lands at Center=({cx},{cy}). For side-by-side comparison: Left slot=({left_x},{cy}), Center VS=({cx},{cy}), Right slot=({right_x},{cy}), Below-Left label=({left_x},{label_y}), Below-Right label=({right_x},{label_y}).\n",
        r.left, r.top, r.right, r.bottom
    ))
}

pub(crate) fn is_canvas_app_snap(snap: &UiSnapshot) -> bool {
    let title = snap.window.title.to_ascii_lowercase();
    let proc = snap.window.process_name.to_ascii_lowercase();
    let doc_url = snap
        .nodes
        .iter()
        .find(|n| n.role == "doc")
        .and_then(|n| n.value.as_deref())
        .unwrap_or("")
        .to_ascii_lowercase();
    [
        "excalidraw", "figma", "figjam", "tldraw", "miro", "canva", "whiteboard", "photopea",
        "photoshop", "krita", "gimp", "mspaint", "paint", "blender", "draw.io", "diagrams.net",
        "lucidchart", "illustrator", "chess.com", "lichess",
    ]
    .iter()
    .any(|k| title.contains(k) || proc.contains(k) || doc_url.contains(k))
}

/// The game, video or canvas that fills much of a page offering little else to act on.
/// Reading its pixels alone keeps the detail that a full-window frame throws away.
pub(crate) fn media_region(snap: &UiSnapshot) -> Option<buadive_uia::Rect> {
    let page = snap.nodes.iter().find(|n| n.role == "doc").map_or(snap.window.rect, |n| n.rect);
    let controls = snap.nodes.iter().filter(|n| {
        let (x, y) = n.center();
        n.is_interactive()
            && !matches!(n.role.as_str(), "img" | "doc" | "win" | "pane")
            && page.contains_point(x, y)
    });
    if controls.count() > 8 {
        return None;
    }
    snap.nodes
        .iter()
        .filter(|n| n.role == "img")
        .map(|n| buadive_uia::Rect {
            left: n.rect.left.max(page.left),
            top: n.rect.top.max(page.top),
            right: n.rect.right.min(page.right),
            bottom: n.rect.bottom.min(page.bottom),
        })
        .filter(|r| r.width() >= 320 && r.height() >= 240 && r.area() * 4 >= page.area())
        .max_by_key(buadive_uia::Rect::area)
}

#[test]
fn a_game_page_is_read_from_its_picture() {
    use buadive_uia::{Rect, UiAction, UiNode, WindowInfo};
    let node = |role: &str, left, top, right, bottom| UiNode {
        role: role.into(),
        rect: Rect { left, top, right, bottom },
        actions: if role == "img" { vec![UiAction::Invoke] } else { Vec::new() },
        ..Default::default()
    };
    let window = Rect { left: 0, top: 0, right: 3072, bottom: 1837 };
    let mut snap = UiSnapshot {
        window: WindowInfo { rect: window, ..Default::default() },
        // Title-bar buttons sit outside the page.
        nodes: vec![
            node("btn", 2900, 0, 2980, 40),
            node("doc", 0, 46, 3072, 1837),
            node("img", 330, 90, 2740, 1900),
        ],
        ..Default::default()
    };
    assert_eq!(media_region(&snap), Some(Rect { left: 330, top: 90, right: 2740, bottom: 1837 }));
    // A page full of controls is read whole.
    snap.nodes.extend((0..9).map(|i| node("btn", 10, 100 + i * 50, 60, 140 + i * 50)));
    assert_eq!(media_region(&snap), None);
}

fn keyboard_game(snap: &UiSnapshot) -> bool {
    buadive_uia::is_browser_process(&snap.window.process_name)
        && snap.window.title.to_ascii_lowercase().split(|c: char| !c.is_alphanumeric())
            .any(|s| matches!(s, "tetris" | "tetrio"))
}

fn needs_canvas_vision(snap: &UiSnapshot, goal: &str, round: usize) -> bool {
    #[cfg(target_os = "linux")]
    if keyboard_game(snap) || (crate::executor::cookie_window(snap) && crate::executor::repeat_game_requested(goal)) {
        return true;
    }
    let interactive_count = snap.nodes.iter().filter(|n| n.is_interactive()).count();
    if interactive_count <= 8 || is_canvas_app_snap(snap) {
        return true;
    }
    if round == 1 {
        let g = goal.to_ascii_lowercase();
        let spatial_goal = [
            "draw ", "circle", "ellipse", "rectangle", "square", "arrow", "sketch", "diagram",
            "donut", "torus", "cube", "mesh", "highlight", "annotate", "point to",
        ]
        .iter()
        .any(|k| g.contains(k));
        if spatial_goal {
            return true;
        }
    }
    false
}

/// Only dispatch a contiguous prefix. A held step blocks everything behind it,
/// and the completed plan must still describe the actions we already attempted.
#[cfg(target_os = "linux")]
#[derive(Default)]
struct EarlySteps {
    sent: Vec<PlannedStep>,
    failed: bool,
}

#[cfg(target_os = "linux")]
impl EarlySteps {
    fn accepts(&self, seq: u64) -> bool {
        !self.failed && seq == self.sent.len() as u64 + 1
    }

    fn agrees(&self, decision: &AgentDecision) -> bool {
        self.sent.is_empty() || (!self.failed && matches!(
            decision, AgentDecision::Steps { steps, .. } if steps.starts_with(&self.sent)
        ))
    }
}

#[cfg(all(test, target_os = "linux"))]
#[test]
fn early_dispatch_requires_a_matching_contiguous_successful_prefix() {
    let mut early = EarlySteps::default();
    assert!(!early.accepts(2));
    let first = PlannedStep { tool: "list_apps".into(), args: serde_json::json!({}) };
    let next = PlannedStep { tool: "list_windows".into(), args: serde_json::json!({}) };
    early.sent.push(first.clone());
    assert!(!early.accepts(1));
    assert!(early.accepts(2));
    assert!(!early.accepts(3));
    let final_plan = AgentDecision::Steps { thought: None, steps: vec![first, next.clone()] };
    assert!(early.agrees(&final_plan));
    assert!(!early.agrees(&AgentDecision::Steps { thought: None, steps: vec![next] }));
    early.failed = true;
    assert!(!early.accepts(2));
    assert!(!early.agrees(&final_plan));
}

/// Bound idle planning, including alternation between the same few actions.
/// A productive task can keep working across provider context rollovers.
#[derive(Default)]
struct Progress {
    goal: String,
    idle: usize,
    recent: std::collections::VecDeque<u64>,
    framing_granted: bool,
    recovery_granted: bool,
    replan_used: bool,
    #[cfg(target_os = "linux")]
    input_since_capture: bool,
    #[cfg(target_os = "linux")]
    last_capture: Option<((u32, u32), buadive_cursor::LumaFrame)>,
}

impl Progress {
    // Spend a single extra planning window per unchanged scene. A fresh read
    // alone cannot earn more retries.
    fn grant_replan(&mut self) -> bool {
        if self.replan_used { return false; }
        self.replan_used = true;
        self.idle = 2;
        true
    }

    fn stalled(&mut self, goal: &str) -> bool {
        if self.goal != goal {
            *self = Self { goal: goal.into(), ..Self::default() };
        }
        self.idle += 1;
        self.idle > 3
    }

    #[cfg(target_os = "linux")]
    fn visual_input(tool: &str) -> bool {
        matches!(tool, "click" | "hotkey" | "key" | "press" | "press_key" | "keypress" | "hold_key")
    }

    #[cfg(target_os = "linux")]
    fn observe_linux(
        &mut self, action: &PlannedStep, exec: &mut crate::executor::ExecutedAction, dom_changed: bool,
    ) -> bool {
        if exec.aborted_by_user {
            return false;
        }
        let frame = exec.image_meta.as_mut().and_then(|meta| {
            meta.progress_frame.take().map(|frame| ((meta.width, meta.height), frame))
        });
        // Scrolling has a stronger, panel-specific movement check.
        let effect = if action.tool == "scroll" { exec.observed_effect } else { dom_changed };
        self.observe_input(action, effect, exec.settled_visual_change, frame)
    }

    #[cfg(target_os = "linux")]
    fn observe_input(
        &mut self, action: &PlannedStep, effect: bool, settled_pixels: bool,
        capture: Option<((u32, u32), buadive_cursor::LumaFrame)>,
    ) -> bool {
        let input = Self::visual_input(&action.tool);
        self.input_since_capture |= input;
        // Keyboard batches often end in a screenshot with no per-key observation.
        // Consume the input once so passive screenshots cannot sustain a task.
        let visual = if let Some((size, frame)) = capture {
            let changed = std::mem::take(&mut self.input_since_capture)
                && self.last_capture.as_ref().is_some_and(|(prev_size, prev)| {
                    if size != *prev_size || frame.hwnd == 0 || frame.hwnd != prev.hwnd || frame.bounds != prev.bounds {
                        return false;
                    }
                    // Ignore desktop chrome and isolated blinking pixels, while
                    // retaining small, high-contrast changes on a canvas.
                    use buadive_cursor::cv_watch::{CV_H, CV_W};
                    let body = CV_W * 5..CV_W * (CV_H - 2);
                    frame.luma[body.clone()].iter().zip(&prev.luma[body])
                        .filter(|(a, b)| a.abs_diff(**b) >= 32).take(6).count() == 6
                });
            self.last_capture = Some((size, frame));
            changed
        } else {
            false
        };
        let changed = visual || (input && settled_pixels) || (effect && is_mutating_desktop_tool(&action.tool));
        self.observe(action, changed);
        changed
    }

    #[cfg(target_os = "linux")]
    fn input_failed(&mut self, tool: &str) {
        self.input_since_capture = false;
        // Let the planner see the error once, without retrying the input here.
        if Self::visual_input(tool) && self.idle == 3 && !self.recovery_granted {
            self.recovery_granted = true;
            self.idle -= 1;
        }
    }

    fn observe(&mut self, action: &PlannedStep, changed: bool) {
        use std::hash::{DefaultHasher, Hash, Hasher};
        let mut h = DefaultHasher::new();
        action.tool.hash(&mut h);
        action.args.hash(&mut h);
        let key = h.finish();
        let passive = matches!(action.tool.as_str(), "wait" | "watch_dom" | "inspect" | "read_page" | "screenshot" | "snippet");
        if changed {
            self.framing_granted = false;
            self.recovery_granted = false;
            self.replan_used = false;
        } else if self.idle == 3 && !self.framing_granted && !self.recovery_granted
            && matches!(action.tool.as_str(), "screenshot" | "snippet") && !self.recent.contains(&key)
        {
            // A new crop at the idle limit gets one chance to inform an input.
            self.framing_granted = true;
            self.idle -= 1;
        }
        if changed || (!passive && action.tool != "scroll" && !self.recent.contains(&key)) {
            self.idle = 0;
        }
        if self.recent.len() == 64 { self.recent.pop_front(); }
        self.recent.push_back(key);
    }
}

#[test]
fn fresh_visual_evidence_gets_one_turn_to_answer_at_the_idle_limit() {
    let mut p = Progress::default();
    for _ in 0..3 { assert!(!p.stalled("identify shapes")); }
    for crop in [1, 2] {
        p.observe(&PlannedStep { tool: "snippet".into(), args: serde_json::json!({"crop":crop}) }, false);
        assert_eq!(p.stalled("identify shapes"), crop == 2);
    }
    assert!(!p.stalled("read totals"));
    let shot = PlannedStep { tool: "screenshot".into(), args: serde_json::json!({}) };
    p.observe(&shot, false);
    for _ in 0..2 { assert!(!p.stalled("read totals")); }
    p.observe(&shot, false);
    assert!(p.stalled("read totals"));
}

#[test]
fn replan_after_three_idle_turns_is_bounded_until_real_progress() {
    let mut p = Progress::default();
    for _ in 0..3 { assert!(!p.stalled("add models")); }
    assert!(p.stalled("add models") && p.grant_replan());
    assert!(!p.stalled("add models"));
    assert!(p.stalled("add models") && !p.grant_replan());
    let click = PlannedStep { tool: "click".into(), args: serde_json::json!({"id":"e12"}) };
    p.observe(&click, true);
    assert!(!p.stalled("add models"));
    assert!(!p.replan_used);
}

#[test]
fn productive_tasks_continue_beyond_24_but_idle_plans_stop() {
    let mut progress = Progress::default();
    for i in 0..40 {
        assert!(!progress.stalled("organize"));
        progress.observe(&PlannedStep { tool:"click".into(), args:serde_json::json!({"id":i}) }, false);
    }
    for _ in 0..3 {
        assert!(!progress.stalled("organize"));
        progress.observe(&PlannedStep { tool:"inspect".into(), args:serde_json::json!({}) }, false);
    }
    assert!(progress.stalled("organize"));
    assert!(!progress.stalled("new request"));
}

#[cfg(all(test, target_os = "linux"))]
mod linux_progress_tests {
    use super::*;
    use buadive_cursor::cv_watch::{CV_H, CV_W, LumaFrame};

    fn step(tool: &str) -> PlannedStep {
        PlannedStep { tool: tool.into(), args: serde_json::json!({}) }
    }

    fn frame(x: usize) -> ((u32, u32), LumaFrame) {
        let mut pixels = vec![0; CV_W * CV_H];
        for y in 20..24 {
            pixels[y * CV_W + x..y * CV_W + x + 3].fill(180);
        }
        ((640, 360), LumaFrame::from_luma(7, (40, 10, 640, 360), pixels))
    }

    #[test]
    fn repeated_key_batches_with_visual_effect_survive_static_dom() {
        let mut progress = Progress::default();
        let (key, wait, shot) = (step("hotkey"), step("wait"), step("screenshot"));
        assert!(!progress.stalled("play"));
        progress.observe_input(&shot, false, false, Some(frame(20)));
        for turn in 1..=140 {
            assert!(!progress.stalled("play"));
            for i in 1..=6 {
                progress.observe_input(&key, false, false, None);
                if turn % 2 == 0 && (i == 2 || i == 6) {
                    progress.observe_input(&wait, false, true, None);
                }
            }
            assert!(progress.observe_input(&shot, false, false, Some(frame(20 + turn % 30))));
        }
        for _ in 0..3 {
            assert!(!progress.stalled("play"));
            progress.observe_input(&key, false, false, None);
            assert!(!progress.observe_input(&shot, false, false, Some(frame(40))));
        }
        assert!(progress.stalled("play"));
    }

    #[test]
    fn passive_animation_and_changed_crop_do_not_reset_the_guard() {
        let mut progress = Progress::default();
        let shot = step("screenshot");
        assert!(!progress.stalled("play"));
        progress.observe_input(&shot, false, false, Some(frame(20)));
        progress.observe_input(&step("hotkey"), false, false, None);
        let mut moved = frame(40);
        moved.1.bounds.0 += 8;
        assert!(!progress.observe_input(&shot, false, false, Some(moved)));
        for i in 0..3 {
            assert!(!progress.stalled("play"));
            assert!(!progress.observe_input(&step("wait"), true, true, None));
            assert!(!progress.observe_input(&shot, false, false, Some(frame(20 + i))));
        }
        assert!(progress.stalled("play"));
    }

    #[test]
    fn blocked_input_after_three_views_gets_one_recovery_turn() {
        let mut progress = Progress::default();
        for args in [
            serde_json::json!({"scope":"window","resolution":"480p"}),
            serde_json::json!({"region":[10,20,600,400],"resolution":"480p"}),
            serde_json::json!({"region":[10,20,600,400],"resolution":"360p"}),
        ] {
            assert!(!progress.stalled("play"));
            progress.observe_input(&PlannedStep { tool: "screenshot".into(), args }, false, false, Some(frame(20)));
        }
        assert!(!progress.stalled("play"));
        progress.input_failed("click");
        assert!(!progress.stalled("play"));
        progress.input_failed("click");
        assert!(progress.stalled("play"));
    }
}

// Display only the short user-facing action plan in the response envelope.
fn public_plan(raw: &str) -> Option<String> {
    let fields = raw.trim_start().strip_prefix('{')?.trim_start().strip_prefix("\"thought\"")?;
    let value = fields.trim_start().strip_prefix(':')?.trim_start();
    let plan = serde_json::Deserializer::from_str(value).into_iter::<String>().next()?.ok()?;
    (!plan.trim().is_empty()).then(|| plan.trim().chars().take(240).collect())
}

/// The text of a top-level `"done"` answer, as far as it has arrived. A `done` step inside a batch
/// doesn't count: the steps before it haven't run yet.
fn partial_answer(raw: &str) -> Option<String> {
    let mut rest = raw[raw.find('{')? + 1..].trim_start();
    loop {
        let mut key = serde_json::Deserializer::from_str(rest).into_iter::<String>();
        let name = key.next()?.ok()?;
        rest = rest[key.byte_offset()..].trim_start().strip_prefix(':')?.trim_start();
        if name == "done" { break; }
        let mut value = serde_json::Deserializer::from_str(rest).into_iter::<serde_json::Value>();
        // A confirmation of something visible is never written out.
        if value.next()?.ok()? == true && name == "quiet" { return None; }
        rest = rest[value.byte_offset()..].trim_start().strip_prefix(',')?.trim_start();
    }
    let text = rest.strip_prefix('"')?;
    let mut escaped = false;
    let end = text.find(|c| {
        let closes = c == '"' && !escaped;
        escaped = c == '\\' && !escaped;
        closes
    });
    let mut text = &text[..end.unwrap_or(text.len())];
    // An escape cut in half, or half of a surrogate pair, waits for the rest.
    for _ in 0..3 {
        if let Ok(answer) = serde_json::from_str::<String>(&format!("\"{text}\"")) {
            return (!is_placeholder_done(&answer)).then_some(answer);
        }
        text = &text[..text.rfind('\\')?];
    }
    None
}

/// Turns before a replacement for transports that report no context size, and the turn to
/// warm the next session at.
fn turn_limits(provider: &buadive_core::ProviderKind) -> (usize, usize) {
    match provider {
        buadive_core::ProviderKind::Codex => (80, 76),
        buadive_core::ProviderKind::Claude => (60, 56),
        _ => (10, 7),
    }
}

fn signature(cfg: &AppConfig, account: Option<uuid::Uuid>) -> String {
    format!("{}:{}:{}:{account:?}", cfg.provider.id(), cfg.model, cfg.reasoning_effort.as_str())
}

/// The model picks in settings that move a running task to another model.
fn model_choice(cfg: &AppConfig) -> (buadive_core::ProviderKind, String, buadive_core::ReasoningEffort, Option<uuid::Uuid>) {
    (cfg.provider.clone(), cfg.model.clone(), cfg.reasoning_effort, cfg.account_id(&cfg.provider))
}

/// Notes written on a conversation itself. They record what happened, so a later
/// correction does not make them stale.
fn checkpoint(summary: String, covered_turns: usize, covered_actions: usize) -> CompactedMemory {
    CompactedMemory { summary, covered_turns, covered_actions, elapsed_ms: 0, watermark_intent_generation: u64::MAX }
}

fn saved_notes(memory: &CompactedMemory) -> SavedNotes {
    SavedNotes {
        summary: memory.summary.clone(),
        covered_turns: memory.covered_turns,
        covered_actions: memory.covered_actions,
    }
}

fn ready_reply(raw: &str) -> bool {
    raw.trim().eq_ignore_ascii_case("READY") ||
        matches!(extract_decision(raw), Ok(AgentDecision::Done { summary, .. }) if summary.trim().eq_ignore_ascii_case("READY"))
}

#[cfg(test)]
fn model_error(raw: &str, model: &str) -> String {
    if let Some(quota) = provider_limit(raw, model) { return quota; }
    let low = raw.to_ascii_lowercase();
    if ["network is unreachable","connection refused","connection reset","dns error",
        "failed to connect","error sending request","no such host","internet disconnected",
        "network error","connection timed out"].iter().any(|e|low.contains(e)) {
        return "Network connection weak or unavailable. Check your internet and retry.".into();
    }
    if low.contains("timeout") || low.contains("timed out") {
        return "Model took too long. Check the connection or choose another model in Settings.".into();
    }
    if ["unauthorized","sign in","not authenticated","401","invalid api key"].iter().any(|e|low.contains(e)) {
        return format!("Sign in again for {model} in Settings.");
    }
    format!("{model} unavailable. Choose a working model in Settings.")
}

fn provider_limit(raw: &str, provider: &str) -> Option<String> {
    let lower = raw.to_ascii_lowercase();
    let label = if ["quota reached", "quota exceeded", "quota exhausted", "insufficient_quota",
        "usage limit reached", "hit your usage limit", "exceeded your current quota"]
        .iter().any(|p| lower.contains(p)) {
        "quota reached"
    } else if ["rate limit reached", "rate limit exceeded", "rate_limit_exceeded",
        "too many requests", "http 429"].iter().any(|p| lower.contains(p)) {
        "rate limited"
    } else {
        return None;
    };
    let reset = lower.split_once("resets in ").and_then(|(_, s)| s.split_whitespace().next())
        .map(|s| s.trim_end_matches(['.', ',', '"']))
        .filter(|s| s.len() <= 24 && s.starts_with(|c: char| c.is_ascii_digit())
            && s.ends_with(['s', 'm', 'h', 'd'])
            && s.chars().all(|c| c.is_ascii_digit() || "smhd".contains(c)));
    Some(match reset {
        Some(delay) => format!("{provider} {label}. Resets in {delay}. Switch providers or retry later."),
        None => format!("{provider} {label}. Switch providers or retry later."),
    })
}

#[cfg(target_os = "linux")]
fn silent_voice_reply(summary: &str, spoken: bool) -> bool {
    let line = summary.trim().trim_matches(['.', '!', '`', '*']).to_ascii_lowercase();
    // Older turns may still be present in a warm provider thread.
    line == "ignore_speech" || (spoken && matches!(line.as_str(),
        "no action taken" | "no action needed" | "nothing to do"))
}

#[cfg(target_os = "linux")]
#[test]
fn silent_voice_replies_do_not_hide_action_failures() {
    assert!(silent_voice_reply("IGNORE_SPEECH", true));
    assert!(silent_voice_reply("No action taken.", true));
    assert!(!silent_voice_reply("No action taken. Access denied.", true));
}

fn is_placeholder_done(summary: &str) -> bool {
    let s = summary.trim();
    if s.is_empty() {
        return true;
    }
    let alnum = s.chars().filter(|c| c.is_alphanumeric()).count();
    if alnum < 2 {
        return true;
    }
    matches!(
        s.to_ascii_lowercase().as_str(),
        "..." | "…" | "concise verified result" | "<verified summary>"
    )
}

/// A drawing request can't end before anything was drawn, whatever the reply claims. Without this a
/// model whose draw steps never ran could finish with "I can't verify the diagram was drawn".
fn nothing_drawn(goal: &str, summary: &str, drew: bool) -> bool {
    let low = summary.to_ascii_lowercase().replace('’', "'");
    // A question back to the user is a reply, not a claim that the picture exists.
    let asks = summary.trim_end().ends_with('?')
        || ["please restate", "please specify", "haven't said what", "don't have enough of your original instruction",
            "don't have the rest of the task", "don't have the original request"].iter().any(|p| low.contains(p));
    // "Explain it with a diagram" reads as a question, but it asks for the diagram too.
    let wanted = screen_diagram_request(goal) || drawing_request(goal) && !is_informational_question(goal);
    !drew && !asks && wanted
}

const NOTHING_DRAWN: &str = "Nothing has been drawn for this request: no draw_strokes, drag or type_text has run, and any draw steps you planned earlier did not execute. Draw it now with draw_strokes on an open canvas (open one first if none is open), then finish. If drawing is impossible here, say why.";

const NOTHING_ON_SCREEN: &str = "Nothing has been drawn for this request: annotate_screen has not run. Draw it now with annotate_screen \"items\" over the screen, then finish with the explanation.";

fn nothing_drawn_note(goal: &str) -> &'static str {
    if screen_diagram_request(goal) { NOTHING_ON_SCREEN } else { NOTHING_DRAWN }
}

/// Tools that put marks or words on a canvas, or over the screen for a diagram drawn there.
fn marks_canvas(tool: &str, goal: &str) -> bool {
    matches!(tool, "draw_strokes" | "drag" | "drag_drop" | "type_text" | "clipboard_write" | "clipboard_copy_files")
        || (matches!(tool, "annotate_screen" | "highlight") && screen_diagram_request(goal))
}

/// "Explain it with a diagram" or "draw it on my screen": drawn with `annotate_screen` over the
/// screen, not inside an app. "Explain this diagram" is about one that is already there.
pub(crate) fn screen_diagram_request(goal: &str) -> bool {
    let words: Vec<&str> = goal.split(|c: char| !c.is_alphanumeric()).collect();
    let starts = |prefixes: &[&str]| words.iter().any(|word| has_prefix(word, prefixes));
    let is = |names: &[&str]| words.iter().any(|word| names.iter().any(|name| word.eq_ignore_ascii_case(name)));
    let low = buadive_core::french::fold(&buadive_core::romanian::fold(&goal.to_lowercase()));
    let explains = starts(&["explain", "explic", "expliqu", "הסבר", "תסביר"]);
    let with_diagram = ["with a diagram", "with a flowchart", "as a diagram", "as a flowchart", "using a diagram",
        "avec un schema", "avec un diagramme", "cu o diagrama", "cu o schema", "עם תרשים", "בתרשים"]
        .iter().any(|phrase| low.contains(phrase))
        && (explains || starts(&["show", "teach", "walk", "understand", "montr", "arat", "תראה"]));
    let drawn_over_screen = drawing_request(goal)
        && (explains || is(&["screen"]) || starts(&["overlay", "ecran", "מסך", "המסך"]));
    (with_diagram || drawn_over_screen)
        && !is(&["paint", "mspaint", "excalidraw", "canvas", "whiteboard", "figma", "miro", "tldraw", "blender"])
        && !low.contains("draw.io")
}

#[test]
fn a_diagram_can_be_drawn_over_the_screen() {
    for goal in ["Explain how DNS works with a diagram", "Show me how OAuth works as a flowchart",
        "Draw me a flowchart of this on my screen", "Draw the request flow and explain it",
        "dessine sur l'écran comment ça marche", "תסביר עם תרשים איך זה עובד"] {
        assert!(screen_diagram_request(goal), "{goal}");
        assert!(marks_canvas("annotate_screen", goal), "{goal}");
        assert!(nothing_drawn(goal, "Here is how it works.", false), "{goal}");
    }
    for goal in ["Draw a house in Paint", "Open Excalidraw and draw a diagram that explains DNS", "Draw a cat",
        "Show me where the Save button is", "Explain this diagram", "Show me how to draw a circle",
        "Fix the problem with a diagram in the report"] {
        assert!(!screen_diagram_request(goal), "{goal}");
        assert!(!marks_canvas("annotate_screen", goal), "{goal}");
    }
}

pub(crate) fn drawing_request(goal: &str) -> bool {
    goal.split(|c: char| !c.is_alphanumeric()).any(|word|
        matches!(word.to_ascii_lowercase().as_str(), "draw" | "sketch" | "illustrate" | "drawing")
            || has_prefix(word, &["deseneaz", "desenez", "desena", "schiteaz", "schitez", "picteaz", "pictez",
                "צייר", "ציירי", "תצייר", "לצייר", "שרטט", "תשרטט", "לשרטט"])
            || has_prefix(word, &["dessin", "esquiss", "peins", "peindr"]))
}

/// "Mai încearcă" (try again) or "vreau o casă 3D", which mean the picture while Paint is in front.
fn drawing_follow_up(goal: &str) -> bool {
    goal.split(|c: char| !c.is_alphanumeric()).any(|word|
        has_prefix(word, &["incearc", "vreau", "adaug", "colore", "refa", "corect",
            "נסה", "נסי", "תנסה", "תנסי", "תוסיפ", "תוסיף", "תצבע", "תתקנ", "תתקן"])
            || has_prefix(word, &["reessa", "essaie", "essaye", "veux", "voudr", "ajout", "colorie", "corrig"]))
}

fn has_prefix(word: &str, prefixes: &[&str]) -> bool {
    let word = buadive_core::french::fold(&buadive_core::romanian::fold(&word.to_lowercase()));
    prefixes.iter().any(|p| word.starts_with(p))
}

fn missing_desktop_tools(summary: &str) -> bool {
    let s = summary.to_ascii_lowercase().replace('’', "'");
    !["permission", "denied", "restricted", "blocked", "disabled", "policy", "unauthorized"]
        .iter().any(|reason| s.contains(reason))
        && ["can't control your computer", "cannot control your computer", "can't access your desktop",
            "cannot access your desktop", "don't have access to your computer", "no computer use tools",
            "no computer-use tools", "don't have computer use", "can't interact with your screen",
            "cannot interact with your screen", "can't see your screen", "cannot see your screen"]
            .iter().any(|claim| s.contains(claim))
}

#[test]
fn distinguish_missing_desktop_tools_from_actual_blockers() {
    assert!(missing_desktop_tools("I can’t control your computer from this chat."));
    assert!(missing_desktop_tools("I have no computer-use tools."));
    assert!(!missing_desktop_tools("I cannot see your screen because permission was denied."));
    assert!(!missing_desktop_tools("I cannot access your desktop folder because it is restricted."));
    assert!(!missing_desktop_tools("Opened the app."));
}

fn missing_draw_tool(summary: &str) -> bool {
    let s = summary.to_ascii_lowercase().replace('’', "'");
    ["can't draw", "cannot draw", "unable to draw", "no drawing tool", "can't access the canvas"]
        .iter().any(|phrase| s.contains(phrase))
}

/// Whether a confirmation also says that something went wrong, so it must be shown.
fn mentions_problem(summary: &str) -> bool {
    let low = summary.to_ascii_lowercase().replace('’', "'");
    low.split(|c: char| !c.is_alphanumeric() && c != '\'').any(|word| {
        ["n't", "fail", "error", "permission"].iter().any(|part| word.contains(part))
            || ["not", "no", "cannot", "unable", "missing", "instead", "but", "however", "unconfirmed"].contains(&word)
    })
}

/// Match the normal turn instructions so the first turn can reuse the standby thread.
pub fn standby_system_prompt(cfg: &AppConfig) -> String {
    build_turn_system_prompt(cfg, &cfg.model, cfg.reasoning_effort)
}

fn build_turn_system_prompt(cfg: &AppConfig, model: &str, effort: buadive_core::ReasoningEffort) -> String {
    let base = crate::model_profile::ModelPromptProfile::for_model(&cfg.provider, model, effort)
        .build_system_prompt(crate::prompt::core_system_prompt());
    if cfg.shows_answers_on_screen() {
        base + crate::prompt::ON_SCREEN_ANSWERS
    } else {
        base
    }
}

#[cfg(target_os = "linux")]
fn replenish_stopped_codex(_provider: &buadive_core::ProviderKind, _stopped: bool) -> bool {
    // Free-tier discipline: never pre-warm a replacement session on cancel.
    false
}

fn should_prewarm_standby_session(_turns_in_session: usize, _precompact_trigger_turn: usize) -> bool {
    // Free-tier discipline: never pre-warm background model sessions.
    false
}

fn normalized_draft(text: &str) -> String {
    text.chars().filter(|c| c.is_alphanumeric()).flat_map(char::to_lowercase).collect()
}

fn violates_draft_hold(goal: &str, tool: &str, args: &serde_json::Value) -> bool {
    if !agenda::hold_enter(goal) { return false; }
    match tool {
        "hotkey" | "press" | "key" | "press_key" | "keypress" | "hold_key" =>
            crate::executor::extract_hotkey_string(args).split('+')
                .any(|key| matches!(key.trim().to_ascii_lowercase().as_str(), "enter" | "return")),
        "type_text" | "set_value" => {
            let body = args["text"].as_str().or_else(|| args["value"].as_str()).unwrap_or("");
            args["press_enter"].as_bool() == Some(true)
                || (agenda::is_draft_qualifier(body) && agenda::hold_enter(body)
                    && normalized_draft(goal).contains(&normalized_draft(body)))
        }
        _ => false,
    }
}

#[test]
fn draft_hold_rejects_submit_and_echoed_editor_instructions() {
    let goal = "Review the logs. In the prompt, don't press enter yet.";
    for (tool, args) in [
        ("hotkey", serde_json::json!({"keys":["ctrl","Enter"]})),
        ("type_text", serde_json::json!({"text":"Review the logs","press_enter":true})),
        ("type_text", serde_json::json!({"text":"in the prompt. Don't press enter."})),
    ] {
        assert!(violates_draft_hold(goal, tool, &args));
        assert!(!violates_draft_hold("submit it", tool, &args));
    }
    assert!(!violates_draft_hold(goal, "type_text", &serde_json::json!({"text":"Review the logs."})));
}

fn missing_instruction(summary: &str) -> bool {
    let lower = summary.to_ascii_lowercase().replace('’', "'");
    ["please restate", "don't have enough of your original instruction",
     "don't have the rest of the task", "don't have the original request",
     "couldn't confirm the", "could not confirm the", "didn't take any action"]
        .iter().any(|s| lower.contains(s))
}

/// A screenshot is a request for model input. Holding it through a long watch
/// sends the planner pixels from before the event alongside the post-event DOM.
/// Return control to the planner and drop the whole dependent suffix together.
fn yield_before_blocking_watch(steps: &mut Vec<PlannedStep>) -> bool {
    if let Some(i) = steps.windows(2).position(|w| {
        w[0].tool == "screenshot" && matches!(w[1].tool.as_str(), "wait" | "watch_dom")
            && (w[1].args["until_change"] == true || crate::executor::has_semantic_dom_watch(&w[1].args))
            && w[1].args["ms"].as_u64().unwrap_or(12000) > 1500
    }) {
        steps.truncate(i + 1);
        return true;
    }
    false
}

#[test]
fn never_mix_pre_event_pixels_with_post_event_state() {
    let step = |tool: &str, args| PlannedStep { tool: tool.into(), args };
    let shot = step("screenshot", serde_json::json!({}));
    let gate = step("wait", serde_json::json!({"wait_for_exact":"Ready"}));
    let mut batch = vec![shot.clone(), gate.clone(), step("click", serde_json::json!({"id":"e3"}))];
    assert!(yield_before_blocking_watch(&mut batch));
    assert_eq!(batch.len(), 1);
    assert!(!yield_before_blocking_watch(&mut vec![gate, shot]));
}

fn pending_live_observation(goal: &str, summary: &str) -> bool {
    let goal = format!(" {} ", goal.to_lowercase());
    let summary = summary.to_lowercase().replace('’', "'");
    ["as soon as ", "the moment ", "once ", "when ", "until ", "if "]
        .iter().any(|phrase| goal.contains(&format!(" {phrase}")))
        && ["can't see", "cannot see", "not visible yet", "still waiting", "hasn't appeared",
            "has not appeared", "on standby", "hasn't happened", "has not happened"]
            .iter().any(|phrase| summary.contains(phrase))
        && !["expired", "closed", "ended", "deadline passed", "too late", "permission",
            "sign in", "access denied", "cancelled", "stopped", "?"]
            .iter().any(|phrase| summary.contains(phrase))
}

fn user_requested_reload(goal: &str) -> bool {
    let g = goal.to_ascii_lowercase();
    ["reload", "refresh", "hard refresh", "hard reload", "restart the page", "reset the page", "press f5", "hit f5"]
        .iter()
        .any(|p| g.contains(p))
}

fn is_reload_hotkey_str(keys: &str) -> bool {
    let norm = keys
        .to_ascii_lowercase()
        .split('+')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("+");
    matches!(
        norm.as_str(),
        "f5" | "shift+f5" | "ctrl+r" | "ctrl+f5" | "ctrl+shift+r" | "cmd+r" | "super+r" | "ctrl+alt+r"
    )
}

/// Blocks browser reload/refresh as an automatic recovery action unless explicitly requested by
/// the user. Keeps stateful forms and interactive canvases intact.
fn blocks_automatic_reload(
    goal: &str,
    tool: &str,
    args: &serde_json::Value,
    snap: Option<&UiSnapshot>,
) -> Option<&'static str> {
    if user_requested_reload(goal) {
        return None;
    }
    match tool {
        "hotkey" | "press" | "press_key" | "keypress" | "key" => {
            let keys = args
                .get("keys")
                .or_else(|| args.get("key"))
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if is_reload_hotkey_str(keys) {
                return Some(
                    "[RELOAD BLOCKED]: Browser reload/refresh was blocked because the user did not request it. Keep the current page/session state intact and inspect the live controls instead.",
                );
            }
        }
        "click" => {
            let name = snap
                .and_then(|s| s.find_node(args["id"].as_str(), args["name"].as_str()))
                .map(|n| n.name.as_str())
                .or_else(|| args.get("name").and_then(|v| v.as_str()))
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            if matches!(name.as_str(), "reload" | "reload this page" | "refresh" | "refresh page") {
                return Some(
                    "[RELOAD BLOCKED]: Clicking the browser reload/refresh control was blocked because the user did not request it. Keep the current page/session state intact.",
                );
            }
        }
        _ => {}
    }
    None
}

/// Rejects premature `done!` claims when the summary describes an intermediate, pending, or
/// partial state rather than verified completion against the user's stated constraints.
const READBACK_NOTE: &str = "[READBACK] Verify each requested item independently in its own settings. An enabled parent or different mode is not proof. Read the exact saved option for the item you assumed was set. Never toggle blindly. Repair only confirmed mismatches, and report any uncertainty.";

fn needs_setting_readback(goal: &str, summary: &str) -> bool {
    let g = goal.to_lowercase();
    let s = summary.to_lowercase();
    ["both ", "each ", "every ", "all "].iter().any(|x| g.contains(x))
        && (s.contains("already") || s.contains("not verified") || s.contains("unverified")
            || s.contains("still running") || s.contains("still counting"))
        && ["enabled", "disabled", "checked", "selected", "configured", "turned on", "turned off"]
            .iter().any(|x| s.contains(x))
        && !is_clarification_or_incomplete(summary)
}

#[test]
fn multi_target_settings_require_independent_evidence() {
    assert!(needs_setting_readback("Enable alerts for each folder", "The second was already enabled."));
    assert!(needs_setting_readback("Enable alerts for each folder", "Both enabled. Final activation was not verified."));
    assert!(!needs_setting_readback("Enable alerts for each folder", "Verified both enabled after reopening."));
    assert!(!needs_setting_readback("Enable alerts", "Already enabled."));
    assert!(!needs_setting_readback("Order both products", "Both were already delivered."));
}

fn completion_supported(goal: &str, summary: &str) -> bool {
    let normalized = summary.trim().to_ascii_lowercase().replace('’', "'");
    // Honest uncertainty can end a run without retrying a consequential
    // action. It cannot establish that the intended recipient was reached.
    if requests_delivery(goal) && !agenda::hold_enter(goal)
        && normalized.contains("delivery")
        && ["could not be verified", "could not be independently verified", "couldn't verify delivery",
            "unable to confirm delivery", "delivery unconfirmed", "delivery was not verified"]
            .iter().any(|p| normalized.contains(p))
    {
        return false;
    }
    !is_clarification_or_incomplete(summary)
        && !pending_live_observation(goal, summary)
        && unverified_end_state_reason(goal, summary).is_none()
        && !["so i could not verify", "so i couldn't verify", "so i was unable to verify",
             "so i could not complete", "so i couldn't complete"].iter().any(|p| normalized.contains(p))
        // A progress update can precede the actual outcome. Check the final
        // sentence too, without treating an earlier recovered error as failure.
        && !normalized.split(['.', '!', '?', '\n']).map(str::trim).filter(|s| !s.is_empty())
            .any(|sentence| {
                let failure = ["i failed to ", "i couldn't ", "i could not ", "i wasn't able to ",
                    "i was unable to ", "i can't access ", "i cannot access ", "unable to ",
                    "failed:", "deadline passed"].iter().any(|prefix| sentence.starts_with(prefix));
                failure && (normalized.starts_with(sentence)
                    || sentence.contains("so i did not ") || sentence.contains("so i didn't ")
                    || normalized.trim_end_matches(['.', '!', '?']).ends_with(sentence))
            })
}

fn requests_delivery(goal: &str) -> bool {
    goal.to_ascii_lowercase().split_whitespace().any(|word| {
        matches!(word.trim_matches(|c: char| !c.is_alphabetic()), "notify" | "send" | "page" | "contact" | "invite")
    })
}

fn unverified_end_state_reason(goal: &str, summary: &str) -> Option<&'static str> {
    let g = goal.to_ascii_lowercase();
    let s = summary.to_ascii_lowercase().replace('’', "'");

    // Do not block honest failure/blocker reports (do not include "cancelled" here because
    // "cancelled two orders" is an action verb on cancellation tasks).
    if ["could not", "couldn't", "failed", "unable to", "blocked", "timed out", "deadline passed", "stopped"]
        .iter()
        .any(|p| s.contains(p))
    {
        return None;
    }

    // 1. Edited / drafted / filled vs. actually confirmed / submitted.
    let requires_commit = ["submit", "book", "reserve", "confirm", "register", "send", "pay", "place order", "purchase", "save", "schedule"]
        .iter()
        .any(|p| g.contains(p));
    let sounds_only_edited = ["drafted", "edited", "filled out", "filled in", "entered", "selected", "typed", "ready to submit", "ready to send", "ready to confirm", "not yet submitted", "not submitted"]
        .iter()
        .any(|p| s.contains(p));
    let sounds_confirmed = ["confirmed", "submitted", "booked", "reserved", "registered", "sent", "paid", "saved", "scheduled", "receipt", "confirmation"]
        .iter()
        .any(|p| s.contains(p));
    let explicitly_uncommitted = ["not submitted", "not yet submitted", "not confirmed", "not sent",
        "not paid", "not booked", "not yet confirmed", "not yet sent", "not yet saved"]
        .iter().any(|p| s.contains(p));
    if requires_commit && !agenda::hold_enter(goal) && (explicitly_uncommitted || (sounds_only_edited && !sounds_confirmed)) {
        return Some("The goal requires a committed/confirmed result, but your summary only describes an edited or prepared state.");
    }

    // A pre-existing pending entry cannot establish a new delivery. Ask for
    // independent evidence first, without encouraging duplicate sends.
    if requests_delivery(&g) && !agenda::hold_enter(goal)
        && ["already pending", "appears pending", "is pending", "are pending", "request pending", "remains pending"]
            .iter().any(|p| s.contains(p))
        && !["was sent", "i sent", "i paged", "delivered to", "notification sent", "invitation sent"]
            .iter().any(|p| s.contains(p))
    {
        return Some("A pending entry does not establish delivery to the intended recipient. Check the recipient, timestamp and activity log before doing anything else. Do not send twice. If uncertain, report that the action could not be verified.");
    }

    // 2. Pending / queued / processing vs. delivered / completed.
    let sounds_pending = ["still pending", "currently pending", "in progress", "processing", "queued", "awaiting confirmation", "not yet delivered", "not delivered"]
        .iter()
        .any(|p| s.contains(p));
    if sounds_pending {
        return Some("Your summary indicates the state is still pending or in progress rather than visibly completed or delivered.");
    }

    // 3. Partial vs. complete cleanup when user asked to clear/remove/cancel/delete all or multiple.
    let requires_cleanup = ["remove all", "delete all", "cancel all", "clear all", "no remaining", "all remaining", "both ", "every "]
        .iter()
        .any(|p| g.contains(p));
    let negated_remaining = ["zero remaining", "no remaining", "none remaining", "0 remaining", "nothing remaining"]
        .iter()
        .any(|p| s.contains(p));
    let sounds_partial = (!negated_remaining && s.contains("remaining"))
        || ["still left", "partially", "only one", "leftover", "some remain", "still open", "still active"]
            .iter()
            .any(|p| s.contains(p));
    if requires_cleanup && sounds_partial {
        return Some("The goal asks for complete cleanup/multi-item action, but your summary suggests items remain.");
    }

    None
}

#[test]
fn pending_condition_is_distinct_from_a_finished_or_blocked_task() {
    let goal = "Notify me as soon as the light changes";
    assert!(pending_live_observation(goal, "I can’t see the signal yet."));
    assert!(pending_live_observation("When ready, proceed", "Still waiting for readiness."));
    for summary in ["Completed", "Still waiting but the session ended", "I can't see it. Sign in first.",
        "The deadline passed while on standby.", "I can't see it. Which panel?"] {
        assert!(!pending_live_observation(goal, summary));
    }
    assert!(!pending_live_observation("Describe the page", "I can't see the page"));
}

#[test]
fn blocks_unrequested_reload_hotkeys_and_buttons() {
    let mut snap = UiSnapshot::default();
    snap.nodes = vec![buadive_uia::UiNode {
        id: "e1".into(),
        name: "Reload".into(),
        ..Default::default()
    }];
    assert!(blocks_automatic_reload("Play the game", "hotkey", &serde_json::json!({"keys": "Ctrl+R"}), Some(&snap)).is_some());
    assert!(blocks_automatic_reload("Submit the form", "hotkey", &serde_json::json!({"keys": "F5"}), Some(&snap)).is_some());
    assert!(blocks_automatic_reload("Submit the form", "hotkey", &serde_json::json!({"keys": "ctrl+shift+r"}), Some(&snap)).is_some());
    assert!(blocks_automatic_reload("Play the game", "click", &serde_json::json!({"id": "e1"}), Some(&snap)).is_some());
    assert!(blocks_automatic_reload("Play the game", "hotkey", &serde_json::json!({"keys": "left"}), Some(&snap)).is_none());
    // Explicit user request is allowed.
    assert!(blocks_automatic_reload("Refresh the page", "hotkey", &serde_json::json!({"keys": "Ctrl+R"}), Some(&snap)).is_none());
    assert!(blocks_automatic_reload("Please reload this page", "click", &serde_json::json!({"id": "e1"}), Some(&snap)).is_none());
}

#[test]
fn unverified_end_state_distinguishes_edited_pending_and_partial() {
    assert!(!completion_supported("Submit both requests", "Filled in but not submitted."));
    assert!(!completion_supported("Notify the reviewer", "The reviewer is already pending."));
    assert!(!completion_supported("Notify the reviewer", "Reminder logged. Delivery to the reviewer could not be independently verified."));
    assert!(completion_supported("Check delivery status", "Delivery unconfirmed."));
    assert!(completion_supported("Invite Pat", "Invitation sent. Acceptance is pending."));
    assert!(completion_supported("Show pending requests", "One request is pending."));
    assert!(!completion_supported("Open the form", "I couldn’t access the form. No changes made."));
    assert!(!completion_supported("Open the form", "I wasn’t able to find the form."));
    assert!(!completion_supported("Schedule a time", "I haven’t submitted it. I can’t verify the time."));
    assert!(!completion_supported("Pay the bill", "Failed: deadline passed"));
    assert!(!completion_supported("Start when ready", "Standing by. I could not see the signal, so I did not start. The panel was locked."));
    assert!(!completion_supported("Submit both", "First submitted. I couldn't submit the second."));
    assert!(!completion_supported("Register both", "Payment declined, so I could not verify both registrations. Please advise."));
    assert!(completion_supported("Upload the file", "Retried. I could not use drag and drop. Upload confirmed via file picker."));
    assert!(!completion_supported("When ready, send the report", "Still waiting for readiness."));
    assert!(completion_supported("Prepare a draft", "Draft ready, not sent."));
    assert!(completion_supported("Draft a message but don't send it", "Draft ready, not sent."));
    assert!(unverified_end_state_reason("Book a pickup slot and confirm", "I filled in the form and selected a time.").is_some());
    assert!(unverified_end_state_reason("Book a pickup slot and confirm", "Booking confirmed with receipt #123.").is_none());
    assert!(unverified_end_state_reason("Send the message", "Message is still pending confirmation.").is_some());
    assert!(unverified_end_state_reason("Cancel all pending orders", "Cancelled two orders; one order still remaining.").is_some());
    assert!(unverified_end_state_reason("Cancel all pending orders", "All orders cancelled; zero remaining.").is_none());
    assert!(unverified_end_state_reason("Book a slot", "Failed: deadline passed before confirming.").is_none());
}

fn is_clarification_or_incomplete(summary: &str) -> bool {
    let s = summary.trim();
    let low = s.to_ascii_lowercase().replace('’', "'");
    s.ends_with('?')
        || missing_instruction(s)
        || missing_draw_tool(s)
        || low.starts_with("incomplete:")
        || low.contains("is incomplete")
        || low.contains("please specify")
        || low.contains("haven't said what")
        || low.contains("what would you like me to")
        || low.contains("i can't verify")
        || low.contains("i couldn't verify")
        || low.contains("unable to verify")
        || low.contains("cannot verify")
        || low.contains("canvas is blank")
        || low.contains("nothing was drawn")
}

#[cfg(test)]
mod tests {
    #[test]
    fn cancel_paused_task_targets_one_checkpoint_and_rejects_claimed_tasks() {
        let older = super::PausedTaskStatus::new("Same goal");
        let newer = super::PausedTaskStatus::new("Same goal");
        let mut status = super::LiveStatus {
            running: true,
            goal: "Active task".into(),
            status_text: "Active task · 2 paused".into(),
            paused_tasks: vec![newer.clone(), older.clone()],
            ..Default::default()
        };

        assert!(status.cancel_paused_task(older.id));
        assert!(!older.claim(), "a cancelled checkpoint cannot resume");
        assert_eq!(status.paused_tasks.len(), 1);
        assert_eq!(status.paused_tasks[0].id, newer.id);
        assert!(status.running);
        assert_eq!(status.goal, "Active task");
        assert_eq!(status.status_text, "Active task · 1 paused");

        assert!(newer.claim(), "the other checkpoint can still resume");
        assert!(!status.cancel_paused_task(newer.id), "a stale click cannot cancel it");
    }

    #[test]
    fn readiness_and_status_are_distinct() {
        assert!(super::ready_reply(r#"{"done":"READY"}"#));
        assert!(!super::ready_reply(r#"{"tool":"click","args":{}}"#));
        assert!(!super::ready_reply("not ready"));
        assert!(super::model_error("dns error", "Test").contains("Network"));
        assert!(!super::model_error("quota exceeded", "Test").contains("Network"));
        assert!(super::model_error("invalid model", "Test").contains("Settings"));
        assert_eq!(super::public_plan(r#"{"thought":"Choose shapes","steps":["#).as_deref(),Some("Choose shapes"));
        assert!(super::public_plan(r#"{"thought":"Choos"#).is_none());
    }

    #[test]
    fn a_missing_canvas_report_is_not_success() {
        assert!(super::drawing_request("Open paint? And draw a Lamborghini"));
        assert!(!super::drawing_request("Open the drawer"));
        for goal in ["deschide Paint și desenează-mi o casă.", "Desenează o casă 3D în Paint.", "Nu ai desenat o casă 3D, ci una 2D.", "Poți să-mi desenezi un copac?"] {
            assert!(super::drawing_request(goal), "{goal}");
        }
        for goal in ["Închide Paint.", "Salvează desenul", "caută pe YouTube o muzică plăcută."] {
            assert!(!super::drawing_request(goal) && !super::drawing_follow_up(goal), "{goal}");
        }
        for goal in ["Mai încearcă odată.", "Nu, vreau o casă 3D.", "Colorează acoperișul cu roșu"] {
            assert!(super::drawing_follow_up(goal), "{goal}");
        }
        assert!(super::is_clarification_or_incomplete(
            "Paint is open, but I can’t draw on its canvas with the tools available in this session."));
    }

    #[test]
    fn quota_notices_keep_the_reset_time_and_drop_the_upsell() {
        let warning = "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h13m56s.";
        assert_eq!(super::provider_limit(warning, "Antigravity").unwrap(),
            "Antigravity quota reached. Resets in 1h13m56s. Switch providers or retry later.");
        assert!(super::provider_limit("HTTP 429 Too Many Requests", "API").is_some());
        assert!(super::provider_limit("invalid JSON", "API").is_none());
    }

    #[test]
    fn answers_can_be_read_while_they_arrive() {
        let part = super::partial_answer;
        assert_eq!(part(r#"{"done":"Red, gre"#).as_deref(), Some("Red, gre"));
        assert_eq!(part("```json\n{ \"thought\": \"Say \\\"done\\\"\", \"done\" : \"Red").as_deref(), Some("Red"));
        assert_eq!(part(r#"{"done":"Say \"hi\" now"}"#).as_deref(), Some("Say \"hi\" now"));
        // Escapes cut in half.
        assert_eq!(part(r#"{"done":"One line\"#).as_deref(), Some("One line"));
        assert_eq!(part(r#"{"done":"Smile \ud83d\ude"#).as_deref(), Some("Smile "));
        // No answer yet, or a claim about steps that have not run.
        for raw in [r#"{"quiet":true,"done":"Opened GitHub"}"#, "", "{", r#"{"do"#, r#"{"done":"#, r#"{"done":""#, r#"{"done":"..."#, r#"{"thought":"The done"#,
            r#"{"tool":"click","args":{"done":"x"}}"#,
            r#"{"steps":[{"tool":"done","args":{"summary":"Opened it"}}]}"#] {
            assert_eq!(part(raw), None, "{raw}");
        }
        // Every prefix of a full answer only ever adds to what is on screen.
        let full = r#"{"thought":"x","done":"Caf\u00e9 \ud83d\ude00 costs \"5\"\nBye"}"#;
        let mut last = String::new();
        for (i, _) in full.char_indices() {
            if let Some(now) = part(&full[..i]) {
                assert!(now.starts_with(&last), "{last:?} -> {now:?}");
                last = now;
            }
        }
        assert_eq!(last, "Café 😀 costs \"5\"\nBye");

        let mut live = super::LiveStatus { draft_text: last, ..Default::default() };
        live.publish_reply("Done");
        assert!(live.draft_text.is_empty());
    }

    #[test]
    fn confirmations_that_mention_a_problem_are_shown() {
        for text in ["Opened GitHub", "Switched to Notes.", "Opened https://github.com", "Paused the video"] {
            assert!(!super::mentions_problem(text), "{text}");
        }
        for text in ["Opened Chrome, but the page is blank", "Chrome launched, but I can’t confirm the window",
            "Opened Safari instead", "Accessibility permission missing", "Opened it; sign-in failed", "Page not found"] {
            assert!(super::mentions_problem(text), "{text}");
        }
        let mut live = super::LiveStatus { output_quiet: true, ..Default::default() };
        live.publish_reply("42");
        assert!(!live.output_quiet, "a new reply is shown unless marked");
    }

    #[test]
    fn compact_caption_is_short_lived_and_does_not_echo_payloads() {
        let mut live = super::LiveStatus { running: true, ..Default::default() };
        live.begin_tool("type_text", &serde_json::json!({"text":"private input"}));
        assert_eq!(live.compact_tool().unwrap().1, "Typing");
        live.begin_tool("screenshot", &serde_json::Value::Null);
        live.tool_text = "Captured (124ms)".into();
        assert_eq!(live.compact_tool().unwrap().1, "Capturing screen");
        live.activity = super::Activity::Thinking;
        assert!(live.compact_tool().is_some());
        live.tool_caption.as_mut().unwrap().1 -= std::time::Duration::from_secs(1);
        assert!(live.compact_tool().is_none());
        live.running = false;
        assert!(live.compact_tool().is_none());
    }

    #[test]
    fn activity_and_reply_clock_are_independent() {
        let mut live = super::LiveStatus::default();
        live.begin_tool("open_url", &serde_json::Value::Null);
        assert_eq!(live.activity, super::Activity::Acting);
        live.publish_reply("Opened");
        let clock = live.output_clock.clone();
        assert!(chrono::NaiveTime::parse_from_str(&clock, "%H:%M:%S").is_ok());
        live.begin_tool("watch_dom", &serde_json::Value::Null);
        assert_eq!(live.activity, super::Activity::Watching);
        assert_eq!(live.output_clock, clock);
        assert_eq!(live.output_text, "Opened");
        #[cfg(target_os = "linux")]
        {
            for tool in ["hotkey", "press_key", "hold_key", "type_text"] {
                live.begin_tool("click", &serde_json::Value::Null);
                live.begin_tool(tool, &serde_json::json!({"keys":"space"}));
                assert!(live.tool_text.is_empty() && live.action_flash.is_none(), "{tool}");
            }
            for tool in [
                "inspect", "read_page", "screenshot", "snippet", "wait", "watch_dom", "list_windows",
                "list_apps", "list_files", "read_file", "memory_search", "memory_read", "clipboard_read",
            ] {
                live.begin_tool("click", &serde_json::Value::Null);
                assert!(live.action_flash.is_some());
                live.begin_tool(tool, &serde_json::Value::Null);
                assert!(live.tool_text.is_empty() && live.action_flash.is_none(), "{tool}");
                assert!(matches!(live.activity, Activity::Reading | Activity::Watching), "{tool}");
                assert_eq!(live.output_text, "Opened");
            }
        }
        live.begin_tool("screenshot", &serde_json::Value::Null);
        assert_eq!(live.activity, super::Activity::Reading);
    }

    use super::*;

    #[test]
    fn merges_multi_clause_voice_instructions_without_erasing_earlier_clauses() {
        let m1 = merge_voice_clauses("Niko Omilana", "And play his most popular video");
        let m2 = merge_voice_clauses(&m1, "And comment Good video.");
        assert_eq!(m2, "Niko Omilana. And play his most popular video. And comment Good video.");
        assert!(is_explicit_correction("Actually open Spotify instead"));
        assert!(!is_explicit_correction("And play his most popular video"));
    }

    #[test]
    fn join_voice_noun_phrase_across_silence() {
        assert_eq!(super::merge_voice_clauses("Can you draw a", "car like a Lamborghini"), "Can you draw a car like a Lamborghini");
    }

    #[test]
    fn unchanged_speech_seals_only_its_own_partial_without_replacing_the_goal() {
        let mut input = SteerEvent::voice_partial("Draw a house. And add a window", "And add a window", 7)
            .in_session(4).in_utterance(2).with_revision(3);
        let end = SteerEvent::utterance_end("And add a window", 4, 4)
            .in_session(4).in_utterance(2);
        for stale in [
            end.clone().in_utterance(1),
            end.clone().in_session(5).in_utterance(2),
            end.clone().with_revision(1),
        ] {
            assert!(consume_unchanged_end(&mut input, &stale));
            assert!(!input.is_final);
        }
        let updated = SteerEvent::voice_final("And add a window upstairs", 5)
            .in_session(4).in_utterance(2).with_revision(4);
        assert!(!consume_unchanged_end(&mut input, &updated));
        assert!(!input.is_final);
        assert!(consume_unchanged_end(&mut input, &end));
        assert!(input.is_final);
        assert_eq!(input.revision, 4);
        assert_eq!(input.text, "Draw a house. And add a window");
        assert!(consume_unchanged_end(&mut input, &end));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn immediate_correction_keeps_the_goal_and_updates_only_the_new_clause() {
        let mut input = SteerEvent::voice_final("Draw a house", 3).in_session(1).in_utterance(1);
        let mut prefix = String::new();
        let part = SteerEvent::voice_partial("Actually, make it", "make it", 3).in_session(1).in_utterance(2);
        apply_cumulative_voice_update(&mut input, &mut prefix, &part);
        let end = SteerEvent::voice_final("Actually, make it red", 4).in_session(1).in_utterance(2);
        apply_cumulative_voice_update(&mut input, &mut prefix, &end);
        assert_eq!(input.text, "Draw a house. Actually, make it red");
    }

    #[test]
    fn editor_location_and_hold_extend_the_dictation() {
        let mut goal = SteerEvent::voice_final("Tell it to review my logs.", 6).in_session(4).in_utterance(1);
        let first = SteerEvent::voice_partial("in the prompt.", "in the prompt.", 3).in_session(4).in_utterance(2);
        let last = SteerEvent::voice_final("In the prompt, don't press enter yet.", 7).in_session(4).in_utterance(2);
        let mut prefix = String::new();
        assert!(agenda::revises_plan(&goal, &last));
        for e in [first, last] {
            assert!(agenda::route(&goal, &e).is_none());
            apply_cumulative_voice_update(&mut goal, &mut prefix, &e);
        }
        assert_eq!(goal.text, "Tell it to review my logs. In the prompt, don't press enter yet.");
    }

    #[test]
    fn revised_pivot_does_not_restart_every_partial() {
        let mut goal = SteerEvent::voice_partial("uh, copy all of See more.", "", 6).in_session(1).in_utterance(9);
        let mut prefix = String::new();
        for tail in ["uh, copy all of model", "uh, copy all of the model names and go back"] {
            let e = SteerEvent::voice_partial(format!("Or, you know what, {tail}"), "", 8).in_session(1).in_utterance(9);
            assert!(agenda::route(&goal, &e).is_none());
            apply_cumulative_voice_update(&mut goal, &mut prefix, &e);
            assert_eq!(goal.text, tail);
        }
    }

    #[test]
    fn typed_refinement_preserves_the_voice_goal() {
        let mut input = SteerEvent::voice_final("Draw a house", 3).in_session(1);
        let edit = SteerEvent::text_final("make it red", 3).in_session(2);
        apply_cumulative_voice_update(&mut input, &mut String::new(), &edit);
        assert_eq!(input.text, "Draw a house. make it red");
    }

    #[test]
    fn multi_clause_streaming_partials_never_erase_earlier_clause() {
        let mut input = SteerEvent::voice_final("Open Google Docs.", 3)
            .in_session(10)
            .in_utterance(1);
        let mut prefix = String::new();

        let p1 = SteerEvent::voice_partial("and type heading", "and type heading", 3)
            .in_session(10)
            .in_utterance(2);
        apply_cumulative_voice_update(&mut input, &mut prefix, &p1);
        assert_eq!(input.text, "Open Google Docs. and type heading");

        // Second partial of utterance #2 must KEEP "Open Google Docs." intact!
        let p2 = SteerEvent::voice_partial("and type heading one what's up", "one what's up", 6)
            .in_session(10)
            .in_utterance(2);
        apply_cumulative_voice_update(&mut input, &mut prefix, &p2);
        assert_eq!(input.text, "Open Google Docs. and type heading one what's up");

        // Explicit correction replaces cleanly
        let corr = SteerEvent::voice_final("Actually open YouTube instead.", 4)
            .in_session(10)
            .in_utterance(3);
        apply_cumulative_voice_update(&mut input, &mut prefix, &corr);
        assert_eq!(input.text, "Actually open YouTube instead.");
        assert!(prefix.is_empty());
    }

    #[test]
    fn flags_clarification_questions_as_not_completed() {
        assert!(is_clarification_or_incomplete("Your request ('Send') is incomplete — please specify who to send to."));
        assert!(is_clarification_or_incomplete("What would you like me to write?"));
        assert!(is_clarification_or_incomplete("I don’t have the rest of the task you want me to continue."));
        assert!(is_clarification_or_incomplete("Please restate just that action."));
        assert!(!is_clarification_or_incomplete("Typed and sent 'Who is this?' in WhatsApp."));
    }

    #[test]
    fn attaches_canvas_auto_vision_for_excalidraw_even_with_many_toolbar_nodes() {
        use buadive_uia::{UiNode, WindowInfo};
        let mut snap = UiSnapshot::default();
        snap.window = WindowInfo {
            title: "Main: Excalidraw Whiteboard".into(),
            process_name: "Dia.exe".into(),
            ..Default::default()
        };
        for i in 0..30 {
            snap.nodes.push(UiNode {
                id: format!("e{i}"),
                role: "btn".into(),
                name: format!("Tool {i}"),
                automation_id: String::new(),
                value: None,
                state: None,
                rect: buadive_uia::Rect::default(),
                actions: vec![buadive_uia::UiAction::Invoke],
                has_focus: false,
                is_enabled: true,
                runtime_id: Vec::new(),
                ..Default::default()
            });
        }
        assert!(needs_canvas_vision(&snap, "Draw a circle", 1));
        assert!(needs_canvas_vision(&snap, "Color it green", 2));

        snap.window.title = "Main: LinkedIn Feed".into();
        assert!(!needs_canvas_vision(&snap, "Scroll down", 1));
        assert!(needs_canvas_vision(&snap, "Highlight the setup.exe file", 1));
    }

    #[test]
    fn computes_exact_ms_paint_palette_swatch_coordinates() {
        use buadive_uia::{Rect, UiNode};
        let node = |name: &str, cx: i32, cy: i32| UiNode {
            id: "e1".into(),
            role: "rad".into(),
            name: name.into(),
            automation_id: String::new(),
            value: None,
            state: None,
            rect: Rect { left: cx - 20, top: cy - 20, right: cx + 20, bottom: cy + 20 },
            actions: vec![],
            has_focus: false,
            is_enabled: true,
            runtime_id: Vec::new(),
            ..Default::default()
        };
        let mut snap = UiSnapshot::default();
        snap.nodes.push(node("Color 1: Black", 1742, 381));
        snap.nodes.push(node("Color 2: White", 1742, 457));
        snap.nodes.push(node("Edit colors", 2326, 419));

        let hint = paint_palette_hint(&snap).unwrap();
        assert!(hint.contains("DarkRed(1907,376)"), "hint={hint}");
        assert!(hint.contains("Brown(1907,419)"), "hint={hint}");
        assert!(hint.contains("Cream(2052,419)"), "hint={hint}");
        assert!(hint.contains("SkyBlue(2150,419)"), "hint={hint}");
    }

    #[test]
    fn requires_visual_verify_for_drawing_and_canvas_creation_batches_only() {
        let step = |tool: &str| PlannedStep {
            tool: tool.into(),
            args: serde_json::json!({}),
        };

        // Any draw_strokes batch (even with trailing done!) MUST trigger visual verification
        assert!(is_visual_creation_batch(
            &[step("click"), step("draw_strokes"), step("click"), step("done")],
            true,
            "Make a 3D house colored",
        ));
        assert!(is_visual_creation_batch(
            &[step("draw_strokes"), step("done")],
            false,
            "Sketch a star",
        ));

        // Canvas drag or multi-step Blender hotkey creation triggers visual verify
        assert!(is_visual_creation_batch(
            &[step("drag"), step("done")],
            true,
            "Draw a box",
        ));
        assert!(is_visual_creation_batch(
            &[step("hotkey"), step("hotkey"), step("hotkey"), step("done")],
            true,
            "Build a 3D house mesh in Blender",
        ));

        // Non-creation 1-step canvas actions and non-canvas apps stay 0ms overhead!
        assert!(!is_visual_creation_batch(
            &[step("hotkey"), step("done")],
            true,
            "Undo in Paint",
        ));
        assert!(!is_visual_creation_batch(
            &[step("click"), step("type_text"), step("done")],
            false,
            "Search LinkedIn",
        ));
    }

    #[test]
    fn detects_continuous_until_stop_conversation_goals() {
        assert!(is_continuous_until_stop_goal(
            "Text my friend Ali and hold a convo with him until I say stop"
        ));
        assert!(is_continuous_until_stop_goal("Keep replying to him until I stop"));
        assert!(is_continuous_until_stop_goal("Keep playing Krillion until I say stop"));
        assert!(!is_continuous_until_stop_goal("Text Ali hey what's up"));
        assert!(is_placeholder_done("..."));
        assert!(is_placeholder_done("…"));
        assert!(is_placeholder_done(""));
        assert!(!is_placeholder_done("Opened Downloads."));
    }

    #[test]
    fn watermarked_precompaction_preserves_inflight_delta_and_skips_short_runs() {
        let turn = |g: &str, s: &str| SessionTurn {
            goal: g.into(),
            summary: s.into(),
        };

        // Short 1-turn run pays zero background compaction overhead
        assert!(build_precompaction_input(
            None,
            &[turn("Open WhatsApp", "Opened WhatsApp")],
            1,
            &["open_url: WhatsApp".into()],
            1,
            "Open WhatsApp",
        )
        .is_none());

        // Long session builds compact digest across turns + actions
        let history = vec![
            turn("Open WhatsApp", "Opened WhatsApp Web tab"),
            turn("Message Saim", "Sent 'meeting at 8pm' to Saim"),
            turn("Open YouTube", "Playing Lofi Girl"),
            turn("Open Excalidraw", "Drew architecture boxes"),
        ];
        let actions = vec![
            "open_url: WhatsApp".into(),
            "type_text: meeting at 8pm".into(),
            "open_url: YouTube".into(),
            "draw_strokes: 2 boxes".into(),
        ];
        let digest = build_precompaction_input(None, &history, 4, &actions, 4, "Color boxes").unwrap();
        assert!(digest.contains("Message Saim"));
        assert!(digest.contains("meeting at 8pm"));

        // Suppose background compaction captured turns 1..2 (actions 1..2), while turns 3..4 ran concurrently!
        let compacted = CompactedMemory {
            summary: "- Opened WhatsApp Web and told Saim 'meeting at 8pm'".into(),
            covered_turns: 2,
            covered_actions: 2,
            elapsed_ms: 950,
            watermark_intent_generation: 0,
        };
        let rendered = format_session_memory_block(Some(&compacted), &history, 4, &actions, 4, true);
        assert!(rendered.contains("[PRE-COMPACTED SESSION SUMMARY (through turn 2)]"));
        assert!(rendered.contains("meeting at 8pm"));
        assert!(rendered.contains("[RECENT TURNS SINCE COMPACTION]"));
        assert!(rendered.contains("3. User: \"Open YouTube\""));
        assert!(rendered.contains("4. User: \"Open Excalidraw\""));
        // Turns 1..2 MUST NOT be duplicated verbatim after the summary
        assert!(!rendered.contains("1. User: \"Open WhatsApp\""));
        assert!(rendered.contains("draw_strokes: 2 boxes"));
        assert!(!rendered.contains("open_url: WhatsApp"));
    }

    #[test]
    fn computes_dynamic_chess_blender_and_excalidraw_layout_hints() {
        use buadive_uia::{Rect, UiNode, WindowInfo};

        // 1. Chess.com 1088x1088 square board
        let mut chess = UiSnapshot::default();
        chess.window = WindowInfo {
            title: "Main: Play Chess Online - Chess.com".into(),
            process_name: "Dia.exe".into(),
            ..Default::default()
        };
        chess.nodes.push(UiNode {
            id: "e16".into(),
            role: "doc".into(),
            name: "Chess.com".into(),
            automation_id: String::new(),
            value: Some("https://www.chess.com/play/computer".into()),
            state: None,
            rect: Rect { left: 470, top: 90, right: 3052, bottom: 1804 },
            actions: vec![],
            has_focus: false,
            is_enabled: true,
            runtime_id: vec![],
            ..Default::default()
        });
        chess.nodes.push(UiNode {
            id: "e20".into(),
            role: "img".into(),
            name: String::new(),
            automation_id: String::new(),
            value: None,
            state: None,
            rect: Rect { left: 916, top: 222, right: 2004, bottom: 1310 },
            actions: vec![],
            has_focus: false,
            is_enabled: true,
            runtime_id: vec![],
            ..Default::default()
        });
        let ch = chess_board_hint(&chess).unwrap();
        assert!(ch.contains("a=984"), "ch={ch}");
        assert!(ch.contains("e=1528"), "ch={ch}");
        assert!(ch.contains("2=1106"), "ch={ch}");
        assert!(ch.contains("4=834"), "ch={ch}");

        // 2. Blender workspace coords
        let mut bl = UiSnapshot::default();
        bl.window = WindowInfo {
            title: "Blender 5.3.1".into(),
            process_name: "blender.exe".into(),
            rect: Rect { left: 0, top: 0, right: 3000, bottom: 1800 },
            ..Default::default()
        };
        let bh = blender_workspace_hint(&bl).unwrap();
        assert!(bh.contains("3D Viewport=(1260,828)"), "bh={bh}");
        assert!(bh.contains("Scripting Text Editor=(1560,810)"), "bh={bh}");

        // 3. Excalidraw layout coords
        let mut ex = UiSnapshot::default();
        ex.window = WindowInfo {
            title: "Main: Excalidraw Whiteboard".into(),
            process_name: "Dia.exe".into(),
            ..Default::default()
        };
        ex.nodes.push(UiNode {
            id: "e16".into(),
            role: "doc".into(),
            name: "Excalidraw".into(),
            automation_id: String::new(),
            value: Some("https://excalidraw.com/".into()),
            state: None,
            rect: Rect { left: 470, top: 90, right: 3050, bottom: 1800 },
            actions: vec![],
            has_focus: false,
            is_enabled: true,
            runtime_id: vec![],
            ..Default::default()
        });
        let eh = excalidraw_canvas_hint(&ex).unwrap();
        assert!(eh.contains("Left slot="), "eh={eh}");
        assert!(eh.contains("Right slot="), "eh={eh}");
    }

    #[test]
    fn mid_turn_dom_change_never_breaks_chained_or_semantic_waits() {
        let semantic_wait = PlannedStep {
            tool: "wait".into(),
            args: serde_json::json!({"wait_for": "DESCEND ▼|SURFACE ▲", "ms": 7500}),
        };
        let cv_wait = PlannedStep {
            tool: "wait".into(),
            args: serde_json::json!({"until_change": true, "delay_ms": 450, "ms": 3500}),
        };
        // Standalone non-semantic wait at idx 0 converts when DOM already changed mid-turn
        assert!(should_convert_mid_turn_wait(true, 0, &cv_wait));
        assert!(!should_convert_mid_turn_wait(false, 0, &cv_wait));
        // Chained wait at idx > 0 (e.g. click -> click -> wait, or type_text -> wait) NEVER converts!
        assert!(!should_convert_mid_turn_wait(true, 1, &cv_wait));
        assert!(!should_convert_mid_turn_wait(true, 2, &cv_wait));
        // Semantic DOM predicate wait NEVER converts even at idx == 0!
        assert!(!should_convert_mid_turn_wait(true, 0, &semantic_wait));
        assert!(!should_convert_mid_turn_wait(true, 1, &semantic_wait));
    }

    #[test]
    fn chess_live_game_state_detects_turn_and_checkmate() {
        use buadive_uia::{Rect, UiNode};
        let txt = |name: &str| UiNode {
            id: "e1".into(),
            role: "text".into(),
            name: name.into(),
            automation_id: String::new(),
            value: None,
            state: None,
            rect: Rect::default(),
            actions: vec![],
            has_focus: false,
            is_enabled: true,
            runtime_id: vec![],
            ..Default::default()
        };
        let mut snap = UiSnapshot::default();
        assert!(chess_live_game_state(&snap).contains("No readable move list"));
        snap.nodes.push(txt("Starting Position"));
        assert!(chess_live_game_state(&snap).contains("WHITE TO MOVE NOW"));
        snap.nodes.push(txt("1."));
        assert!(chess_live_game_state(&snap).contains("Incomplete row"));
        snap.nodes.clear();

        snap.nodes.extend([txt("1."), txt("e4"), txt("c5"), txt("2."), txt("Bc4")]);
        assert!(chess_live_game_state(&snap).contains("White 'Bc4'"));

        snap.nodes.push(txt("Nc6"));
        let st = chess_live_game_state(&snap);
        assert!(st.contains("WHITE TO MOVE NOW"), "st={st}");
        assert!(st.contains("Nc6"), "st={st}");

        snap.nodes.push(txt("Rematch"));
        assert!(chess_live_game_state(&snap).contains("GAME OVER"));
    }

    #[test]
    fn rejects_premature_chess_done_until_game_over_visible() {
        use buadive_uia::{Rect, UiNode, WindowInfo};
        let mut snap = UiSnapshot::default();
        snap.window = WindowInfo {
            title: "Main: Play Chess Online - Chess.com".into(),
            process_name: "Dia.exe".into(),
            ..Default::default()
        };
        assert!(should_reject_premature_chess_done(
            &snap,
            "Checkmate the bot as fast as you can"
        ));
        assert!(!should_reject_premature_chess_done(&snap, "Open Chess.com"));
        assert!(!should_reject_premature_chess_done(&snap, "Estimate window size"));

        snap.nodes.push(UiNode {
            id: "e50".into(),
            role: "btn".into(),
            name: "Rematch".into(),
            automation_id: String::new(),
            value: None,
            state: None,
            rect: Rect::default(),
            actions: vec![],
            has_focus: false,
            is_enabled: true,
            runtime_id: vec![],
            ..Default::default()
        });
        assert!(!should_reject_premature_chess_done(
            &snap,
            "Checkmate the bot as fast as you can"
        ));
    }
}

fn is_mutating_desktop_tool(tool: &str) -> bool {
    !matches!(
        tool,
        "done"
            | "inspect"
            | "read_page"
            | "screenshot"
            | "snippet"
            | "watch_dom"
            | "wait"
            | "list_windows"
            | "list_files"
            | "list_apps"
            | "read_file"
            | "memory_read"
            | "memory_search"
            | "clipboard_read"
    )
}

fn is_non_nav_interaction_tool(tool: &str) -> bool {
    matches!(
        tool,
        "click"
            | "type_text"
            | "clipboard_write"
            | "clipboard_copy_files"
            | "scroll"
            | "drag"
            | "drag_drop"
            | "draw_strokes"
            | "hotkey"
            | "annotate_screen"
            | "toggle"
            | "select"
            | "expand"
            | "snippet"
    )
}

fn goal_requires_post_nav_action(goal: &str) -> bool {
    let low = goal.trim().to_ascii_lowercase();
    const POST_NAV_NEEDLES: &[&str] = &[
        "write ",
        "type ",
        "bullet",
        "summary",
        "paragraph",
        "essay",
        "draft",
        "paste",
        "dictate",
        "click ",
        "press ",
        "select ",
        "toggle ",
        "scroll ",
        "switch account",
        "sort by",
        "filter ",
        "highlight",
        "annotate",
        "point out",
        "circle ",
        "draw ",
        "sketch",
        "diagram",
        "drag",
        "copy ",
        "download",
        "export ",
        "how many",
        "play ",
        "pause",
        "send ",
        "delete ",
        "rename ",
        "full screen",
        "fullscreen",
        "maximize",
        "minimize",
        "uncheck",
        "crop",
        "control ",
        "ctrl+",
        "ctrl ",
    ];
    POST_NAV_NEEDLES.iter().any(|p| low.contains(p))
}

/// True when a Codex `Effort=Off` (`0`-reasoning-token) turn is complex enough that
/// `Low` reasoning dramatically improves accuracy (multi-step crops/pastes, visual grounding,
/// filter checkboxes, window layout changes, or long multi-clause commands) without adding
/// multi-second latency on simple single-step DOM clicks/scrolls/opens.
pub(crate) fn codex_needs_low_reasoning(goal: &str) -> bool {
    let low = goal.trim().to_ascii_lowercase();
    let wc = low.split_whitespace().count();
    if wc >= 14 {
        return true;
    }
    if [
        "crop", "snippet", "screenshot", "split screen", "uncheck", "highlight", "annotate",
        "diagram", "draw ", "sketch", "full screen", "fullscreen", "maximize", "control shift",
        "ctrl+shift", "individual", "each comment",
    ]
    .iter()
    .any(|kw| low.contains(kw))
    {
        return true;
    }
    wc >= 8 && (low.contains(" and ") || low.contains(" then "))
}

fn describe_blocked_target(
    tool: &str,
    args: &serde_json::Value,
    snap: Option<&UiSnapshot>,
) -> String {
    let id = args.get("id").and_then(|v| v.as_str());
    let name = args.get("name").and_then(|v| v.as_str());
    if let Some(node) = snap.and_then(|s| s.find_node(id, name)) {
        return format!("'{tool}' on \"{}\" ({})", node.name, node.id);
    }
    if let Some(n) = name {
        return format!("'{tool}' on \"{n}\"");
    }
    if let Some(i) = id {
        return format!("'{tool}' on {i}");
    }
    if let (Some(x), Some(y)) = (args.get("x").and_then(|v| v.as_i64()), args.get("y").and_then(|v| v.as_i64())) {
        return format!("'{tool}' at ({x},{y})");
    }
    format!("'{tool}'")
}

fn is_informational_question(goal: &str) -> bool {
    let trimmed = goal.trim().to_ascii_lowercase();
    let mut clean = trimmed.trim_start_matches(|c: char| !c.is_ascii_alphanumeric());
    for filler in ["uh ", "uh, ", "um ", "um, ", "so ", "so, ", "wait ", "wait, ", "hey ", "hey, "] {
        if let Some(rest) = clean.strip_prefix(filler) {
            clean = rest.trim_start();
            break;
        }
    }
    // Only treat as a pure informational question if there is no trailing
    // imperative sentence after `?` (e.g. "What's the price? Copy it.").
    if let Some(q_idx) = clean.find('?') {
        if !clean[q_idx + 1..].trim().is_empty() {
            return false;
        }
    }
    const INFO_PREFIXES: &[&str] = &[
        "what can ",
        "what do ",
        "what does ",
        "what did ",
        "what are ",
        "what is ",
        "what's ",
        "whats ",
        "how can ",
        "how do ",
        "how does ",
        "how did ",
        "why did ",
        "why do ",
        "why does ",
        "why are ",
        "why is ",
        "why would ",
        "why have ",
        "who ",
        "when ",
        "where ",
        "explain ",
        "describe ",
        "tell me what",
        "tell me how",
        "tell me why",
        "can you explain",
        "can you tell me",
        "do you know",
        "are you able to",
    ];
    INFO_PREFIXES.iter().any(|p| clean.starts_with(p))
}

fn should_reject_missing_highlight_done(goal: &str, summary: &str) -> bool {
    if is_clarification_or_incomplete(summary) || is_informational_question(goal) {
        return false;
    }
    let sum_low = summary.to_ascii_lowercase();
    const BLOCKER_WORDS: &[&str] = &[
        "could not", "couldn't", "cannot", "can't", "unable", "blocked", "not found",
        "not visible", "clarify", "permission", "sign in", "log in", "missing",
    ];
    if BLOCKER_WORDS.iter().any(|p| sum_low.contains(p)) {
        return false;
    }
    let low = goal.trim().to_ascii_lowercase();
    ["highlight", "annotate", "point out", "circle the"]
        .iter()
        .any(|p| low.contains(p))
}

fn should_reject_nav_only_done(goal: &str, summary: &str) -> bool {
    if is_clarification_or_incomplete(summary) || is_informational_question(goal) {
        return false;
    }
    let sum_low = summary.to_ascii_lowercase();
    const BLOCKER_WORDS: &[&str] = &[
        "could not", "couldn't", "cannot", "can't", "unable", "blocked", "not found",
        "not visible", "clarify", "permission", "sign in", "log in", "missing",
    ];
    if BLOCKER_WORDS.iter().any(|p| sum_low.contains(p)) {
        return false;
    }
    goal_requires_post_nav_action(goal)
}

/// Strips a premature inline `{"tool":"done"}` at the end of a `steps` batch when:
/// 1. The batch ran an observation tool (`screenshot`/`inspect`/`list_files`/`read_file`/etc.)
///    whose output the model hasn't even seen yet, OR
/// 2. The batch ONLY navigated (`open_url`/`switch_tab`/`open_app`/...) while NO content/UI
///    interaction has run yet and the user's goal explicitly requires post-navigation work!
fn should_strip_premature_batch_done(
    batch_steps: &[PlannedStep],
    goal: &str,
    prior_non_nav_actions: bool,
) -> Option<String> {
    if batch_steps.len() < 2 || batch_steps.last()?.tool != "done" {
        return None;
    }
    let preceding = &batch_steps[..batch_steps.len() - 1];
    let has_observation = preceding.iter().any(|s| {
        matches!(s.tool.as_str(), "screenshot" | "inspect")
    });
    if has_observation {
        return Some(
            "Your batch included an observation tool (screenshot/inspect) before inline done — you must read its output first.".into(),
        );
    }
    let has_nav = preceding.iter().any(|s| {
        matches!(
            s.tool.as_str(),
            "open_url" | "switch_tab" | "open_app" | "open_path" | "window_control" | "focus_window"
        )
    });
    let has_interaction = preceding.iter().any(|s| is_non_nav_interaction_tool(&s.tool));
    if has_nav && !has_interaction && !prior_non_nav_actions && goal_requires_post_nav_action(goal) {
        return Some(
            "Your batch only navigated/opened the page and prematurely appended done before executing the remaining user actions.".into(),
        );
    }
    None
}

/// Detects when a low-reasoning model claims `done` with 0 executed desktop actions
/// despite an explicit imperative desktop-action goal (e.g. "scroll down, click Issues",
/// "draw a house", "type hello and paste screenshot", "calculate 7*8 by clicking buttons").
fn should_reject_unexecuted_done(goal: &str, summary: &str) -> bool {
    if is_clarification_or_incomplete(summary) || is_informational_question(goal) {
        return false;
    }
    let sum_low = summary.to_ascii_lowercase();
    let truthful_blocker = [
        "could not",
        "couldn't",
        "cannot",
        "can't",
        "unable",
        "blocked",
        "not found",
        "not visible",
        "clarify",
        "permission",
        "sign in",
        "log in",
        "missing",
    ];
    if truthful_blocker.iter().any(|p| sum_low.contains(p)) {
        return false;
    }
    let low = goal.to_ascii_lowercase();
    let reply_only_opt_out = [
        "no desktop action",
        "no actions needed",
        "reply only",
        "just reply",
        "just answer",
        "just tell me",
        "what is on",
        "what's on",
        "what is open",
    ];
    if reply_only_opt_out.iter().any(|p| low.contains(p)) {
        return false;
    }
    // Only let "without clicking" / "don't click" opt out when NO other visual/UI action
    // (highlight, annotate, scroll, write, drag, etc.) was requested!
    let click_opt_out = ["without clicking", "do not click", "don't click"];
    let wants_non_click_action = [
        "highlight", "annotate", "point out", "circle", "scroll", "write", "type", "paste",
        "copy", "draw", "drag", "snippet", "screenshot",
    ]
    .iter()
    .any(|v| low.contains(v));
    if !wants_non_click_action && click_opt_out.iter().any(|p| low.contains(p)) {
        return false;
    }
    const ACTION_VERBS: &[&str] = &[
        "scroll",
        "click",
        "press",
        "type",
        "write",
        "paste",
        "copy",
        "draw",
        "sketch",
        "fill",
        "toggle",
        "select",
        "drag",
        "snippet",
        "screenshot",
        "annotate",
        "highlight",
        "clear",
        "delete",
        "submit",
        "calculate",
        "multiply",
        "divide",
        "subtract",
        "maximize",
        "minimize",
        "restore",
        "fullscreen",
        "uncheck",
        "crop",
        "close",
        "retry",
    ];
    let tokens: Vec<&str> = low
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|t| !t.is_empty())
        .collect();
    for (i, &tok) in tokens.iter().enumerate() {
        if ACTION_VERBS.contains(&tok) {
            return true;
        }
        if tok == "paint" {
            let prev = i.checked_sub(1).and_then(|j| tokens.get(j).copied()).unwrap_or("");
            if !matches!(prev, "open" | "launch" | "start" | "close" | "focus" | "ms" | "microsoft" | "in") {
                return true;
            }
        }
    }
    false
}

/// Detects when the model claims a requested document, link, file, or control is absent
/// from the screen so we can auto-verify once with a fast 360p SoM screenshot + 160-node DOM.
fn should_visually_verify_missing_claim(summary: &str) -> bool {
    let low = summary.to_ascii_lowercase();
    [
        "not on the screen",
        "not on screen",
        "not visible",
        "not found",
        "cannot find",
        "can't find",
        "couldn't find",
        "could not find",
        "cannot see",
        "can't see",
        "don't see",
        "do not see",
        "not present",
        "not shown",
        "not listed",
        "no documents",
        "no files",
        "no download",
        "isn't on screen",
        "aren't on screen",
        "are not on screen",
        "isn't visible",
        "aren't visible",
    ]
    .iter()
    .any(|p| low.contains(p))
}

fn retry_network_turn(diag: &FailureDiagnosis, attempts: u8, dispatched: bool) -> bool {
    use FailureDiagnosis::*;
    !dispatched && attempts < 3 && matches!(diag, Offline | WeakInternet | ProviderTimeout | TransportError)
}

#[test]
fn strips_premature_inline_done_after_navigation_or_observation() {
    let mk = |tool: &str, args: serde_json::Value| PlannedStep {
        tool: tool.into(),
        args,
    };
    // Demo 4 failure: open_url("docs.new") + done when user asked to write 3 bullets!
    assert!(should_strip_premature_batch_done(
        &[
            mk("open_url", serde_json::json!({"url": "https://docs.new"})),
            mk("done", serde_json::json!({"summary": "Opened doc and wrote bullets."})),
        ],
        "Open a new Google Doc (docs.new) and write a 3-bullet summary of BUA Dive.",
        false
    ).is_some());

    // Demo 2 failure: switch_tab("YouTube") + done when user asked to click avatar & scroll!
    assert!(should_strip_premature_batch_done(
        &[
            mk("switch_tab", serde_json::json!({"target": "YouTube"})),
            mk("done", serde_json::json!({"summary": "Scrolled accounts list."})),
        ],
        "Open YouTube, click my profile avatar, open Switch account, and scroll through the accounts list.",
        false
    ).is_some());

    // Demo 1 waste: observation tool (screenshot/inspect) followed by inline done!
    assert!(should_strip_premature_batch_done(
        &[
            mk("screenshot", serde_json::json!({"resolution": "360p"})),
            mk("done", serde_json::json!({"summary": "Done"})),
        ],
        "Highlight how many stars it has.",
        true
    ).is_some());

    // Legit 1-shot navigation (no post-nav interaction asked): MUST NOT strip!
    assert!(should_strip_premature_batch_done(
        &[
            mk("open_url", serde_json::json!({"url": "https://www.youtube.com/results?search_query=MrBeast"})),
            mk("done", serde_json::json!({"summary": "Searched MrBeast on YouTube."})),
        ],
        "Open YouTube and search MrBeast",
        false
    ).is_none());

    // Legit complete batch with actual typing + done: MUST NOT strip!
    assert!(should_strip_premature_batch_done(
        &[
            mk("clipboard_write", serde_json::json!({"text": "- Fast", "paste": true})),
            mk("done", serde_json::json!({"summary": "Wrote 3 bullets."})),
        ],
        "Open docs.new and write a 3-bullet summary.",
        false
    ).is_none());
}

#[test]
fn rejects_zero_action_hallucinated_done_for_action_goals() {
    assert!(should_reject_unexecuted_done(
        "Open https://github.com/AliSharjeell/BUADive, scroll down 600px, click the Issues tab, then click Code",
        "Scrolled down and back up, opened Issues, then returned to Code."
    ));
    assert!(should_reject_unexecuted_done(
        "Calculate 7 times 8 by clicking buttons in Calculator",
        "The result is 56."
    ));
    assert!(should_reject_unexecuted_done(
        "Open https://github.com/AliSharjeell/BUADive and highlight its star count on screen without clicking the Star button.",
        "annotated"
    ));
    assert!(!should_reject_unexecuted_done(
        "Reply with a short greeting only, no desktop actions needed",
        "Hello!"
    ));
    assert!(!should_reject_unexecuted_done(
        "What's on screen right now?",
        "GitHub is open."
    ));
    assert!(!should_reject_unexecuted_done(
        "Open Paint",
        "Opened Paint."
    ));
    assert!(!should_reject_unexecuted_done(
        "Click the missing button",
        "Could not find that button; please clarify."
    ));
}

#[test]
fn network_retries_are_bounded_and_never_replay_actions() {
    use FailureDiagnosis::*;
    for reason in [Offline, WeakInternet, ProviderTimeout, TransportError] {
        for attempt in 0..3 {
            assert!(retry_network_turn(&reason, attempt, false));
            assert!(!retry_network_turn(&reason, attempt, true));
        }
        assert!(!retry_network_turn(&reason, 3, false));
    }
    for reason in [InvalidModel, AuthRequired, QuotaExceeded, ProviderSlow] {
        assert!(!retry_network_turn(&reason, 0, false));
    }
}

#[test]
fn spoken_object_completes_a_paused_drawing() {
    assert_eq!(merge_voice_clauses("Draw me a...", "Two-story house."), "Draw me a Two-story house.");
}

fn panel_clock_ms() -> u64 {
    static START: std::sync::OnceLock<Instant> = std::sync::OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_millis() as u64
}

// All three dispatch paths require motion inside the requested region.
fn track_scroll(
    record: &mut TaskRecord,
    action: &mut crate::executor::ExecutedAction,
    before: Option<&UiSnapshot>,
    args: &serde_json::Value,
    generation: u64,
) {
    use crate::verify::PanelScrollOutcome;
    if action.tool != "scroll" { return; }
    action.observed_effect = false;
    let (Some(old), Some(new), Some(rect), Some((x,y))) =
        (before, action.new_snapshot.as_ref(), action.scroll_panel_rect, action.scroll_point)
    else {
        record.invalidate_scroll_target();
        action.output.push_str(" [scroll unverified: missing panel evidence]");
        return;
    };
    let direction = args["direction"].as_str().unwrap_or("down");
    let url = new.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.clone());
    let prior = record.active_scroll_target(new.window.hwnd, url.as_deref(), panel_clock_ms(), 30_000)
        .filter(|t| t.rect() == rect && t.last_direction == direction);
    let outcome = crate::verify::verify_panel_scroll(old, new, rect, direction,
        prior.is_some(), prior.map_or(0, |t| t.consecutive_unchanged));
    match outcome {
        PanelScrollOutcome::Moved { after_rows, .. } if !action.aborted_by_user => {
            action.observed_effect = true;
            action.output.push_str(" [verified row movement]");
            record.record_verified_scroll(crate::task_record::VerifiedScrollTarget {
                hwnd:new.window.hwnd, document_url:url, left:rect.left, top:rect.top,
                right:rect.right, bottom:rect.bottom, point_x:x, point_y:y,
                last_direction:direction.to_string(), visible_rows:after_rows, opener_name:None,
                generation, verified_at_ms:panel_clock_ms(), consecutive_unchanged:0,
            });
        }
        PanelScrollOutcome::AtBoundary { .. } => {
            action.output.push_str(" [unchanged at probable boundary, do not repeat]");
        }
        _ => {
            // Virtualized Electron/web views (e.g. T3 Code Conversation, Google Docs, PDFs) often
            // omit per-line UIA rows inside the scrollable pane even though pixels visibly scrolled.
            // Accept strong CV tile movement (>=8/48 tiles, well above 1-3 tile tooltips/clocks)
            // as verified visual scroll so local scroll commands finish cleanly in 0 cloud calls!
            if !action.aborted_by_user
                && action.cv_checked
                && parse_cv_changed_tiles(&action.output).is_some_and(|tiles| tiles >= 8)
            {
                action.observed_effect = true;
                action.output.push_str(" [verified visual scroll]");
                record.record_verified_scroll(crate::task_record::VerifiedScrollTarget {
                    hwnd: new.window.hwnd,
                    document_url: url,
                    left: rect.left,
                    top: rect.top,
                    right: rect.right,
                    bottom: rect.bottom,
                    point_x: x,
                    point_y: y,
                    last_direction: direction.to_string(),
                    visible_rows: Vec::new(),
                    opener_name: None,
                    generation,
                    verified_at_ms: panel_clock_ms(),
                    consecutive_unchanged: 0,
                });
            } else {
                if prior.is_some() {
                    if let Some(t) = record.verified_scroll.as_mut() { t.consecutive_unchanged += 1; }
                } else { record.invalidate_scroll_target(); }
                action.output.push_str(" [movement unconfirmed. Check the panel before repeating.]");
            }
        }
    }
}

/// Extracts changed tile count `N` from `[CV: screen changed (N/48 tiles, ...)]`.
fn parse_cv_changed_tiles(output: &str) -> Option<usize> {
    let marker = "[CV: screen changed (";
    let start = output.find(marker)? + marker.len();
    let rest = &output[start..];
    let slash = rest.find('/')?;
    rest[..slash].trim().parse::<usize>().ok()
}

/// Limit the optimization to an explicitly planned image after bare keys.
/// A shortcut, target, expectation, explicit wait, or saved capture needs
/// the normal barriers even if adjacent keys happen to be directional.
fn keys_then_frame(steps: &[PlannedStep]) -> bool {
    let Some((frame, keys)) = steps.split_last() else { return false; };
    if keys.is_empty() || frame.tool != "screenshot"
        || frame.args.get("save_path").is_some()
        || frame.args["copy_to_clipboard"].as_bool() == Some(true)
        || !crate::plan_guard::StepExpectation::from_step(frame).is_empty()
    {
        return false;
    }
    keys.iter().all(|step| {
        if !matches!(step.tool.as_str(), "hotkey" | "press" | "press_key" | "keypress" | "key")
            || !step.args.as_object().is_some_and(|args| args.len() == 1)
        {
            return false;
        }
        let key = crate::executor::extract_hotkey_string(&step.args).to_ascii_lowercase();
        matches!(key.as_str(), "left" | "right" | "up" | "down" | "space"
            | "arrowleft" | "arrowright" | "arrowup" | "arrowdown")
            || (key.len() == 1 && key.as_bytes()[0].is_ascii_alphanumeric())
    })
}

#[test]
fn keyboard_observation_requires_plain_keys_and_a_fresh_frame() {
    let action = |tool: &str, args| PlannedStep { tool: tool.to_string(), args };
    let key = |k| action("hotkey", serde_json::json!({"keys":k}));
    let frame = || action("screenshot", serde_json::json!({"resolution":"360p"}));
    assert!(keys_then_frame(&[key("Left"), key("left"), key("z"), key("space"), frame()]));
    assert!(keys_then_frame(&[action("press", serde_json::json!({"key":"up"})), frame()]));
    assert!(keys_then_frame(&[key("ArrowDown"), key("ArrowLeft"), frame()]));
    assert!(!keys_then_frame(&[frame()]));
    assert!(!keys_then_frame(&[key("down"), key("right")]));
    for k in ["ctrl+w", "alt+tab", "tab", "delete", "enter", "esc", ""] {
        assert!(!keys_then_frame(&[key(k), frame()]));
    }
    for step in [
        action("hotkey", serde_json::json!({"keys":"left","expect_text":"Ready"})),
        action("hotkey", serde_json::json!({"keys":"left","x":400,"y":500})),
        action("wait", serde_json::json!({"ms":50})),
        action("type_text", serde_json::json!({"text":"x"})),
    ] {
        assert!(!keys_then_frame(&[key("right"), step, frame()]));
    }
    assert!(!keys_then_frame(&[key("left"), action("screenshot", serde_json::json!({"copy_to_clipboard":true}))]));
}

/// The most drawing steps that may run while one reply is still arriving.
const MAX_PAINT_CHAIN: usize = 64;

/// A drawing step safe to run before the whole plan has arrived: strokes that stay on
/// the paper (the rest are refitted with the full plan), or a plain click or drag inside
/// the Paint window.
fn plain_paint_step(step: &PlannedStep, window: buadive_uia::Rect, paper: Option<[i32; 4]>) -> bool {
    let point = |x: &str, y: &str| {
        let get = |k: &str| step.args.get(k).and_then(|v| v.as_i64()).and_then(|v| i32::try_from(v).ok());
        get(x).zip(get(y))
    };
    let inside = |p: Option<(i32, i32)>| p.is_some_and(|(x, y)| window.contains_point(x, y));
    let flag = |k: &str| step.args.get(k).and_then(|v| v.as_bool()).unwrap_or(false);
    match step.tool.as_str() {
        "draw_strokes" => paper.is_none_or(|bounds| {
            let mut fitted = step.args.clone();
            crate::executor::fit_paper(&mut fitted, bounds);
            fitted == step.args
        }),
        "drag" => inside(point("from_x", "from_y")) && inside(point("to_x", "to_y")),
        "click" => {
            !flag("double") && !flag("right")
                && (step.args.get("name").is_some() || inside(point("x", "y")))
        }
        _ => false,
    }
}

#[test]
fn paint_steps_that_may_run_while_streaming() {
    let step = |tool: &str, args| PlannedStep { tool: tool.into(), args };
    let window = buadive_uia::Rect { left: 0, top: 0, right: 1000, bottom: 800 };
    let paper = Some([100, 200, 900, 700]);
    let ok = |s: PlannedStep| plain_paint_step(&s, window, paper);
    assert!(ok(step("click", serde_json::json!({"name":"Pencil"}))));
    assert!(ok(step("click", serde_json::json!({"x":500,"y":400}))));
    assert!(!ok(step("click", serde_json::json!({"x":500,"y":900}))));
    assert!(!ok(step("click", serde_json::json!({"x":500,"y":400,"double":true}))));
    assert!(ok(step("draw_strokes", serde_json::json!({"strokes":[[[200,300],[400,500]]]}))));
    // Off the paper: the full plan refits it.
    assert!(!ok(step("draw_strokes", serde_json::json!({"strokes":[[[0,0],[950,750]]]}))));
    assert!(!ok(step("hotkey", serde_json::json!({"keys":"ctrl+a"}))));
}

fn needs_input_settle(static_canvas: bool, tool: &str) -> bool {
    !(static_canvas && matches!(tool, "drag" | "draw_strokes"))
}

#[test]
fn canvas_strokes_skip_only_redundant_settles() {
    assert!(!needs_input_settle(true, "drag"));
    assert!(!needs_input_settle(true, "draw_strokes"));
    assert!(needs_input_settle(true, "hotkey"));
    assert!(needs_input_settle(false, "drag"));
    assert!(needs_input_settle(true, "click"));
}

fn should_retarget_scroll(
    before: Option<&UiSnapshot>,
    after: Option<&UiSnapshot>,
    point: Option<(i32, i32)>,
    region: Option<buadive_uia::Rect>,
) -> bool {
    let (Some(old), Some(new), Some((x,y)), Some(previous)) = (before,after,point,region) else { return false };
    let url = |snap: &UiSnapshot| snap.nodes.iter().find(|n| n.role == "doc").and_then(|n| n.value.clone());
    if old.window.hwnd != new.window.hwnd || url(old) != url(new) { return false; }
    let Ok((_, _, panel)) = crate::executor::resolve_scroll_target_detailed(new,None,None,None,true,None)
        else { return false };
    if x >= panel.left && x < panel.right && y >= panel.top && y < panel.bottom { return false; }
    let rows = crate::verify::visible_panel_rows(new, panel);
    // Don't repeat after a late animation, while replacing the panel, or at a possible boundary.
    rows.len() >= 2 && rows == crate::verify::visible_panel_rows(old, panel)
        && crate::verify::visible_panel_rows(old, previous) == crate::verify::visible_panel_rows(new, previous)
}

#[test]
fn only_retarget_a_stationary_popup_after_a_miss_outside_it() {
    use crate::fixture::{Dive4Fixture, FixtureScene};
    let scene = Dive4Fixture::new(FixtureScene::SwitcherPopupOpen { mirrored:false }).snapshot();
    let retry = |pt| should_retarget_scroll(Some(&scene),Some(&scene),Some(pt),Some(scene.window.rect));
    assert!(retry((700,450)));
    assert!(!retry((1550,350)));
    let mut next = scene.clone();
    next.window.hwnd += 1;
    assert!(!should_retarget_scroll(Some(&scene),Some(&next),Some((700,450)),Some(scene.window.rect)));
}

#[derive(Default)]
struct LastObservation {
    seq: u64,
    latest: Option<(Instant, crate::verify::ActionObservationTag)>,
}

impl LastObservation {
    fn note(&mut self, action: &crate::executor::ExecutedAction, args: &serde_json::Value) {
        if !is_mutating_desktop_tool(&action.tool) || action.aborted_by_user { return; }
        self.seq += 1;
        let expected = match action.tool.as_str() {
            "scroll" => "panel rows move",
            "toggle" => "requested state",
            "open_url" | "switch_tab" => "destination document",
            "type_text" => "editor content changes",
            "click" => "target reacts",
            _ => "visible effect",
        };
        let tag = crate::verify::ActionObservationTag {
            action_id:self.seq, tool:action.tool.clone(),
            target:args.get("name").or_else(|| args.get("id")).and_then(|v| v.as_str())
                .unwrap_or("").chars().take(64).collect(),
            dt_ms:action.duration_ms.saturating_sub(action.dispatched_at_offset_ms),
            expected:expected.into(),
            state:if action.observed_effect { VerificationState::Verified } else { VerificationState::Checking },
        };
        self.latest = Some((Instant::now(),tag));
    }

    fn for_prompt(&self) -> Option<String> {
        let (observed,tag) = self.latest.as_ref()?;
        let mut tag = tag.clone();
        tag.dt_ms = tag.dt_ms.saturating_add(observed.elapsed().as_millis() as u64);
        Some(tag.format_prompt_tag())
    }
}

#[derive(Default)]
struct ViewBaseline {
    delivered: Option<(String, buadive_cursor::cv_watch::LumaFrame)>,
    queued: Option<(String, buadive_cursor::cv_watch::LumaFrame)>,
}

impl ViewBaseline {
    fn clear(&mut self) {
        self.delivered = None;
        self.queued = None;
    }

    fn queue(&mut self, view: Option<(String, buadive_cursor::cv_watch::LumaFrame)>) {
        if view.is_some() {
            self.queued = view;
        }
    }

    fn take_for_turn(
        &mut self,
        reset_session: bool,
    ) -> Option<(String, buadive_cursor::cv_watch::LumaFrame)> {
        if reset_session {
            self.delivered = None;
        }
        self.queued.take()
    }

    fn commit_delivered(&mut self, sent: Option<(String, buadive_cursor::cv_watch::LumaFrame)>) {
        if sent.is_some() {
            self.delivered = sent;
        }
    }

    fn delivered(&self) -> Option<&(String, buadive_cursor::cv_watch::LumaFrame)> {
        self.delivered.as_ref()
    }
}

#[test]
fn view_baseline_survives_intervening_turns_and_ignores_failed_delivery() {
    use buadive_cursor::cv_watch::{LumaFrame, CV_H, CV_W};
    let frame = || LumaFrame::from_luma(7, (0, 0, 1280, 720), vec![12; CV_W * CV_H]);
    let mut vb = ViewBaseline::default();
    vb.queue(Some(("k1".into(), frame())));
    // Failed turn drops requested_view without promoting delivered baseline!
    let _failed = vb.take_for_turn(false);
    assert!(vb.delivered().is_none());

    // Successful delivery promotes baseline and survives an intervening non-screenshot turn!
    vb.queue(Some(("k1".into(), frame())));
    let sent = vb.take_for_turn(false);
    vb.commit_delivered(sent);
    assert_eq!(vb.delivered().map(|(k, _)| k.as_str()), Some("k1"));

    let intervening = vb.take_for_turn(false);
    assert!(intervening.is_none());
    vb.commit_delivered(intervening);
    assert_eq!(vb.delivered().map(|(k, _)| k.as_str()), Some("k1"));

    // Session reset clears prior delivered baseline.
    let _ = vb.take_for_turn(true);
    assert!(vb.delivered().is_none());
}

#[cfg(target_os = "linux")]
#[test]
fn only_stopped_codex_needs_an_early_standby() {
    use buadive_core::ProviderKind;
    assert!(replenish_stopped_codex(&ProviderKind::Codex, true));
    assert!(!replenish_stopped_codex(&ProviderKind::Codex, false));
    assert!(!replenish_stopped_codex(&ProviderKind::Claude, true));
}

#[test]
fn standby_session_prewarm_waits_for_rollover_window() {
    for turn in 0..6 {
        assert!(
            !should_prewarm_standby_session(turn, 7),
            "turn {turn} should reuse active session without creating a standby session"
        );
    }
    for turn in 6..=10 {
        assert!(should_prewarm_standby_session(turn, 7));
    }
}

#[test]
fn parses_cv_changed_tile_counts_for_visual_scroll_verification() {
    assert_eq!(
        parse_cv_changed_tiles(
            "Sent scroll down x3 at (1536,912) [CV: screen changed (20/48 tiles, onset 18ms, settled in 271ms)]"
        ),
        Some(20)
    );
    assert_eq!(
        parse_cv_changed_tiles("Sent scroll down x3 [CV: no visual screen change in 110ms]"),
        None
    );
}

#[test]
fn luna_trace_guards_block_fake_maximize_paste_and_step_up_complex_codex_turns() {
    assert!(should_reject_nav_only_done(
        "Please make my T3 full screen man.",
        "T3 Code is maximized."
    ));
    assert!(should_reject_nav_only_done(
        "go to my browser, click on Control Shift T",
        "Sent Ctrl+Shift+T in the open Dia window."
    ));
    assert!(should_reject_unexecuted_done(
        "Can you please paste the screenshots crop?",
        "Pasted the screenshot crop into the document."
    ));
    assert!(should_reject_unexecuted_done(
        "Uh, can you retry?",
        "Highlighted the Response status control."
    ));
    assert!(!should_reject_unexecuted_done(
        "What can you draw?",
        "Ready."
    ));
    assert!(!should_reject_unexecuted_done(
        "Why did you close the split screen?",
        "I accidentally clicked Close."
    ));
    assert!(should_reject_unexecuted_done(
        "What is the top video? Copy the link.",
        "Copied the link."
    ));
    assert!(codex_needs_low_reasoning(
        "Take screenshot crops of five comments and paste them in Google Docs"
    ));
    assert!(codex_needs_low_reasoning("Uncheck the unresponded status"));
    assert!(!codex_needs_low_reasoning("Scroll down"));
    assert!(!codex_needs_low_reasoning("Click Submit"));
}
