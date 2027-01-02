//! Workflow verification predicates and non-blocking background verification tracker
//! with strict scene-generation fencing (DIVE2.md §Desktop / MiniSkydive).

use buadive_core::VerificationState;
use buadive_uia::UiSnapshot;
use parking_lot::RwLock;
use std::sync::Arc;
use std::time::Instant;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerificationCheck {
    pub state: VerificationState,
    pub evidence: String,
    pub needs_escalation: bool,
}

impl VerificationCheck {
    pub fn verified(evidence: impl Into<String>) -> Self {
        Self {
            state: VerificationState::Verified,
            evidence: evidence.into(),
            needs_escalation: false,
        }
    }

    pub fn checking(evidence: impl Into<String>) -> Self {
        Self {
            state: VerificationState::Checking,
            evidence: evidence.into(),
            needs_escalation: true,
        }
    }

    pub fn uncertain(evidence: impl Into<String>) -> Self {
        Self {
            state: VerificationState::Uncertain,
            evidence: evidence.into(),
            needs_escalation: true,
        }
    }

    pub fn blocked(evidence: impl Into<String>) -> Self {
        Self {
            state: VerificationState::Blocked,
            evidence: evidence.into(),
            needs_escalation: false,
        }
    }
}

/// Strict D4.4 evidence ladder ordered from cheapest local check to full-scene fallback.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum EvidenceLevel {
    LocalState = 0,
    TargetedSubtree = 1,
    LocalTargetRegionCv = 2,
    DirtyCrop = 3,
    FullScene = 4,
}

/// Expected post-action effect declared before dispatch (D4.4 §1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ExpectedEffect {
    NewDocument { hint: String },
    ToggleState { target_name: String, expect_checked: bool },
    PanelRowsChanged { direction: String },
    DraftTextPresent { editor_id: String, expected_text: String },
    MetricValueVisible { range_hint: String, metric_hint: String },
    ControlTransition { description: String },
}

impl ExpectedEffect {
    pub fn label(&self) -> String {
        match self {
            Self::NewDocument { hint } => format!("document '{hint}'"),
            Self::ToggleState {
                target_name,
                expect_checked,
            } => format!(
                "toggle '{target_name}' {}",
                if *expect_checked { "checked" } else { "unchecked" }
            ),
            Self::PanelRowsChanged { direction } => format!("panel rows shifted {direction}"),
            Self::DraftTextPresent { editor_id, .. } => format!("draft text in {editor_id}"),
            Self::MetricValueVisible {
                range_hint,
                metric_hint,
            } => format!("{range_hint} {metric_hint} visible"),
            Self::ControlTransition { description } => description.clone(),
        }
    }
}

/// FlashCUA-inspired elapsed-time observation tag stamped onto UIA diffs and visual frames (D4.4).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionObservationTag {
    pub action_id: u64,
    pub tool: String,
    pub target: String,
    pub dt_ms: u64,
    pub expected: String,
    pub state: VerificationState,
}

impl ActionObservationTag {
    pub fn format_prompt_tag(&self) -> String {
        let target_part = if self.target.trim().is_empty() {
            String::new()
        } else {
            format!(" \"{}\"", self.target.trim())
        };
        let exp_part = if self.expected.trim().is_empty() {
            String::new()
        } else {
            format!(" expected=\"{}\"", self.expected.trim())
        };
        format!(
            "[OBS action=#{} {}{} dt={}ms state={}{}]",
            self.action_id,
            self.tool,
            target_part,
            self.dt_ms,
            self.state.label(),
            exp_part
        )
    }
}

