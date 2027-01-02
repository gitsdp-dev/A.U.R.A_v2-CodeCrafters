use chrono::{DateTime, Utc};
use parking_lot::{Mutex, RwLock};
use serde::{Deserialize, Serialize};
use std::sync::atomic::{AtomicU64, Ordering};
#[cfg(test)]
use std::sync::atomic::AtomicUsize;
use std::sync::Arc;
use tokio::sync::broadcast;
use uuid::Uuid;

/// Additive versioned schema counter for `RunTrace` (legacy V2/V3 JSON traces default to 1).
pub const TRACE_SCHEMA_VERSION: u32 = 2;
/// Hard per-run retention cap so long multi-hour sessions keep O(1) memory & fast flushes (#63).
pub const MAX_EVENTS_PER_RUN: usize = 600;
const MAX_ATTEMPTS_PER_RUN: usize = 200;
const MAX_IMAGE_TELEMETRY_PER_RUN: usize = 200;

fn default_schema_version() -> u32 {
    1
}

fn is_zero(n: &usize) -> bool {
    *n == 0
}

/// Stable FNV-1a 64-bit hash used to deduplicate and identify images within a run without storing pixels.
pub fn fnv1a_64(bytes: &[u8]) -> u64 {
    let mut hash: u64 = 0xcbf29ce484222325;
    for &b in bytes {
        hash ^= b as u64;
        hash = hash.wrapping_mul(0x100000001b3);
    }
    hash
}

/// Correlation IDs tying together speech, planning, action dispatch, and target generations (D4.0).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct CorrelationIds {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session_id: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub utterance_id: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub transcript_revision: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub intent_generation: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub task_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub plan_revision: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub action_id: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_generation: Option<u64>,
}

/// Provenance of any visual frame captured or sent to a model provider (D4.0).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ImageSourceKind {
    ExplicitScreenshot,
    AutoVisualVerify,
    AutoCanvasFrame,
    MissingVisualCheck,
    DirtyCrop,
    LensCrop,
    Snippet,
}

/// Detailed accounting for every image captured or handed to a provider — never stores raw pixels.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ImageTelemetry {
    pub source: ImageSourceKind,
    pub step: usize,
    pub width: u32,
    pub height: u32,
    pub encoded_bytes: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub request_bytes: Option<u64>,
    pub hash_fnv64: u64,
    pub encode_ms: u64,
    pub provider_delivered: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub monotonic_ms: Option<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttemptOutcome {
    #[default]
    InProgress,
    Completed,
    Cancelled,
    TimedOut,
    Blocked,
    Failed,
    Unknown,
    Incomplete,
}

/// Separate per-utterance / per-attempt critical-path timing span (D4.0).
/// Every setter preserves the earliest monotonic timestamp (`record_earliest`) so retries or
/// later steps never overwrite the true first dispatch or observation.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct AttemptSpan {
    pub attempt_id: u64,
    #[serde(default)]
    pub correlation: CorrelationIds,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audio_cue_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_voiced_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub decoder_start_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub decoder_end_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub partial_emitted_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub usable_intent_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub final_received_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub readiness_cached: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub readiness_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub planner_request_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thinking_ms: Option<u64>,
    #[serde(default)]
    pub thinking_chars: usize,
    #[serde(default)]
    pub thinking_stall: bool,
    #[serde(default)]
    pub speculative_prefetches: usize,
    #[serde(default)]
    pub local_reflex_used: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_token_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_complete_action_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gate_decision_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub native_input_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_effect_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub verified_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub completed_ms: Option<u64>,
    #[serde(default)]
    pub outcome: AttemptOutcome,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

impl AttemptSpan {
    pub fn record_earliest(slot: &mut Option<u64>, ms: u64) {
        match slot {
            Some(prev) => *prev = (*prev).min(ms),
            None => *slot = Some(ms),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VerificationState {
    #[default]
    Executed,
    Checking,
    Verified,
    Blocked,
    Uncertain,
}

impl VerificationState {
    pub fn label(&self) -> &'static str {
        match self {
            Self::Executed => "executed",
            Self::Checking => "checking",
            Self::Verified => "verified",
            Self::Blocked => "blocked",
            Self::Uncertain => "uncertain",
        }
    }
}

/// Structured milestone latencies and execution counters tracked on every run and Arena replay.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct RunMetrics {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub speech_onset_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_intent_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub final_transcript_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub readiness_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_output_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_valid_command_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_dispatch_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_effect_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub execution_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub verification_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cancel_ack_ms: Option<u64>,
    #[serde(default)]
    pub model_calls: usize,
    #[serde(default)]
    pub local_actions: usize,
    #[serde(default)]
    pub streamed_actions: usize,
    #[serde(default)]
    pub screenshot_bytes: u64,
    /// Actual number of images delivered to a model provider (including auto verify/canvas/SoM/Lens frames).
    #[serde(default)]
    pub provider_images_count: usize,
    /// Encoded base64 bytes of all images actually handed to a model provider.
    #[serde(default)]
    pub provider_image_bytes: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub readiness_cached: Option<bool>,
    #[serde(default)]
    pub full_uia_count: usize,
    #[serde(default)]
    pub targeted_uia_count: usize,
    #[serde(default)]
    pub local_cv_checks: usize,
    #[serde(default)]
    pub queue_depth_max: usize,
    #[serde(default)]
    pub dropped_audio_frames: usize,
    #[serde(default)]
    pub observation_wait_ms: u64,
    #[serde(default)]
    pub stale_rejected: usize,
    #[serde(default)]
    pub duplicate_rejected: usize,
    #[serde(default)]
    pub started_before_speech_end: bool,
    #[serde(default)]
    pub verification_state: VerificationState,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub image_telemetry: Vec<ImageTelemetry>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub attempts: Vec<AttemptSpan>,
}

impl RunMetrics {
    pub fn record_earliest_dispatch(&mut self, ms: u64) {
        AttemptSpan::record_earliest(&mut self.first_dispatch_ms, ms);
    }

    pub fn record_earliest_effect(&mut self, ms: u64) {
        AttemptSpan::record_earliest(&mut self.first_effect_ms, ms);
    }

    /// Count frames in assembled provider requests, never just a local capture.
    /// This metric is not a transport or server acknowledgment.
    pub fn mark_image_requested(&mut self, hash: u64) {
        if let Some(image) = self.image_telemetry.iter_mut().rev()
            .find(|i| i.hash_fnv64 == hash && !i.provider_delivered)
        {
            image.provider_delivered = true;
            image.request_bytes = Some(image.encoded_bytes);
            self.provider_images_count += 1;
            self.provider_image_bytes = self.provider_image_bytes.saturating_add(image.encoded_bytes);
        }
    }

    pub fn record_image(&mut self, entry: ImageTelemetry) {
        self.screenshot_bytes = self.screenshot_bytes.saturating_add(entry.encoded_bytes);
        if entry.provider_delivered {
            self.provider_images_count += 1;
            self.provider_image_bytes = self
                .provider_image_bytes
                .saturating_add(entry.request_bytes.unwrap_or(entry.encoded_bytes));
        }
        self.image_telemetry.push(entry);
    }

    pub fn has_any_timing(&self) -> bool {
        self.readiness_ms.is_some()
            || self.first_dispatch_ms.is_some()
            || self.first_effect_ms.is_some()
            || self.execution_ms.is_some()
            || self.verification_ms.is_some()
            || self.cancel_ack_ms.is_some()
            || self.model_calls > 0
            || self.local_actions > 0
            || self.streamed_actions > 0
            || self.provider_images_count > 0
    }
}

/// Summary percentiles computed across repeated Dive Arena benchmark trials.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct LatencyStats {
    pub count: usize,
    pub min_ms: u64,
    pub p50_ms: u64,
    pub p95_ms: u64,
    pub max_ms: u64,
}

