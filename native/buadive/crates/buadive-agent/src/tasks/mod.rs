//! Long-lived task and session state: the paused-goal stack, task records, the
//! session chain saved to disk and session-local recall.

pub(crate) mod agenda;
pub(crate) mod session_chain;
pub(crate) mod session_recall;
pub mod task_record;
