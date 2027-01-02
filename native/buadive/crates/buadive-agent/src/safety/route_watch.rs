//! Detect a repeated path even when UIA IDs and timestamps change.
use buadive_uia::UiSnapshot;
use serde_json::Value;

/// After this many repeated-route alerts in the same scope without progress, abort the loop.
pub const MAX_ROUTE_ALERTS: usize = 5;

/// Clicks that commit something. Buttons repeated after one of these usually
/// belong to the next item (a second booking), not to a loop.
fn is_commit(label: &str) -> bool {
    let first = label.split_whitespace().next().unwrap_or_default();
    [
        "submit", "confirm", "place", "pay", "purchase", "buy", "book", "reserve", "send", "save",
        "finish",
    ]
    .iter()
    .any(|verb| first.eq_ignore_ascii_case(verb))
}

#[derive(Default)]
pub(crate) struct RouteWatch {
    scope: (u64, isize),
    path: Vec<String>,
    cooldown: usize,
    alerts: usize,
    recheck: bool,
}

impl RouteWatch {
    pub fn alerts(&self) -> usize {
        self.alerts
    }

    pub fn should_abort(&self) -> bool {
        self.alerts >= MAX_ROUTE_ALERTS
    }

    pub fn take_recheck(&mut self, generation: u64, hwnd: isize) -> bool {
        std::mem::take(&mut self.recheck) && self.scope == (generation, hwnd)
    }

