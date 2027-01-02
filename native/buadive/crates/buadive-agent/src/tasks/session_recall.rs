//! Session-local user instructions survive short-lived provider threads. These
//! records are references only, never an executable queue or a source of UI IDs.
use std::collections::VecDeque;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(crate) struct Recall {
    entries: VecDeque<Entry>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Entry {
    goal: String,
    result: Option<String>,
}

fn clip(s: &str, limit: usize) -> String {
    let s = s.trim();
    if s.chars().count() <= limit {
        return s.into();
    }
    let tail = s.char_indices().rev().nth(limit / 3 - 1).unwrap().0;
    format!(
        "{} … {}",
        s.chars().take(limit * 2 / 3 - 3).collect::<String>(),
        &s[tail..]
    )
}

impl Recall {
    pub fn discard(&mut self, goal: &str) {
        let goal = clip(goal, 2048);
        self.entries.retain(|e| e.goal != goal);
    }

    pub fn remember(&mut self, goal: &str, result: Option<&str>) {
        let goal = clip(goal, 2048);
        if goal.is_empty() || crate::agenda::is_destructive_goal(&goal) {
            return;
        }
        self.entries.retain(|e| e.goal != goal);
        self.entries.push_back(Entry {
            goal,
            result: result.map(|s| clip(s, 200)),
        });
        if self.entries.len() > 64 {
            self.entries.pop_front();
        }
    }

    pub fn render(&self, active: &str, rebuild: bool) -> String {
        let query = active.to_lowercase();
        let words: Vec<_> = query
            .split(|c: char| !c.is_alphanumeric())
            .filter(|w| {
                w.len() >= 4
                    && !matches!(
                        *w,
                        "this"
                            | "that"
                            | "please"
                            | "what"
                            | "have"
                            | "with"
                            | "just"
                            | "from"
                            | "your"
                            | "then"
                    )
            })
            .take(32)
            .collect();
        let follow_up = [
            "continue",
            "i told",
            "before",
            "earlier",
            "original",
            "forget",
            "last task",
            "previous",
            "again",
        ]
        .iter()
        .any(|p| query.contains(p));
        let mut ranked = Vec::new();
        for (age, e) in self.entries.iter().rev().enumerate() {
            if e.goal == active {
                continue;
            }
            let goal = e.goal.to_lowercase();
            let hits = words.iter().filter(|w| goal.contains(**w)).count();
            let unfinished = e.result.is_none();
            if age < 3 || hits > 0 || (unfinished && (follow_up || rebuild || age < 6)) {
                let score = hits.min(5) * 3
                    + usize::from(age < 2) * 6
                    + usize::from(unfinished && follow_up) * 10;
                ranked.push((score, age, e));
            }
        }
        ranked.sort_by_key(|(score, age, _)| (std::cmp::Reverse(*score), *age));
        let mut budget: usize = if follow_up || rebuild { 3500 } else { 1100 };
        let mut lines = Vec::new();
        for (_, age, e) in ranked.into_iter().take(7) {
            if budget < 160 {
                break;
            }
            let result = e.result.as_deref().unwrap_or("interrupted or unresolved");
            let line = format!(
                "- {:?} -> {:?}\n",
                clip(
                    &e.goal,
                    budget
                        .saturating_sub(32 + result.chars().count())
                        .clamp(48, 2048)
                ),
                result
            );
            let size = line.chars().count();
            if size > budget {
                continue;
            }
            budget -= size;
            lines.push((age, line));
        }
        if lines.is_empty() {
            return String::new();
        }
        lines.sort_by_key(|(age, _)| std::cmp::Reverse(*age));
        let mut out = String::from(
            "[SAME SESSION, oldest first] Reference only. Resolve follow-ups against the last substantive request. Prior replies are unverified. Never replay, submit or resume from history alone. Follow the current goal and check live targets.\n",
        );
        for (_, line) in lines {
            out.push_str(&line);
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn interrupted_request_survives_detours_and_thread_rotation() {
        let mut r = Recall::default();
        r.remember(
            "Review the logs and draft a report. Do not press Enter.",
            None,
        );
        for n in 0..20 {
            r.remember(&format!("Switch tab {n}"), Some("Switched"));
        }
        let prompt = r.render("Do what I told you before", true);
        assert!(prompt.contains("Review the logs"));
        assert!(prompt.contains("Do not press Enter"));
        assert!(
            r.render("find the report", false)
                .contains("Review the logs")
        );
        r.remember(
            "Review the logs and draft a report. Do not press Enter.",
            Some("Drafted"),
        );
        assert!(
            !r.render("continue", true)
                .contains("interrupted or unresolved")
        );
        assert!(Recall::default().render("continue", true).is_empty());
    }

    #[test]
    fn cancelled_instructions_are_not_candidates_for_continue() {
        let mut r = Recall::default();
        r.remember("Review the build", None);
        r.remember("Check the old report", None);
        r.discard("Check the old report");
        r.remember("Delete the original file", None);
        let prompt = r.render("continue", true);
        assert!(prompt.contains("Review the build"));
        assert!(!prompt.contains("old report") && !prompt.contains("Delete"));
    }

    #[test]
    fn bounded_unicode_history_keeps_final_constraint() {
        let mut r = Recall::default();
        for i in 0..75 {
            r.remember(&format!("{} {i} draft only", "é".repeat(3000)), None);
        }
        assert_eq!(r.entries.len(), 64);
        let prompt = r.render("continue", true);
        assert!(prompt.contains("74 draft only"));
        assert!(r.render("draft", false).contains("74 draft only"));
        assert!(prompt.chars().count() < 3800);
    }
}
