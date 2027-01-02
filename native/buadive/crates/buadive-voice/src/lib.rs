//! Slimmed steering-only subset of upstream `buadive-voice`.
//!
//! A.U.R.A. uses its own Python voice/wake-word pipeline (no second speech model,
//! no audio capture crates, and no GPL `tinyasr` dependency). Only the pure-text
//! audience classification, speech-correction helpers, ring buffer (for replay
//! tests), and incremental steering logic are kept here.

pub mod audience;
pub mod corrector;
pub mod ring;
pub mod steerer;

pub use corrector::{ContextSpeechCorrector, CorrectionContext, CorrectionOutcome};
pub use ring::{AudioRingBuffer, TimestampedFrame};
pub use steerer::{
    classify_dormant_wake, classify_speech_signal, has_actionable_text, next_session,
    DormantWakeDecision, FinalizedSpeech, IncrementalWordSteerer, SteerDecision,
};