impl LatencyStats {
    pub fn from_samples(samples: &[u64]) -> Option<Self> {
        if samples.is_empty() {
            return None;
        }
        let mut sorted = samples.to_vec();
        sorted.sort_unstable();
        let n = sorted.len();
        let at_pct = |num: usize, den: usize| -> u64 {
            let idx = ((n * num).div_ceil(den)).saturating_sub(1).min(n - 1);
            sorted[idx]
        };
        Some(Self {
            count: n,
            min_ms: sorted[0],
            p50_ms: at_pct(50, 100),
            p95_ms: at_pct(95, 100),
            max_ms: sorted[n - 1],
        })
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TraceEventKind {
    RunStarted,
    ContextHandoff,
    ReadinessCheck,
    LocalDecision,
    UserUtterance,
    ChatQuestion,
    AssistantReply,
    WordSteer,
    DomChangeSteer,
    DomSnapshot,
    ModelThought,
    StreamAction,
    ToolCall,
    ToolResult,
    Verification,
    LensSelection,
    StatusUpdate,
    Error,
    RunCompleted,
    RunCancelled,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TraceEvent {
    pub id: String,
    pub step: usize,
    pub kind: TraceEventKind,
    pub title: String,
    pub content: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_args: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub duration_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub monotonic_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub correlation: Option<CorrelationIds>,
    pub timestamp: DateTime<Utc>,
}

impl TraceEvent {
    pub fn new(step: usize, kind: TraceEventKind, title: impl Into<String>, content: impl Into<String>) -> Self {
        Self {
            id: Uuid::new_v4().to_string(),
            step,
            kind,
            title: title.into(),
            content: content.into(),
            tool_name: None,
            tool_args: None,
            duration_ms: None,
            monotonic_ms: None,
            correlation: None,
            timestamp: Utc::now(),
        }
    }

    pub fn with_duration(mut self, ms: u64) -> Self {
        self.duration_ms = Some(ms);
        self
    }

    pub fn with_monotonic_ms(mut self, ms: u64) -> Self {
        self.monotonic_ms = Some(ms);
        self
    }

    pub fn with_correlation(mut self, corr: CorrelationIds) -> Self {
        self.correlation = Some(corr);
        self
    }

    pub fn with_tool(mut self, name: impl Into<String>, args: serde_json::Value) -> Self {
        self.tool_name = Some(name.into());
        self.tool_args = Some(args);
        self
    }

    pub fn to_markdown(&self) -> String {
        let mut out = format!(
            "### [Step {}] {} ({:?})\n- Time: `{}`\n",
            self.step,
            self.title,
            self.kind,
            self.timestamp.format("%H:%M:%S%.3f")
        );
        if let Some(ms) = self.duration_ms {
            out.push_str(&format!("- Duration: `{} ms`\n", ms));
        }
        if let Some(tool) = &self.tool_name {
            out.push_str(&format!("- Tool: `{}`\n", tool));
        }
        if let Some(args) = &self.tool_args {
            out.push_str(&format!(
                "```json\n{}\n```\n",
                serde_json::to_string_pretty(args).unwrap_or_default()
            ));
        }
        if !self.content.trim().is_empty() {
            out.push_str(&format!("\n{}\n", self.content.trim()));
        }
        out
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChatLine {
    pub from_user: bool,
    pub text: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunTrace {
    #[serde(default = "default_schema_version")]
    pub schema_version: u32,
    pub run_id: String,
    pub goal: String,
    pub provider: String,
    pub model: String,
    pub reasoning_effort: String,
    pub started_at: DateTime<Utc>,
    #[serde(default)]
    pub finished_at: Option<DateTime<Utc>>,
    #[serde(default)]
    pub total_ms: Option<u64>,
    #[serde(default)]
    pub success: Option<bool>,
    #[serde(default)]
    pub summary: Option<String>,
    #[serde(default, skip_serializing_if = "is_zero")]
    pub command_count: usize,
    #[serde(default)]
    pub metrics: RunMetrics,
    #[serde(default)]
    pub dropped_events: usize,
    #[serde(default)]
    pub events: Vec<TraceEvent>,
    /// Only intentional chat messages, never tool output or partial speech.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub dialogue: Vec<ChatLine>,
}

/// A follow-up reuses the run ID, but it must not inherit a pending removal.
pub struct CompletedRun {
    run_id: String,
    finished_at: Option<DateTime<Utc>>,
}

impl CompletedRun {
    pub fn matches(&self, run: &RunTrace) -> bool {
        run.success.is_some() && self.run_id == run.run_id && self.finished_at == run.finished_at
    }
}

impl RunTrace {
    pub fn new(
        goal: impl Into<String>,
        provider: impl Into<String>,
        model: impl Into<String>,
        reasoning_effort: impl Into<String>,
    ) -> Self {
        Self {
            schema_version: TRACE_SCHEMA_VERSION,
            run_id: Uuid::new_v4().to_string(),
            goal: goal.into(),
            provider: provider.into(),
            model: model.into(),
            reasoning_effort: reasoning_effort.into(),
            started_at: Utc::now(),
            finished_at: None,
            total_ms: None,
            success: None,
            summary: None,
            command_count: 0,
            metrics: RunMetrics::default(),
            dropped_events: 0,
            events: Vec::new(),
            dialogue: Vec::new(),
        }
    }

    pub fn completion(&self) -> Option<CompletedRun> {
        self.success.map(|_| CompletedRun {
            run_id: self.run_id.clone(),
            finished_at: self.finished_at,
        })
    }

    /// Count of user commands in this run, preserved even when detailed step events
    /// are omitted from persisted Recent activity history.
    pub fn command_count(&self) -> usize {
        let from_events = self
            .events
            .iter()
            .filter(|e| e.kind == TraceEventKind::RunStarted)
            .count();
        self.command_count.max(from_events)
    }

    /// Returns a lightweight, privacy-safe copy for persisted Recent activity history:
    /// retains run metadata, summary, command count, and aggregate numeric metrics while
    /// omitting detailed `events` payloads (DOM snapshots, model thoughts, tool args/results,
    /// utterances) and per-attempt/image telemetry records.
    pub fn sanitized_for_history(&self) -> Self {
        let mut metrics = self.metrics.clone();
        metrics.image_telemetry.clear();
        metrics.attempts.clear();
        Self {
            schema_version: self.schema_version,
            run_id: self.run_id.clone(),
            goal: self.goal.clone(),
            provider: self.provider.clone(),
            model: self.model.clone(),
            reasoning_effort: self.reasoning_effort.clone(),
            started_at: self.started_at,
            finished_at: self.finished_at,
            total_ms: self.total_ms,
            success: self.success,
            summary: self.summary.clone(),
            command_count: self.command_count(),
            metrics,
            dropped_events: 0,
            events: Vec::new(),
            dialogue: self.dialogue[self.dialogue.len().saturating_sub(40)..].to_vec(),
        }
    }

    pub fn header_markdown(&self) -> String {
        let mut out = format!(
            "# BUA Dive Run Trace\n\n- **Run ID**: `{}`\n- **Goal**: {}\n- **Model**: `{} / {} ({})`\n- **Started**: `{}`\n",
            self.run_id,
            self.goal,
            self.provider,
            self.model,
            self.reasoning_effort,
            self.started_at.to_rfc3339()
        );
        if let Some(ms) = self.total_ms {
            out.push_str(&format!("- **Total Duration**: `{} ms`\n", ms));
        }
        if let Some(ok) = self.success {
            out.push_str(&format!("- **Outcome**: {}\n", if ok { "SUCCESS" } else { "FAILED" }));
        }
        if let Some(summary) = &self.summary {
            out.push_str(&format!("- **Summary**: {}\n", summary));
        }
        if self.dropped_events > 0 {
            out.push_str(&format!("- **Compacted Older Events**: `{}`\n", self.dropped_events));
        }
        if self.metrics.has_any_timing() {
            let m = &self.metrics;
            let mut parts = Vec::new();
            if let Some(v) = m.readiness_ms { parts.push(format!("readiness={}ms", v)); }
            if let Some(v) = m.first_output_ms { parts.push(format!("first_output={}ms", v)); }
            if let Some(v) = m.first_valid_command_ms { parts.push(format!("first_cmd={}ms", v)); }
            if let Some(v) = m.first_dispatch_ms { parts.push(format!("first_dispatch={}ms", v)); }
            if let Some(v) = m.first_effect_ms { parts.push(format!("first_effect={}ms", v)); }
            if let Some(v) = m.execution_ms { parts.push(format!("exec={}ms", v)); }
            if let Some(v) = m.verification_ms { parts.push(format!("verify={}ms", v)); }
            if let Some(v) = m.cancel_ack_ms { parts.push(format!("cancel_ack={}ms", v)); }
            parts.push(format!("calls={}", m.model_calls));
            if m.local_actions > 0 { parts.push(format!("local={}", m.local_actions)); }
            if m.streamed_actions > 0 { parts.push(format!("streamed={}", m.streamed_actions)); }
            if m.provider_images_count > 0 {
                parts.push(format!("provider_imgs={}({}B)", m.provider_images_count, m.provider_image_bytes));
            } else if m.screenshot_bytes > 0 {
                parts.push(format!("screenshots={}B", m.screenshot_bytes));
            }
            if m.full_uia_count > 0 || m.targeted_uia_count > 0 {
                parts.push(format!("uia={}/{}", m.full_uia_count, m.targeted_uia_count));
            }
            if m.local_cv_checks > 0 { parts.push(format!("cv={}", m.local_cv_checks)); }
            if m.started_before_speech_end { parts.push("pre_speech_end=true".into()); }
            parts.push(format!("state={}", m.verification_state.label()));
            out.push_str(&format!("- **Metrics**: `{}`\n", parts.join(" | ")));
        }
        out.push_str("\n---\n\n");
        out
    }

    pub fn to_markdown(&self) -> String {
        let mut out = self.header_markdown();
        for ev in &self.events {
            out.push_str(&ev.to_markdown());
            out.push('\n');
        }
        out
    }

    pub fn to_json_pretty(&self) -> String {
        serde_json::to_string_pretty(self).unwrap_or_else(|_| "{}".to_string())
    }
}

const MAX_PERSISTED_RUNS: usize = 50;
static PERSIST_TMP_SEQ: AtomicU64 = AtomicU64::new(0);

/// Lightweight, sanitized record written to `recent-runs.json`.
/// Structurally omits `events` so sensitive trace payloads (DOM snapshots, model thoughts,
/// tool arguments/results, user utterances) are never persisted by default.
#[derive(Debug, Clone, Serialize)]
struct PersistedRun {
    schema_version: u32,
    run_id: String,
    goal: String,
    provider: String,
    model: String,
    reasoning_effort: String,
    started_at: DateTime<Utc>,
    #[serde(skip_serializing_if = "Option::is_none")]
    finished_at: Option<DateTime<Utc>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    total_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    success: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    summary: Option<String>,
    #[serde(skip_serializing_if = "is_zero")]
    command_count: usize,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    dialogue: Vec<ChatLine>,
    metrics: RunMetrics,
}

impl PersistedRun {
    fn from_trace(run: &RunTrace) -> Self {
        let sanitized = run.sanitized_for_history();
        Self {
            schema_version: sanitized.schema_version,
            run_id: sanitized.run_id,
            goal: sanitized.goal,
            provider: sanitized.provider,
            model: sanitized.model,
            reasoning_effort: sanitized.reasoning_effort,
            started_at: sanitized.started_at,
            finished_at: sanitized.finished_at,
            total_ms: sanitized.total_ms,
            success: sanitized.success,
            summary: sanitized.summary,
            command_count: sanitized.command_count,
            dialogue: sanitized.dialogue,
            metrics: sanitized.metrics,
        }
    }
}

#[cfg(windows)]
#[link(name = "kernel32")]
unsafe extern "system" {
    fn MoveFileExW(
        lp_existing_file_name: *const u16,
        lp_new_file_name: *const u16,
        dw_flags: u32,
    ) -> i32;
}

#[cfg(windows)]
fn replace_file_atomic(tmp: &std::path::Path, dst: &std::path::Path) -> std::io::Result<()> {
    use std::os::windows::ffi::OsStrExt;

    const MOVEFILE_REPLACE_EXISTING: u32 = 0x0000_0001;
    const MOVEFILE_WRITE_THROUGH: u32 = 0x0000_0008;

    let src: Vec<u16> = tmp
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let dest: Vec<u16> = dst
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();

    // SAFETY: `src` and `dest` are NUL-terminated UTF-16 buffers that outlive the FFI call.
    let ok = unsafe {
        MoveFileExW(
            src.as_ptr(),
            dest.as_ptr(),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    };
    if ok != 0 {
        Ok(())
    } else {
        Err(std::io::Error::last_os_error())
    }
}

#[cfg(not(windows))]
fn replace_file_atomic(tmp: &std::path::Path, dst: &std::path::Path) -> std::io::Result<()> {
    std::fs::rename(tmp, dst)?;
    if let Some(parent) = dst.parent().filter(|p| !p.as_os_str().is_empty()) {
        if let Ok(dir) = std::fs::File::open(parent) {
            let _ = dir.sync_all();
        }
    }
    Ok(())
}

#[derive(Clone)]
pub struct TraceStore {
    inner: Arc<RwLock<Vec<RunTrace>>>,
    tx: broadcast::Sender<(String, TraceEvent)>,
    history_path: Option<std::path::PathBuf>,
    persist_lock: Arc<Mutex<()>>,
    history_generation: Arc<AtomicU64>,
    #[cfg(test)]
    test_log: Option<Arc<TestTraceLog>>,
    #[cfg(test)]
    before_persist: Option<Arc<dyn Fn() + Send + Sync>>,
}

#[cfg(test)]
struct TestTraceLog {
    dir: std::path::PathBuf,
    bytes_written: AtomicUsize,
}

#[cfg(test)]
impl Drop for TestTraceLog {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Default for TraceStore {
    fn default() -> Self {
        Self::new()
    }
}

impl TraceStore {
    pub fn new() -> Self {
        let (tx, _) = broadcast::channel(512);
        Self {
            inner: Arc::new(RwLock::new(Vec::new())),
            tx,
            history_path: None,
            persist_lock: Arc::new(Mutex::new(())),
            history_generation: Arc::new(AtomicU64::new(0)),
            #[cfg(test)]
            test_log: None,
            #[cfg(test)]
            before_persist: None,
        }
    }

    /// Creates a `TraceStore` backed by `BUADive-Computer/logs/recent-runs.json` so the
    /// Companion sidebar keeps recent sessions across app restarts.
    pub fn new_persistent() -> Self {
        Self::with_history_path(Self::default_history_path())
    }

    /// Creates a `TraceStore` that restores and saves lightweight completed run summaries at `path`.
    pub fn with_history_path(path: impl Into<std::path::PathBuf>) -> Self {
        let path = path.into();
        let loaded = Self::load_history(&path).unwrap_or_default();
        let (tx, _) = broadcast::channel(512);
        Self {
            inner: Arc::new(RwLock::new(loaded)),
            tx,
            history_path: Some(path),
            persist_lock: Arc::new(Mutex::new(())),
            history_generation: Arc::new(AtomicU64::new(0)),
            #[cfg(test)]
            test_log: None,
            #[cfg(test)]
            before_persist: None,
        }
    }

    fn default_history_path() -> std::path::PathBuf {
        crate::AppConfig::config_path()
            .parent()
            .map(|p| p.join("logs"))
            .unwrap_or_else(|| std::env::temp_dir().join("buadive-logs"))
            .join("recent-runs.json")
    }

    fn load_history(path: &std::path::Path) -> std::io::Result<Vec<RunTrace>> {
        let raw = match std::fs::read(path) {
            Ok(raw) => raw,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(e) => return Err(e),
        };
        let mut runs: Vec<RunTrace> = serde_json::from_slice(&raw)?;
        if runs.len() > MAX_PERSISTED_RUNS {
            let drain = runs.len() - MAX_PERSISTED_RUNS;
            runs.drain(0..drain);
        }
        // Any run still marked active came from a prior crash/forced exit; settle it cleanly.
        for run in &mut runs {
            if run.success.is_none() {
                run.success = Some(false);
                if run.finished_at.is_none() {
                    run.finished_at = Some(
                        run.events
                            .last()
                            .map_or(run.started_at, |e| e.timestamp),
                    );
                }
                if run.summary.is_none() {
                    run.summary = Some("Interrupted by previous exit".to_string());
                }
            }
            // Strip any legacy sensitive event payloads when loading older history files.
            *run = run.sanitized_for_history();
        }
        Ok(runs)
    }

    fn persist_snapshot(path: &std::path::Path, runs: &[PersistedRun]) -> std::io::Result<()> {
        use std::io::Write;

        if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
            std::fs::create_dir_all(parent)?;
        }
        let bytes = serde_json::to_vec(runs)
            .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
        let seq = PERSIST_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let file_name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("recent-runs.json");
        let tmp = path.with_file_name(format!(
            ".{file_name}.{}.{}.tmp",
            std::process::id(),
            seq
        ));
        {
            let mut file = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&tmp)?;
            if let Err(err) = file.write_all(&bytes).and_then(|_| file.sync_all()) {
                drop(file);
                let _ = std::fs::remove_file(&tmp);
                return Err(err);
            }
        }
        if let Err(err) = replace_file_atomic(&tmp, path) {
            let _ = std::fs::remove_file(&tmp);
            return Err(err);
        }
        Ok(())
    }

    fn persist_if_current(&self, generation: u64, runs: &[PersistedRun]) {
        let Some(path) = self.history_path.as_deref() else {
            return;
        };
        let _persist_guard = self.persist_lock.lock();
        if self.history_generation.load(Ordering::SeqCst) != generation {
            return;
        }
        let _ = Self::persist_snapshot(path, runs);
    }

    /// Remove only completed entries from Recent activity. A failed write leaves them visible.
    pub fn remove_completed(&self, entries: &[CompletedRun]) -> std::io::Result<()> {
        let _persist_guard = self.persist_lock.lock();
        let keep = |run: &RunTrace| !entries.iter().any(|entry| entry.matches(run));
        if let Some(path) = &self.history_path {
            let has_active = {
                let runs = self.inner.read();
                if runs.iter().all(keep) {
                    return Ok(());
                }
                runs.iter().any(|r| r.success.is_none())
            };
            // resume() clears the in-memory summary. Keep the last saved turn on disk
            // rather than dropping it or writing the unfinished command.
            let saved = if has_active { Self::load_history(path)? } else { Vec::new() };
            let remaining: Vec<_> = self.inner.read().iter()
                .filter(|r| keep(r))
                .filter_map(|run| match run.success {
                    Some(_) => Some(run),
                    None => saved.iter().find(|s| s.run_id == run.run_id),
                })
                .map(PersistedRun::from_trace)
                .collect();
            Self::persist_snapshot(path, &remaining)?;
        }
        self.inner.write().retain(keep);
        self.history_generation.fetch_add(1, Ordering::SeqCst);
        Ok(())
    }

    /// Clears all in-memory runs and removes any persisted run history file.
    /// Serialized with persistence writes so an older in-flight snapshot can never
    /// resurrect deleted traces on disk.
    /// If the file can't be removed, the runs stay in memory for a retry.
    pub fn clear(&self) -> std::io::Result<()> {
        let _persist_guard = self.persist_lock.lock();
        if let Some(path) = &self.history_path
            && let Err(e) = std::fs::remove_file(path)
            && e.kind() != std::io::ErrorKind::NotFound
        {
            return Err(e);
        }

        let mut guard = self.inner.write();
        guard.clear();
        self.history_generation.fetch_add(1, Ordering::SeqCst);
        Ok(())
    }

    pub fn subscribe(&self) -> broadcast::Receiver<(String, TraceEvent)> {
        self.tx.subscribe()
    }

    pub fn start_run(&self, trace: RunTrace) -> String {
        let id = trace.run_id.clone();
        let mut guard = self.inner.write();
        guard.push(trace);
        if guard.len() > MAX_PERSISTED_RUNS {
            let drain = guard.len() - MAX_PERSISTED_RUNS;
            guard.drain(0..drain);
        }
        id
    }

    /// Resume the active continuous session trace (even after Stop/Cancel or model switches),
    /// accumulating active work time while keeping all prior steps in one single conversation.
    pub fn resume(&self, id: &str, goal: &str) -> Option<usize> {
        // A completed trace must not become active halfway through removing it.
        let _persist_guard = self.persist_lock.lock();
        let mut guard = self.inner.write();
        let run = guard.last_mut().filter(|r| r.run_id == id)?;
        run.finished_at = None;
        run.success = None;
        run.summary = None;
        run.goal = goal.to_owned();
        Some(run.events.last().map_or(0, |e| e.step + 1))
    }

    pub fn update_model_info(&self, id: &str, provider: &str, model: &str, effort: &str) {
        let mut guard = self.inner.write();
        if let Some(run) = guard.iter_mut().rev().find(|r| r.run_id == id) {
            run.provider = provider.to_string();
            run.model = model.to_string();
            run.reasoning_effort = effort.to_string();
        }
    }

    pub fn push_event(&self, run_id: &str, event: TraceEvent) {
        let header_if_new: Option<String> = {
            let mut guard = self.inner.write();
            if let Some(run) = guard.iter_mut().rev().find(|r| r.run_id == run_id) {
                let is_first = run.events.is_empty() && run.dropped_events == 0;
                if event.kind == TraceEventKind::RunStarted {
                    run.command_count = run.command_count.saturating_add(1);
                }
                if matches!(event.kind, TraceEventKind::ChatQuestion | TraceEventKind::AssistantReply) {
                    if run.dialogue.len() >= 40 { run.dialogue.remove(0); }
                    run.dialogue.push(ChatLine {
                        from_user: event.kind == TraceEventKind::ChatQuestion,
                        text: event.content.chars().take(1000).collect(),
                    });
                }
                run.events.push(event.clone());
                if run.events.len() > MAX_EVENTS_PER_RUN {
                    let overflow = run.events.len() - MAX_EVENTS_PER_RUN;
                    run.events.drain(0..overflow);
                    run.dropped_events += overflow;
                }
                if is_first {
                    Some(run.header_markdown())
                } else {
                    None
                }
            } else {
                None
            }
        };
        // Broadcast and flush strictly OUTSIDE `inner.write()` using O(1) append-only writes (#63)!
        let _ = self.tx.send((run_id.to_string(), event.clone()));
        #[cfg(test)]
        if self.test_log.is_none() {
            return;
        }
        if let Some(header) = header_if_new {
            let chunk = format!("{header}{}\n", event.to_markdown());
            let _ = self.write_latest_trace(&chunk, false);
        } else {
            let chunk = format!("{}\n", event.to_markdown());
            let _ = self.write_latest_trace(&chunk, true);
        }
    }

    #[cfg(not(test))]
    fn latest_trace_path() -> std::path::PathBuf {
        let log_dir = crate::AppConfig::config_path()
            .parent()
            .map(|p| p.join("logs"))
            .unwrap_or_else(|| std::env::temp_dir().join("buadive-logs"));
        let _ = std::fs::create_dir_all(&log_dir);
        log_dir.join("latest-trace.md")
    }

    fn write_latest_trace(&self, chunk: &str, append: bool) -> std::io::Result<()> {
        use std::io::Write;
        #[cfg(test)]
        let Some(log) = &self.test_log else {
            return Ok(());
        };
        #[cfg(test)]
        let path = log.dir.join("latest-trace.md");
        #[cfg(not(test))]
        let path = Self::latest_trace_path();
        let mut file = std::fs::OpenOptions::new()
            .create(true)
            .write(true)
            .append(append)
            .truncate(!append)
            .open(path)?;
        file.write_all(chunk.as_bytes())?;
        #[cfg(test)]
        log.bytes_written.fetch_add(chunk.len(), Ordering::Relaxed);
        Ok(())
    }

    pub fn update_goal(&self, run_id: &str, goal: impl Into<String>) {
        let mut guard = self.inner.write();
        if let Some(run) = guard.iter_mut().rev().find(|r| r.run_id == run_id) {
            run.goal = goal.into();
        }
    }

    pub fn update_metrics(&self, run_id: &str, update: impl FnOnce(&mut RunMetrics)) {
        let mut guard = self.inner.write();
        if let Some(run) = guard.iter_mut().rev().find(|r| r.run_id == run_id) {
            update(&mut run.metrics);
        }
    }

    pub fn start_attempt(&self, run_id: &str, correlation: CorrelationIds) -> u64 {
        let mut guard = self.inner.write();
        let Some(run) = guard.iter_mut().rev().find(|r| r.run_id == run_id) else {
            return 0;
        };
        let next_id = run.metrics.attempts.last().map_or(1, |a| a.attempt_id + 1);
        run.metrics.attempts.push(AttemptSpan {
            attempt_id: next_id,
            correlation,
            outcome: AttemptOutcome::InProgress,
            ..Default::default()
        });
        if run.metrics.attempts.len() > MAX_ATTEMPTS_PER_RUN {
            let drop_n = run.metrics.attempts.len() - MAX_ATTEMPTS_PER_RUN;
            run.metrics.attempts.drain(0..drop_n);
        }
        next_id
    }

    pub fn update_attempt(
        &self,
        run_id: &str,
        attempt_id: u64,
        update: impl FnOnce(&mut AttemptSpan),
    ) {
        let mut guard = self.inner.write();
        if let Some(run) = guard.iter_mut().rev().find(|r| r.run_id == run_id) {
            if let Some(span) = run
                .metrics
                .attempts
                .iter_mut()
                .rev()
                .find(|a| a.attempt_id == attempt_id)
            {
                update(span);
            }
        }
    }

    pub fn finish_attempt(
        &self,
        run_id: &str,
        attempt_id: u64,
        outcome: AttemptOutcome,
        completed_ms: u64,
        note: Option<String>,
    ) {
        self.update_attempt(run_id, attempt_id, |span| {
            if span.outcome == AttemptOutcome::InProgress {
                span.outcome = outcome;
                span.completed_ms = Some(completed_ms);
                if note.is_some() {
                    span.note = note;
                }
            }
        });
    }

    /// Marks any still-open attempt spans as `Incomplete` or `Cancelled` when a run stops early,
    /// guaranteeing every started attempt terminates explicitly (D4.0).
    pub fn close_open_attempts(&self, run_id: &str, outcome: AttemptOutcome, completed_ms: u64, note: &str) {
        let mut guard = self.inner.write();
        if let Some(run) = guard.iter_mut().rev().find(|r| r.run_id == run_id) {
            for span in &mut run.metrics.attempts {
                if span.outcome == AttemptOutcome::InProgress {
                    span.outcome = outcome;
                    span.completed_ms = Some(completed_ms);
                    if span.note.is_none() && !note.is_empty() {
                        span.note = Some(note.to_string());
                    }
                }
            }
        }
    }

    pub fn record_image_telemetry(&self, run_id: &str, entry: ImageTelemetry) {
        self.update_metrics(run_id, |m| {
            m.record_image(entry);
            if m.image_telemetry.len() > MAX_IMAGE_TELEMETRY_PER_RUN {
                let drop_n = m.image_telemetry.len() - MAX_IMAGE_TELEMETRY_PER_RUN;
                m.image_telemetry.drain(0..drop_n);
            }
        });
    }

    pub fn finish_run(&self, run_id: &str, success: bool, summary: impl Into<String>) {
        // Snapshot the run under the write lock and render/persist strictly OUTSIDE the lock (#63)!
        let (snapshot, pending_persist) = {
            // Serialize completion with removal, but never hold inner across disk I/O.
            let _persist_guard = self.persist_lock.lock();
            let mut guard = self.inner.write();
            let snapshot = if let Some(run) = guard.iter_mut().rev().find(|r| r.run_id == run_id) {
                let now = Utc::now();
                run.finished_at = Some(now);
                let start = run.events.iter().rev().find(|e| e.kind == TraceEventKind::RunStarted)
                    .map_or(run.started_at, |e| e.timestamp);
                run.total_ms = Some(run.total_ms.unwrap_or(0) + (now - start).num_milliseconds().max(0) as u64);
                run.success = Some(success);
                run.summary = Some(summary.into());
                Some(run.clone())
            } else {
                None
            };
            let pending_persist = if snapshot.is_some() && self.history_path.is_some() {
                let generation = self.history_generation.fetch_add(1, Ordering::SeqCst) + 1;
                let sanitized: Vec<PersistedRun> =
                    guard.iter().map(PersistedRun::from_trace).collect();
                Some((generation, sanitized))
            } else {
                None
            };
            (snapshot, pending_persist)
        };
        if let Some((generation, runs)) = pending_persist {
            #[cfg(test)]
            if let Some(ref hook) = self.before_persist {
                hook();
            }
            self.persist_if_current(generation, &runs);
        }
        #[cfg(not(test))]
        if let Some(run) = snapshot {
            let md = run.to_markdown();
            let _ = self.write_latest_trace(&md, false);
        }
        #[cfg(test)]
        let _ = snapshot;
    }

    pub fn runs(&self) -> Vec<RunTrace> {
        self.inner.read().clone()
    }

    pub fn latest_run(&self) -> Option<RunTrace> {
        self.inner.read().last().cloned()
    }

    pub fn get_run(&self, run_id: &str) -> Option<RunTrace> {
        self.inner.read().iter().rev().find(|r| r.run_id == run_id).cloned()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn four_phrases_share_one_trace_and_keep_their_steps() {
        let store = TraceStore::new();
        let id = store.start_run(RunTrace::new("open", "test", "model", "low"));
        for i in 0..4 {
            if i > 0 { assert_eq!(store.resume(&id, "next"), Some(i)); }
            store.push_event(&id, TraceEvent::new(i, TraceEventKind::RunStarted, "Command", ""));
            store.finish_run(&id, true, "done");
        }
        assert_eq!(store.runs().len(), 1);
        assert_eq!(store.latest_run().unwrap().events.len(), 4);
        store.start_run(RunTrace::new("new", "test", "model", "low"));
        assert!(store.resume(&id, "old").is_none());
    }

    #[test]
    fn trace_store_records_and_exports_markdown_and_json() {
        let store = TraceStore::new();
        let run_id = store.start_run(RunTrace::new(
            "Open YouTube and go to MrBeast",
            "antigravity",
            "gemini-helium-low",
            "low",
        ));
        store.push_event(
            &run_id,
            TraceEvent::new(1, TraceEventKind::ToolCall, "open_url", "Opening YouTube")
                .with_tool("open_url", serde_json::json!({"url": "https://www.youtube.com/@MrBeast/videos"}))
                .with_duration(42),
        );
        store.finish_run(&run_id, true, "Navigated to MrBeast videos");

        let run = store.get_run(&run_id).expect("run should exist");
        assert_eq!(run.events.len(), 1);
        assert_eq!(run.success, Some(true));
        let md = run.to_markdown();
        assert!(md.contains("Open YouTube and go to MrBeast"));
        assert!(md.contains("open_url"));
        assert!(md.contains("42 ms"));
        let json = run.to_json_pretty();
        assert!(json.contains("gemini-helium-low"));
    }

    #[test]
    fn metrics_and_percentile_stats_export_cleanly() {
        let store = TraceStore::new();
        let run_id = store.start_run(RunTrace::new("Open YouTube", "antigravity", "gemini-helium", "low"));
        store.update_metrics(&run_id, |m| {
            m.readiness_ms = Some(12);
            m.first_dispatch_ms = Some(64);
            m.execution_ms = Some(70);
            m.verification_ms = Some(28);
            m.local_actions = 1;
            m.started_before_speech_end = true;
            m.verification_state = VerificationState::Verified;
        });
        let run = store.get_run(&run_id).unwrap();
        let md = run.to_markdown();
        assert!(md.contains("readiness=12ms"));
        assert!(md.contains("first_dispatch=64ms"));
        assert!(md.contains("verify=28ms"));
        assert!(md.contains("pre_speech_end=true"));
        assert!(md.contains("state=verified"));

        let stats = LatencyStats::from_samples(&[90, 10, 40, 20, 50, 30, 80, 60, 70, 100]).unwrap();
        assert_eq!(stats.count, 10);
        assert_eq!(stats.min_ms, 10);
        assert_eq!(stats.p50_ms, 50);
        assert_eq!(stats.p95_ms, 100);
        assert_eq!(stats.max_ms, 100);
        assert!(LatencyStats::from_samples(&[]).is_none());
    }

    #[test]
    fn d40_spans_preserve_earliest_timestamps_count_all_images_and_read_legacy_json() {
        let store = TraceStore::new();
        let run_id = store.start_run(RunTrace::new("Scroll list", "antigravity", "gemini-helium", "low"));
        let a1 = store.start_attempt(
            &run_id,
            CorrelationIds {
                session_id: Some(1),
                utterance_id: Some(2),
                transcript_revision: Some(3),
                intent_generation: Some(1),
                ..Default::default()
            },
        );
        store.update_attempt(&run_id, a1, |s| {
            AttemptSpan::record_earliest(&mut s.native_input_ms, 140);
            AttemptSpan::record_earliest(&mut s.native_input_ms, 520);
            AttemptSpan::record_earliest(&mut s.first_effect_ms, 210);
            AttemptSpan::record_earliest(&mut s.first_effect_ms, 880);
        });
        store.record_image_telemetry(
            &run_id,
            ImageTelemetry {
                source: ImageSourceKind::AutoVisualVerify,
                step: 2,
                width: 640,
                height: 360,
                encoded_bytes: 14_000,
                request_bytes: Some(14_200),
                hash_fnv64: fnv1a_64(b"frame-a"),
                encode_ms: 19,
                provider_delivered: true,
                monotonic_ms: Some(250),
            },
        );
        // Stop while attempt is still in flight -> closes explicitly as Incomplete/Cancelled.
        store.close_open_attempts(&run_id, AttemptOutcome::Cancelled, 300, "stopped mid-action");

        let run = store.get_run(&run_id).unwrap();
        assert_eq!(run.schema_version, TRACE_SCHEMA_VERSION);
        assert_eq!(run.metrics.provider_images_count, 1);
        assert_eq!(run.metrics.provider_image_bytes, 14_200);
        assert_eq!(run.metrics.attempts.len(), 1);
        assert_eq!(run.metrics.attempts[0].native_input_ms, Some(140));
        assert_eq!(run.metrics.attempts[0].first_effect_ms, Some(210));
        assert_eq!(run.metrics.attempts[0].outcome, AttemptOutcome::Cancelled);

        // Legacy V3 JSON without schema_version or D4.0 fields must still deserialize cleanly!
        let legacy_json = r#"{
            "run_id": "legacy-1",
            "goal": "Open YouTube",
            "provider": "antigravity",
            "model": "gemini-helium",
            "reasoning_effort": "low",
            "started_at": "2026-12-28T00:00:00Z",
            "finished_at": null,
            "total_ms": null,
            "success": null,
            "summary": null,
            "metrics": {"model_calls": 1},
            "events": []
        }"#;
        let parsed: RunTrace = serde_json::from_str(legacy_json).expect("legacy trace must parse");
        assert_eq!(parsed.schema_version, 1);
        assert_eq!(parsed.metrics.model_calls, 1);
        assert_eq!(parsed.metrics.provider_images_count, 0);
    }
}

#[test]
fn discarded_frames_do_not_count_as_requested() {
    let mut m = RunMetrics::default();
    let frame = ImageTelemetry {source: ImageSourceKind::ExplicitScreenshot, step:1,
        width:20,height:20, encoded_bytes:1234,request_bytes:None,hash_fnv64:17,
        encode_ms:5,provider_delivered:false,monotonic_ms:None};
    m.record_image(frame.clone());
    m.record_image(frame);
    assert_eq!(m.provider_images_count, 0);
    m.mark_image_requested(17);
    assert_eq!((m.provider_images_count,m.provider_image_bytes), (1,1234));
    assert!(!m.image_telemetry[0].provider_delivered);
    assert!(m.image_telemetry[1].provider_delivered);
}

#[test]
fn trace_store_caps_events_and_appends_1k_tool_results() {
    let dir = std::env::temp_dir().join(format!("buadive-trace-test-{}", Uuid::new_v4()));
    std::fs::create_dir(&dir).unwrap();
    let log = Arc::new(TestTraceLog {
        dir,
        bytes_written: AtomicUsize::new(0),
    });
    let store = TraceStore {
        test_log: Some(Arc::clone(&log)),
        ..TraceStore::new()
    };
    let id = store.start_run(RunTrace::new("Stress test", "codex", "gpt-6-luna", "low"));
    let event_count = 1000;
    for i in 0..event_count {
        let event = TraceEvent::new(
            i,
            TraceEventKind::ToolResult,
            format!("trace-test-{i}"),
            "ok",
        )
        .with_tool("click", serde_json::json!({"id": format!("e{i}")}))
        .with_duration(12);
        store.push_event(&id, event);
    }

    let markdown = std::fs::read_to_string(log.dir.join("latest-trace.md")).unwrap();
    assert_eq!(
        log.bytes_written.load(Ordering::Relaxed),
        markdown.len(),
        "trace bytes must be written only once before the run finishes"
    );
    let headings: Vec<_> = markdown
        .lines()
        .filter(|line| line.starts_with("### [Step "))
        .collect();
    let expected: Vec<_> = (0..event_count)
        .map(|i| format!("### [Step {i}] trace-test-{i} (ToolResult)"))
        .collect();
    assert_eq!(headings, expected);

    let run = store.get_run(&id).unwrap();
    assert_eq!(run.events.len(), MAX_EVENTS_PER_RUN);
    assert_eq!(run.dropped_events, event_count - MAX_EVENTS_PER_RUN);
    assert!(run.to_markdown().contains("Compacted Older Events"));
}

#[test]
fn pending_finish_cannot_restore_a_removed_run() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("recent-runs.json");
    let mut store = TraceStore::with_history_path(&path);
    let first = store.start_run(RunTrace::new("First", "test", "model", "low"));
    store.finish_run(&first, true, "Done");
    let remove = [store.get_run(&first).unwrap().completion().unwrap()];
    let second = store.start_run(RunTrace::new("Second", "test", "model", "low"));
    store.push_event(&second, TraceEvent::new(0, TraceEventKind::DomSnapshot, "DOM", "private"));

    // Remove the first entry after finish_run takes its snapshot but before it writes it.
    let remover = store.clone();
    store.before_persist = Some(Arc::new(move || remover.remove_completed(&remove).unwrap()));
    store.finish_run(&second, false, "Stopped");
    let restored = TraceStore::with_history_path(&path).runs();
    assert_eq!(restored.len(), 1);
    assert_eq!(restored[0].run_id, second);
    assert!(!std::fs::read_to_string(&path).unwrap().contains("private"));
    assert_eq!(store.get_run(&second).unwrap().events.len(), 1);
}

#[test]
fn clearing_recent_activity_preserves_a_resumed_run_and_its_saved_summary() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("recent-runs.json");
    let store = TraceStore::with_history_path(&path);
    for goal in ["First", "Second"] {
        let id = store.start_run(RunTrace::new(goal, "test", "model", "low"));
        store.finish_run(&id, true, goal);
    }
    let pending: Vec<_> = store.runs().iter().filter_map(RunTrace::completion).collect();
    let id = store.latest_run().unwrap().run_id;
    store.resume(&id, "Follow-up").unwrap();
    store.remove_completed(&pending).unwrap();
    assert!(store.get_run(&id).unwrap().success.is_none());
    let restored = TraceStore::with_history_path(&path).runs();
    assert_eq!(restored.len(), 1);
    assert_eq!(restored[0].summary.as_deref(), Some("Second"));

    // The same confirmation is stale even if the follow-up has already finished.
    store.finish_run(&id, true, "New answer");
    store.remove_completed(&pending).unwrap();
    let restored = TraceStore::with_history_path(&path).get_run(&id).unwrap();
    assert_eq!(restored.summary.as_deref(), Some("New answer"));
    store.remove_completed(&[restored.completion().unwrap()]).unwrap();
    assert!(TraceStore::with_history_path(&path).runs().is_empty());
}

#[test]
fn failed_recent_activity_write_keeps_the_entry() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("recent-runs.json");
    let store = TraceStore::with_history_path(&path);
    let id = store.start_run(RunTrace::new("Keep me", "test", "model", "low"));
    store.finish_run(&id, true, "Done");
    let entry = store.get_run(&id).unwrap().completion().unwrap();
    std::fs::remove_file(&path).unwrap();
    std::fs::create_dir(&path).unwrap(); // An atomic replacement cannot overwrite a directory.
    assert!(store.remove_completed(&[entry]).is_err());
    assert!(store.get_run(&id).is_some());
}

#[test]
fn persistent_trace_store_round_trips_sanitizes_caps_settles_interrupted_and_clears() {
    let dir = std::env::temp_dir().join(format!("buadive-history-test-{}", Uuid::new_v4()));
    let path = dir.join("recent-runs.json");

    {
        let store = TraceStore::with_history_path(&path);
        assert!(store.runs().is_empty());
        for i in 0..55 {
            let id = store.start_run(RunTrace::new(
                format!("Task {i}"),
                "antigravity",
                "gemini-helium",
                "low",
            ));
            store.push_event(
                &id,
                TraceEvent::new(0, TraceEventKind::RunStarted, "Run started", format!("Goal: Task {i}")),
            );
            store.push_event(
                &id,
                TraceEvent::new(
                    1,
                    TraceEventKind::DomSnapshot,
                    "DOM",
                    "SECRET_DOM_PASSWORD_123",
                ),
            );
            store.push_event(
                &id,
                TraceEvent::new(
                    1,
                    TraceEventKind::ModelThought,
                    "Plan Thought",
                    "SECRET_MODEL_THOUGHT_456",
                ),
            );
            store.push_event(
                &id,
                TraceEvent::new(1, TraceEventKind::ToolCall, "Tool: type_text", "")
                    .with_tool("type_text", serde_json::json!({"text": "SECRET_TOOL_ARG_789"})),
            );
            store.push_event(
                &id,
                TraceEvent::new(1, TraceEventKind::ToolResult, "Action", "SECRET_TOOL_RESULT_000"),
            );
            let attempt = store.start_attempt(&id, CorrelationIds::default());
            store.finish_attempt(
                &id,
                attempt,
                AttemptOutcome::Completed,
                42,
                Some("SECRET_ATTEMPT_NOTE".into()),
            );
            store.record_image_telemetry(
                &id,
                ImageTelemetry {
                    source: ImageSourceKind::ExplicitScreenshot,
                    step: 1,
                    width: 640,
                    height: 360,
                    encoded_bytes: 8192,
                    request_bytes: Some(8192),
                    hash_fnv64: fnv1a_64(b"frame"),
                    encode_ms: 8,
                    provider_delivered: true,
                    monotonic_ms: Some(12),
                },
            );
            store.update_metrics(&id, |m| {
                m.model_calls = 3;
                m.local_actions = 2;
            });
            if i == 54 {
                // Simulate a resumed multi-command session in Recent activity.
                assert!(store.resume(&id, "Task 54").is_some());
                store.push_event(
                    &id,
                    TraceEvent::new(2, TraceEventKind::RunStarted, "Run started", "Goal: Follow-up"),
                );
            }
            store.finish_run(&id, true, format!("Finished {i}"));
        }

        // In-memory store retains full live events for the active session.
        assert!(!store.latest_run().unwrap().events.is_empty());
    }

    // Persisted file omits sensitive trace payloads and leaves no stale temp files behind.
    let raw = std::fs::read_to_string(&path).unwrap();
    for forbidden in [
        "SECRET_DOM_PASSWORD_123",
        "SECRET_MODEL_THOUGHT_456",
        "SECRET_TOOL_ARG_789",
        "SECRET_TOOL_RESULT_000",
        "SECRET_ATTEMPT_NOTE",
        "\"events\"",
    ] {
        assert!(
            !raw.contains(forbidden),
            "persisted history must not contain sensitive payload marker `{forbidden}`"
        );
    }
    let leftover_tmps: Vec<_> = std::fs::read_dir(&dir)
        .unwrap()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
        .collect();
    assert!(leftover_tmps.is_empty(), "atomic replace must not leave .tmp files");

    let reloaded = TraceStore::with_history_path(&path);
    let runs = reloaded.runs();
    assert_eq!(runs.len(), MAX_PERSISTED_RUNS);
    assert_eq!(runs.first().unwrap().goal, "Task 5");
    let last = runs.last().unwrap();
    assert_eq!(last.goal, "Task 54");
    assert_eq!(last.provider, "antigravity");
    assert_eq!(last.model, "gemini-helium");
    assert_eq!(last.reasoning_effort, "low");
    assert_eq!(last.success, Some(true));
    assert_eq!(last.summary.as_deref(), Some("Finished 54"));
    assert!(last.finished_at.is_some());
    assert!(last.total_ms.is_some());
    assert_eq!(last.command_count(), 2);
    assert_eq!(last.metrics.model_calls, 3);
    assert_eq!(last.metrics.local_actions, 2);
    assert!(last.metrics.attempts.is_empty());
    assert!(last.metrics.image_telemetry.is_empty());
    assert!(last.events.is_empty());

    // Simulate a legacy interrupted run persisted with raw events and without completion status.
    let mut interrupted_run = RunTrace::new("Crashed mid-task", "codex", "gpt-6-luna", "low");
    interrupted_run.events.push(TraceEvent::new(
        0,
        TraceEventKind::RunStarted,
        "Run started",
        "Goal: Crashed mid-task",
    ));
    interrupted_run.events.push(TraceEvent::new(
        1,
        TraceEventKind::DomSnapshot,
        "DOM",
        "LEGACY_SENSITIVE_DOM",
    ));
    std::fs::write(&path, serde_json::to_vec(&vec![interrupted_run]).unwrap()).unwrap();
    let recovered = TraceStore::with_history_path(&path);
    assert_eq!(recovered.runs().len(), 1);
    assert_eq!(recovered.runs()[0].success, Some(false));
    assert!(recovered.runs()[0].finished_at.is_some());
    assert_eq!(recovered.runs()[0].command_count(), 1);
    assert!(recovered.runs()[0].events.is_empty());

    // Clearing wipes both memory and disk file.
    recovered.clear().unwrap();
    assert!(recovered.runs().is_empty());
    assert!(!path.exists());

    // Corrupted JSON falls back cleanly to empty history.
    std::fs::write(&path, "{not valid json").unwrap();
    let fallback = TraceStore::with_history_path(&path);
    assert!(fallback.runs().is_empty());

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn failed_clear_keeps_recent_activity_until_retry() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("recent-runs.json");
    let store = TraceStore::with_history_path(&path);
    let id = store.start_run(RunTrace::new("Saved run", "codex", "test", "low"));
    store.finish_run(&id, true, "Done");

    // Force remove_file to fail without relying on platform-specific permissions.
    std::fs::remove_file(&path).unwrap();
    std::fs::create_dir(&path).unwrap();
    assert!(store.clear().is_err());
    assert!(store.get_run(&id).is_some());

    std::fs::remove_dir(&path).unwrap();
    store.clear().unwrap();
    assert!(store.runs().is_empty());
}

#[test]
fn clear_prevents_in_flight_finish_snapshot_from_resurrecting_deleted_traces() {
    use std::sync::atomic::AtomicBool;
    use std::sync::mpsc;

    let dir = std::env::temp_dir().join(format!("buadive-clear-race-test-{}", Uuid::new_v4()));
    let path = dir.join("recent-runs.json");

    let armed = Arc::new(AtomicBool::new(false));
    let (entered_tx, entered_rx) = mpsc::channel();
    let (release_tx, release_rx) = mpsc::channel();
    let release_rx = Arc::new(Mutex::new(release_rx));

    let hook_armed = Arc::clone(&armed);
    let hook_entered = Mutex::new(Some(entered_tx));
    let hook_release = Arc::clone(&release_rx);

    let mut store = TraceStore::with_history_path(&path);
    store.before_persist = Some(Arc::new(move || {
        if hook_armed
            .compare_exchange(true, false, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            if let Some(tx) = hook_entered.lock().take() {
                let _ = tx.send(());
            }
            let _ = hook_release.lock().recv();
        }
    }));

    // Persist an initial run so the history file already exists on disk.
    let run1 = store.start_run(RunTrace::new("Run before clear", "codex", "gpt-6-luna", "low"));
    store.finish_run(&run1, true, "Done 1");
    assert!(path.exists());

    // Start a second run, arm the pause point right after `finish_run` clones the snapshot
    // and releases `inner.write()`, then run `clear()` before the stale snapshot persists.
    let run2 = store.start_run(RunTrace::new("In-flight run", "codex", "gpt-6-luna", "low"));
    armed.store(true, Ordering::SeqCst);

    let worker_store = store.clone();
    let worker = std::thread::spawn(move || {
        worker_store.finish_run(&run2, true, "Done 2");
    });

    entered_rx
        .recv()
        .expect("finish_run should reach the post-snapshot persistence seam");

    store.clear().unwrap();
    assert!(store.runs().is_empty());
    assert!(!path.exists(), "clear() must delete the persisted history file");

    // Let the stale finish snapshot resume; it must observe the newer generation and skip writing.
    release_tx.send(()).unwrap();
    worker.join().unwrap();

    assert!(
        !path.exists(),
        "stale pre-clear snapshot must never resurrect deleted traces on disk"
    );
    assert!(store.runs().is_empty());
    assert!(TraceStore::with_history_path(&path).runs().is_empty());

    // A new run started and finished after clear() persists cleanly on its own.
    let run3 = store.start_run(RunTrace::new("Run after clear", "codex", "gpt-6-luna", "low"));
    store.finish_run(&run3, true, "Done 3");
    let reloaded = TraceStore::with_history_path(&path).runs();
    assert_eq!(reloaded.len(), 1);
    assert_eq!(reloaded[0].goal, "Run after clear");

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn older_finish_snapshot_cannot_overwrite_newer_finish_on_disk() {
    use std::sync::atomic::AtomicBool;
    use std::sync::mpsc;

    let dir = std::env::temp_dir().join(format!("buadive-order-race-test-{}", Uuid::new_v4()));
    let path = dir.join("recent-runs.json");

    let armed = Arc::new(AtomicBool::new(true));
    let (entered_tx, entered_rx) = mpsc::channel();
    let (release_tx, release_rx) = mpsc::channel();
    let release_rx = Arc::new(Mutex::new(release_rx));

    let hook_armed = Arc::clone(&armed);
    let hook_entered = Mutex::new(Some(entered_tx));
    let hook_release = Arc::clone(&release_rx);

    let mut store = TraceStore::with_history_path(&path);
    store.before_persist = Some(Arc::new(move || {
        if hook_armed
            .compare_exchange(true, false, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            if let Some(tx) = hook_entered.lock().take() {
                let _ = tx.send(());
            }
            let _ = hook_release.lock().recv();
        }
    }));

    let run1 = store.start_run(RunTrace::new("Older run", "codex", "gpt-6-luna", "low"));
    let worker_store = store.clone();
    let worker = std::thread::spawn(move || {
        worker_store.finish_run(&run1, true, "Done older");
    });

    entered_rx
        .recv()
        .expect("older finish_run should pause after taking snapshot");

    // Newer run completes and persists while the older snapshot is still paused.
    let run2 = store.start_run(RunTrace::new("Newer run", "codex", "gpt-6-luna", "low"));
    store.finish_run(&run2, true, "Done newer");

    // Releasing the older finish must not overwrite the newer snapshot on disk.
    release_tx.send(()).unwrap();
    worker.join().unwrap();

    let reloaded = TraceStore::with_history_path(&path).runs();
    assert_eq!(reloaded.len(), 2);
    assert_eq!(reloaded[0].goal, "Older run");
    assert_eq!(reloaded[1].goal, "Newer run");

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn chat_reloads_on_the_original_run_without_raw_voice_or_tool_events() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("recent-runs.json");
    let store = TraceStore::with_history_path(&path);
    let id = store.start_run(RunTrace::new("Make a poster", "codex", "test", "low"));
    for (kind, text) in [
        (TraceEventKind::UserUtterance, "private partial"),
        (TraceEventKind::ChatQuestion, "What colour is it?"),
        (TraceEventKind::ToolResult, "private tool data"),
        (TraceEventKind::AssistantReply, "Blue on white."),
    ] {
        store.push_event(&id, TraceEvent::new(2, kind, "Test", text));
    }
    store.finish_run(&id, true, "Saved");
    let raw = std::fs::read_to_string(&path).unwrap();
    assert!(!raw.contains("private"));
    let restored = TraceStore::with_history_path(&path).get_run(&id).unwrap();
    assert_eq!(restored.goal, "Make a poster");
    assert!(restored.events.is_empty());
    assert_eq!(restored.dialogue.len(), 2);
    assert!(restored.dialogue[0].from_user);
    assert_eq!(restored.dialogue[0].text, "What colour is it?");
    assert!(!restored.dialogue[1].from_user);
    assert_eq!(restored.dialogue[1].text, "Blue on white.");
}
