//! The session as one long-running chain. Every request, action, result, reply and set of
//! handoff notes goes into one transcript, saved to disk so a relaunch continues it. A
//! conversation that nears the model's window, or a switch to another model, starts from that
//! transcript, the way UniversalResume carries a chat from one coding agent to the next.

use std::collections::VecDeque;
use std::path::Path;

use buadive_core::{ByokConfig, ProviderKind, ReasoningEffort};
use buadive_providers::ContextFill;
use buadive_uia::UiSnapshot;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::harness::SessionTurn;
use crate::session_recall::Recall;

/// A conversation is replaced once it fills this share of the model's window.
const REPLACE_AT_PERCENT: u64 = 75;
/// Backstop for very long conversations whose size is reported.
const MAX_TURNS_WHEN_SIZED: usize = 600;

const MAX_ENTRIES: usize = 400;
const INPUT_CHARS: usize = 300;
const OUTPUT_CHARS: usize = 600;
/// Page and file text is often the fact the task needs later.
const PAGE_CHARS: usize = 1500;
const NOTES_CHARS: usize = 6000;

/// The model's window in tokens. `BUADIVE_CONTEXT_WINDOW` overrides it, to test
/// replacement without filling a real one.
pub(crate) fn context_window(provider: &ProviderKind, model: &str, reported: Option<u64>) -> u64 {
    std::env::var("BUADIVE_CONTEXT_WINDOW")
        .ok()
        .and_then(|value| value.trim().parse().ok())
        .or(reported)
        .unwrap_or(match provider {
            ProviderKind::Claude if model.contains("[1m]") => 1_000_000,
            ProviderKind::Claude => 200_000,
            ProviderKind::Codex => 256_000,
            _ => 128_000,
        })
}

/// Whether the next turn should start a fresh conversation. Transports that report no size
/// go by `turn_cap`.
pub(crate) fn replace_due(context: Option<ContextFill>, window: u64, turns: usize, turn_cap: usize) -> bool {
    match context {
        Some(fill) => {
            fill.used.saturating_mul(100) >= window.saturating_mul(REPLACE_AT_PERCENT)
                || turns >= MAX_TURNS_WHEN_SIZED
        }
        None => turns >= turn_cap,
    }
}

/// Shortly before a replacement, when the next session is worth warming.
pub(crate) fn replace_near(context: Option<ContextFill>, window: u64, turns: usize, warm_turn: usize) -> bool {
    match context {
        Some(fill) => fill.used.saturating_mul(100) >= window.saturating_mul(REPLACE_AT_PERCENT - 5),
        None => turns >= warm_turn,
    }
}

/// The provider conversation that is live, so it can write notes before it is left.
#[derive(Clone)]
pub(crate) struct LiveModel {
    pub provider: ProviderKind,
    pub account: Option<uuid::Uuid>,
    pub cli_isolation: bool,
    pub byok: ByokConfig,
    pub model: String,
    pub effort: ReasoningEffort,
    pub codex_fast: bool,
    pub system_prompt: String,
}

