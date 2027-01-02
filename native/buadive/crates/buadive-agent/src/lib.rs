//! Agent layer for BUA Dive.
//!
//! Organized by what each module does, with the three entry points left at the root
//! (`harness.rs` — the run loop, `executor.rs` — desktop tools, `lib.rs` — this facade):
//!
//!   context/    what the model sees: prompt, per-model profiles, pointer/lens detail,
//!               background observation ring
//!   runtime/    per-turn live helpers: prepare, settle, draft stream, thought stream,
//!               shadow-mode stream reflex
//!   decision/   deterministic local decisions before any cloud turn: controller, local
//!               shortcuts, numbered controls, navigation decision model
//!   safety/     consent, execution gate, reflex guard, loop detection, verification
//!   plans/      planner-step handling: native drawing tools, cheap-model plan guards
//!   tasks/      long-lived state: paused goals, task record, session chain, recall
//!   games/      built-in game engines (chess, tic-tac-toe, falling blocks, gameplay)
//!   testing/    fixtures, Dive Arena replay benchmark, sandbox harness, boundary tests
//!
//! The flat module names below (`buadive_agent::prompt`, `::gate`, `::numbers`,
//! `::controller`, ...) are the stable public API for other crates and the internal
//! `crate::<module>` paths; keep the aliases when moving files between categories.

pub mod context;
pub mod decision;
pub mod games;
pub mod plans;
pub mod runtime;
pub mod safety;
pub mod tasks;
pub mod testing;

pub mod executor;
pub mod harness;

pub use context::{lens_flow, model_profile, observer, prompt};
pub(crate) use context::point;

pub use decision::controller;
#[cfg(target_os = "linux")]
pub(crate) use decision::jev_navigation;
pub(crate) use decision::local;
pub use decision::numbers;

pub(crate) use games::{bot, search};
#[cfg(target_os = "linux")]
pub(crate) use games::{linux_blocks, linux_board, linux_gameplay};
pub use games::tictactoe;

pub use plans::plan_guard;
pub(crate) use plans::shapes;

pub(crate) use runtime::dialogue;
pub use runtime::{draft_stream, prepare, settle, stream_shadow, thought_spec};

pub(crate) use safety::{consent, route_watch};
pub use safety::{gate, reflex_guard, verify};

pub use tasks::task_record;
pub(crate) use tasks::{agenda, session_chain, session_recall};

pub use testing::{arena, fixture, sandbox};

pub use arena::{run_dive_arena, ArenaReport, ArenaScenarioOutcome};
pub use executor::{ExecutedAction, ToolExecutor};
pub use agenda::PausedTaskStatus;
pub use harness::{AgentHarness, AgentRunOutcome, LiveStatus, SessionTurn};
pub use prompt::system_prompt;
pub use sandbox::{
    run_sandbox_deterministic_tests, run_sandbox_window_process, run_test_case, SandboxHandle,
    TestCaseResult, TestMode,
};
pub use task_record::TaskRecord;