/// Verifies a toggle control with elapsed-time awareness (D4.4 §2):
/// - If already checked/unchecked as expected -> `Verified`.
/// - If unchanged while `dt_ms < settle_budget_ms` (e.g. a 90ms unchanged frame on a 600ms
///   heart/like animation) -> `Checking` (pending, DO NOT auto-reclick!).
/// - Once `dt_ms >= settle_budget_ms` with still no state change -> `Uncertain`.
pub fn verify_delayed_toggle(
    snap: &UiSnapshot,
    target_name: &str,
    expect_checked: bool,
    dt_ms: u64,
    settle_budget_ms: u64,
) -> VerificationCheck {
    let want = target_name.trim().to_ascii_lowercase();
    let Some(node) = snap.nodes.iter().find(|n| {
        matches!(n.role.as_str(), "chk" | "btn" | "rad")
            && n.name.trim().eq_ignore_ascii_case(&want)
    }) else {
        return if dt_ms < settle_budget_ms {
            VerificationCheck::checking(format!(
                "Toggle '{target_name}' still transitioning (dt={dt_ms}ms); pending, do not re-click."
            ))
        } else {
            VerificationCheck::uncertain(format!(
                "Toggle '{target_name}' not visible after {dt_ms}ms."
            ))
        };
    };
    let st = node.state.as_deref().unwrap_or("").to_ascii_lowercase();
    let Some(is_checked) = checked_value(&st) else {
        return VerificationCheck::uncertain("Toggle state is unavailable. Do not re-click.");
    };
    if is_checked == expect_checked {
        VerificationCheck::verified(format!(
            "Toggle '{}' confirmed {} at dt={}ms.",
            node.name,
            if expect_checked { "checked" } else { "unchecked" },
            dt_ms
        ))
    } else if dt_ms < settle_budget_ms {
        VerificationCheck::checking(format!(
            "Toggle '{}' unchanged at dt={}ms (within {}ms animation budget) — pending, do NOT re-click.",
            node.name, dt_ms, settle_budget_ms
        ))
    } else {
        VerificationCheck::uncertain(format!(
            "Toggle '{}' still not {} after dt={}ms.",
            node.name,
            if expect_checked { "checked" } else { "unchecked" },
            dt_ms
        ))
    }
}

/// Reads BOTH the selected date/filter range (e.g. `"Lifetime"`) and the corresponding numeric
/// analytics metric from UIA in one local pass so no extra screenshot or confirmation turn is needed (D4.4 §4).
pub fn verify_analytics_metric_present(
    snap: &UiSnapshot,
    range_hint: &str,
    metric_label: &str,
) -> VerificationCheck {
    let range_q = range_hint.trim().to_ascii_lowercase();
    let metric_q = metric_label.trim().to_ascii_lowercase();

    let range_selected = range_q.is_empty()
        || snap.nodes.iter().any(|n| {
            let nl = n.name.to_ascii_lowercase();
            let vl = n.value.as_deref().unwrap_or("").to_ascii_lowercase();
            let matches_range = nl.contains(&range_q) || vl.contains(&range_q);
            let active_state = matches!(n.role.as_str(), "combo" | "btn" | "tab" | "text" | "item")
                && (n.state.as_deref().is_none_or(|s| {
                    let sl = s.to_ascii_lowercase();
                    sl.contains("selected") || sl.contains("checked") || sl.is_empty()
                }));
            matches_range && active_state
        });
    if !range_selected {
        return VerificationCheck::checking(format!(
            "Date range '{range_hint}' is not confirmed selected yet."
        ));
    }

    let metric_hit = snap.nodes.iter().find_map(|n| {
        let combined = format!("{} {}", n.name, n.value.as_deref().unwrap_or(""));
        let low = combined.to_ascii_lowercase();
        let has_digit = combined.chars().any(|c| c.is_ascii_digit());
        if has_digit && (metric_q.is_empty() || low.contains(&metric_q)) {
            Some(combined.trim().to_string())
        } else {
            None
        }
    });

    match metric_hit {
        Some(val) => VerificationCheck::verified(format!(
            "Verified '{range_hint}' range with metric '{val}' directly from UIA (0 screenshots)."
        )),
        None => VerificationCheck::checking(format!(
            "Range '{range_hint}' active, but numeric value for '{metric_label}' is not visible yet."
        )),
    }
}

