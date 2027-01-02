//! GS1-inspired pure-Rust deterministic decision controller and finite-choice UIA candidate
//! ranker (DIVE2.md §2).
//!
//! Evaluates finite candidate sets WITH an explicit `NoneOfThese` option before spending a
//! cloud LLM turn or clicking the wrong control. Confidence NEVER grants authorization for
//! consequential actions (Send, Post, Buy, Delete).

use buadive_core::{SteerEvent, SteerSignal};
use buadive_cursor::AppCatalog;
use buadive_providers::is_consequential_step;
use buadive_uia::{UiNode, UiSnapshot};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ScoredCandidate {
    pub id: String,
    pub label: String,
    pub role: String,
    pub score: f32,
    pub probability: f32,
    pub is_none_of_these: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum EvidenceNeed {
    /// Run a fast targeted C++ UIA role/name query before spending a screenshot or LLM turn.
    TargetedUia {
        roles: Vec<String>,
        name_hint: Option<String>,
        reason: String,
    },
    /// Inspect the parent/children of ambiguous controls or take a tight crop.
    InspectAmbiguous {
        candidate_ids: Vec<String>,
        reason: String,
    },
    /// Capture a cropped screenshot because UIA lacks sufficient structure.
    SelectiveScreenshot { reason: String },
}

#[derive(Debug, Clone, PartialEq)]
pub enum ControllerDecision {
    /// Immediate local cancellation.
    Stop,
    /// Filler speech only — prepare session concurrently without spending a planning turn.
    WaitForSpeech { reason: String },
    /// Hold pending actions while resolving a pause or correction ("Wait", "Actually...").
    Hold { reason: String },
    /// Answer a status query ("What's left?") directly from the TaskRecord without mutating desktop.
    AnswerStatus,
    /// High-confidence, eligible, reversible local action (ready to run once readiness is verified).
    ExecuteLocal {
        tool: &'static str,
        args: Value,
        has_trailing_clause: bool,
        confidence: f32,
        candidates: Vec<ScoredCandidate>,
    },
    /// Consequential action (Send / Post / Delete / Purchase) — MUST pass authorization & target-binding gate.
    RequireAuthorization {
        verb: String,
        target_hint: Option<String>,
        reason: String,
    },
    /// `NoneOfThese` won or candidates were ambiguous — gather cheaper targeted evidence first!
    GatherEvidence {
        need: EvidenceNeed,
        candidates: Vec<ScoredCandidate>,
    },
    /// Defer complex planning, recovery, or multi-step reasoning to the user's selected provider.
    ConsultPlanner {
        reason: String,
        candidates: Vec<ScoredCandidate>,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CandidateIntent {
    TypeMessage,
    Search,
    Click,
    Toggle,
}

/// Only complete, reversible navigation commands may use a shorter end pause.
/// In particular, keep the full pause for free text, window moves and shortcuts.
#[cfg(target_os = "linux")]
pub fn short_navigation_request(text: &str) -> bool {
    match crate::local::launch_with_catalog_state(text, true, None) {
        Some(("scroll", _)) => true,
        Some(("window_control", args)) => matches!(args["action"].as_str(),
            Some("workspace" | "previous_workspace" | "next_workspace" | "launcher")),
        _ => false,
    }
}

#[cfg(target_os = "linux")]
pub fn early_navigation_request(text: &str) -> bool {
    crate::local::absolute_workspace(text).is_some()
        || matches!(crate::local::launch_with_catalog_state(text, false, None),
            Some(("open_url", args)) if matches!(args["url"].as_str(),
                Some("https://www.youtube.com/" | "https://github.com/")))
}

#[cfg(target_os = "linux")]
#[test]
fn early_sites_must_resolve_to_an_allowlisted_home_page() {
    for head in ["open youtube", "launch github"] {
        assert!(early_navigation_request(head), "{head}");
        let event = SteerEvent::voice_partial(head, head, 2).with_signal(SteerSignal::DirectLocal);
        let action = crate::local::early_launch(&event, None).unwrap();
        assert_eq!(action.tool, "open_url");
        assert!(action.has_trailing_clause);
    }
    for text in ["Open Docs", "Open YouTube Music", "Open example.com", "Open the first link",
        "Send a message", "Delete all", "I told him to open YouTube"]
    {
        assert!(!early_navigation_request(text), "{text}");
    }
}

#[cfg(target_os = "linux")]
#[test]
fn short_pauses_are_limited_to_complete_navigation() {
    assert!(short_navigation_request("Scroll down."));
    for text in ["Scroll", "I told him to scroll down", "Scroll down and click send", "Close tab", "Type hello"] {
        assert!(!short_navigation_request(text), "{text}");
    }
}

/// Evaluates the current utterance + live UIA snapshot deterministically in <0.2ms.
pub fn decide(
    input: &SteerEvent,
    snap: Option<&UiSnapshot>,
    apps: Option<&AppCatalog>,
) -> ControllerDecision {
    decide_with_context(input, snap, apps, None)
}

/// Context-aware D4.3 controller decision that also honors a recently verified scroll panel
/// (for contextual `"More down."`) and unique menu links (for `"Click my profile."`).
pub fn decide_with_context(
    input: &SteerEvent,
    snap: Option<&UiSnapshot>,
    apps: Option<&AppCatalog>,
    active_scroll: Option<&crate::task_record::VerifiedScrollTarget>,
) -> ControllerDecision {
    if input.signal == SteerSignal::Stop {
        return ControllerDecision::Stop;
    }
    if input.signal == SteerSignal::Hold {
        return ControllerDecision::Hold {
            reason: "User requested a pause or mid-flight correction.".into(),
        };
    }
    if input.signal == SteerSignal::PrepareSession {
        return ControllerDecision::WaitForSpeech {
            reason: "Filler speech only; preparing session without spending a planning turn.".into(),
        };
    }

    let trimmed = input.text.trim();
    if trimmed.is_empty() {
        return ControllerDecision::WaitForSpeech {
            reason: "Empty utterance.".into(),
        };
    }

    let clean = trimmed
        .trim_end_matches(['.', '!', '?', ','])
        .to_ascii_lowercase()
        .replace('’', "'");
    let cmd = strip_conversational_prefix(&clean);

    // 1. Direct status introspection ("What's left?", "What is pending?")
    if matches!(
        cmd,
        "what's left"
            | "whats left"
            | "what is left"
            | "what's pending"
            | "whats pending"
            | "what is pending"
            | "status"
            | "what did you do"
    ) {
        return ControllerDecision::AnswerStatus;
    }

    // 2. Standalone consequential commit commands ("Send", "Post it", "Buy now", "Delete it")
    //    Confidence NEVER authorizes these — route explicitly to Authorization Gate!
    if is_consequential_utterance(cmd) {
        return ControllerDecision::RequireAuthorization {
            verb: cmd.to_string(),
            target_hint: None,
            reason: "Consequential action requires bound target, unchanged draft, and explicit authorization.".into(),
        };
    }

    // 3. Contextual verified-panel scroll ("More down." in same verified panel & document)
    if let Some(sc) = crate::local::contextual_scroll_followup(&input.text, active_scroll) {
        return ControllerDecision::ExecuteLocal {
            tool: sc.tool,
            args: sc.args,
            has_trailing_clause: sc.has_trailing_clause,
            confidence: 0.96,
            candidates: vec![],
        };
    }

    // 3b. Unambiguous deterministic launches, unique open-menu links, location callouts, and playback toggles
    if let Some(launch) = crate::local::early_launch(input, apps) {
        if !is_consequential_step(launch.tool, &launch.args) {
            return ControllerDecision::ExecuteLocal {
                tool: launch.tool,
                args: launch.args,
                has_trailing_clause: launch.has_trailing_clause,
                confidence: 0.96,
                candidates: vec![],
            };
        }
    }
    if let Some(s) = snap {
        if !input.is_final && crate::local::competing_menu_scopes(&input.text, s) {
            return ControllerDecision::WaitForSpeech { reason: "Multiple navigation scopes match this partial.".into() };
        }
        if let Some(menu_hit) = input.is_final.then(|| crate::local::latest_video_insights(&input.text, s)).flatten()
            .or_else(|| crate::local::click_unique_menu_link(&input.text, s)) {
            return ControllerDecision::ExecuteLocal {
                tool: menu_hit.tool,
                args: menu_hit.args,
                has_trailing_clause: false,
                confidence: 0.95,
                candidates: vec![],
            };
        }
        if let Some(loc) = crate::local::point_out(&input.text, s) {
            return ControllerDecision::ExecuteLocal {
                tool: loc.tool,
                args: loc.args,
                has_trailing_clause: loc.has_trailing_clause,
                confidence: 0.93,
                candidates: vec![],
            };
        }
        if input.is_final {
            if let Some(query) = crate::local::location_query(&input.text) {
                if query.len() >= 4 {
                    return ControllerDecision::GatherEvidence {
                        need: EvidenceNeed::TargetedUia {
                            roles: vec!["text".into(), "link".into(), "btn".into(), "group".into()],
                            name_hint: Some(query),
                            reason: "Locate the requested label before asking for an image.".into(),
                        },
                        candidates: vec![],
                    };
                }
            }
        }
        if let Some((tool, args)) = crate::local::playback(&input.text, s) {
            return ControllerDecision::ExecuteLocal {
                tool,
                args,
                has_trailing_clause: false,
                confidence: 0.95,
                candidates: vec![],
            };
        }
    }

    // 4. Finite-choice UIA candidate ranking WITH explicit `NoneOfThese`!
    let Some(s) = snap else {
        return ControllerDecision::ConsultPlanner {
            reason: "No UIA snapshot available yet.".into(),
            candidates: vec![],
        };
    };

    // 4a. Direct message/text typing ("type <payload>" / "write <payload>")
    if input.is_final {
        if let Some(payload) = extract_direct_type_payload(trimmed) {
            let ranked = rank_candidates(s, CandidateIntent::TypeMessage, &payload);
            return interpret_type_ranking(s, &payload, ranked);
        }

        // 4b. Direct click ("click <target>" / "press <target>" / "tap <target>")
        if let Some(target) = extract_direct_click_target(cmd) {
            let ranked = rank_candidates(s, CandidateIntent::Click, &target);
            return interpret_click_ranking(&target, ranked);
        }

        // 4c. Direct toggle ("toggle <target>" / "check <target>" / "uncheck <target>")
        if let Some(target) = extract_direct_toggle_target(cmd) {
            let ranked = rank_candidates(s, CandidateIntent::Toggle, &target);
            let mut decision = interpret_toggle_ranking(&target, ranked);
            if let ControllerDecision::ExecuteLocal { args, .. } = &mut decision {
                if cmd.starts_with("check ") || cmd.starts_with("uncheck ") {
                    args["expect_checked"] = json!(cmd.starts_with("check "));
                }
            }
            return decision;
        }
    }

    ControllerDecision::ConsultPlanner {
        reason: "Complex or multi-step request routed to selected model.".into(),
        candidates: vec![],
    }
}

/// Ranks visible, enabled UIA controls for `intent` and `query` and appends an explicit
/// calibrated `NoneOfThese` option (GS1 finite-choice paradigm).
pub fn rank_candidates(
    snap: &UiSnapshot,
    intent: CandidateIntent,
    query: &str,
) -> Vec<ScoredCandidate> {
    let q = query.trim().to_ascii_lowercase();
    let win_h = snap.window.rect.height().max(1);
    let win_top = snap.window.rect.top;
    let win_left = snap.window.rect.left;
    let win_w = snap.window.rect.width().max(1);

    let mut raw_scores: Vec<(String, String, String, f32, bool)> = Vec::new();
    for node in &snap.nodes {
        // Filter out disabled, empty-rect, or self-window controls strictly!
        if !node.is_enabled || node.rect.is_empty() {
            continue;
        }
        let score = score_node(node, intent, &q, win_left, win_top, win_w, win_h);
        if score > 0.0 {
            let label = if !node.name.is_empty() {
                node.name.clone()
            } else if !node.automation_id.is_empty() {
                node.automation_id.clone()
            } else {
                node.role.clone()
            };
            raw_scores.push((node.id.clone(), label, node.role.clone(), score, false));
        }
    }

    // Always append `NoneOfThese` with a calibrated baseline logit so poor/wrong-region matches
    // (like browser address bars when typing a WhatsApp message!) lose to `NoneOfThese`!
    let none_score = match intent {
        CandidateIntent::TypeMessage => 4.6,
        CandidateIntent::Search => 4.2,
        CandidateIntent::Click | CandidateIntent::Toggle => 4.8,
    };
    raw_scores.push((
        "none".into(),
        "None of these".into(),
        "none".into(),
        none_score,
        true,
    ));

    // Keep top 5 candidates + NoneOfThese
    raw_scores.sort_by(|a, b| b.3.partial_cmp(&a.3).unwrap_or(std::cmp::Ordering::Equal));
    let mut kept = Vec::new();
    let mut has_none = false;
    for item in raw_scores {
        if item.4 {
            has_none = true;
            kept.push(item);
        } else if kept.len() < 5 {
            kept.push(item);
        }
    }
    if !has_none {
        kept.push(("none".into(), "None of these".into(), "none".into(), none_score, true));
    }

    // Softmax probability normalization
    let max_s = kept
        .iter()
        .map(|x| x.3)
        .fold(f32::NEG_INFINITY, f32::max);
    let exps: Vec<f32> = kept.iter().map(|x| ((x.3 - max_s) * 1.15).exp()).collect();
    let sum_exp: f32 = exps.iter().sum::<f32>().max(1e-6);

    let mut out: Vec<ScoredCandidate> = kept
        .into_iter()
        .zip(exps)
        .map(|((id, label, role, score, is_none), e)| ScoredCandidate {
            id,
            label,
            role,
            score,
            probability: e / sum_exp,
            is_none_of_these: is_none,
        })
        .collect();
    out.sort_by(|a, b| {
        b.probability
            .partial_cmp(&a.probability)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    out
}

fn score_node(
    node: &UiNode,
    intent: CandidateIntent,
    q: &str,
    win_left: i32,
    win_top: i32,
    win_w: i32,
    win_h: i32,
) -> f32 {
    let name_low = node.name.trim().to_ascii_lowercase();
    let aid_low = node.automation_id.trim().to_ascii_lowercase();
    let (cx, cy) = node.center();
    let rel_y = (cy - win_top) as f32 / win_h as f32;
    let rel_x = (cx - win_left) as f32 / win_w as f32;

    match intent {
        CandidateIntent::TypeMessage => {
            if !matches!(node.role.as_str(), "edit" | "combo") {
                return 0.0;
            }
            // Strongly reject browser address bars & chat-list search bars!
            let is_browser_chrome = name_low.contains("address")
                || name_low.contains("search or ask anything")
                || name_low.contains("search or enter")
                || name_low.contains("url");
            if is_browser_chrome {
                return 0.4;
            }
            let is_search_bar = name_low.contains("search")
                || name_low.contains("filter")
                || aid_low.contains("search");
            if is_search_bar {
                return 1.2;
            }

            let mut score = 4.2f32;
            let is_composer = [
                "type a message",
                "message",
                "comment",
                "reply",
                "compose",
                "write a",
                "chat",
                "editor",
                "document",
            ]
            .iter()
            .any(|kw| name_low.contains(kw) || aid_low.contains(kw));
            if is_composer {
                score += 3.6;
            }
            if node.has_focus {
                score += 2.2;
            }
            // Message composers typically sit in the lower half / main content pane
            if rel_y >= 0.55 {
                score += 1.2;
            }
            if rel_x >= 0.25 {
                score += 0.5;
            }
            score
        }
        CandidateIntent::Search => {
            if !matches!(node.role.as_str(), "edit" | "combo") {
                return 0.0;
            }
            let mut score = 2.0f32;
            if name_low.contains("search") || aid_low.contains("search") {
                score += 4.5;
            }
            if rel_y <= 0.30 {
                score += 1.0;
            }
            if node.has_focus {
                score += 1.0;
            }
            score
        }
        CandidateIntent::Click => {
            if !node.is_interactive() || matches!(node.role.as_str(), "doc" | "win" | "pane") {
                return 0.0;
            }
            if q.is_empty() || name_low.is_empty() {
                return 0.0;
            }
            let mut score = if name_low == q {
                8.4f32
            } else if name_low.starts_with(q) && name_low.len() <= q.len() + 18 {
                6.8
            } else if contains_word_phrase(&name_low, q) {
                5.6
            } else if q.len() >= 4 && name_low.contains(q) {
                4.4
            } else {
                return 0.0;
            };
            if matches!(node.role.as_str(), "btn" | "tab" | "link" | "menu") {
                score += 0.8;
            }
            if node.has_focus {
                score += 0.4;
            }
            score
        }
        CandidateIntent::Toggle => {
            if !matches!(node.role.as_str(), "chk" | "rad" | "btn") {
                return 0.0;
            }
            if q.is_empty() || name_low.is_empty() {
                return 0.0;
            }
            let mut score = if name_low == q {
                8.2
            } else if contains_word_phrase(&name_low, q) {
                6.2
            } else if q.len() >= 4 && name_low.contains(q) {
                4.8
            } else {
                return 0.0;
            };
            if node.role == "chk" {
                score += 1.0;
            }
            score
        }
    }
}

fn interpret_type_ranking(
    snap: &UiSnapshot,
    payload: &str,
    ranked: Vec<ScoredCandidate>,
) -> ControllerDecision {
    let top = ranked.first();
    let second = ranked.get(1);
    match top {
        Some(best) if best.is_none_of_these => {
            // Missing message composer (exact WhatsApp bug from DIVE2.md)!
            // Trigger a fast targeted UIA query instead of clicking browser search!
            ControllerDecision::GatherEvidence {
                need: EvidenceNeed::TargetedUia {
                    roles: vec!["edit".into(), "combo".into()],
                    name_hint: Some("message".into()),
                    reason: format!(
                        "No reliable composer in {} snapshot (NoneOfThese={:.0}%); running targeted UIA editor query.",
                        snap.window.title,
                        best.probability * 100.0
                    ),
                },
                candidates: ranked,
            }
        }
        Some(best) => {
            let margin = best.probability - second.map_or(0.0, |s| s.probability);
            if best.probability >= 0.72 && margin >= 0.25 {
                // Draft only (`press_enter: false`) — NEVER auto-send!
                ControllerDecision::ExecuteLocal {
                    tool: "type_text",
                    args: json!({
                        "id": best.id,
                        "name": best.label,
                        "text": payload,
                        "press_enter": false
                    }),
                    has_trailing_clause: false,
                    confidence: best.probability,
                    candidates: ranked,
                }
            } else {
                let ids = ranked
                    .iter()
                    .filter(|c| !c.is_none_of_these)
                    .take(2)
                    .map(|c| c.id.clone())
                    .collect();
                ControllerDecision::GatherEvidence {
                    need: EvidenceNeed::InspectAmbiguous {
                        candidate_ids: ids,
                        reason: "Multiple plausible text fields; inspecting subtree before typing.".into(),
                    },
                    candidates: ranked,
                }
            }
        }
        None => ControllerDecision::ConsultPlanner {
            reason: "No candidate editors found.".into(),
            candidates: ranked,
        },
    }
}

fn interpret_click_ranking(target: &str, ranked: Vec<ScoredCandidate>) -> ControllerDecision {
    let Some(best) = ranked.first() else {
        return ControllerDecision::ConsultPlanner {
            reason: "No clickable candidates found.".into(),
            candidates: ranked,
        };
    };
    if best.is_none_of_these {
        return ControllerDecision::GatherEvidence {
            need: EvidenceNeed::TargetedUia {
                roles: vec!["btn".into(), "tab".into(), "link".into(), "menu".into()],
                name_hint: Some(target.to_string()),
                reason: format!("Control '{}' not confidently matched in current UIA snapshot.", target),
            },
            candidates: ranked,
        };
    }
    let args = json!({ "id": best.id, "name": best.label });
    if is_consequential_step("click", &args) {
        return ControllerDecision::RequireAuthorization {
            verb: format!("click {}", best.label),
            target_hint: Some(best.label.clone()),
            reason: "Confidence never authorizes consequential controls like Send, Post, Buy, or Delete.".into(),
        };
    }
    let second_prob = ranked.get(1).map_or(0.0, |s| s.probability);
    let margin = best.probability - second_prob;
    if best.probability >= 0.78 && margin >= 0.28 {
        ControllerDecision::ExecuteLocal {
            tool: "click",
            args,
            has_trailing_clause: false,
            confidence: best.probability,
            candidates: ranked,
        }
    } else {
        let ids = ranked
            .iter()
            .filter(|c| !c.is_none_of_these)
            .take(2)
            .map(|c| c.id.clone())
            .collect();
        ControllerDecision::GatherEvidence {
            need: EvidenceNeed::InspectAmbiguous {
                candidate_ids: ids,
                reason: format!("Ambiguous click match for '{}'; inspecting context first.", target),
            },
            candidates: ranked,
        }
    }
}

fn interpret_toggle_ranking(target: &str, ranked: Vec<ScoredCandidate>) -> ControllerDecision {
    let Some(best) = ranked.first() else {
        return ControllerDecision::ConsultPlanner {
            reason: "No toggleable controls found.".into(),
            candidates: ranked,
        };
    };
    if best.is_none_of_these {
        return ControllerDecision::ConsultPlanner {
            reason: format!("Toggle target '{}' not visible in UIA.", target),
            candidates: ranked,
        };
    }
    let second_prob = ranked.get(1).map_or(0.0, |s| s.probability);
    if best.probability >= 0.76 && (best.probability - second_prob) >= 0.25 {
        ControllerDecision::ExecuteLocal {
            tool: "toggle",
            args: json!({ "id": best.id, "name": best.label }),
            has_trailing_clause: false,
            confidence: best.probability,
            candidates: ranked,
        }
    } else {
        ControllerDecision::ConsultPlanner {
            reason: format!("Ambiguous toggle target '{}'.", target),
            candidates: ranked,
        }
    }
}

fn strip_conversational_prefix(mut s: &str) -> &str {
    loop {
        let before = s;
        for p in [
            "uh, ", "uh ", "um, ", "um ", "okay, ", "okay ", "ok, ", "ok ", "please ",
            "can you ", "could you ", "just ", "now ",
        ] {
            if let Some(rest) = s.strip_prefix(p) {
                s = rest.trim_start();
            }
        }
        if s == before {
            break;
        }
    }
    s.trim()
}

fn is_consequential_utterance(cmd: &str) -> bool {
    matches!(
        cmd,
        "send"
            | "send it"
            | "send message"
            | "send the message"
            | "post"
            | "post it"
            | "post comment"
            | "post the comment"
            | "submit order"
            | "place order"
            | "buy it"
            | "buy now"
            | "delete it"
            | "delete forever"
            | "delete permanently"
    )
}

fn extract_direct_type_payload(raw: &str) -> Option<String> {
    let trimmed = raw.trim().trim_end_matches(['.', '!']);
    let low = trimmed.to_ascii_lowercase();
    for prefix in ["type ", "write "] {
        if low.starts_with(prefix) {
            let tail = trimmed[prefix.len()..].trim();
            // Reject multi-clause typing commands ("type hello and send") so the planner/task record handles both
            let tail_low = tail.to_ascii_lowercase();
            if tail.is_empty()
                || tail_low.contains(" and ")
                || tail_low.contains(" then ")
                || tail_low.contains(" in ")
                || tail_low.contains(" into ")
            {
                return None;
            }
            let unquoted = tail.trim_matches(['"', '\'', '“', '”', '‘', '’']).trim();
            if !unquoted.is_empty() {
                return Some(unquoted.to_string());
            }
        }
    }
    None
}

fn extract_direct_click_target(cmd: &str) -> Option<String> {
    let rest = cmd
        .strip_prefix("click ")
        .or_else(|| cmd.strip_prefix("click on "))
        .or_else(|| cmd.strip_prefix("press "))
        .or_else(|| cmd.strip_prefix("tap "))?
        .trim();
    if rest.is_empty() || rest.contains(" and ") || rest.contains(" then ") {
        return None;
    }
    let clean = rest
        .trim_start_matches("the ")
        .trim_end_matches(" button")
        .trim_end_matches(" tab")
        .trim();
    (!clean.is_empty()).then(|| clean.to_string())
}

fn extract_direct_toggle_target(cmd: &str) -> Option<String> {
    let rest = cmd
        .strip_prefix("toggle ")
        .or_else(|| cmd.strip_prefix("check "))
        .or_else(|| cmd.strip_prefix("uncheck "))?
        .trim();
    if rest.is_empty() || rest.contains(" and ") || rest.contains(" then ") {
        return None;
    }
    let clean = rest.trim_start_matches("the ").trim();
    (!clean.is_empty()).then(|| clean.to_string())
}

/// Disambiguates two editors with identical labels (e.g. LinkedIn main `"Add a comment…"`
/// vs nested reply `"Add a comment…"`) using parent comment text / mention anchor proximity,
/// horizontal nesting indentation, and focus (D4.3 §4).
pub fn resolve_nested_reply_editor<'a>(
    snap: &'a UiSnapshot,
    parent_hint: Option<&str>,
    mention_hint: Option<&str>,
) -> Option<&'a UiNode> {
    let editors: Vec<&UiNode> = snap
        .nodes
        .iter()
        .filter(|n| n.is_enabled && !n.is_protected && !n.rect.is_empty() && matches!(n.role.as_str(), "edit" | "combo"))
        .filter(|n| {
            let low = n.name.to_ascii_lowercase();
            !low.contains("search") && !low.contains("address") && !low.contains("url")
        })
        .collect();
    if editors.is_empty() {
        return None;
    }
    let anchor_y: Option<i32> = snap
        .nodes
        .iter()
        .filter(|n| !n.rect.is_empty() && !matches!(n.role.as_str(), "edit" | "combo"))
        .find_map(|n| {
            let low = n.name.to_ascii_lowercase();
            let hit_parent = parent_hint
                .map(|p| p.trim().to_ascii_lowercase())
                .filter(|p| !p.is_empty())
                .is_some_and(|p| low.contains(&p));
            let hit_mention = mention_hint
                .map(|m| m.trim().to_ascii_lowercase())
                .filter(|m| !m.is_empty())
                .is_some_and(|m| low.contains(&m));
            let hit_reply_banner = low.contains("replying to");
            (hit_parent || hit_mention || hit_reply_banner).then_some(n.rect.bottom)
        });
    let min_left = editors.iter().map(|e| e.rect.left).min().unwrap_or(0);

    let mut best: Option<(&UiNode, i32)> = None;
    for ed in editors {
        let mut score = 0i32;
        if ed.has_focus {
            score += 40;
        }
        if ed.rect.left > min_left + 16 {
            // Nested reply editor is indented right of the main comment box!
            score += 35;
        }
        if let Some(ay) = anchor_y {
            let dy = ed.rect.top - ay;
            if (0..=160).contains(&dy) {
                score += 80 - (dy / 4);
            } else if dy < 0 {
                // Editor strictly ABOVE the target parent comment is the main composer, not the reply!
                score -= 50;
            }
        }
        if best.is_none_or(|(_, bs)| score > bs) {
            best = Some((ed, score));
        }
    }
    best.filter(|(_, s)| *s > 0).map(|(n, _)| n)
}

fn contains_word_phrase(haystack: &str, needle: &str) -> bool {
    haystack.match_indices(needle).any(|(i, _)| {
        let is_w = |c: char| c.is_alphanumeric() || c == '_';
        !haystack[..i].chars().next_back().is_some_and(is_w)
            && !haystack[i + needle.len()..].chars().next().is_some_and(is_w)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use buadive_uia::{Rect, UiAction, WindowInfo};

    fn make_node(id: &str, role: &str, name: &str, rect: Rect, focused: bool) -> UiNode {
        UiNode {
            id: id.into(),
            role: role.into(),
            name: name.into(),
            automation_id: String::new(),
            value: None,
            state: None,
            rect,
            actions: vec![UiAction::Invoke],
            has_focus: focused,
            is_enabled: true,
            runtime_id: vec![],
            ..Default::default()
        }
    }

    #[test]
    fn whatsapp_missing_composer_picks_none_of_these_instead_of_browser_search() {
        let snap = UiSnapshot {
            window: WindowInfo {
                hwnd: 100,
                title: "WhatsApp".into(),
                process_name: "Dia.exe".into(),
                rect: Rect { left: 0, top: 0, right: 1920, bottom: 1080 },
                ..Default::default()
            },
            nodes: vec![
                make_node("e5", "edit", "Search or ask anything", Rect { left: 300, top: 18, right: 1200, bottom: 52 }, false),
                make_node("e32", "edit", "Search or start a new chat", Rect { left: 40, top: 110, right: 420, bottom: 148 }, false),
                make_node("e47", "btn", "New chat", Rect { left: 380, top: 70, right: 410, bottom: 100 }, false),
            ],
            ..Default::default()
        };

        let ev = SteerEvent::voice_final("Type who is this", 4);
        let decision = decide(&ev, Some(&snap), None);
        match decision {
            ControllerDecision::GatherEvidence {
                need: EvidenceNeed::TargetedUia { roles, .. },
                candidates,
            } => {
                assert!(roles.iter().any(|r| r == "edit"));
                assert!(candidates[0].is_none_of_these, "NoneOfThese must beat search bars!");
            }
            other => panic!("expected TargetedUia GatherEvidence, got {other:?}"),
        }
    }

    #[test]
    fn whatsapp_visible_composer_drafts_cleanly_without_auto_sending() {
        let snap = UiSnapshot {
            window: WindowInfo {
                hwnd: 100,
                title: "WhatsApp".into(),
                process_name: "Dia.exe".into(),
                rect: Rect { left: 0, top: 0, right: 1920, bottom: 1080 },
                ..Default::default()
            },
            nodes: vec![
                make_node("e5", "edit", "Search or ask anything", Rect { left: 300, top: 18, right: 1200, bottom: 52 }, false),
                make_node("e32", "edit", "Search or start a new chat", Rect { left: 40, top: 110, right: 420, bottom: 148 }, false),
                make_node("e68", "edit", "Type a message", Rect { left: 500, top: 980, right: 1750, bottom: 1030 }, false),
                make_node("e73", "btn", "Send", Rect { left: 1770, top: 980, right: 1830, bottom: 1030 }, false),
            ],
            ..Default::default()
        };

        let ev = SteerEvent::voice_final("Type who is this", 4);
        match decide(&ev, Some(&snap), None) {
            ControllerDecision::ExecuteLocal { tool, args, .. } => {
                assert_eq!(tool, "type_text");
                assert_eq!(args["id"], "e68");
                assert_eq!(args["text"], "who is this");
                assert_eq!(args["press_enter"], false);
            }
            other => panic!("expected local type_text into composer e68, got {other:?}"),
        }

        // Clicking Send or saying "Send" MUST NEVER be auto-dispatched from confidence alone!
        let send_ev = SteerEvent::voice_final("Send", 1);
        assert!(matches!(
            decide(&send_ev, Some(&snap), None),
            ControllerDecision::RequireAuthorization { .. }
        ));
        let click_send = SteerEvent::voice_final("Click Send", 2);
        assert!(matches!(
            decide(&click_send, Some(&snap), None),
            ControllerDecision::RequireAuthorization { .. }
        ));
    }

    #[test]
    fn clicks_popular_tab_locally_and_answers_whats_left_without_planner() {
        let snap = UiSnapshot {
            window: WindowInfo {
                hwnd: 200,
                title: "Niko Omilana - YouTube".into(),
                process_name: "Dia.exe".into(),
                rect: Rect { left: 0, top: 0, right: 1920, bottom: 1080 },
                ..Default::default()
            },
            nodes: vec![
                make_node("e10", "btn", "Latest", Rect { left: 300, top: 340, right: 380, bottom: 375 }, false),
                make_node("e11", "btn", "Popular", Rect { left: 390, top: 340, right: 470, bottom: 375 }, false),
                make_node("e12", "btn", "Oldest", Rect { left: 480, top: 340, right: 560, bottom: 375 }, false),
            ],
            ..Default::default()
        };

        let ev = SteerEvent::voice_final("Click Popular", 2);
        match decide(&ev, Some(&snap), None) {
            ControllerDecision::ExecuteLocal { tool, args, confidence, .. } => {
                assert_eq!(tool, "click");
                assert_eq!(args["id"], "e11");
                assert!(confidence >= 0.78);
            }
            other => panic!("expected click e11, got {other:?}"),
        }

        assert_eq!(
            decide(&SteerEvent::voice_final("What's left?", 2), Some(&snap), None),
            ControllerDecision::AnswerStatus
        );
    }
}

/// Bind a reply draft only when the active reply banner uniquely anchors an editor.
/// Never turn an ambiguous typed request into a send or erase an existing draft.
pub(crate) fn bind_reply_draft(
    goal: &str, snap: &UiSnapshot, args: &mut Value,
) -> Result<(), &'static str> {
    let lower = goal.to_lowercase();
    if !args.is_object() { return Err("Missing draft parameters."); }
    if !lower.split_whitespace().any(|w| matches!(w, "reply" | "respond" | "replying")) {
        return Ok(());
    }
    let editors = snap.nodes.iter().filter(|n| n.role == "edit" && n.is_enabled && !n.rect.is_empty()
        && ["comment", "reply"].iter().any(|s| n.name.to_ascii_lowercase().contains(s)));
    if editors.clone().count() < 2 { return Ok(()); }
    let mut banners = snap.nodes.iter().filter(|n| n.name.to_ascii_lowercase().starts_with("replying to ")
        && !n.rect.is_empty() && n.role != "edit");
    let missing = "Cannot verify a unique nested reply editor. Refresh the reply thread before typing.";
    let banner = banners.next().ok_or(missing)?;
    let target = resolve_nested_reply_editor(snap, None, None).ok_or(missing)?;
    let mut nearby = editors.filter(|n| (0..=160).contains(&(n.rect.top - banner.rect.bottom)));
    if banners.next().is_some() || nearby.next().is_none_or(|n| n.id != target.id) || nearby.next().is_some()
        || target.is_protected || target.id.is_empty()
        || args["press_enter"].as_bool().unwrap_or(false)
        || (args["clear"].as_bool().unwrap_or(false) && target.value.as_deref().is_none_or(|v| !v.is_empty()))
    { return Err(missing); }
    if lower.split_whitespace().filter(|w| w.starts_with('@'))
        .any(|w| !banner.name.to_lowercase().contains(w.trim_end_matches([',','.','?']))) {
        return Err(missing);
    }
    args["id"] = json!(target.id);
    args["name"] = json!(target.name);
    Ok(())
}
