//! Dive 5 Phase D5.1 — Concurrent Speculative Thought-Stream Engine.
//!
//! Inspired by Skydive's concurrent `Live video + Live audio + Reasoning + Actions` timeline:
//! - **Tier A (Always ON, zero side effects):** Scans streaming `TurnDelta::Thought` chunks for
//!   referenced live UIA element IDs (`e12`) or unique quoted control names (`"Search"`) and
//!   emits non-mutating `PreGlide` hints so the visual cursor glides smoothly to the likely target
//!   *while the model is still thinking* (`0 ms` cursor glide wait on confirmation).
//! - **Tier B (Opt-in `speculative_thought_nav`, strictly reversible only):** Extracts ONLY
//!   non-hedged, sentence-terminated reversible navigation (`open_url` / `switch_tab` matching
//!   an already-open tab). NEVER executes clicks, typing, toggles, hotkeys, or consequential actions.

use buadive_providers::PlannedStep;
use buadive_uia::UiSnapshot;
use serde_json::json;

#[derive(Debug, Clone, PartialEq)]
pub enum SpeculativeHint {
    /// Zero-risk visual cursor pre-glide (hover preview only, NO click/input!).
    PreGlide {
        id: String,
        name: String,
        x: i32,
        y: i32,
    },
    /// Strictly reversible navigation (`open_url` or `switch_tab`) from a completed,
    /// non-hedged commitment clause in `TurnDelta::Thought`.
    ReversibleNav {
        dedup_key: String,
        step: PlannedStep,
    },
}

pub struct ThoughtSpeculator {
    buf: String,
    last_preglide_id: Option<String>,
    nav_dispatched: bool,
    allow_reversible_nav: bool,
    scanned_nav_pos: usize,
}

impl ThoughtSpeculator {
    pub fn new(allow_reversible_nav: bool) -> Self {
        Self {
            buf: String::new(),
            last_preglide_id: None,
            nav_dispatched: false,
            allow_reversible_nav,
            scanned_nav_pos: 0,
        }
    }

    /// Feeds the next `TurnDelta::Thought` chunk and returns any safe speculative hints.
    pub fn push_thought(&mut self, chunk: &str, snap: Option<&UiSnapshot>) -> Vec<SpeculativeHint> {
        if chunk.is_empty() || self.buf.len() > 8192 {
            return Vec::new();
        }
        self.buf.push_str(chunk);
        let mut out = Vec::new();

        // Tier A: Zero-risk UIA target pre-glide (only when snapshot exists)
        if let Some(s) = snap {
            if let Some(hint) = self.find_latest_preglide(s) {
                if let SpeculativeHint::PreGlide { ref id, .. } = hint {
                    if self.last_preglide_id.as_deref() != Some(id.as_str()) {
                        self.last_preglide_id = Some(id.clone());
                        out.push(hint);
                    }
                }
            }
        }

        // Tier B: Opt-in strictly reversible navigation on completed non-hedged sentences
        if self.allow_reversible_nav && !self.nav_dispatched {
            if let Some(nav) = self.scan_committed_reversible_nav(snap) {
                self.nav_dispatched = true;
                out.push(nav);
            }
        }

        out
    }

    fn find_latest_preglide(&self, snap: &UiSnapshot) -> Option<SpeculativeHint> {
        // 1. Scan for most recent explicit element ID token like `e12` bounded by non-alnum chars
        let bytes = self.buf.as_bytes();
        let mut best_id: Option<&str> = None;
        let mut i = 0usize;
        while i < bytes.len() {
            if bytes[i] == b'e' && (i == 0 || !bytes[i - 1].is_ascii_alphanumeric()) {
                let mut j = i + 1;
                while j < bytes.len() && bytes[j].is_ascii_digit() && j - i <= 4 {
                    j += 1;
                }
                if j > i + 1 && (j == bytes.len() || !bytes[j].is_ascii_alphanumeric()) {
                    let cand = &self.buf[i..j];
                    if snap.nodes.iter().any(|n| n.id == cand && n.is_interactive() && !n.is_protected) {
                        best_id = Some(cand);
                    }
                }
                i = j;
            } else {
                i += 1;
            }
        }
        if let Some(eid) = best_id {
            if let Some(node) = snap.nodes.iter().find(|n| n.id == eid) {
                let (x, y) = node.center();
                if x != 0 || y != 0 {
                    return Some(SpeculativeHint::PreGlide {
                        id: node.id.clone(),
                        name: node.name.clone(),
                        x,
                        y,
                    });
                }
            }
        }

        // 2. Fallback: scan for unique quoted interactive control label (e.g. `"Submit Query"`)
        let mut start = None;
        let mut last_quote: Option<&str> = None;
        for (idx, ch) in self.buf.char_indices() {
            if ch == '"' {
                if let Some(s) = start.take() {
                    let inner = self.buf[s..idx].trim();
                    if inner.len() >= 3 && inner.len() <= 48 {
                        last_quote = Some(inner);
                    }
                } else {
                    start = Some(idx + 1);
                }
            }
        }
        if let Some(label) = last_quote {
            let matches: Vec<_> = snap
                .nodes
                .iter()
                .filter(|n| n.is_interactive() && !n.is_protected && n.name.eq_ignore_ascii_case(label))
                .collect();
            if matches.len() == 1 {
                let node = matches[0];
                let (x, y) = node.center();
                if x != 0 || y != 0 {
                    return Some(SpeculativeHint::PreGlide {
                        id: node.id.clone(),
                        name: node.name.clone(),
                        x,
                        y,
                    });
                }
            }
        }
        None
    }

