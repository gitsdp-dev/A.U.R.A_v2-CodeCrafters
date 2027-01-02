//! Minimal pure helper module retained for `codex_app.rs` (`openai_reasoning_effort`).
//! Direct HTTP API key clients remain in Python so Gemini API keys never enter Rust.

pub mod client {
    use buadive_core::ReasoningEffort;

    pub(crate) fn openai_reasoning_effort(model: &str, effort: ReasoningEffort) -> &'static str {
        if effort == ReasoningEffort::None {
            let m = model.trim().to_ascii_lowercase();
            if ["o1", "o3", "o4"].iter().any(|p| m.starts_with(p))
                || ["astra", "gpt-6.1-sol", "gpt-6.2-sol"].iter().any(|p| m.contains(p))
            {
                return "low";
            }
        }
        effort.as_str()
    }
}