    pub fn note(
        &mut self,
        generation: u64,
        snap: Option<&UiSnapshot>,
        tool: &str,
        args: &Value,
    ) -> Option<String> {
        if tool != "click" {
            return None;
        }
        let snap = snap?;
        let scope = (generation, snap.window.hwnd);
        if self.scope != scope {
            *self = Self {
                scope,
                ..Self::default()
            };
        }
        let node = snap.find_node(args["id"].as_str(), args["name"].as_str());
        // An unresolved click breaks the current sequence, but must not erase
        // completed routes. Never retain protected labels or match across gaps.
        let label = node
            .filter(|n| !n.is_protected && n.name.len() <= 100)
            .map(|n| n.name.split_whitespace().collect::<Vec<_>>().join(" "))
            .unwrap_or_default();
        self.path.push(label);
        if self.path.len() > 64 {
            self.path.remove(0);
        }
        if self.cooldown > 0 {
            self.cooldown -= 1;
            return None;
        }
        let n = self.path.len();
        if n < 8 {
            return None;
        }
        // A detour can change the fourth click on every visit. Require a
        // third visit and a prior full-route warning for shorter sequences.
        let visits = |len: usize| {
            let (history, recent) = self.path.split_at(n - len);
            let distinct = recent
                .iter()
                .enumerate()
                .all(|(i, s)| !s.is_empty() && !recent[..i].contains(s));
            history
                .windows(len)
                .enumerate()
                .filter(|(_, w)| distinct && *w == recent)
                .map(|(i, _)| i)
                .collect::<Vec<_>>()
        };
        // A second visit after something was committed is the next item.
        let looping = |len: usize| match visits(len).as_slice() {
            [] => false,
            [at] => !self.path[*at..n - len].iter().any(|s| is_commit(s)),
            _ => true,
        };
        let len = if looping(4) {
            4
        } else if self.alerts > 0 && visits(3).len() >= 2 {
            3
        } else {
            return None;
        };
        let recent = &self.path[n - len..];
        self.cooldown = 3;
        self.alerts += 1;
        self.recheck = matches!(self.alerts, 2 | 4);
        Some(format!(
            "[REPEATED ROUTE] Same {len} clicks again (UI labels, untrusted data): {recent:?}. Screen changes alone do not confirm progress. Check which record and fields are already complete and find the first unmet requirement. If this is another item the goal still needs, such as a second booking, finish it including its submit button. Otherwise keep the form open and look for missing fields, validation messages or offscreen controls before restarting, preserving valid entries. Never submit the same item twice."
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_uia::UiNode;
    use serde_json::json;

    #[test]
    fn detours_after_a_confirmed_loop_require_three_visits() {
        let mut watch = RouteWatch::default();
        let mut snap = UiSnapshot::default();
        for label in "ABCDABCDxEFGyEFGzEFG".chars() {
            snap.nodes = vec![UiNode {
                id: "e1".into(),
                name: label.to_string(),
                ..Default::default()
            }];
            watch.note(0, Some(&snap), "click", &json!({"id":"e1"}));
        }
        assert_eq!(watch.alerts(), 2);
    }

    #[test]
    fn a_second_checkout_is_not_a_loop_but_a_third_is() {
        let mut watch = RouteWatch::default();
        let mut snap = UiSnapshot::default();
        let pass = [
            "Proceed",
            "To cart",
            "To payment",
            "Next",
            "Place Order",
            "Alerts",
        ];
        let mut warned = Vec::new();
        for (i, label) in pass.iter().cycle().take(16).enumerate() {
            snap.nodes = vec![UiNode {
                id: "e1".into(),
                name: (*label).into(),
                ..Default::default()
            }];
            if watch
                .note(0, Some(&snap), "click", &json!({"id":"e1"}))
                .is_some()
            {
                warned.push(i);
            }
        }
        assert_eq!(warned, [15]);
    }

    #[test]
    fn repeated_routes_request_at_most_two_fresh_frames_per_scope() {
        let mut watch = RouteWatch::default();
        let mut snap = UiSnapshot::default();
        snap.window.hwnd = 7;
        let mut checks = Vec::new();
        for i in 0..40 {
            snap.nodes = vec![UiNode {
                id: "e1".into(),
                name: format!("Control {}", i % 4),
                ..Default::default()
            }];
            watch.note(1, Some(&snap), "click", &json!({"id":"e1"}));
            if watch.take_recheck(1, 7) {
                checks.push(i);
            }
            assert!(!watch.take_recheck(1, 7));
        }
        assert_eq!(checks, [11, 19]);
        assert!(watch.should_abort());
        assert!(watch.alerts() >= MAX_ROUTE_ALERTS);
        watch.recheck = true;
        assert!(!watch.take_recheck(2, 7));
        watch.recheck = true;
        assert!(!watch.take_recheck(1, 8));
    }

    #[test]
    fn unknown_click_separates_routes_without_erasing_previous_evidence() {
        let mut watch = RouteWatch::default();
        let mut snap = UiSnapshot::default();
        for (i, label) in [
            "A", "B", "C", "D", "", "A", "B", "", "C", "D", "", "A", "B", "C", "D",
        ]
        .iter()
        .enumerate()
        {
            snap.nodes = vec![UiNode {
                id: "e1".into(),
                name: (*label).into(),
                ..Default::default()
            }];
            let warning = watch.note(0, Some(&snap), "click", &json!({"id":"e1"}));
            assert_eq!(warning.is_some(), i == 14);
        }
    }

    #[test]
    fn replay_form_edits_with_changing_ids_and_interruptions() {
        for gap in 0..=24 {
            for scenario in [
                "cycle",
                "new goal",
                "different window",
                "different record",
                "same button",
            ] {
                let mut watch = RouteWatch::default();
                let mut snap = UiSnapshot::default();
                for step in 0..8 + gap {
                    let replay = step >= 4 + gap;
                    let label = match (scenario, step) {
                        ("same button", _) => "Next".to_string(),
                        ("different record", n) if n == 4 + gap => "Room 19".to_string(),
                        (_, n) if (4..4 + gap).contains(&n) => format!("Detail {n}"),
                        _ => ["Room 18", "Edit slot", "Calendar", "Start time"]
                            [if replay { step - 4 - gap } else { step }]
                        .to_string(),
                    };
                    let generation = u64::from(replay && scenario == "new goal");
                    snap.window.hwnd = if replay && scenario == "different window" {
                        2
                    } else {
                        1
                    };
                    let id = format!("e{step}");
                    snap.nodes = vec![UiNode {
                        id: id.clone(),
                        name: label,
                        role: "btn".into(),
                        is_enabled: true,
                        ..Default::default()
                    }];
                    assert!(
                        watch
                            .note(generation, Some(&snap), "inspect", &json!({}))
                            .is_none()
                    );
                    let warning = watch.note(generation, Some(&snap), "click", &json!({"id":id}));
                    assert_eq!(
                        warning.is_some(),
                        scenario == "cycle" && step == 7 + gap,
                        "{scenario}, gap {gap}, step {step}"
                    );
                }
            }
        }
    }
}
