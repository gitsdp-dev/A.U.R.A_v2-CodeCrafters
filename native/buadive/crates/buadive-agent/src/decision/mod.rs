//! Deterministic local decision making that answers before any cloud LLM turn:
//! the GS1 controller, the shortcut router, the numbered-control engine and the
//! optional Linux navigation decision model (`jev_navigation`).

pub mod controller;
#[cfg(target_os = "linux")]
pub(crate) mod jev_navigation;
pub(crate) mod local;
pub mod numbers;
