pub mod app_command;
pub mod app_notes;
pub mod config;
pub mod hardware;
pub mod languages;
pub mod memory;
pub mod network;
pub mod paths;
pub mod process;
pub mod steer;
pub mod trace;

pub use app_command::AppCommand;
pub use app_notes::{sanitize_note_line, AppNoteEntry, AppNotesStore};
pub use config::{
    default_excluded_apps, find_moonshine_medium, is_excluded_app, is_local_url, moonshine_medium_installed,
    AppConfig, ByokConfig, CustomSpeechModel, CustomSttApiConfig, Dive4ExperimentsConfig, HotkeyConfig, NotchMode,
    ProviderKind, ReasoningEffort, SpeechModel, SpeechOutput, SttBackend, UiLanguage, VoiceConfig,
    VoiceFeedbackMode,
};
pub use languages::{arabic, bengali, chinese, french, hebrew, indonesian, romanian, russian, turkish};
pub use memory::{MemoryHit, MemoryStore, RecentVisit};
pub use network::{
    detect_quota_or_rate_limit, diagnose_provider_error, diagnose_slow_turn, FailureDiagnosis,
    NetworkMonitor, NetworkSnapshot, NetworkStatus,
};
pub use steer::{ControlPriority, SteerEvent, SteerSignal, SteerSource, SteeringHub};
pub use trace::{
    fnv1a_64, AttemptOutcome, AttemptSpan, CorrelationIds, ImageSourceKind, ImageTelemetry,
    LatencyStats, RunMetrics, RunTrace, TraceEvent, TraceEventKind, TraceStore, VerificationState,
    TRACE_SCHEMA_VERSION,
};

pub use uuid::Uuid;

/// The English phrase the local matchers know for a Russian, Arabic, Bengali, Turkish, Chinese,
/// Hebrew, Indonesian, Romanian or French one.
pub fn to_english(raw: &str) -> Option<String> {
    russian::interpret(raw)
        .or_else(|| arabic::interpret(raw))
        .or_else(|| bengali::interpret(raw))
        .or_else(|| turkish::interpret(raw))
        .or_else(|| chinese::interpret(raw))
        .or_else(|| hebrew::interpret(raw))
        .or_else(|| indonesian::command(raw).map(Into::into))
        .or_else(|| romanian::interpret(raw))
        .or_else(|| french::interpret(raw))
}

#[cfg(target_os = "linux")]
pub mod linux;
