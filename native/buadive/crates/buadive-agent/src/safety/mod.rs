//! Safety and verification: consent, the desktop execution gate, the local-reflex
//! guard, repeated-path loop detection and post-action verification.

pub(crate) mod consent;
pub mod gate;
pub mod reflex_guard;
pub(crate) mod route_watch;
pub mod verify;