/// Selects the cheapest next verification tier along the D4.4 evidence ladder.
pub fn select_evidence_level(
    local_state_answered: bool,
    targeted_uia_available: bool,
    local_cv_region_available: bool,
    dirty_crop_available: bool,
    widespread_or_new_document: bool,
) -> EvidenceLevel {
    if local_state_answered {
        EvidenceLevel::LocalState
    } else if targeted_uia_available {
        EvidenceLevel::TargetedSubtree
    } else if local_cv_region_available {
        EvidenceLevel::LocalTargetRegionCv
    } else if dirty_crop_available && !widespread_or_new_document {
        EvidenceLevel::DirtyCrop
    } else {
        EvidenceLevel::FullScene
    }
}

/// Prevents sending the exact same image twice in one unchanged context and rejects reusing
/// cached crops across different provider/user accounts (D4.4 §5).
#[derive(Debug, Default, Clone)]
pub struct ImageDeduplicator {
    last_account_scope: String,
    last_context_hash: u64,
    last_image_hash: u64,
}

impl ImageDeduplicator {
    pub fn new() -> Self {
        Self::default()
    }

    /// Returns `true` if this image should be delivered to the provider, or `false` if the exact
    /// same image was already sent for the same account & unchanged DOM context.
    pub fn should_send(&mut self, account_scope: &str, context_hash: u64, image_hash: u64) -> bool {
        if self.last_image_hash != 0
            && self.last_account_scope == account_scope
            && self.last_context_hash == context_hash
            && self.last_image_hash == image_hash
        {
            return false;
        }
        self.last_account_scope = account_scope.to_string();
        self.last_context_hash = context_hash;
        self.last_image_hash = image_hash;
        true
    }

    /// True only when a previously cached crop belongs to the exact active `account_scope`.
    pub fn can_reuse_crop_for_account(&self, crop_account_scope: &str, active_account_scope: &str) -> bool {
        !crop_account_scope.is_empty() && crop_account_scope == active_account_scope
    }
}

/// Panel-scoped scroll verification outcome (D4.3 §3):
/// Strictly inspects visible rows inside `panel_rect` while ignoring background feeds or videos!
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PanelScrollOutcome {
    Moved {
        before_rows: Vec<String>,
        after_rows: Vec<String>,
        detail: String,
    },
    AtBoundary {
        detail: String,
    },
    MissedTarget {
        detail: String,
    },
}

/// Extracts ordered visible row signatures inside `panel_rect`, completely ignoring controls,
/// ads, or animated feeds outside the target panel.
pub fn visible_panel_rows(snap: &UiSnapshot, panel_rect: buadive_uia::Rect) -> Vec<(String, i32)> {
    let mut rows: Vec<(String, i32)> = snap
        .nodes
        .iter()
        .filter(|n| {
            !n.rect.is_empty()
                && !n.name.trim().is_empty()
                && matches!(n.role.as_str(), "item" | "menu" | "link" | "btn" | "text" | "tab")
                && {
                    let (cx, cy) = n.center();
                    cx >= panel_rect.left
                        && cx <= panel_rect.right
                        && cy >= panel_rect.top
                        && cy <= panel_rect.bottom
                }
        })
        .map(|n| (n.name.trim().to_string(), n.rect.top))
        .collect();
    rows.sort_by_key(|(_, top)| *top);
    rows
}

