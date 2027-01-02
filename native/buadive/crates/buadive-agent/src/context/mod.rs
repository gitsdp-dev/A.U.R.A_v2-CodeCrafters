//! What the model sees around a turn: system prompt, per-model prompt profiles,
//! pointer and Dive-Lens gesture detail, and the background observation ring.

pub mod lens_flow;
pub mod model_profile;
pub mod observer;
pub(crate) mod point;
pub mod prompt;
