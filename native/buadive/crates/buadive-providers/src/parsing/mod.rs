//! Model-output parsing: raw text, JSONL / streamed records and the RIL dialect
//! into typed `PlannedStep` / `AgentDecision` / `ReflexDecision` values.

pub mod plan;
pub mod ril;
pub mod stream_parser;
