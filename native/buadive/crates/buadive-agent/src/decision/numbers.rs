//! Dive 3 Phase 3 zero-LLM `"Show numbers"` / `"Click number 7"` voice command engine
//! (inspired by OpenDive `numbers.js`). Executes numbered control clicks in <20 ms locally.

use buadive_cursor::{SomCandidate, MAX_SOM_BADGES};
use buadive_uia::UiSnapshot;
use parking_lot::Mutex;
use std::time::{Duration, Instant};

pub const NUMBER_OVERLAY_TTL: Duration = Duration::from_secs(20);

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NumberVoiceCommand {
    Show,
    Hide,
    Click(usize),
    /// Malformed or out-of-range number selection while numbers are active — cancel cleanly
    /// without guessing or forwarding to a model.
    Invalid,
}

fn parse_number_token(raw: &str) -> Option<usize> {
    let clean = raw
        .trim()
        .trim_start_matches('#')
        .replace('-', " ")
        .to_ascii_lowercase();
    if let Ok(n) = clean.parse::<usize>() {
        return (1..=MAX_SOM_BADGES).contains(&n).then_some(n);
    }
    let ones = [
        ("zero", 0usize),
        ("one", 1),
        ("two", 2),
        ("three", 3),
        ("four", 4),
        ("five", 5),
        ("six", 6),
        ("seven", 7),
        ("eight", 8),
        ("nine", 9),
        ("ten", 10),
        ("eleven", 11),
        ("twelve", 12),
        ("thirteen", 13),
        ("fourteen", 14),
        ("fifteen", 15),
        ("sixteen", 16),
        ("seventeen", 17),
        ("eighteen", 18),
        ("nineteen", 19),
    ];
    if let Some((_, v)) = ones.iter().find(|(w, _)| *w == clean) {
        return (*v >= 1 && *v <= MAX_SOM_BADGES).then_some(*v);
    }
    let tens = [("twenty", 20usize), ("thirty", 30), ("forty", 40)];
    let parts: Vec<&str> = clean.split_whitespace().collect();
    if let Some((_, t)) = tens.iter().find(|(w, _)| Some(*w) == parts.first().copied()) {
        let total = match parts.len() {
            1 => *t,
            2 => {
                let u = ones
                    .iter()
                    .find(|(w, v)| *w == parts[1] && *v >= 1 && *v <= 9)
                    .map(|(_, v)| *v)?;
                t + u
            }
            _ => return None,
        };
        return (1..=MAX_SOM_BADGES).contains(&total).then_some(total);
    }
    None
}

/// Parses spoken/typed number commands locally. Returns `None` for normal commands unrelated
/// to number badges.
pub fn parse_number_command(input: &str, overlay_active: bool) -> Option<NumberVoiceCommand> {
    let text = input
        .trim()
        .trim_end_matches(['.', '!', '?', ','])
        .to_ascii_lowercase();
    let text = text.strip_prefix("please ").unwrap_or(&text).trim();

    if matches!(text, "show numbers" | "show the numbers" | "number controls") {
        return Some(NumberVoiceCommand::Show);
    }
    if matches!(text, "hide numbers" | "hide the numbers" | "clear numbers") {
        return Some(NumberVoiceCommand::Hide);
    }
    let rest = text
        .strip_prefix("click number ")
        .or_else(|| text.strip_prefix("press number "))
        .or_else(|| text.strip_prefix("tap number "))
        .or_else(|| text.strip_prefix("click #"))
        .or_else(|| {
            if overlay_active {
                text.strip_prefix("click ")
                    .or_else(|| text.strip_prefix("press "))
                    .or_else(|| text.strip_prefix("number "))
            } else {
                None
            }
        });
    if let Some(arg) = rest {
        return Some(match parse_number_token(arg) {
            Some(n) => NumberVoiceCommand::Click(n),
            None => NumberVoiceCommand::Invalid,
        });
    }
    if overlay_active && matches!(text, "click" | "click number" | "number") {
        return Some(NumberVoiceCommand::Invalid);
    }
    None
}

/// Builds up to `MAX_SOM_BADGES` interactive candidates from a `UiSnapshot`.
pub fn build_som_candidates(snap: &UiSnapshot) -> Vec<SomCandidate> {
    snap.nodes
        .iter()
        .filter(|n| n.is_interactive() && n.is_enabled && !n.is_protected && !n.rect.is_empty())
        .take(MAX_SOM_BADGES)
        .enumerate()
        .map(|(i, n)| SomCandidate {
            index: i + 1,
            element_id: n.id.clone(),
            name: n.name.clone(),
            role: n.role.clone(),
            rect: (n.rect.left, n.rect.top, n.rect.right, n.rect.bottom),
        })
        .collect()
}

/// Stores the currently visible `"Show numbers"` overlay mapping with a strict 20s TTL.
#[derive(Default)]
pub struct NumberOverlayStore {
    inner: Mutex<Option<(isize, Instant, Vec<SomCandidate>)>>,
}

impl NumberOverlayStore {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn set(&self, hwnd: isize, items: Vec<SomCandidate>) {
        *self.inner.lock() = Some((hwnd, Instant::now() + NUMBER_OVERLAY_TTL, items));
    }

    pub fn clear(&self) {
        *self.inner.lock() = None;
    }

    pub fn is_active(&self) -> bool {
        let mut g = self.inner.lock();
        if let Some((_, exp, _)) = *g {
            if Instant::now() < exp {
                return true;
            }
            *g = None;
        }
        false
    }

    pub fn resolve(&self, index: usize) -> Option<(isize, SomCandidate)> {
        let mut g = self.inner.lock();
        let (hwnd, exp, items) = g.as_ref()?;
        if Instant::now() >= *exp {
            *g = None;
            return None;
        }
        let item = items.iter().find(|c| c.index == index)?.clone();
        Some((*hwnd, item))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_digits_words_and_rejects_out_of_range_numbers() {
        assert_eq!(parse_number_command("Show numbers.", false), Some(NumberVoiceCommand::Show));
        assert_eq!(parse_number_command("Hide the numbers", true), Some(NumberVoiceCommand::Hide));
        assert_eq!(parse_number_command("Click number 7", false), Some(NumberVoiceCommand::Click(7)));
        assert_eq!(parse_number_command("Click number twenty-three", false), Some(NumberVoiceCommand::Click(23)));
        assert_eq!(parse_number_command("Click seven", true), Some(NumberVoiceCommand::Click(7)));
        assert_eq!(parse_number_command("Click #48", false), Some(NumberVoiceCommand::Click(48)));
        // Out of range (0 or >48) -> Invalid, never guessed
        assert_eq!(parse_number_command("Click number 0", true), Some(NumberVoiceCommand::Invalid));
        assert_eq!(parse_number_command("Click number 99", true), Some(NumberVoiceCommand::Invalid));
        // Normal speech when inactive stays None
        assert_eq!(parse_number_command("Click Save", false), None);
    }

    #[test]
    fn store_resolves_active_badges_and_clears_cleanly() {
        let store = NumberOverlayStore::new();
        assert!(!store.is_active());
        store.set(
            55,
            vec![SomCandidate {
                index: 3,
                element_id: "e3".into(),
                name: "Submit".into(),
                role: "btn".into(),
                rect: (10, 10, 80, 40),
            }],
        );
        assert!(store.is_active());
        let (hwnd, cand) = store.resolve(3).unwrap();
        assert_eq!(hwnd, 55);
        assert_eq!(cand.element_id, "e3");
        assert!(store.resolve(4).is_none());
        store.clear();
        assert!(!store.is_active());
    }
}