/// Verifies whether a scroll actually changed the rows inside `panel_rect` (D4.3 §3).
/// Unrelated background feed/video changes outside `panel_rect` NEVER count as a scroll effect.
/// Distinguishes a confirmed scroll boundary (e.g. second unchanged scroll at end of list or
/// native ScrollPattern boundary) from a missed target (zero movement on a fresh panel).
pub fn verify_panel_scroll(
    before: &UiSnapshot,
    after: &UiSnapshot,
    panel_rect: buadive_uia::Rect,
    direction: &str,
    panel_was_already_verified: bool,
    prior_unchanged: usize,
) -> PanelScrollOutcome {
    let before_rows = visible_panel_rows(before, panel_rect);
    let after_rows = visible_panel_rows(after, panel_rect);
    let before_names: Vec<String> = before_rows.iter().map(|(n, _)| n.clone()).collect();
    let after_names: Vec<String> = after_rows.iter().map(|(n, _)| n.clone()).collect();

    // Tooltips, clocks and single animated rows must not complete a wheel command.
    // Prefer shared, unambiguous anchors. Virtual lists can replace a whole page.
    let mut forward = 0;
    let mut backward = 0;
    for (name, y) in &before_rows {
        if before_names.iter().filter(|n| *n == name).count() != 1 { continue; }
        let mut matches = after_rows.iter().filter(|(label, _)| label == name);
        let Some((_, next_y)) = matches.next() else { continue };
        if matches.next().is_some() { continue; }
        let dy = if direction == "up" { next_y - y } else { y - next_y };
        if dy >= 12 { forward += 1; }
        if dy <= -12 { backward += 1; }
    }
    let removed = before_names.iter().filter(|n| !after_names.contains(n)).count();
    let added = after_names.iter().filter(|n| !before_names.contains(n)).count();
    let changed_page = removed >= 2 && added >= 2;
    if before.window.hwnd == after.window.hwnd && backward == 0
        && (forward >= 2 || changed_page || (forward == 1 && removed > 0 && added > 0))
    {
        return PanelScrollOutcome::Moved {
            before_rows: before_names,
            after_rows: after_names,
            detail: format!("Panel rows moved after scrolling {direction}."),
        };
    }
    // Unchanged rows inside the panel: distinguish confirmed boundary vs missed target!
    if panel_was_already_verified && prior_unchanged >= 1 && before_rows == after_rows && !before_rows.is_empty() {
        PanelScrollOutcome::AtBoundary {
            detail: format!(
                "Verified panel rows stayed identical scrolling {direction}; reached scroll boundary."
            ),
        }
    } else {
        PanelScrollOutcome::MissedTarget {
            detail: format!(
                "Target panel rows did not move after scrolling {direction} (possible missed target or non-scrollable area)."
            ),
        }
    }
}

/// Verifies YouTube channel's Popular tab is actively selected and results belong to `channel_hint`.
pub fn verify_youtube_popular(snap: &UiSnapshot, channel_hint: &str) -> VerificationCheck {
    let ch = channel_hint.trim().to_ascii_lowercase();
    let title_low = snap.window.title.to_ascii_lowercase();
    let channel_present = ch.is_empty()
        || title_low.contains(&ch)
        || snap
            .nodes
            .iter()
            .any(|n| n.name.to_ascii_lowercase().contains(&ch));

    let popular_selected = snap.nodes.iter().any(|n| {
        let name = n.name.trim().to_ascii_lowercase();
        (name == "popular" || name.starts_with("popular "))
            && n.state
                .as_deref()
                .is_some_and(|st| st.contains("selected") || st.contains("checked"))
    });

    if channel_present && popular_selected {
        VerificationCheck::verified(format!(
            "Popular tab selected on {} channel.",
            if channel_hint.is_empty() {
                "YouTube"
            } else {
                channel_hint
            }
        ))
    } else if !channel_present {
        VerificationCheck::checking(format!(
            "Channel '{}' not yet visible on current YouTube page.",
            channel_hint
        ))
    } else {
        VerificationCheck::checking(
            "Popular sort chip is not selected yet (do not substitute Latest).",
        )
    }
}

