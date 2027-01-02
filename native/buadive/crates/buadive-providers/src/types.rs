use crate::cli_version::OutdatedCli;
use buadive_core::{ProviderKind, ReasoningEffort};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelInfo {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub description: String,
    /// Reasoning effort levels supported by this specific model (e.g. ["low","medium","high","xhigh"]).
    /// Empty means the model does not expose a separate reasoning effort selector.
    #[serde(default)]
    pub supported_efforts: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProviderStatus {
    pub kind: ProviderKind,
    pub id: String,
    pub label: String,
    pub short_label: String,
    pub command: String,
    pub executable_path: Option<String>,
    pub installed: bool,
    /// Set when the CLI is too old to sign in or run. Its account is then not probed. Kept until a
    /// supported version is confirmed, even while the executable is missing: see `needs_update`.
    #[serde(default)]
    pub outdated: Option<OutdatedCli>,
    /// None for unsupported probes, timeouts and unrecognized CLI errors.
    #[serde(default)]
    pub signed_in: Option<bool>,
    #[serde(skip)]
    pub account_email: Option<String>,
    pub login_command: String,
    pub protocol: String,
    pub supports_effort: bool,
    pub effort_levels: Vec<String>,
    pub supports_vision: bool,
    pub models: Vec<ModelInfo>,
    pub source: String,
}

impl ProviderStatus {
    /// The update to offer. A CLI that has been removed is missing, not outdated.
    pub fn needs_update(&self) -> Option<&OutdatedCli> {
        self.outdated.as_ref().filter(|_| self.installed)
    }
}

#[derive(Debug, Clone)]
pub struct ChatImage {
    pub mime_type: String,
    pub base64_data: String,
}

#[derive(Debug, Clone)]
pub struct TurnRequest {
    pub system_prompt: String,
    pub prompt: String,
    pub images: Vec<ChatImage>,
    pub model: String,
    pub effort: ReasoningEffort,
    /// Only Codex transports read this per-turn override.
    pub codex_fast: bool,
    /// True on step 1 of a task (starts a fresh session on warm ACP); false reuses the warm task session!
    pub new_session: bool,
}

#[derive(Debug, Clone)]
pub enum TurnDelta {
    Thought(String),
    Text(String),
}

/// How full a model's conversation is after a call, where the transport reports it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ContextFill {
    /// Tokens the next call starts from: the last call's input and output.
    pub used: u64,
    pub window: Option<u64>,
}

#[derive(Debug, Clone)]
pub struct TurnResponse {
    pub raw_text: String,
    pub thoughts: String,
    pub elapsed_ms: u64,
    pub context: Option<ContextFill>,
}

/// Capabilities advertised by a provider transport (DIVE2.md §3).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProviderCapabilities {
    /// Whether this provider reliably streams ordered text/action tokens incrementally.
    pub supports_streaming_actions: bool,
    /// Whether this provider can run background sidecar compaction without interrupting the main turn.
    pub supports_sidecar_compaction: bool,
    /// Whether the provider keeps a warm persistent process/HTTP pool across turns.
    pub supports_persistent_session: bool,
}

impl ProviderCapabilities {
    pub fn for_kind(kind: &ProviderKind) -> Self {
        match kind {
            ProviderKind::Antigravity
            | ProviderKind::Cursor
            | ProviderKind::Grok
            | ProviderKind::Kiro
            | ProviderKind::OpenCode => Self {
                supports_streaming_actions: true,
                supports_sidecar_compaction: true,
                supports_persistent_session: true,
            },
            ProviderKind::Codex | ProviderKind::Claude => Self {
                supports_streaming_actions: true,
                supports_sidecar_compaction: false,
                supports_persistent_session: true,
            },
            ProviderKind::OpenAiByok | ProviderKind::AnthropicByok | ProviderKind::GeminiByok => Self {
                supports_streaming_actions: true,
                supports_sidecar_compaction: true,
                supports_persistent_session: true,
            },
            ProviderKind::FreebuffByok => Self {
                supports_streaming_actions: false,
                supports_sidecar_compaction: true,
                supports_persistent_session: true,
            },
            ProviderKind::Pi => Self {
                supports_streaming_actions: false,
                supports_sidecar_compaction: false,
                supports_persistent_session: false,
            },
        }
    }
}
