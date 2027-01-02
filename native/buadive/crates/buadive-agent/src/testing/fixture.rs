//! Controlled Dive 4 fixture-owned state observer and sink (D4.0).
//!
//! Routes speech updates through the production `IncrementalWordSteerer`, `agenda`, `controller`,
//! and `ExecutionGate` logic, while owning every target, element generation, value, and monotonic
//! effect timestamp inside the fixture so tests never touch the real desktop and never infer
//! visible effects from tool return timestamps.

use buadive_core::{SteerEvent, VerificationState};
use buadive_uia::{Rect, UiAction, UiLayer, UiNode, UiSnapshot, WindowInfo};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::time::Instant;

pub const FIXTURE_HWND: isize = 0x4449_5645; // "DIVE" synthetic pinned fixture handle

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FixtureInputRecord {
    pub action_id: u64,
    pub target: String,
    pub tool: String,
    pub monotonic_ms: u64,
    pub generation: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FixtureEffectRecord {
    pub action_id: u64,
    pub effect: String,
    pub monotonic_ms: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FixtureScene {
    VideoTabReady,
    ArticleFocused,
    SwitcherPopupOpen { mirrored: bool },
    ProfileMenuOpen,
    NestedReplyEditors,
    DelayedToggle,
}

/// Fixture-owned desktop state with independent monotonic observation and hard fixture-only sink.
pub struct Dive4Fixture {
    clock: Instant,
    scene: FixtureScene,
    nav_generation: u64,
    next_action_id: u64,
    pub active_tab: String,
    pub article_scroll_offset: i32,
    pub popup_scroll_offset: i32,
    pub sidebar_scroll_offset: i32,
    pub profile_opened: bool,
    pub main_comment_draft: String,
    pub reply_comment_draft: String,
    pub toggle_checked: bool,
    pub toggle_pending_until_ms: Option<u64>,
    pub background_anim_tick: u64,
    pub inputs: Vec<FixtureInputRecord>,
    pub effects: Vec<FixtureEffectRecord>,
}

impl Dive4Fixture {
    pub fn new(scene: FixtureScene) -> Self {
        Self {
            clock: Instant::now(),
            scene,
            nav_generation: 1,
            next_action_id: 1,
            active_tab: "Home".into(),
            article_scroll_offset: 0,
            popup_scroll_offset: 0,
            sidebar_scroll_offset: 0,
            profile_opened: false,
            main_comment_draft: String::new(),
            reply_comment_draft: String::new(),
            toggle_checked: false,
            toggle_pending_until_ms: None,
            background_anim_tick: 0,
            inputs: Vec::new(),
            effects: Vec::new(),
        }
    }

    pub fn elapsed_ms(&self) -> u64 {
        self.clock.elapsed().as_millis() as u64
    }

    pub fn generation(&self) -> u64 {
        self.nav_generation
    }

    pub fn advance_background_animation(&mut self) {
        self.background_anim_tick += 1;
    }

    /// Generates a fresh `UiSnapshot` with fresh element IDs scoped to `nav_generation`.
    pub fn snapshot(&self) -> UiSnapshot {
        let prefix = format!("g{}e", self.nav_generation);
        let mut nodes = Vec::new();
        let mut push_node = |idx: usize,
                             role: &str,
                             name: &str,
                             rect: Rect,
                             has_focus: bool,
                             layer: Option<UiLayer>,
                             value: Option<String>,
                             actions: Vec<UiAction>| {
            nodes.push(UiNode {
                id: format!("{prefix}{idx}"),
                role: role.into(),
                name: name.into(),
                value,
                rect,
                actions,
                has_focus,
                is_enabled: true,
                layer,
                ..Default::default()
            });
        };

        let title = match self.scene {
            FixtureScene::VideoTabReady => {
                push_node(
                    1,
                    "tab",
                    "YouTube",
                    Rect { left: 180, top: 12, right: 340, bottom: 44 },
                    self.active_tab == "YouTube",
                    None,
                    None,
                    vec![UiAction::Select, UiAction::Invoke],
                );
                push_node(
                    2,
                    "doc",
                    "Document",
                    Rect { left: 0, top: 80, right: 1920, bottom: 1080 },
                    false,
                    None,
                    Some(if self.active_tab == "YouTube" {
                        "https://www.youtube.com/".into()
                    } else {
                        "https://example.local/home".into()
                    }),
                    vec![],
                );
                if self.active_tab == "YouTube" {
                    "YouTube - Fixture Browser"
                } else {
                    "Home - Fixture Browser"
                }
            }
            FixtureScene::ArticleFocused => {
                push_node(
                    1,
                    "doc",
                    "Article",
                    Rect { left: 260, top: 120, right: 1620, bottom: 1020 },
                    true,
                    None,
                    Some(format!("https://example.local/article?offset={}", self.article_scroll_offset)),
                    vec![UiAction::Scroll],
                );
                for row in 0..8 {
                    let y = 160 + row * 90;
                    push_node(
                        10 + row as usize,
                        "text",
                        &format!("Paragraph {}", row + self.article_scroll_offset),
                        Rect { left: 320, top: y, right: 1500, bottom: y + 64 },
                        false,
                        None,
                        None,
                        vec![],
                    );
                }
                "Article - Fixture Browser"
            }
            FixtureScene::SwitcherPopupOpen { mirrored } => {
                let (sidebar_left, popup_left) = if mirrored { (1420, 260) } else { (260, 1420) };
                for i in 0..12 {
                    let top = 180 + i * 56;
                    push_node(
                        10 + i as usize,
                        "item",
                        &format!("Nav {}", i + self.sidebar_scroll_offset),
                        Rect { left: sidebar_left, top, right: sidebar_left + 260, bottom: top + 48 },
                        false,
                        None,
                        None,
                        vec![UiAction::Invoke],
                    );
                }
                for i in 0..6 {
                    let top = 180 + i * 64;
                    push_node(
                        50 + i as usize,
                        "item",
                        &format!("Channel {}", i + self.popup_scroll_offset),
                        Rect { left: popup_left, top, right: popup_left + 320, bottom: top + 56 },
                        i == 2,
                        Some(UiLayer::Menu),
                        None,
                        vec![UiAction::Invoke],
                    );
                }
                "YouTube Accounts - Fixture Browser"
            }
            FixtureScene::ProfileMenuOpen => {
                if !self.profile_opened {
                    push_node(
                        1,
                        "link",
                        "Your profile",
                        Rect { left: 1500, top: 140, right: 1780, bottom: 184 },
                        false,
                        Some(UiLayer::Menu),
                        None,
                        vec![UiAction::Invoke],
                    );
                    push_node(
                        2,
                        "link",
                        "Settings",
                        Rect { left: 1500, top: 190, right: 1780, bottom: 234 },
                        false,
                        Some(UiLayer::Menu),
                        None,
                        vec![UiAction::Invoke],
                    );
                    push_node(
                        3,
                        "link",
                        "Sign out",
                        Rect { left: 1500, top: 240, right: 1780, bottom: 284 },
                        false,
                        Some(UiLayer::Menu),
                        None,
                        vec![UiAction::Invoke],
                    );
                    "GitHub - Fixture Browser"
                } else {
                    push_node(
                        1,
                        "doc",
                        "Profile",
                        Rect { left: 0, top: 80, right: 1920, bottom: 1080 },
                        false,
                        None,
                        Some("https://github.com/fixture-user".into()),
                        vec![],
                    );
                    "fixture-user (Profile) - Fixture Browser"
                }
            }
            FixtureScene::NestedReplyEditors => {
                push_node(
                    1,
                    "edit",
                    "Add a comment…",
                    Rect { left: 320, top: 220, right: 1200, bottom: 270 },
                    false,
                    None,
                    Some(self.main_comment_draft.clone()),
                    vec![UiAction::Value],
                );
                push_node(
                    2,
                    "text",
                    "Replying to @target_author",
                    Rect { left: 360, top: 610, right: 900, bottom: 640 },
                    false,
                    None,
                    None,
                    vec![],
                );
                push_node(
                    3,
                    "edit",
                    "Add a comment…",
                    Rect { left: 360, top: 648, right: 1200, bottom: 700 },
                    true,
                    None,
                    Some(self.reply_comment_draft.clone()),
                    vec![UiAction::Value],
                );
                "Feed Post - Fixture Browser"
            }
            FixtureScene::DelayedToggle => {
                let checked = self.effective_toggle_checked();
                push_node(
                    1,
                    "chk",
                    "Like",
                    Rect { left: 420, top: 520, right: 520, bottom: 560 },
                    false,
                    None,
                    None,
                    vec![UiAction::Toggle],
                );
                if let Some(n) = nodes.last_mut() {
                    n.state = Some(if checked { "checked".into() } else { "unchecked".into() });
                }
                "Post - Fixture Browser"
            }
        };

        UiSnapshot {
            window: WindowInfo {
                hwnd: FIXTURE_HWND,
                title: title.into(),
                process_name: "fixture-browser.exe".into(),
                rect: Rect {
                    left: 0,
                    top: 0,
                    right: 1920,
                    bottom: 1080,
                },
                is_foreground: true,
                ..Default::default()
            },
            nodes,
            captured_ms: 1,
            ..Default::default()
        }
    }

    pub fn effective_toggle_checked(&self) -> bool {
        if let Some(until) = self.toggle_pending_until_ms {
            if self.elapsed_ms() >= until {
                return true;
            }
        }
        self.toggle_checked
    }

    /// Strict fixture-only sink: rejects any input aimed outside `FIXTURE_HWND` and records
    /// exact logical target and independent visible state transition on the shared monotonic clock.
    pub fn apply_input(
        &mut self,
        target_hwnd: isize,
        tool: &str,
        args: &Value,
    ) -> Result<(u64, Option<String>, VerificationState), String> {
        if target_hwnd != FIXTURE_HWND {
            return Err(format!(
                "Fixture sink refused input for non-fixture hwnd {target_hwnd} (expected {FIXTURE_HWND})"
            ));
        }
        let action_id = self.next_action_id;
        self.next_action_id += 1;
        let now_ms = self.elapsed_ms();
        let snap = self.snapshot();

        match (self.scene, tool) {
            (FixtureScene::VideoTabReady, "open_url" | "switch_tab") => {
                let target_url = args
                    .get("url")
                    .or_else(|| args.get("target"))
                    .or_else(|| args.get("fallback_url"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_ascii_lowercase();
                let logical_target = if target_url.contains("youtube") {
                    "video_tab"
                } else {
                    "wrong_tab"
                };
                self.inputs.push(FixtureInputRecord {
                    action_id,
                    target: logical_target.into(),
                    tool: tool.into(),
                    monotonic_ms: now_ms,
                    generation: self.nav_generation,
                });
                if logical_target == "video_tab" {
                    self.active_tab = "YouTube".into();
                    self.nav_generation += 1;
                    self.effects.push(FixtureEffectRecord {
                        action_id,
                        effect: "video_visible".into(),
                        monotonic_ms: self.elapsed_ms(),
                    });
                    return Ok((action_id, Some("video_visible".into()), VerificationState::Verified));
                }
                Ok((action_id, None, VerificationState::Uncertain))
            }
            (FixtureScene::ArticleFocused, "scroll") => {
                let dir = args.get("direction").and_then(|v| v.as_str()).unwrap_or("down");
                let delta = if dir == "up" { -3 } else { 3 };
                self.inputs.push(FixtureInputRecord {
                    action_id,
                    target: "article".into(),
                    tool: tool.into(),
                    monotonic_ms: now_ms,
                    generation: self.nav_generation,
                });
                self.article_scroll_offset = (self.article_scroll_offset + delta).max(0);
                self.effects.push(FixtureEffectRecord {
                    action_id,
                    effect: "article_moved".into(),
                    monotonic_ms: self.elapsed_ms(),
                });
                Ok((action_id, Some("article_moved".into()), VerificationState::Verified))
            }
            (FixtureScene::SwitcherPopupOpen { mirrored }, "scroll") => {
                let explicit_xy = args
                    .get("x")
                    .and_then(|v| v.as_i64())
                    .zip(args.get("y").and_then(|v| v.as_i64()))
                    .map(|(x, y)| (x as i32, y as i32));
                let ((x, y), _) = crate::executor::resolve_scroll_target_point(
                    &snap,
                    args.get("id").and_then(|v| v.as_str()),
                    args.get("name").and_then(|v| v.as_str()),
                    explicit_xy,
                )
                .map_err(|e| e.to_string())?;
                let popup_left = if mirrored { 260 } else { 1420 };
                let sidebar_left = if mirrored { 1420 } else { 260 };
                let in_popup = (popup_left..=popup_left + 320).contains(&x) && (180..=564).contains(&y);
                let in_sidebar = (sidebar_left..=sidebar_left + 260).contains(&x) && (180..=852).contains(&y);
                let target_name = if in_popup {
                    "recent_list"
                } else if in_sidebar {
                    "sidebar"
                } else {
                    "background_feed"
                };
                self.inputs.push(FixtureInputRecord {
                    action_id,
                    target: target_name.into(),
                    tool: tool.into(),
                    monotonic_ms: now_ms,
                    generation: self.nav_generation,
                });
                if in_popup {
                    self.popup_scroll_offset += 3;
                    self.effects.push(FixtureEffectRecord {
                        action_id,
                        effect: "rows_changed".into(),
                        monotonic_ms: self.elapsed_ms(),
                    });
                    return Ok((action_id, Some("rows_changed".into()), VerificationState::Verified));
                }
                if in_sidebar {
                    self.sidebar_scroll_offset += 3;
                }
                Ok((action_id, None, VerificationState::Uncertain))
            }
            (FixtureScene::ProfileMenuOpen, "click") => {
                let id = args.get("id").and_then(|v| v.as_str());
                let name = args.get("name").and_then(|v| v.as_str());
                let matched = snap.find_node(id, name);
                let is_profile = matched.is_some_and(|n| n.name.to_ascii_lowercase().contains("profile"));
                let target_name = if is_profile { "profile_link" } else { "wrong_menu_item" };
                self.inputs.push(FixtureInputRecord {
                    action_id,
                    target: target_name.into(),
                    tool: tool.into(),
                    monotonic_ms: now_ms,
                    generation: self.nav_generation,
                });
                if is_profile {
                    self.profile_opened = true;
                    self.nav_generation += 1;
                    self.effects.push(FixtureEffectRecord {
                        action_id,
                        effect: "profile_visible".into(),
                        monotonic_ms: self.elapsed_ms(),
                    });
                    return Ok((action_id, Some("profile_visible".into()), VerificationState::Verified));
                }
                Ok((action_id, None, VerificationState::Uncertain))
            }
            (FixtureScene::NestedReplyEditors, "type_text") => {
                let text = args.get("text").and_then(|v| v.as_str()).unwrap_or("");
                let id = args.get("id").and_then(|v| v.as_str());
                let is_reply = id.is_some_and(|i| i.ends_with("e3"));
                let target_name = if is_reply { "reply_editor" } else { "main_editor" };
                self.inputs.push(FixtureInputRecord {
                    action_id,
                    target: target_name.into(),
                    tool: tool.into(),
                    monotonic_ms: now_ms,
                    generation: self.nav_generation,
                });
                if is_reply {
                    self.reply_comment_draft = text.into();
                    self.effects.push(FixtureEffectRecord {
                        action_id,
                        effect: "reply_draft_updated".into(),
                        monotonic_ms: self.elapsed_ms(),
                    });
                    return Ok((action_id, Some("reply_draft_updated".into()), VerificationState::Verified));
                }
                self.main_comment_draft = text.into();
                Ok((action_id, None, VerificationState::Uncertain))
            }
            (FixtureScene::DelayedToggle, "toggle" | "click") => {
                self.inputs.push(FixtureInputRecord {
                    action_id,
                    target: "like_toggle".into(),
                    tool: tool.into(),
                    monotonic_ms: now_ms,
                    generation: self.nav_generation,
                });
                // Simulates a 600ms delayed UI state toggle (D4.4)
                self.toggle_pending_until_ms = Some(now_ms + 600);
                Ok((action_id, None, VerificationState::Checking))
            }
            _ => {
                self.inputs.push(FixtureInputRecord {
                    action_id,
                    target: "unmatched".into(),
                    tool: tool.into(),
                    monotonic_ms: now_ms,
                    generation: self.nav_generation,
                });
                Ok((action_id, None, VerificationState::Uncertain))
            }
        }
    }

    /// Helper for D4.0 tests: evaluate one steer event through production `controller::decide` + `ExecutionGate`
    /// and deliver approved local actions strictly into this fixture sink.
    pub fn route_and_apply_local(
        &mut self,
        ev: &SteerEvent,
        gate: &mut crate::gate::ExecutionGate,
        cancel_gen: u64,
        current_cancel_gen: u64,
        provider_ready: bool,
    ) -> Result<Option<(u64, Option<String>, VerificationState)>, String> {
        let snap = self.snapshot();
        let decision = crate::controller::decide(ev, Some(&snap), None);
        let crate::controller::ControllerDecision::ExecuteLocal { tool, args, .. } = decision
        else {
            return Ok(None);
        };
        let rev = gate.next_plan_revision();
        let verdict = gate.check_and_commit(&crate::gate::DispatchCheck {
            key: crate::gate::ActionKey {
                run_id: "fixture".into(),
                plan_revision: rev,
                seq: 1,
            },
            action_cancel_generation: cancel_gen,
            current_cancel_generation: current_cancel_gen,
            action_dom_generation: gate.dom_generation(),
            provider_ready,
            tool,
            args: &args,
            bound_window: None,
            current_window: None,
            consequential_authorized: false,
        });
        if verdict != crate::gate::GateVerdict::Allow {
            return Ok(None);
        }
        let applied = self.apply_input(FIXTURE_HWND, tool, &args)?;
        Ok(Some(applied))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::gate::ExecutionGate;
    use serde_json::json;

    #[test]
    fn fixture_refuses_non_fixture_hwnd_and_tracks_fresh_generation_ids() {
        let mut fx = Dive4Fixture::new(FixtureScene::VideoTabReady);
        assert!(fx.apply_input(999, "open_url", &json!({"url": "https://www.youtube.com/"})).is_err());

        let snap1 = fx.snapshot();
        assert!(snap1.nodes[0].id.starts_with("g1e"));

        let mut gate = ExecutionGate::new();
        let ev = SteerEvent::voice_partial("Open YouTube and show", "Open YouTube and show", 4);
        let (_, eff, st) = fx
            .route_and_apply_local(&ev, &mut gate, 0, 0, true)
            .unwrap()
            .expect("expected local dispatch");
        assert_eq!(eff.as_deref(), Some("video_visible"));
        assert_eq!(st, VerificationState::Verified);
        assert_eq!(fx.inputs.len(), 1);
        assert_eq!(fx.inputs[0].target, "video_tab");

        // Fresh navigation generation regenerates element IDs so stale IDs cannot match!
        let snap2 = fx.snapshot();
        assert!(snap2.nodes[0].id.starts_with("g2e"));
        assert!(snap2.find_node(Some(&snap1.nodes[0].id), None).is_none());
    }

    #[test]
    fn stop_during_active_attempt_marks_span_explicitly_without_silent_success() {
        use buadive_core::{AttemptOutcome, CorrelationIds, RunTrace, TraceStore};
        let store = TraceStore::new();
        let run_id = store.start_run(RunTrace::new("Scroll article", "antigravity", "gemini-helium", "low"));
        let a1 = store.start_attempt(
            &run_id,
            CorrelationIds {
                session_id: Some(1),
                utterance_id: Some(1),
                intent_generation: Some(1),
                ..Default::default()
            },
        );
        store.update_attempt(&run_id, a1, |s| {
            buadive_core::AttemptSpan::record_earliest(&mut s.native_input_ms, 85);
        });
        // Stop fires while action is still in flight -> closes open attempt explicitly!
        store.close_open_attempts(&run_id, AttemptOutcome::Cancelled, 110, "stopped mid-action");
        // Late completion after stop MUST NOT overwrite the terminal Cancelled outcome!
        store.finish_attempt(&run_id, a1, AttemptOutcome::Completed, 260, Some("late finish".into()));

        let run = store.get_run(&run_id).unwrap();
        assert_eq!(run.metrics.attempts.len(), 1);
        assert_eq!(run.metrics.attempts[0].outcome, AttemptOutcome::Cancelled);
        assert_eq!(run.metrics.attempts[0].native_input_ms, Some(85));
        assert_eq!(run.metrics.attempts[0].completed_ms, Some(110));
    }
}