/// Verifies WhatsApp displays BOTH the expected chat header AND a writable message composer
/// (never mistaking the sidebar chat-search box for the message composer!).
pub fn verify_whatsapp_chat_ready(snap: &UiSnapshot, contact_hint: &str) -> VerificationCheck {
    let contact = contact_hint.trim().to_ascii_lowercase();
    let win_h = snap.window.rect.height().max(1);
    let win_top = snap.window.rect.top;

    let composer = snap.nodes.iter().find(|n| {
        if !n.is_enabled || !matches!(n.role.as_str(), "edit" | "combo") {
            return false;
        }
        let low = n.name.to_ascii_lowercase();
        let is_search = low.contains("search") || low.contains("address");
        if is_search {
            return false;
        }
        let (_, cy) = n.center();
        let lower_half = (cy - win_top) as f32 / win_h as f32 >= 0.55;
        low.contains("type a message") || low.contains("message") || lower_half
    });

    let header_ok = contact.is_empty()
        || snap.nodes.iter().any(|n| {
            let low = n.name.to_ascii_lowercase();
            let (_, cy) = n.center();
            let upper_content = (cy - win_top) as f32 / win_h as f32 <= 0.35;
            low.contains(&contact) && upper_content
        });

    match (header_ok, composer) {
        (true, Some(c)) => VerificationCheck::verified(format!(
            "WhatsApp chat '{}' header and writable composer ({}) are both ready.",
            contact_hint, c.id
        )),
        (false, _) => VerificationCheck::checking(format!(
            "Expected WhatsApp chat header '{}' not confirmed yet.",
            contact_hint
        )),
        (true, None) => VerificationCheck::checking(
            "Chat header visible, but writable message composer is missing; run targeted UIA query.",
        ),
    }
}

/// Verifies that an input field holds the intended value directly from UIA (0 screenshots!).
pub fn verify_field_value(
    snap: &UiSnapshot,
    id: Option<&str>,
    name: Option<&str>,
    expected: &str,
) -> VerificationCheck {
    let Some(node) = snap.find_node(id, name) else {
        return VerificationCheck::uncertain("Target input control is no longer visible in UIA.");
    };
    let want = expected.trim();
    if let Some(ref val) = node.value {
        if val.contains(want) {
            return VerificationCheck::verified(format!(
                "Verified field '{}' contains expected text ({} chars).",
                node.name,
                want.chars().count()
            ));
        }
        return VerificationCheck::checking(format!(
            "Field '{}' value '{}' does not yet match expected '{}'.",
            node.name, val, want
        ));
    }
    if node.name.contains(want) {
        return VerificationCheck::verified(format!("Verified control text contains '{}'.", want));
    }
    VerificationCheck::uncertain(format!(
        "Control '{}' does not expose ValuePattern readback; inspect region if confirmation is required.",
        node.name
    ))
}

/// Verifies an app or URL launch by inspecting process name, window title, or browser document URL.
pub fn verify_launch_effect(snap: &UiSnapshot, expected_needle: &str) -> VerificationCheck {
    let needle = expected_needle.trim().to_ascii_lowercase();
    if needle.is_empty() {
        return VerificationCheck::verified("Window observed.");
    }
    let title_ok = snap.window.title.to_ascii_lowercase().contains(&needle);
    let proc_ok = snap.window.process_name.to_ascii_lowercase().contains(&needle);
    let doc_ok = snap.nodes.iter().any(|n| {
        n.role == "doc"
            && n.value
                .as_deref()
                .is_some_and(|u| u.to_ascii_lowercase().contains(&needle))
    });
    if title_ok || proc_ok || doc_ok {
        VerificationCheck::verified(format!(
            "Verified active destination '{}' ({}).",
            snap.window.title, snap.window.process_name
        ))
    } else {
        VerificationCheck::checking(format!(
            "Destination '{}' not active yet (currently '{}').",
            expected_needle, snap.window.title
        ))
    }
}