    fn scan_committed_reversible_nav(&mut self, snap: Option<&UiSnapshot>) -> Option<SpeculativeHint> {
        // Only inspect complete sentences ending in '\n', '!', or '.' followed by whitespace/EOF
        // (never split inside URLs like `https://www.youtube.com/results?search_query=rust`!).
        let tail = &self.buf[self.scanned_nav_pos..];
        let bytes = tail.as_bytes();
        let mut start = 0usize;
        let mut consumed = 0usize;
        let mut i = 0usize;
        while i < bytes.len() {
            let b = bytes[i];
            let is_end = b == b'\n'
                || b == b'!'
                || (b == b'.' && (i + 1 == bytes.len() || bytes[i + 1].is_ascii_whitespace()));
            if !is_end {
                i += 1;
                continue;
            }
            let end = i + 1;
            consumed = end;
            let sentence = tail[start..end].trim();
            start = end;
            i = end;
            if sentence.len() < 8 {
                continue;
            }
            let low = sentence.to_ascii_lowercase();
            // Reject ANY uncertainty, negation, question, or alternative branching!
            // Strip URLs before checking `?` so query strings like `?search_query=rust` aren't flagged as questions.
            if is_hedged_or_risky(&strip_urls(&low)) {
                continue;
            }
            // Must express clear first-person commitment to open/navigate/switch
            let committed = [
                "i will open ", "i'll open ", "let's open ", "opening ",
                "i will switch to ", "i'll switch to ", "let's switch to ", "switching to ",
                "i will navigate to ", "i'll navigate to ", "navigating to ",
            ]
            .iter()
            .any(|p| low.contains(p));
            if !committed {
                continue;
            }

            // 1. Committed explicit HTTPS URL
            if let Some(pos) = low.find("https://") {
                let raw_url = &sentence[pos..];
                let url = raw_url
                    .split(|c: char| c.is_whitespace() || matches!(c, '"' | '\'' | ')' | ']' | '`' | ','))
                    .next()
                    .unwrap_or("")
                    .trim_end_matches(['.', '!', ';']);
                if url.starts_with("https://") && url.len() >= 12 && url.contains('.') {
                    self.scanned_nav_pos += consumed;
                    return Some(SpeculativeHint::ReversibleNav {
                        dedup_key: format!("open_url:{}", url.to_ascii_lowercase()),
                        step: PlannedStep {
                            tool: "open_url".into(),
                            args: json!({ "url": url }),
                        },
                    });
                }
            }

            // 2. Committed switch to an already-open browser tab from snapshot
            if let Some(s) = snap {
                for tab in &s.browser_tabs {
                    if tab.is_selected {
                        continue;
                    }
                    let t_low = tab.title.to_ascii_lowercase();
                    let short = t_low.split(['-', '—', '|', '·']).next().unwrap_or("").trim();
                    if short.len() >= 4 && low.contains(short) {
                        self.scanned_nav_pos += consumed;
                        return Some(SpeculativeHint::ReversibleNav {
                            dedup_key: format!("switch_tab:{}", short),
                            step: PlannedStep {
                                tool: "switch_tab".into(),
                                args: json!({ "target": short }),
                            },
                        });
                    }
                }
            }
        }
        self.scanned_nav_pos += consumed;
        None
    }
}

