//! Dive 3 Phase 4 cache-safe per-model prompt profiles and opt-in 1-turn stuck escalation.
//!
//! Keeps the shared `SYSTEM_PROMPT` prefix byte-for-byte identical across turns so Anthropic /
//! OpenAI / Gemini prompt caches stay hot, while appending at most a concise (<= 220 token)
//! family addendum tuned for cheap low-reasoning models (`GPT-6 Luna Low`, `Gemini Helium Low`,
//! `Claude Haiku`, and local VLMs like `Qwen3-VL`).

use buadive_core::{ProviderKind, ReasoningEffort};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ModelFamily {
    Gpt6LunaLow,
    GeminiHeliumLow,
    ClaudeSonnetLow,
    ClaudeHaiku,
    LocalVlm,
    Standard,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ModelPromptProfile {
    pub family: ModelFamily,
    pub label: &'static str,
    pub prefer_set_of_mark: bool,
    pub addendum: &'static str,
}

impl ModelPromptProfile {
    pub fn for_model(provider: &ProviderKind, model: &str, effort: ReasoningEffort) -> Self {
        let m = model.trim().to_ascii_lowercase();
        let is_low = matches!(effort, ReasoningEffort::None | ReasoningEffort::Low);

        // A whole word: "gemini" must not count as a "mini" model.
        let mini = m.split(|c: char| !c.is_ascii_alphanumeric()).any(|word| word == "mini");

        if m.contains("luna") || (matches!(provider, ProviderKind::Codex | ProviderKind::OpenAiByok) && is_low && (mini || m.contains("nano") || m.contains("gpt-6"))) {
            return Self {
                family: ModelFamily::Gpt6LunaLow,
                label: "GPT-6 Luna Low",
                prefer_set_of_mark: true,
                addendum: "\n[PROFILE: GPT-6 LUNA LOW]\n- Prefer compact multi-step JSON batches for deterministic clicks/typing; attach optional `expect_text`/`expect_window` checks after risky clicks so failures stop immediately.\n- When asked to click, type, or operate an app on screen, ALWAYS emit the actual tool actions first — NEVER answer from mental math or claim done without executing the requested UI actions.\n- For visual fallbacks, pick numbered Set-of-Mark badges (`click {\"number\":7}`) or exact UIA IDs instead of estimating pixels.\n- Keep `thought` <= 12 words (or omit on trivial clicks/games).",
            };
        }

        if m.contains("helium") || (matches!(provider, ProviderKind::Antigravity | ProviderKind::GeminiByok) && is_low && m.contains("flash")) {
            return Self {
                family: ModelFamily::GeminiHeliumLow,
                label: "Gemini Helium Low",
                prefer_set_of_mark: true,
                addendum: "\n[PROFILE: GEMINI HELIUM LOW]\n- Output strictly ONE raw JSON object with valid double-quoted keys (no markdown fences, no commentary).\n- Always read `LAYER: Dialog/Sheet/Menu` nodes FIRST before touching underlying window controls.\n- Never repeat a failed click ID; use Set-of-Mark badge numbers (`click {\"number\":N}`) or `screenshot {\"resolution\":\"360p\",\"som\":true}` if a control is missing.",
            };
        }

        // Sonnet 5.6 cannot turn thinking off and still thinks for seconds at low effort, which
        // loses timed steps. The last line is Anthropic's documented way to ask for less of it.
        if is_low && (m.contains("sonnet-5-6") || m == "sonnet") {
            return Self {
                family: ModelFamily::ClaudeSonnetLow,
                label: "Claude Sonnet 5.6 / Low",
                prefer_set_of_mark: true,
                addendum: "\n[PROFILE: CLAUDE SONNET]\n- Keep plans crisp and batched; rely on live UIA IDs and Set-of-Mark badge numbers rather than coordinate math.\n- Stop and report truthfully if a control is missing or protected.\n- When something failed, read the reason on screen and fix it before trying that action again.\n- Use zero thinking. Go on instinct and reply immediately. Even one line of thinking is too slow. The one exception is arithmetic that takes several steps: always work that out in your thinking, using only numbers. Your reply should still be complete. If you're missing information, look it up before you reply.",
            };
        }

        if m.contains("haiku") || (matches!(provider, ProviderKind::Claude | ProviderKind::AnthropicByok) && is_low) {
            return Self {
                family: ModelFamily::ClaudeHaiku,
                label: "Claude Haiku / Low",
                prefer_set_of_mark: true,
                addendum: "\n[PROFILE: CLAUDE HAIKU]\n- Keep plans crisp and batched; rely on live UIA IDs and Set-of-Mark badge numbers rather than coordinate math.\n- Stop and report truthfully if a control is missing or protected.",
            };
        }

        const COMPACT_HINTS: &[&str] = &[
            "qwen", "llava", "internvl", "local", "ollama", "llama", "deepseek",
            "mistral", "gemma", "phi", "kimi", "glm", "holo", "sleight", "free",
            "flash", "nano", "lite", "2b", "3b", "4b", "7b", "8b", "9b",
            "14b", "27b", "32b", "35b", "70b",
        ];
        if mini || COMPACT_HINTS.iter().any(|h| m.contains(h)) {
            return Self {
                family: ModelFamily::LocalVlm,
                label: "Compact / Open-Weight",
                prefer_set_of_mark: true,
                addendum: "\n[PROFILE: COMPACT MODEL]\n- Output strictly ONE raw JSON object with valid double-quoted keys (no markdown fences or trailing commas).\n- Prefer UIA `id` or Set-of-Mark `number` (`{\"tool\":\"click\",\"args\":{\"number\":3}}`) over raw x/y pixel guesses.\n- Never repeat a failed click ID; inspect `LAYER: Dialog/Sheet/Menu` first or request `screenshot {\"resolution\":\"360p\",\"som\":true}` if a target is missing.",
            };
        }

        Self {
            family: ModelFamily::Standard,
            label: "Standard",
            prefer_set_of_mark: false,
            addendum: "",
        }
    }

    /// Appends the model-specific addendum strictly AFTER the shared `base_prompt` so
    /// prefix-based KV/prompt caches remain 100% intact.
    pub fn build_system_prompt(&self, base_prompt: &str) -> String {
        if self.addendum.is_empty() {
            base_prompt.to_string()
        } else {
            let mut out = String::with_capacity(base_prompt.len() + self.addendum.len());
            out.push_str(base_prompt);
            out.push_str(self.addendum);
            out
        }
    }
}

/// Long requests, and those about tables, summaries or comparisons, need a plan. Short commands don't.
pub fn complex_task(goal: &str) -> bool {
    const LONG: usize = 15;
    const KINDS: &[&str] = &[
        "spreadsheet", "summary", "summarize", "compare", "analyze", "analyse", "presentation", "organize",
    ];
    let goal = goal.to_lowercase();
    goal.split_whitespace().count() >= LONG
        || goal.split(|c: char| !c.is_alphanumeric()).any(|word| KINDS.contains(&word))
}

/// Tracks consecutive stuck turns (`stale_target`, parse error, or repeated no-progress action)
/// and triggers **exactly one** recovery turn on `stuck_escalation_model` before returning
/// immediately to the cheap default model (DIVE3 §3.4).
#[derive(Debug, Default, Clone)]
pub struct EscalationTracker {
    consecutive_stuck: usize,
    escalated_turns_used: usize,
    escalate_next: bool,
    max_escalations_per_run: usize,
}

impl EscalationTracker {
    pub fn new(max_escalations_per_run: usize) -> Self {
        Self {
            consecutive_stuck: 0,
            escalated_turns_used: 0,
            escalate_next: false,
            max_escalations_per_run,
        }
    }

    /// Record a failed / stale / repeated no-progress turn. After 2 consecutive stuck turns
    /// (and if an escalation model is configured), arms a single recovery escalation turn.
    pub fn record_stuck(&mut self, escalation_model: &str) -> bool {
        self.consecutive_stuck += 1;
        if !escalation_model.trim().is_empty()
            && self.consecutive_stuck >= 2
            && self.escalated_turns_used < self.max_escalations_per_run
        {
            self.escalate_next = true;
            return true;
        }
        false
    }

    /// Gives the next turn to the stronger model, because the task itself is complex.
    pub fn arm(&mut self) {
        self.escalate_next = true;
    }

    /// Record real forward progress, resetting the stuck streak immediately.
    pub fn record_progress(&mut self) {
        self.consecutive_stuck = 0;
        self.escalate_next = false;
    }

    /// Resolves the model ID to use for the upcoming turn. If an escalation turn is armed,
    /// consumes it immediately so the *following* turn drops right back to `base_model`.
    pub fn select_turn_model<'a>(&mut self, base_model: &'a str, escalation_model: &'a str) -> (&'a str, bool) {
        let esc = escalation_model.trim();
        if self.escalate_next && !esc.is_empty() && !esc.eq_ignore_ascii_case(base_model.trim()) {
            self.escalate_next = false;
            self.consecutive_stuck = 0;
            self.escalated_turns_used += 1;
            return (esc, true);
        }
        (base_model, false)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_shared_prompt_prefix_for_prompt_caching() {
        let base = "BASE SYSTEM PROMPT";
        for (prov, model, effort, fam) in [
            (ProviderKind::Codex, "gpt-6-luna", ReasoningEffort::Low, ModelFamily::Gpt6LunaLow),
            (ProviderKind::Antigravity, "gemini-helium", ReasoningEffort::Low, ModelFamily::GeminiHeliumLow),
            (ProviderKind::Claude, "claude-haiku-5-5", ReasoningEffort::Low, ModelFamily::ClaudeHaiku),
            (ProviderKind::Claude, "claude-sonnet-5-6", ReasoningEffort::None, ModelFamily::ClaudeSonnetLow),
            (ProviderKind::Claude, "claude-sonnet-5-6", ReasoningEffort::High, ModelFamily::Standard),
            (ProviderKind::OpenAiByok, "qwen3-vl-8b", ReasoningEffort::Low, ModelFamily::LocalVlm),
            (ProviderKind::OpenAiByok, "llama-3.3-70b-versatile", ReasoningEffort::Low, ModelFamily::LocalVlm),
            (ProviderKind::OpenCode, "opencode/deepseek-v4.1-flash-free", ReasoningEffort::Low, ModelFamily::LocalVlm),
            (ProviderKind::OpenAiByok, "holo4-35b-a3b", ReasoningEffort::Low, ModelFamily::LocalVlm),
            (ProviderKind::OpenAiByok, "sleight-2b", ReasoningEffort::Low, ModelFamily::LocalVlm),
            (ProviderKind::OpenAiByok, "gemini-2.5-pro", ReasoningEffort::Low, ModelFamily::Standard),
            (ProviderKind::Antigravity, "gemini-3-pro", ReasoningEffort::High, ModelFamily::Standard),
            (ProviderKind::Codex, "gpt-6-pro", ReasoningEffort::High, ModelFamily::Standard),
        ] {
            let prof = ModelPromptProfile::for_model(&prov, model, effort);
            assert_eq!(prof.family, fam);
            let full = prof.build_system_prompt(base);
            assert!(full.starts_with(base), "cache prefix must stay byte-identical");
            assert!(prof.addendum.len() < 700, "addendum must stay compact");
        }
    }

    #[test]
    fn only_demanding_requests_are_complex() {
        for goal in [
            "Compare the prices on these two pages",
            "Find last month's electricity bill in Downloads, rename it with today's date and move it to Documents",
            "Summarize this page",
        ] {
            assert!(complex_task(goal), "{goal}");
        }
        for goal in [
            "Open YouTube and look for a guitar tutorial",
            "Open the comparison",
            "Reply to Ana that I'm on my way",
            "",
        ] {
            assert!(!complex_task(goal), "{goal}");
        }
    }

    #[test]
    fn a_complex_task_gets_one_strong_turn() {
        let (base, strong) = ("gemini-3.5-flash-lite", "gemini-helium");
        let mut tracker = EscalationTracker::new(2);
        tracker.arm();
        assert_eq!(tracker.select_turn_model(base, strong), (strong, true));
        assert_eq!(tracker.select_turn_model(base, strong), (base, false));
    }

    #[test]
    fn escalates_for_single_recovery_turn_then_returns_to_cheap_model() {
        let mut tracker = EscalationTracker::new(2);
        assert_eq!(tracker.select_turn_model("gemini-helium", "gemini-neon"), ("gemini-helium", false));
        assert!(!tracker.record_stuck("gemini-neon"));
        assert!(tracker.record_stuck("gemini-neon"));
        // Next turn escalates ONCE
        assert_eq!(tracker.select_turn_model("gemini-helium", "gemini-neon"), ("gemini-neon", true));
        // Immediately returns to cheap model on following turn!
        assert_eq!(tracker.select_turn_model("gemini-helium", "gemini-neon"), ("gemini-helium", false));
        // Progress resets streak cleanly
        tracker.record_stuck("gemini-neon");
        tracker.record_progress();
        assert!(!tracker.record_stuck("gemini-neon"));
    }
}