/// Fast local geometric verification for Excalidraw/Paint drawings separating input delivery
/// from expensive aesthetic visual review (DIVE2.md §Why start here / §Desktop).
pub fn verify_canvas_geometry_delta(changed_tiles: usize, global_mad: f32) -> VerificationCheck {
    if changed_tiles >= 2 || global_mad >= 2.8 {
        VerificationCheck::verified(format!(
            "Canvas geometry changed ({changed_tiles} tiles, MAD={global_mad:.1}); eligible for async quality review."
        ))
    } else {
        VerificationCheck::uncertain(format!(
            "Minimal canvas pixel delta ({changed_tiles} tiles, MAD={global_mad:.1}); verify focus/tool selection."
        ))
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReviewApplyResult {
    Accepted,
    DiscardedStale {
        review_gen: u64,
        current_gen: u64,
    },
}

#[derive(Debug, Clone)]
struct VerificationInner {
    target_hwnd: isize,
    scene_generation: u64,
    state: VerificationState,
    last_evidence: String,
    execution_ms: u64,
    verification_ms: u64,
    started_check_at: Option<Instant>,
}

/// Tracks asynchronous verification state & scene generations so expensive visual checks
/// run without blocking unrelated tasks, and stale reviews from an older generation can
/// NEVER amend a newer drawing or approve a different target!
#[derive(Clone)]
pub struct VerificationTracker {
    inner: Arc<RwLock<VerificationInner>>,
}

impl Default for VerificationTracker {
    fn default() -> Self {
        Self::new()
    }
}

impl VerificationTracker {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(RwLock::new(VerificationInner {
                target_hwnd: 0,
                scene_generation: 0,
                state: VerificationState::Executed,
                last_evidence: String::new(),
                execution_ms: 0,
                verification_ms: 0,
                started_check_at: None,
            })),
        }
    }

    /// Bumps the scene generation whenever a mutating action runs on `target_hwnd`, immediately
    /// invalidating any older in-flight background review.
    pub fn note_scene_mutated(&self, target_hwnd: isize, exec_ms: u64) -> u64 {
        let mut g = self.inner.write();
        g.target_hwnd = target_hwnd;
        g.scene_generation = g.scene_generation.saturating_add(1);
        g.state = VerificationState::Executed;
        g.execution_ms = g.execution_ms.saturating_add(exec_ms);
        g.scene_generation
    }

    /// Marks background visual verification as in progress for `(target_hwnd, scene_gen)`.
    pub fn begin_background_check(&self, target_hwnd: isize) -> (isize, u64) {
        let mut g = self.inner.write();
        g.target_hwnd = target_hwnd;
        g.state = VerificationState::Checking;
        g.started_check_at = Some(Instant::now());
        (g.target_hwnd, g.scene_generation)
    }

    /// Applies the result of a background visual review ONLY if both `target_hwnd` and
    /// `scene_generation` still match the live scene!
    pub fn complete_background_check(
        &self,
        review_hwnd: isize,
        review_gen: u64,
        state: VerificationState,
        evidence: impl Into<String>,
        elapsed_ms: u64,
    ) -> ReviewApplyResult {
        let mut g = self.inner.write();
        if review_gen != g.scene_generation || (review_hwnd != 0 && review_hwnd != g.target_hwnd) {
            return ReviewApplyResult::DiscardedStale {
                review_gen,
                current_gen: g.scene_generation,
            };
        }
        g.state = state;
        g.last_evidence = evidence.into();
        g.verification_ms = g.verification_ms.saturating_add(elapsed_ms);
        g.started_check_at = None;
        ReviewApplyResult::Accepted
    }

    pub fn snapshot(&self) -> (VerificationState, u64, u64, String) {
        let g = self.inner.read();
        (g.state, g.execution_ms, g.verification_ms, g.last_evidence.clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_uia::{Rect, UiNode, WindowInfo};

    fn node(id: &str, role: &str, name: &str, state: Option<&str>, rect: Rect) -> UiNode {
        UiNode {
            id: id.into(),
            role: role.into(),
            name: name.into(),
            automation_id: String::new(),
            value: None,
            state: state.map(str::to_string),
            rect,
            actions: vec![],
            has_focus: false,
            is_enabled: true,
            runtime_id: vec![],
            ..Default::default()
        }
    }

    #[test]
    fn verifies_youtube_popular_and_whatsapp_header_composer_copresence() {
        let mut yt = UiSnapshot::default();
        yt.window = WindowInfo {
            hwnd: 1,
            title: "Niko Omilana - YouTube".into(),
            ..Default::default()
        };
        yt.nodes.push(node("e1", "btn", "Popular", None, Rect { left: 100, top: 200, right: 180, bottom: 230 }));
        assert_eq!(verify_youtube_popular(&yt, "Niko Omilana").state, VerificationState::Checking);

        yt.nodes[0].state = Some("selected".into());
        assert_eq!(verify_youtube_popular(&yt, "Niko Omilana").state, VerificationState::Verified);

        let mut wa = UiSnapshot::default();
        wa.window = WindowInfo {
            hwnd: 2,
            title: "WhatsApp".into(),
            rect: Rect { left: 0, top: 0, right: 1920, bottom: 1080 },
            ..Default::default()
        };
        wa.nodes.push(node("e10", "text", "Ahmed", None, Rect { left: 520, top: 60, right: 640, bottom: 90 }));
        wa.nodes.push(node("e11", "edit", "Search or start a new chat", None, Rect { left: 40, top: 110, right: 380, bottom: 145 }));
        // Missing composer -> Checking, NOT Verified!
        assert_eq!(verify_whatsapp_chat_ready(&wa, "Ahmed").state, VerificationState::Checking);

        wa.nodes.push(node("e68", "edit", "Type a message", None, Rect { left: 500, top: 980, right: 1700, bottom: 1020 }));
        assert_eq!(verify_whatsapp_chat_ready(&wa, "Ahmed").state, VerificationState::Verified);
    }

    #[test]
    fn background_verifier_fences_stale_reviews_when_scene_mutates() {
        let tracker = VerificationTracker::new();
        let gen1 = tracker.note_scene_mutated(500, 5900);
        let (hwnd, rev_gen) = tracker.begin_background_check(500);
        assert_eq!(rev_gen, gen1);

        // User starts a new drawing mutation before the slow visual check finishes!
        let gen2 = tracker.note_scene_mutated(500, 1200);
        assert!(gen2 > gen1);

        // Late visual check from gen1 MUST be discarded!
        assert_eq!(
            tracker.complete_background_check(hwnd, rev_gen, VerificationState::Verified, "old roof ok", 34000),
            ReviewApplyResult::DiscardedStale {
                review_gen: gen1,
                current_gen: gen2,
            }
        );

        // Fresh check on gen2 succeeds and keeps execution_ms separate from verification_ms!
        assert_eq!(
            tracker.complete_background_check(500, gen2, VerificationState::Verified, "new house ok", 420),
            ReviewApplyResult::Accepted
        );
        let (state, exec_ms, verify_ms, evidence) = tracker.snapshot();
        assert_eq!(state, VerificationState::Verified);
        assert_eq!(exec_ms, 7100);
        assert_eq!(verify_ms, 420);
        assert_eq!(evidence, "new house ok");
    }
}

#[test]
fn wheel_proof_rejects_tooltips_and_opposite_motion() {
    use buadive_uia::{Rect, UiNode};
    let r = Rect { left:0, right:600, top:0, bottom:600 };
    let mut before = UiSnapshot::default();
    for i in 1..4 {
        before.nodes.push(UiNode { role:"item".into(), name:format!("item {i}"),
            rect:Rect { top:100*i, bottom:100*i+40, ..r }, ..Default::default() });
    }
    let mut after = before.clone();
    after.nodes.push(UiNode {role:"text".into(),name:"Graph tooltip".into(), rect:r, ..Default::default()});
    let moved = |snap: &UiSnapshot, dir: &str| matches!(verify_panel_scroll(&before,snap,r,dir,false,0), PanelScrollOutcome::Moved{..});
    assert!(!moved(&after,"down"));
    for n in &mut after.nodes { n.rect.top -= 26; n.rect.bottom -= 26; }
    assert!(moved(&after,"down"));
    assert!(!moved(&after,"up"));
}

pub(crate) fn can_crop_recheck(args: &serde_json::Value, goal: &str) -> bool {
    let lower = goal.to_ascii_lowercase();
    args.is_object()
        && args.get("scope").is_none_or(|s| s == "window")
        && args.get("resolution").is_none_or(|s| s == "240p" || s == "360p")
        && ["region","x","y","id","name","save_path","copy_to_clipboard"].iter()
            .all(|k| args.get(*k).is_none())
        && !["screenshot","screen shot","capture","full screen","entire window","whole screen",
            "draw ","annotate","highlight","point out","where is"].iter().any(|s| lower.contains(s))
}

pub(crate) fn recheck_region(
    before: &buadive_cursor::cv_watch::LumaFrame,
    after: &buadive_cursor::cv_watch::LumaFrame,
) -> Option<(i32,i32,i32,i32)> {
    if before.hwnd == 0 || before.hwnd != after.hwnd || before.bounds != after.bounds { return None; }
    let delta = before.diff(after);
    if select_evidence_level(false, false, false, delta.is_visual_change(), delta.is_widespread())
        != EvidenceLevel::DirtyCrop { return None; }
    let r = delta.dirty_bbox_screen(after.bounds, 48, None)?;
    let area = |w: i32, h: i32| i64::from(w) * i64::from(h);
    (area(r.2,r.3) < area(after.bounds.2, after.bounds.3) / 2).then_some(r)
}

#[test]
fn repeat_vision_crops_only_small_changes_in_the_same_window() {
    use buadive_cursor::cv_watch::{CV_W,CV_H,LumaFrame};
    let make = |id,data| LumaFrame::from_luma(id,(-600,50,1600,900),data);
    let baseline = make(1,vec![0;CV_W*CV_H]);
    let mut patch = vec![0;CV_W*CV_H];
    for y in 10..24 { patch[y*CV_W+28..y*CV_W+44].fill(225); }
    let area = recheck_region(&baseline,&make(1,patch.clone())).unwrap();
    assert!(area.0 < 0 && area.2 < 1600);
    assert!(recheck_region(&baseline,&make(2,patch)).is_none());
    assert!(recheck_region(&baseline,&make(1,vec![255;CV_W*CV_H])).is_none());
    assert!(!can_crop_recheck(&serde_json::json!({"resolution":"480p"}), "inspect"));
    assert!(!can_crop_recheck(&serde_json::json!({}), "Take a screenshot"));
}

pub(crate) fn checked_value(state: &str) -> Option<bool> {
    let mut explicit = None;
    let mut selected = None;
    for raw in state.split(',') {
        let token = raw.trim().to_ascii_lowercase();
        match token.as_str() {
            "indeterminate" | "mixed" => return None,
            "checked" | "pressed" | "on" => {
                if explicit == Some(false) {
                    return None;
                }
                explicit = Some(true);
            }
            "unchecked" | "unpressed" | "off" => {
                if explicit == Some(true) {
                    return None;
                }
                explicit = Some(false);
            }
            "selected" => {
                if selected == Some(false) {
                    return None;
                }
                selected = Some(true);
            }
            "unselected" => {
                if selected == Some(true) {
                    return None;
                }
                selected = Some(false);
            }
            _ => {}
        }
    }
    explicit.or(selected)
}

#[test]
fn checked_value_parses_multi_token_uia_states() {
    assert_eq!(checked_value("checked"), Some(true));
    assert_eq!(checked_value("checked,selected"), Some(true));
    assert_eq!(checked_value("unchecked,collapsed"), Some(false));
    assert_eq!(checked_value("unchecked,selected"), Some(false));
    assert_eq!(checked_value("disabled, checked"), Some(true));
    assert_eq!(checked_value("selected"), Some(true));
    assert_eq!(checked_value("disabled"), None);
    assert_eq!(checked_value("indeterminate"), None);
    assert_eq!(checked_value("checked,unchecked"), None);
}
