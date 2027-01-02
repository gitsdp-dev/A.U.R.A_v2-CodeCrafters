//! Live turn runtime helpers: session preparation, settle detection, guarded draft
//! streaming, speculative thought stream, shadow-mode stream reflex and answers to questions
//! asked while a task runs.

pub(crate) mod dialogue;
pub mod draft_stream;
pub mod prepare;
pub mod settle;
pub mod stream_shadow;
pub mod thought_spec;