impl std::fmt::Debug for LiveModel {
    /// Leaves out the API settings, which hold keys.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "LiveModel({} {})", self.provider.id(), self.model)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
enum Kind {
    User,
    Action,
    Reply,
    Notes,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Entry {
    at: i64,
    kind: Kind,
    text: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(crate) struct Transcript {
    entries: VecDeque<Entry>,
}

impl Transcript {
    pub fn user(&mut self, goal: &str) {
        let goal = clip(goal.trim(), NOTES_CHARS);
        if goal.is_empty() {
            return;
        }
        if let Some(last) = self.entries.back_mut() {
            // Speech still arriving extends the same request.
            if last.kind == Kind::User && goal.starts_with(&last.text) {
                last.text = goal;
                return;
            }
        }
        let repeated = self.entries.iter().rev().find(|e| e.kind == Kind::User).is_some_and(|e| e.text == goal);
        if !repeated {
            self.push(Kind::User, goal);
        }
    }

    /// One tool call and what came of it. `secret` keeps its input out.
    pub fn action(&mut self, tool: &str, args: &Value, output: &str, secret: bool) {
        if tool == "done" {
            return;
        }
        let input = if secret {
            "[hidden]".to_string()
        } else if args.as_object().is_some_and(|map| map.is_empty()) || args.is_null() {
            String::new()
        } else {
            clip(&args.to_string(), INPUT_CHARS)
        };
        let limit = if matches!(tool, "read_page" | "read_file") { PAGE_CHARS } else { OUTPUT_CHARS };
        let output = clip(&output.trim().replace('\n', " / "), limit);
        self.push(Kind::Action, format!("▸ {tool} {input} ⎿ {output}"));
    }

    pub fn reply(&mut self, text: &str) {
        let text = clip(text.trim(), NOTES_CHARS);
        if !text.is_empty() {
            self.push(Kind::Reply, text);
        }
    }

    pub fn notes(&mut self, text: &str) {
        let text = clip(text.trim(), NOTES_CHARS);
        if !text.is_empty() {
            self.push(Kind::Notes, text);
        }
    }

    /// The newest entries that fit `budget` characters, oldest first. `from_notes` starts at
    /// the latest handoff notes, which stand for everything before them.
    pub fn render(&self, budget: usize, from_notes: bool) -> String {
        let notes = from_notes.then(|| self.entries.iter().rposition(|e| e.kind == Kind::Notes)).flatten();
        let head = notes.map(|at| line(&self.entries[at]));
        let start = notes.map_or(0, |at| at + 1);
        let mut used = head.as_ref().map_or(0, |h| h.chars().count());
        let mut lines = Vec::new();
        let mut left_out = 0;
        for (index, entry) in self.entries.iter().enumerate().skip(start).rev() {
            let text = line(entry);
            used += text.chars().count() + 1;
            if used > budget && !lines.is_empty() {
                left_out = index + 1 - start;
                break;
            }
            lines.push(text);
        }
        lines.reverse();
        if left_out > 0 {
            lines.insert(0, format!("({left_out} earlier entries left out; memory_search finds past results)"));
        }
        if let Some(head) = head {
            lines.insert(0, head);
        }
        lines.join("\n")
    }

    fn push(&mut self, kind: Kind, text: String) {
        self.entries.push_back(Entry { at: chrono::Local::now().timestamp(), kind, text });
        while self.entries.len() > MAX_ENTRIES {
            self.entries.pop_front();
        }
    }
}

fn line(entry: &Entry) -> String {
    match entry.kind {
        Kind::User => format!("User ({}): {}", age(entry.at), entry.text),
        Kind::Action => entry.text.clone(),
        Kind::Reply => format!("Assistant: {}", entry.text),
        Kind::Notes => format!("[Handoff notes]\n{}", entry.text),
    }
}

pub(crate) fn age(at: i64) -> String {
    let secs = chrono::Local::now().timestamp().saturating_sub(at);
    match secs {
        ..60 => "just now".into(),
        60..3600 => format!("{}m ago", secs / 60),
        3600..86_400 => format!("{}h ago", secs / 3600),
        _ => format!("{}d ago", secs / 86_400),
    }
}

/// Keeps the start and the end of long text, where the request and its outcome usually are.
fn clip(text: &str, limit: usize) -> String {
    let count = text.chars().count();
    if count <= limit {
        return text.to_string();
    }
    let head: String = text.chars().take(limit * 2 / 3).collect();
    let tail: String = text.chars().skip(count - limit / 3).collect();
    format!("{head} …[{} chars cut]… {tail}", count - limit)
}

/// Whether an action's input must stay out of the saved transcript.
pub(crate) fn is_secret(tool: &str, args: &Value, goal: &str, snap: Option<&UiSnapshot>) -> bool {
    if !matches!(tool, "type_text" | "clipboard_write") {
        return false;
    }
    let id = args.get("id").and_then(Value::as_str);
    let name = args.get("name").and_then(Value::as_str);
    let target = snap.and_then(|s| s.find_node(id, name));
    target.is_some_and(|node| node.is_protected || names_a_secret(&node.name))
        || name.is_some_and(names_a_secret)
        || names_a_secret(goal)
}

fn names_a_secret(label: &str) -> bool {
    label.to_lowercase().split(|c: char| !c.is_alphanumeric()).any(|word| {
        matches!(word, "password" | "passcode" | "passphrase" | "pin" | "cvv" | "cvc" | "otp" | "secret")
    })
}

/// The text of a notes reply, which may still arrive in the action format.
pub(crate) fn notes_text(raw: &str) -> Option<String> {
    let body = raw.trim().trim_start_matches("```json").trim_start_matches("```").trim_end_matches("```").trim();
    let text = if body.starts_with('{') {
        serde_json::from_str::<Value>(body).ok()?.get("done")?.as_str()?.to_string()
    } else {
        body.to_string()
    };
    let text = text.trim();
    (!text.is_empty()).then(|| text.chars().take(NOTES_CHARS).collect())
}

/// What a new conversation needs to carry on: the transcript, under a line saying why it is new.
pub(crate) fn switched(from: &str, to: &str, transcript: &Transcript) -> String {
    format!(
        "[PROVIDER CONTEXT HANDOFF]\nSwitched from {from} to {to} inside the SAME session. Continue the current goal from the live screen without repeating finished work. \"▸\" lines are actions already taken, with \"⎿\" their results.\n{}\n",
        transcript.render(24_000, false)
    )
}

pub(crate) fn restored(saved_at: i64, transcript: &Transcript) -> String {
    format!(
        "[RESTORED SESSION]\nBUA Dive restarted. This is the session saved {}. Use it for follow-ups only; never replay, submit or resume from it alone, and check live targets.\n{}\n",
        age(saved_at),
        transcript.render(10_000, true)
    )
}

/// A session saved to disk.
#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(default)]
pub(crate) struct SavedSession {
    pub saved_at: i64,
    pub goal: String,
    pub summary: String,
    pub success: bool,
    pub model_label: String,
    pub turns: Vec<SessionTurn>,
    pub total_turns: usize,
    pub notes: Option<SavedNotes>,
    pub recent_actions: Vec<String>,
    pub total_actions: usize,
    pub recall: Recall,
    pub transcript: Transcript,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(crate) struct SavedNotes {
    pub summary: String,
    pub covered_turns: usize,
    pub covered_actions: usize,
}

impl SavedSession {
    /// Writes through a temporary file, so a crash leaves the last complete session.
    pub fn save(&self, path: &Path) -> std::io::Result<()> {
        let temporary = path.with_extension("json.tmp");
        std::fs::write(&temporary, serde_json::to_vec(self)?)?;
        std::fs::rename(&temporary, path)
    }

    pub fn load(path: &Path) -> Option<Self> {
        serde_json::from_slice(&std::fs::read(path).ok()?).ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn fill(used: u64) -> Option<ContextFill> {
        Some(ContextFill { used, window: Some(1000) })
    }

    #[test]
    fn a_conversation_is_replaced_by_size_when_it_is_known() {
        assert!(!replace_due(fill(749), 1000, 200, 10));
        assert!(replace_due(fill(750), 1000, 1, 80));
        assert!(replace_near(fill(700), 1000, 1, 76));
        assert!(!replace_near(fill(699), 1000, 1, 76));
        // Without a size, the turn count decides.
        assert!(replace_due(None, 1000, 10, 10));
        assert!(!replace_due(None, 1000, 9, 10));
    }

    #[test]
    fn transcript_keeps_the_newest_and_starts_again_from_notes() {
        let mut log = Transcript::default();
        log.user("Book a room");
        log.user("Book a room for Tuesday at 2");
        log.action("click", &json!({"id": "e1"}), "Clicked Book\nForm opened", false);
        log.action("type_text", &json!({"id": "e2", "text": "hunter2"}), "Typed 7 chars", true);
        log.action("done", &json!({}), "", false);
        let whole = log.render(10_000, false);
        assert_eq!(whole.matches("User (").count(), 1, "{whole}");
        assert!(whole.contains("Tuesday at 2") && whole.contains("Clicked Book / Form opened"));
        assert!(whole.contains("[hidden]") && !whole.contains("hunter2"));

        log.notes("Room chosen: Oak. Remaining: confirm.");
        log.action("click", &json!({"name": "Confirm"}), "Clicked Confirm", false);
        let fresh = log.render(10_000, true);
        assert!(fresh.starts_with("[Handoff notes]\nRoom chosen: Oak"), "{fresh}");
        assert!(fresh.contains("Clicked Confirm") && !fresh.contains("Clicked Book"));
        // The notes survive a budget too small for everything after them.
        for i in 0..20 {
            log.action("scroll", &json!({"amount": i}), "Scrolled", false);
        }
        let tight = log.render(200, true);
        assert!(tight.contains("Room chosen: Oak") && tight.contains("earlier entries left out"), "{tight}");
        assert!(tight.contains("\"amount\":19"));
    }

    #[test]
    fn notes_are_read_from_text_or_the_action_format() {
        assert_eq!(notes_text("Done: opened mail.").as_deref(), Some("Done: opened mail."));
        assert_eq!(notes_text("```json\n{\"done\":\"Step 2 left\"}\n```").as_deref(), Some("Step 2 left"));
        assert_eq!(notes_text("{\"steps\":[]}"), None);
        assert_eq!(notes_text("  "), None);
    }

    #[test]
    fn a_saved_session_round_trips() {
        let dir = std::env::temp_dir().join(format!("buadive-chain-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut saved = SavedSession { goal: "Pay rent".into(), total_turns: 3, ..Default::default() };
        saved.transcript.user("Pay rent");
        saved.recall.remember("Pay rent", Some("Paid"));
        let path = dir.join("session.json");
        saved.save(&path).unwrap();
        saved.save(&path).unwrap();
        let loaded = SavedSession::load(&path).unwrap();
        assert_eq!((loaded.goal.as_str(), loaded.total_turns), ("Pay rent", 3));
        assert!(loaded.transcript.render(1000, false).contains("Pay rent"));
        assert!(!loaded.recall.render("continue", true).is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
