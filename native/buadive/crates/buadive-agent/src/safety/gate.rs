//! Single Desktop Execution Gate (DIVE2.md §3 & §4).
//!
//! Enforces strict safety & freshness invariants right before EVERY desktop action:
//! - Cancel-generation fencing (late responses from old generations can NEVER act)
//! - `(run_id, plan_revision, seq)` deduplication (streamed actions are NEVER replayed on final echo)
//! - Provider readiness gating (unknown/failed readiness holds desktop actions)
//! - Navigation invalidation barrier (element IDs from before navigation cannot dispatch until DOM refreshes)
//! - Window & target-identity binding checks
//! - Consequential-action authorization and zero-auto-retry protection (Send / Post / Purchase / Delete)

use buadive_providers::{is_consequential_step, is_navigation_tool};
use serde_json::Value;
use std::collections::HashSet;

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct ActionKey {
    pub run_id: String,
    pub plan_revision: u64,
    pub seq: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WindowBinding {
    pub hwnd: isize,
    pub process_name: String,
    pub title: String,
}

impl WindowBinding {
    pub fn matches(&self, current: &WindowBinding) -> bool {
        if self.hwnd != 0 && current.hwnd != 0 && self.hwnd != current.hwnd {
            return false;
        }
        if !self.process_name.is_empty()
            && !current.process_name.is_empty()
            && !self.process_name.eq_ignore_ascii_case(&current.process_name)
        {
            return false;
        }
        if !self.title.is_empty()
            && !current.title.is_empty()
            && !self.title.eq_ignore_ascii_case(&current.title)
        {
            return false;
        }
        true
    }
}

#[derive(Debug, Clone)]
pub struct DispatchCheck<'a> {
    pub key: ActionKey,
    pub action_cancel_generation: u64,
    pub current_cancel_generation: u64,
    pub action_dom_generation: u64,
    pub provider_ready: bool,
    pub tool: &'a str,
    pub args: &'a Value,
    pub bound_window: Option<&'a WindowBinding>,
    pub current_window: Option<&'a WindowBinding>,
    /// Standalone explicit user authorization for this exact consequential action & target.
    pub consequential_authorized: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GateVerdict {
    Allow,
    RejectStaleGeneration {
        expected: u64,
        got: u64,
    },
    RejectStaleIntentGeneration {
        expected: u64,
        got: u64,
    },
    RejectDuplicate(ActionKey),
    HoldReadinessUnknown,
    HoldNavigationBarrier {
        reason: String,
    },
    RejectWindowChanged {
        expected: String,
        actual: String,
    },
    HoldAuthorizationRequired {
        reason: String,
    },
    HoldUncertainDelivery {
        reason: String,
    },
}

#[derive(Debug, Clone, Default)]
pub struct GateStats {
    pub allowed: usize,
    pub stale_rejected: usize,
    pub duplicate_rejected: usize,
    pub unauthorized_blocked: usize,
    pub navigation_held: usize,
    pub window_mismatch_rejected: usize,
}

/// Owns dispatch authorization, deduplication, generation fencing, and navigation barriers
/// for all local, streamed, and buffered desktop actions.
#[derive(Debug, Default)]
pub struct ExecutionGate {
    plan_revision: u64,
    dom_generation: u64,
    nav_dirty: bool,
    executed_keys: HashSet<ActionKey>,
    attempted_consequential: HashSet<String>,
    stats: GateStats,
}

impl ExecutionGate {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn plan_revision(&self) -> u64 {
        self.plan_revision
    }

    pub fn next_plan_revision(&mut self) -> u64 {
        self.plan_revision += 1;
        self.plan_revision
    }

    pub fn dom_generation(&self) -> u64 {
        self.dom_generation
    }

    pub fn stats(&self) -> &GateStats {
        &self.stats
    }

    /// Call whenever a fresh UIA DOM snapshot has been captured after a navigation.
    pub fn note_dom_refreshed(&mut self) {
        self.dom_generation += 1;
        self.nav_dirty = false;
    }

    /// Call immediately when Stop/Cancel fires to discard navigation state for aborted work.
    pub fn on_cancel(&mut self) {
        self.nav_dirty = false;
        self.plan_revision += 1;
    }

    /// Secondary monotonic fence checked right before native dispatch AND after any blocking lookup
    /// so queued or late provider tokens from a superseded intent generation can NEVER act (D4.1 §4).
    pub fn check_intent_generation(
        &mut self,
        action_intent_generation: u64,
        current_intent_generation: u64,
    ) -> GateVerdict {
        if action_intent_generation != current_intent_generation {
            self.stats.stale_rejected += 1;
            GateVerdict::RejectStaleIntentGeneration {
                expected: current_intent_generation,
                got: action_intent_generation,
            }
        } else {
            GateVerdict::Allow
        }
    }

    /// Checks whether an action with `(run_id, plan_revision, seq)` was already dispatched
    /// (used to skip re-executing streamed steps when the final turn response finishes!).
    pub fn already_executed(&self, key: &ActionKey) -> bool {
        self.executed_keys.contains(key)
    }

    /// Evaluates every pre-dispatch invariant in strict priority order.
    pub fn check_and_commit(&mut self, req: &DispatchCheck<'_>) -> GateVerdict {
        // 1. Cancel-generation fencing (highest priority — late responses from old generations CANNOT act)
        if req.action_cancel_generation != req.current_cancel_generation {
            self.stats.stale_rejected += 1;
            return GateVerdict::RejectStaleGeneration {
                expected: req.current_cancel_generation,
                got: req.action_cancel_generation,
            };
        }

        // 2. Deduplication by (run_id, plan_revision, seq)
        if self.executed_keys.contains(&req.key) {
            self.stats.duplicate_rejected += 1;
            return GateVerdict::RejectDuplicate(req.key.clone());
        }

        // 3. Provider readiness contract: hold desktop actions if readiness is unknown
        if !req.provider_ready {
            return GateVerdict::HoldReadinessUnknown;
        }

        // 4. Window identity guard (e.g. user switched WhatsApp chats or sandbox lost focus)
        if let (Some(bound), Some(curr)) = (req.bound_window, req.current_window) {
            if !bound.matches(curr) {
                self.stats.window_mismatch_rejected += 1;
                return GateVerdict::RejectWindowChanged {
                    expected: format!("{} ({})", bound.title, bound.process_name),
                    actual: format!("{} ({})", curr.title, curr.process_name),
                };
            }
        }

        // 5. Navigation barrier: element IDs from before a navigation are stale!
        let uses_element_id = req
            .args
            .get("id")
            .and_then(|v| v.as_str())
            .is_some_and(|id| !id.trim().is_empty());
        if uses_element_id && (self.nav_dirty || req.action_dom_generation < self.dom_generation) {
            self.stats.navigation_held += 1;
            return GateVerdict::HoldNavigationBarrier {
                reason: "A prior navigation invalidated old UIA element IDs; refresh DOM before clicking.".into(),
            };
        }

        // 6. Consequential action authorization + zero-auto-retry protection
        if is_consequential_step(req.tool, req.args) {
            if !req.consequential_authorized {
                self.stats.unauthorized_blocked += 1;
                return GateVerdict::HoldAuthorizationRequired {
                    reason: format!(
                        "Consequential action '{}' requires explicit authorization and verified target binding.",
                        req.tool
                    ),
                };
            }
            let dedup_sig = format!(
                "{}:{}:{}:{}",
                req.key.run_id,
                req.bound_window.map(|w| w.title.as_str()).unwrap_or(""),
                req.tool,
                req.args
            );
            if !self.attempted_consequential.insert(dedup_sig) {
                self.stats.duplicate_rejected += 1;
                return GateVerdict::HoldUncertainDelivery {
                    reason: "This send/post/delete action was already dispatched; inspect visible evidence instead of auto-retrying.".into(),
                };
            }
        }

        // Commit dispatch key & mark navigation barrier if this action navigates
        self.executed_keys.insert(req.key.clone());
        if is_navigation_tool(req.tool) {
            self.nav_dirty = true;
        }
        self.stats.allowed += 1;
        GateVerdict::Allow
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn enforces_generation_dedup_readiness_navigation_window_and_consequential_guards() {
        let mut gate = ExecutionGate::new();
        let rev = gate.next_plan_revision();
        let key1 = ActionKey {
            run_id: "r1".into(),
            plan_revision: rev,
            seq: 1,
        };

        // 1. Unknown readiness blocks desktop action
        let v0 = gate.check_and_commit(&DispatchCheck {
            key: key1.clone(),
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: 0,
            provider_ready: false,
            tool: "open_url",
            args: &json!({"url": "https://youtube.com"}),
            bound_window: None,
            current_window: None,
            consequential_authorized: false,
        });
        assert_eq!(v0, GateVerdict::HoldReadinessUnknown);

        // 2. Stale cancel generation is rejected
        let v_stale = gate.check_and_commit(&DispatchCheck {
            key: key1.clone(),
            action_cancel_generation: 2,
            current_cancel_generation: 3,
            action_dom_generation: 0,
            provider_ready: true,
            tool: "open_url",
            args: &json!({"url": "https://youtube.com"}),
            bound_window: None,
            current_window: None,
            consequential_authorized: false,
        });
        assert!(matches!(v_stale, GateVerdict::RejectStaleGeneration { expected: 3, got: 2 }));

        // 3. Valid navigation commits and raises navigation barrier
        let v_ok = gate.check_and_commit(&DispatchCheck {
            key: key1.clone(),
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: 0,
            provider_ready: true,
            tool: "open_url",
            args: &json!({"url": "https://youtube.com"}),
            bound_window: None,
            current_window: None,
            consequential_authorized: false,
        });
        assert_eq!(v_ok, GateVerdict::Allow);

        // 4. Replaying same (run_id, plan_revision, seq) when final response echoes it is rejected!
        let v_dup = gate.check_and_commit(&DispatchCheck {
            key: key1.clone(),
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: 0,
            provider_ready: true,
            tool: "open_url",
            args: &json!({"url": "https://youtube.com"}),
            bound_window: None,
            current_window: None,
            consequential_authorized: false,
        });
        assert!(matches!(v_dup, GateVerdict::RejectDuplicate(_)));

        // 5. Clicking old element ID e5 before DOM refreshes is blocked by navigation barrier!
        let key2 = ActionKey {
            run_id: "r1".into(),
            plan_revision: rev,
            seq: 2,
        };
        let v_nav = gate.check_and_commit(&DispatchCheck {
            key: key2.clone(),
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: 0,
            provider_ready: true,
            tool: "click",
            args: &json!({"id": "e5"}),
            bound_window: None,
            current_window: None,
            consequential_authorized: false,
        });
        assert!(matches!(v_nav, GateVerdict::HoldNavigationBarrier { .. }));

        // After DOM refreshes, fresh element click succeeds!
        gate.note_dom_refreshed();
        let dom_gen = gate.dom_generation();
        let v_click = gate.check_and_commit(&DispatchCheck {
            key: key2,
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: dom_gen,
            provider_ready: true,
            tool: "click",
            args: &json!({"id": "e5"}),
            bound_window: None,
            current_window: None,
            consequential_authorized: false,
        });
        assert_eq!(v_click, GateVerdict::Allow);

        // 6. Window switch blocks sending to the wrong WhatsApp chat!
        let bound = WindowBinding {
            hwnd: 50,
            process_name: "Dia.exe".into(),
            title: "Ahmed - WhatsApp".into(),
        };
        let switched = WindowBinding {
            hwnd: 50,
            process_name: "Dia.exe".into(),
            title: "Work Group - WhatsApp".into(),
        };
        let key3 = ActionKey {
            run_id: "r1".into(),
            plan_revision: rev,
            seq: 3,
        };
        let v_win = gate.check_and_commit(&DispatchCheck {
            key: key3.clone(),
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: dom_gen,
            provider_ready: true,
            tool: "click",
            args: &json!({"name": "Send"}),
            bound_window: Some(&bound),
            current_window: Some(&switched),
            consequential_authorized: true,
        });
        assert!(matches!(v_win, GateVerdict::RejectWindowChanged { .. }));

        // 7. Unauthorized Send is blocked; authorized Send runs ONCE and refuses automatic retry!
        let v_unauth = gate.check_and_commit(&DispatchCheck {
            key: key3.clone(),
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: dom_gen,
            provider_ready: true,
            tool: "click",
            args: &json!({"name": "Send"}),
            bound_window: Some(&bound),
            current_window: Some(&bound),
            consequential_authorized: false,
        });
        assert!(matches!(v_unauth, GateVerdict::HoldAuthorizationRequired { .. }));

        let v_send = gate.check_and_commit(&DispatchCheck {
            key: key3,
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: dom_gen,
            provider_ready: true,
            tool: "click",
            args: &json!({"name": "Send"}),
            bound_window: Some(&bound),
            current_window: Some(&bound),
            consequential_authorized: true,
        });
        assert_eq!(v_send, GateVerdict::Allow);

        // Automatic retry on new seq for the exact same Send is blocked as uncertain delivery!
        let key4 = ActionKey {
            run_id: "r1".into(),
            plan_revision: rev,
            seq: 4,
        };
        let v_retry = gate.check_and_commit(&DispatchCheck {
            key: key4,
            action_cancel_generation: 3,
            current_cancel_generation: 3,
            action_dom_generation: dom_gen,
            provider_ready: true,
            tool: "click",
            args: &json!({"name": "Send"}),
            bound_window: Some(&bound),
            current_window: Some(&bound),
            consequential_authorized: true,
        });
        assert!(matches!(v_retry, GateVerdict::HoldUncertainDelivery { .. }));
    }
}