/// Canonical deduplication key matching `SpeculativeHint::ReversibleNav::dedup_key` so
/// `harness.rs` never double-runs an action already executed from a thought commitment.
pub fn reversible_nav_dedup_key(tool: &str, args: &serde_json::Value) -> Option<String> {
    match tool {
        "open_url" => args
            .get("url")
            .and_then(|v| v.as_str())
            .map(|u| format!("open_url:{}", u.trim().trim_end_matches('/').to_ascii_lowercase())),
        "switch_tab" => args
            .get("target")
            .and_then(|v| v.as_str())
            .map(|t| format!("switch_tab:{}", t.trim().to_ascii_lowercase())),
        _ => None,
    }
}

fn strip_urls(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for tok in s.split_whitespace() {
        if tok.contains("https://") || tok.contains("http://") {
            out.push_str("<url> ");
        } else {
            out.push_str(tok);
            out.push(' ');
        }
    }
    out
}

fn is_hedged_or_risky(low: &str) -> bool {
    if low.contains('?') {
        return true;
    }
    const HEDGE: &[&str] = &[
        "maybe", "might", "could", "perhaps", "possibly", "instead", "actually",
        "wait", "not ", "don't", "do not", "shouldn't", "never", "whether",
        " or ", "either", "unless", "if ", "delete", "remove", "send", "pay", "buy", "submit",
    ];
    HEDGE.iter().any(|w| low.contains(w))
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_uia::{BrowserTab, Rect, UiAction, UiNode};

    fn sample_snap() -> UiSnapshot {
        UiSnapshot {
            browser_tabs: vec![
                BrowserTab { title: "GitHub - BUADive".into(), is_selected: true, ..Default::default() },
                BrowserTab { title: "YouTube — Watch".into(), is_selected: false, ..Default::default() },
            ],
            nodes: vec![
                UiNode {
                    id: "e7".into(),
                    role: "btn".into(),
                    name: "Submit Query".into(),
                    rect: Rect { left: 300, top: 100, right: 420, bottom: 140 },
                    actions: vec![UiAction::Invoke],
                    is_enabled: true,
                    ..Default::default()
                },
                UiNode {
                    id: "e9".into(),
                    role: "edit".into(),
                    name: "Password".into(),
                    rect: Rect { left: 300, top: 200, right: 420, bottom: 240 },
                    is_protected: true,
                    is_enabled: true,
                    ..Default::default()
                },
            ],
            ..Default::default()
        }
    }

    #[test]
    fn tier_a_preglides_to_referenced_uia_id_and_skips_protected_fields() {
        let snap = sample_snap();
        let mut spec = ThoughtSpeculator::new(false);
        // Protected e9 must NEVER pre-glide
        assert!(spec.push_thought("Looking at e9 first. ", Some(&snap)).is_empty());
        // Interactive e7 triggers one PreGlide with exact center (360, 120)
        let hints = spec.push_thought("Then I should click e7.", Some(&snap));
        assert_eq!(
            hints,
            vec![SpeculativeHint::PreGlide {
                id: "e7".into(),
                name: "Submit Query".into(),
                x: 360,
                y: 120,
            }]
        );
        // Repeated mention of e7 does not spam duplicate glides
        assert!(spec.push_thought(" Yes, e7.", Some(&snap)).is_empty());
    }

    #[test]
    fn tier_b_rejects_hedged_thoughts_and_only_dispatches_committed_reversible_nav() {
        let snap = sample_snap();
        let mut spec = ThoughtSpeculator::new(true);

        // Hedged / questioning / uncertain thoughts MUST NOT dispatch
        assert!(spec.push_thought("Maybe I could open https://youtube.com or https://reddit.com? ", Some(&snap)).is_empty());
        assert!(spec.push_thought("I shouldn't open https://x.com instead.\n", Some(&snap)).is_empty());

        // Clear committed sentence dispatches open_url once
        let hints = spec.push_thought("I will open https://www.youtube.com/results?search_query=rust.\n", Some(&snap));
        assert!(matches!(
            hints.as_slice(),
            [SpeculativeHint::ReversibleNav { step, .. }]
            if step.tool == "open_url" && step.args["url"] == "https://www.youtube.com/results?search_query=rust"
        ));
        // Second committed sentence in same turn never double-dispatches
        assert!(spec.push_thought("Switching to youtube.\n", Some(&snap)).is_empty());
    }

    #[test]
    fn tier_b_switches_to_open_tab_on_committed_thought() {
        let snap = sample_snap();
        let mut spec = ThoughtSpeculator::new(true);
        let hints = spec.push_thought("Switching to YouTube.\n", Some(&snap));
        assert!(matches!(
            hints.as_slice(),
            [SpeculativeHint::ReversibleNav { dedup_key, step }]
            if dedup_key == "switch_tab:youtube" && step.tool == "switch_tab"
        ));
    }
}
