//! Provider layer for A.U.R.A.'s vendored BUADive engine.
//!
//! Supports the three provider options requested for A.U.R.A. Screen Control:
//! 1. Coding Agent CLIs (`byos/`: Antigravity `agy`, Claude Code `claude`, Codex `codex`)
//! 2. A.U.R.A.'s Gemini API key (via JSON-RPC `bridge.rs` — key never enters Rust)
//! 3. Dedicated Screen-Control Gemini API key (via JSON-RPC `bridge.rs` — key never enters Rust)

pub mod bridge;
pub mod byok;
pub mod byos;
pub mod decision;
pub mod discovery;
pub mod engine;
pub mod local;
pub mod parsing;
pub mod types;
mod usage;

pub use bridge::{
    build_bridge_request, invoke_bridge, BoxFuture, BridgeBackend, BridgeCallCounter, BridgeError,
    BridgeImage, BridgeTurnRequest, BridgeTurnResponse,
};
pub use byos::{acp, claude_stream, codex_app};
pub use decision::jev;
pub use discovery::{
    account_env, clean_provider_env, cli_version, command_for_provider,
    login_command_for_provider, login_info, readiness, resolve_executable, spawn_cli_command,
};
pub use engine::ProviderEngine;
pub use local::{local_reflex, onejev};
pub use parsing::{plan, ril, stream_parser};

pub use cli_version::{check_version, CliVersion, OutdatedCli};
pub use local_reflex::{
    discover_local_reflex, reflex_pack_dir, LocalReflexClient, LocalReflexReply, LocalReflexStatus,
};
pub use onejev::{
    discover_dive_vision, discover_onejev, onejev_pack_dir, shared_onejev, vision_pack_dir,
    LiveVisualEyeSummary, OneJevClient, OneJevStatus, VisualCheckResult,
};
pub use plan::{extract_decision, AgentDecision, PlannedStep};
pub use readiness::{ReadinessCache, ReadinessKey};
pub use ril::{
    parse_reflex_ril, scale_normalized_vision_decision, EscalateKind, ReflexDecision,
    RilStreamParser,
};
pub use stream_parser::{
    is_allowed_tool, is_consequential_label, is_consequential_step, is_message_field,
    is_navigation_tool, is_reversible_early_stream_tool, validate_tool_schema, StreamParseEvent,
    StreamedAction, StreamingActionParser,
};
pub use types::{
    ChatImage, ContextFill, ModelInfo, ProviderCapabilities, ProviderStatus, TurnDelta,
    TurnRequest, TurnResponse,
};
