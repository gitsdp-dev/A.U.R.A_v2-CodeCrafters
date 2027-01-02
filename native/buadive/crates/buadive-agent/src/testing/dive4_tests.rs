//! Replay the boundary between recognition and execution with no desktop, network or wall clock.
//! The last event we can observe here is gate approval, not a visible application effect.
use crate::{
    agenda,
    controller::{decide, ControllerDecision},
    gate::{ActionKey, DispatchCheck, ExecutionGate, GateVerdict},
};
use buadive_core::SteerEvent;
use buadive_voice::{IncrementalWordSteerer, SteerDecision};

fn partial(steerer: &mut IncrementalWordSteerer, hypothesis: &str) -> SteerEvent {
    let (decision, signal) = steerer.on_partial_adaptive(hypothesis, false);
    let SteerDecision::EmitPartial {
        full,
        delta,
        word_count,
        ..
    } = decision
    else {
        panic!("expected a steer for {hypothesis:?}, got {decision:?}");
    };
    SteerEvent::voice_partial(full, delta, word_count)
        .in_session(1)
        .in_utterance(1)
        .with_revision(steerer.revision())
        .with_signal(signal)
}

#[test]
fn stable_prefix_reaches_gate_before_final_and_cannot_replay() {
    for (hypothesis, tool, key, value) in [
        (
            "Open YouTube and show",
            "open_url",
            "url",
            "https://www.youtube.com/",
        ),
        ("Scroll down.", "scroll", "direction", "down"),
    ] {
        let mut speech = IncrementalWordSteerer::new(3);
        let event = partial(&mut speech, hypothesis);
        assert!(!event.is_final);
        let ControllerDecision::ExecuteLocal {
            tool: actual, args, ..
        } = decide(&event, None, None)
        else {
            panic!("planner required for {event:?}")
        };
        assert_eq!(actual, tool);
        assert_eq!(args[key], value);
        let mut gate = ExecutionGate::new();
        let revision = gate.next_plan_revision();
        let mut dispatch = |ready| {
            gate.check_and_commit(&DispatchCheck {
                key: ActionKey {
                    run_id: "voice".into(),
                    plan_revision: revision,
                    seq: 1,
                },
                action_cancel_generation: 0,
                current_cancel_generation: 0,
                action_dom_generation: 0,
                provider_ready: ready,
                tool: actual,
                args: &args,
                bound_window: None,
                current_window: None,
                consequential_authorized: false,
            })
        };
        assert_eq!(dispatch(false), GateVerdict::HoldReadinessUnknown);
        assert_eq!(dispatch(true), GateVerdict::Allow);
        assert!(matches!(dispatch(true), GateVerdict::RejectDuplicate(_)));
    }
}

#[test]
fn stop_and_hold_bypass_stride_while_speaking() {
    for word in ["Stop", "Wait"] {
        let mut speech = IncrementalWordSteerer::new(3);
        partial(&mut speech, "Open YouTube and show");
        let (signal, _) = speech.on_partial_adaptive(word, false);
        assert!(matches!(
            (word, signal),
            ("Stop", SteerDecision::Stop { .. }) | ("Wait", SteerDecision::Hold { .. })
        ));
    }
}

#[test]
fn adding_a_clause_keeps_the_valid_prefix() {
    let mut speech = IncrementalWordSteerer::new(3);
    let prefix = partial(&mut speech, "Open YouTube and show");
    let extended = partial(&mut speech, "Open YouTube and show my channels.");
    assert!(extended.revision > prefix.revision);
    assert_eq!(extended.text, "Open YouTube and show my channels.");
    assert!(agenda::route(&prefix, &extended).is_none());
    assert!(!agenda::revises_plan(&prefix, &extended));
}

#[test]
fn unsafe_or_incomplete_prefix_does_not_qualify_for_local_execution() {
    for text in [
        "Don't open YouTube",
        "Open YouTube Music",
        "Send it",
        "Delete it",
        "Go back",
    ] {
        let e = SteerEvent::voice_partial(text, text, text.split_whitespace().count());
        assert!(
            !matches!(
                decide(&e, None, None),
                ControllerDecision::ExecuteLocal { .. }
            ),
            "{text}"
        );
    }
}

// Remove each ignore as its implementation lands. Run explicitly against V3 to reproduce the misses.
#[test]
fn same_length_correction_emits_a_new_revision_before_silence() {
    let mut speech = IncrementalWordSteerer::new(3);
    let old = partial(&mut speech, "Go to X.");
    let new = partial(&mut speech, "Go to Excalidraw.");
    assert_eq!(new.text, "Go to Excalidraw.");
    assert!(new.revision > old.revision);
}

#[test]
fn replacing_a_target_invalidates_the_pending_plan() {
    let mut speech = IncrementalWordSteerer::new(3);
    let old = partial(&mut speech, "Go to X.");
    let corrected = SteerEvent::voice_final("Go to Excalidraw.", 3)
        .in_session(1)
        .in_utterance(1)
        .with_revision(old.revision + 1);
    assert!(agenda::revises_plan(&old, &corrected));
}

#[test]
fn d41_unchanged_final_shortened_hypothesis_target_suffix_and_late_token_fence() {
    // 1. Unchanged final allocates strictly higher revision without revising plan!
    let mut speech = IncrementalWordSteerer::new(3);
    let p1 = partial(&mut speech, "Open YouTube now.");
    let fin = speech
        .finalize_utterance(&p1.text)
        .expect("unchanged final still emits UtteranceEnd");
    assert!(!fin.text_changed);
    assert!(fin.revision > p1.revision);
    let end_ev = SteerEvent::utterance_end(fin.full, fin.word_count, fin.revision)
        .in_session(1)
        .in_utterance(1);
    assert!(!agenda::revises_plan(&p1, &end_ev));
    assert!(agenda::route(&p1, &end_ev).is_none());

    // 2. Shortened hypothesis invalidates pending plan immediately!
    let mut s2 = IncrementalWordSteerer::new(3);
    let long_p = partial(&mut s2, "Open YouTube and go to studio.");
    let short_p = partial(&mut s2, "Open Excalidraw.");
    assert!(short_p.revision > long_p.revision);
    assert!(agenda::revises_plan(&long_p, &short_p));

    // 3. Target-changing suffix ("Open YouTube" -> "Open YouTube Studio") invalidates plan,
    //    whereas additive clause ("Open YouTube and show" -> "...my channels.") preserves it!
    let yt_base = SteerEvent::voice_partial("Open YouTube", "Open YouTube", 2)
        .in_session(1)
        .in_utterance(5)
        .with_revision(1);
    let yt_studio = SteerEvent::voice_final("Open YouTube Studio", 3)
        .in_session(1)
        .in_utterance(5)
        .with_revision(2);
    assert!(agenda::revises_plan(&yt_base, &yt_studio));

    // 4. Out-of-order old revision is rejected as stale and cannot revive invalidated work!
    assert!(agenda::is_stale_revision(&yt_studio, &yt_base));
    assert!(!agenda::revises_plan(&yt_studio, &yt_base));

    // 5. Late provider token from superseded intent_generation is fenced at the ExecutionGate!
    let hub = buadive_core::SteeringHub::new();
    let old_gen = hub.intent_generation();
    let new_gen = hub.bump_intent_generation();
    let mut gate = ExecutionGate::new();
    assert_eq!(
        gate.check_intent_generation(old_gen, new_gen),
        GateVerdict::RejectStaleIntentGeneration {
            expected: new_gen,
            got: old_gen,
        }
    );
    assert_eq!(gate.check_intent_generation(new_gen, new_gen), GateVerdict::Allow);
}

#[test]
fn acknowledgement_does_not_interrupt_a_drawing() {
    let drawing = SteerEvent::voice_final("Draw a house.", 3)
        .in_session(1)
        .in_utterance(1);
    let thanks = SteerEvent::voice_final("Thank you.", 2)
        .in_session(1)
        .in_utterance(2);
    let change = agenda::route(&drawing, &thanks);
    assert!(
        change.is_none(),
        "acknowledgment stole the active task: {change:?}"
    );
    assert!(agenda::is_standalone_acknowledgment("Thank you."));
    // Dictated courtesy phrases inside a draft command are preserved!
    assert!(!agenda::is_standalone_acknowledgment("Draft a reply saying thank you."));
}

#[test]
fn d42_profile_repeat_deduplicates_scroll_repeat_runs_twice_and_tab_switch_invalidates_edit() {
    use crate::task_record::{DraftKind, SendAuthVerdict, TaskRecord};

    // 1. Four repeated "my profile" requests while link is pending stay on ONE task & ONE navigation!
    let p1 = SteerEvent::voice_final("Open my profile.", 3).in_session(2).in_utterance(1);
    for (uid, phrase) in [
        (2, "My profile."),
        (3, "Click my profile."),
        (4, "Go to my profile."),
    ] {
        let rep = SteerEvent::voice_final(phrase, phrase.split_whitespace().count())
            .in_session(2)
            .in_utterance(uid);
        assert!(
            agenda::route(&p1, &rep).is_none(),
            "repeated profile request should refine in place, not stack detour: {phrase}"
        );
    }
    let mut rec = TaskRecord::from_utterance(&p1);
    assert_eq!(rec.begin_scoped_intent("navigate", "profile"), Some(1));
    // Still pending -> repeated calls deduplicate to None (single navigation!)
    assert_eq!(rec.begin_scoped_intent("navigate", "profile"), None);
    assert_eq!(rec.begin_scoped_intent("navigate", "profile"), None);

    // 2. Repeating "scroll down" AFTER a completed scroll schedules a 2nd independent scroll!
    let occ1 = rec.begin_scoped_intent("scroll", "recent_list").unwrap();
    assert_eq!(occ1, 1);
    rec.complete_scoped_intent("scroll", "recent_list", occ1);
    let occ2 = rec.begin_scoped_intent("scroll", "recent_list").unwrap();
    assert_eq!(occ2, 2);

    // 3. Dictating "Thank you." into an open pending reply slot fills the draft verbatim!
    let reply_open = SteerEvent::voice_final("Comment", 1).in_session(3).in_utterance(1);
    let mut draft_rec = TaskRecord::from_utterance(&reply_open);
    let thanks_body = SteerEvent::voice_final("Thank you.", 2).in_session(3).in_utterance(2);
    assert!(draft_rec.try_fill_pending_draft(&thanks_body));
    assert_eq!(draft_rec.draft.as_ref().unwrap().text.as_deref(), Some("Thank you."));

    // 4. Changing browser tabs in the SAME window (identical HWND!) invalidates edit/send binding!
    draft_rec.bind_target_context(
        777,
        "Dia.exe",
        "LinkedIn Feed",
        "Ali",
        Some("https://www.linkedin.com/feed/".into()),
        Some("reply_editor_3".into()),
    );
    draft_rec.set_draft(DraftKind::Comment, "Thank you.", Some("reply_editor_3".into()));
    let still_valid = draft_rec.observe_live_context(
        777, // SAME browser HWND!
        Some("Ali"),
        Some("https://github.com/AliSharjeell"),
        Some("GitHub"),
        None,
    );
    assert!(!still_valid, "tab/site change within same HWND must invalidate binding");
    assert!(matches!(
        draft_rec.authorize_standalone_send(777, Some("Ali")),
        SendAuthVerdict::TargetInvalidated { .. }
    ));

    // 5. Destructive delete goals are flagged so they are never silently resurrected after a detour!
    assert!(agenda::is_destructive_goal("Delete the draft"));
    assert!(agenda::is_destructive_goal("Remove this message"));
    assert!(!agenda::is_destructive_goal("Draw a house"));
}

#[test]
fn scroll_lands_in_focused_popup_despite_dense_sidebar() {
    use buadive_uia::{Rect, UiNode, UiSnapshot};
    let mut snap = UiSnapshot::default();
    snap.window.rect = Rect {
        left: 0,
        top: 0,
        right: 3072,
        bottom: 1920,
    };
    // Same role on both sides, no ScrollPattern or Menu layer. Mirror to rule out x-based fixes.
    for (sidebar, popup) in [(408, 2540), (2540, 408)] {
        snap.nodes.clear();
        for (left, count) in [(sidebar, 12), (popup, 6)] {
            for i in 0..count {
                let top = 260 + 72 * i;
                snap.nodes.push(UiNode {
                    id: format!("e{}", snap.nodes.len() + 1),
                    role: "item".into(),
                    name: format!("Row {i}"),
                    is_enabled: true,
                    has_focus: left == popup && i == 2,
                    rect: Rect {
                        left,
                        top,
                        right: left + 320,
                        bottom: top + 64,
                    },
                    ..Default::default()
                });
            }
        }
        let ((x, y), _) =
            crate::executor::resolve_scroll_target_point(&snap, None, None, None).unwrap();
        assert!(
            (popup..popup + 320).contains(&x) && (260..684).contains(&y),
            "scroll at ({x}, {y}) missed focused list starting at {popup}"
        );
    }
}

#[test]
fn d43_more_down_reuses_verified_panel_profile_link_resolves_locally_and_nested_editor_binds_safely() {
    use crate::controller::{decide_with_context, resolve_nested_reply_editor};
    use crate::fixture::{Dive4Fixture, FixtureScene, FIXTURE_HWND};
    use crate::task_record::{
        EditorRollbackDecision, NestedEditorBinding, TaskRecord, VerifiedScrollTarget,
    };
    use crate::verify::{verify_panel_scroll, PanelScrollOutcome};
    use buadive_uia::{Rect, UiNode, UiSnapshot};

    // 1. Contextual "More down." resolves locally ONLY when a verified scroll panel exists!
    let fx_popup = Dive4Fixture::new(FixtureScene::SwitcherPopupOpen { mirrored: false });
    let snap_popup = fx_popup.snapshot();
    let more_down = SteerEvent::voice_final("More down.", 2).in_session(1).in_utterance(1);
    assert!(
        !matches!(
            decide_with_context(&more_down, Some(&snap_popup), None, None),
            ControllerDecision::ExecuteLocal { .. }
        ),
        "ambiguous 'more down' without prior verified scroll must NOT scroll randomly"
    );
    let verified = VerifiedScrollTarget {
        hwnd: FIXTURE_HWND,
        document_url: None,
        left: 1420,
        top: 180,
        right: 1740,
        bottom: 564,
        point_x: 1580,
        point_y: 372,
        last_direction: "down".into(),
        visible_rows: vec!["Channel 0".into(), "Channel 1".into()],
        opener_name: Some("Accounts".into()),
        generation: 1,
        verified_at_ms: 100,
        consecutive_unchanged: 0,
    };
    match decide_with_context(&more_down, Some(&snap_popup), None, Some(&verified)) {
        ControllerDecision::ExecuteLocal { tool, args, .. } => {
            assert_eq!(tool, "scroll");
            assert_eq!(args["direction"], "down");
            assert_eq!(args["x"], 1580);
            assert_eq!(args["y"], 372);
            assert_eq!(args["require_panel"], true);
        }
        other => panic!("expected local verified-panel scroll for 'More down.', got {other:?}"),
    }

    // 2. Unresolved panel with require_panel=true NEVER substitutes window_center!
    let mut empty_snap = UiSnapshot::default();
    empty_snap.window.rect = Rect { left: -1920, top: 0, right: 0, bottom: 1080 }; // negative monitor!
    assert!(crate::executor::resolve_scroll_target_detailed(
        &empty_snap,
        None,
        None,
        None,
        true,
        None,
    )
    .is_err());

    // 3. Unique menu link ("Your profile") resolves locally for "Click my profile." (0 planner calls!)
    let fx_prof = Dive4Fixture::new(FixtureScene::ProfileMenuOpen);
    let snap_prof = fx_prof.snapshot();
    let click_prof = SteerEvent::voice_final("Click my profile.", 3).in_session(1).in_utterance(2);
    match decide_with_context(&click_prof, Some(&snap_prof), None, None) {
        ControllerDecision::ExecuteLocal { tool, args, .. } => {
            assert_eq!(tool, "click");
            assert_eq!(args["name"], "Your profile");
        }
        other => panic!("expected local click on 'Your profile', got {other:?}"),
    }

    // 4. Panel-scoped scroll verification ignores background feed movement behind static popup
    //    and distinguishes MissedTarget vs AtBoundary vs Moved!
    let panel_rect = Rect { left: 1420, top: 180, right: 1740, bottom: 564 };
    let mut after_bg_only = snap_popup.clone();
    after_bg_only.nodes.push(UiNode {
        id: "bg99".into(),
        role: "text".into(),
        name: "Animated Background Video Tick 42".into(),
        rect: Rect { left: 100, top: 100, right: 900, bottom: 500 },
        is_enabled: true,
        ..Default::default()
    });
    assert!(matches!(
        verify_panel_scroll(&snap_popup, &after_bg_only, panel_rect, "down", false, 0),
        PanelScrollOutcome::MissedTarget { .. }
    ));
    assert!(matches!(
        verify_panel_scroll(&snap_popup, &after_bg_only, panel_rect, "down", true, 1),
        PanelScrollOutcome::AtBoundary { .. }
    ));
    let mut fx_moved = Dive4Fixture::new(FixtureScene::SwitcherPopupOpen { mirrored: false });
    let _ = fx_moved.apply_input(FIXTURE_HWND, "scroll", &serde_json::json!({"direction": "down"}));
    assert!(matches!(
        verify_panel_scroll(&snap_popup, &fx_moved.snapshot(), panel_rect, "down", false, 0),
        PanelScrollOutcome::Moved { .. }
    ));

    // 5. Identical-label editors ("Add a comment…") bind strictly to the nested reply editor
    //    and rollback restores prior text ONLY if unmodified while preserving user edits!
    let fx_reply = Dive4Fixture::new(FixtureScene::NestedReplyEditors);
    let snap_reply = fx_reply.snapshot();
    let chosen = resolve_nested_reply_editor(&snap_reply, Some("target_author"), Some("@target_author"))
        .expect("should resolve nested reply editor");
    assert!(chosen.id.ends_with("e3"), "picked main editor {} instead of nested reply e3", chosen.id);

    let mut rec = TaskRecord::from_utterance(&click_prof);
    rec.bind_nested_editor(NestedEditorBinding {
        node_id: chosen.id.clone(),
        label: chosen.name.clone(),
        parent_anchor: "Replying to @target_author".into(),
        mention_hint: Some("@target_author".into()),
        hwnd: FIXTURE_HWND,
        document_url: Some("https://www.linkedin.com/feed/".into()),
        pre_edit_value: String::new(),
        dive_written_value: Some("Great post!".into()),
        valid: true,
    });
    assert_eq!(
        rec.evaluate_editor_rollback(FIXTURE_HWND, Some("https://www.linkedin.com/feed/"), "Great post!"),
        EditorRollbackDecision::RestorePrior(String::new())
    );
    // If user edited the draft, preserve user edit!
    assert_eq!(
        rec.evaluate_editor_rollback(
            FIXTURE_HWND,
            Some("https://www.linkedin.com/feed/"),
            "Great post! Adding my own note"
        ),
        EditorRollbackDecision::PreserveUserEdit {
            current: "Great post! Adding my own note".into()
        }
    );
    // If document changed, refuse rollback!
    assert_eq!(
        rec.evaluate_editor_rollback(FIXTURE_HWND, Some("https://github.com/"), "Great post!"),
        EditorRollbackDecision::BindingInvalidated
    );
}

#[test]
fn d44_delayed_toggle_yields_one_click_analytics_verifies_locally_and_dedup_blocks_repeat_images() {
    use crate::verify::{
        select_evidence_level, verify_analytics_metric_present, verify_delayed_toggle,
        ActionObservationTag, EvidenceLevel, ExpectedEffect, ImageDeduplicator,
    };
    use buadive_core::VerificationState;
    use buadive_uia::{Rect, UiNode, UiSnapshot};

    // 1. Delayed toggle (600ms heart animation): 90ms unchanged frame stays Checking (NO re-click!),
    //    600ms checked frame confirms Verified with exactly ONE toggle click!
    let mut snap = UiSnapshot::default();
    snap.nodes.push(UiNode {
        id: "e1".into(),
        role: "chk".into(),
        name: "Like".into(),
        state: Some("unchecked".into()),
        rect: Rect { left: 400, top: 500, right: 480, bottom: 540 },
        is_enabled: true,
        ..Default::default()
    });
    let early = verify_delayed_toggle(&snap, "Like", true, 90, 900);
    assert_eq!(early.state, VerificationState::Checking);
    assert!(early.evidence.contains("do NOT re-click"));

    snap.nodes[0].state = Some("checked".into());
    let confirmed = verify_delayed_toggle(&snap, "Like", true, 620, 900);
    assert_eq!(confirmed.state, VerificationState::Verified);

    let obs = ActionObservationTag {
        action_id: 1,
        tool: "toggle".into(),
        target: "Like".into(),
        dt_ms: 90,
        expected: ExpectedEffect::ToggleState {
            target_name: "Like".into(),
            expect_checked: true,
        }
        .label(),
        state: early.state,
    };
    let tag = obs.format_prompt_tag();
    assert!(tag.contains("dt=90ms") && tag.contains("state=checking"));

    // 2. Analytics Lifetime + metric verifies directly from UIA with 0 screenshots!
    let mut yt_studio = UiSnapshot::default();
    yt_studio.nodes.push(UiNode {
        id: "e10".into(),
        role: "combo".into(),
        name: "Date range".into(),
        value: Some("Lifetime".into()),
        state: Some("selected".into()),
        is_enabled: true,
        ..Default::default()
    });
    yt_studio.nodes.push(UiNode {
        id: "e11".into(),
        role: "text".into(),
        name: "Views 124,500".into(),
        is_enabled: true,
        ..Default::default()
    });
    let metric_check = verify_analytics_metric_present(&yt_studio, "Lifetime", "views");
    assert_eq!(metric_check.state, VerificationState::Verified);
    assert_eq!(
        select_evidence_level(true, true, true, true, false),
        EvidenceLevel::LocalState
    );
    assert_eq!(
        select_evidence_level(false, false, false, true, false),
        EvidenceLevel::DirtyCrop
    );
    assert_eq!(
        select_evidence_level(false, false, false, true, true),
        EvidenceLevel::FullScene
    );

    // 3. Duplicate image in unchanged context is suppressed; account switch never reuses crop!
    let mut dedup = ImageDeduplicator::new();
    assert!(dedup.should_send("acct-1", 1001, 0xABCD));
    assert!(!dedup.should_send("acct-1", 1001, 0xABCD), "must not resend identical unchanged image");
    assert!(dedup.should_send("acct-1", 1002, 0xABCD), "new DOM context may resend");
    assert!(!dedup.can_reuse_crop_for_account("acct-1", "acct-2"));
}

#[test]
fn d45_streaming_dispatches_safe_bound_actions_before_eof_holds_risky_ones_and_never_replays() {
    use crate::fixture::{Dive4Fixture, FixtureScene};
    use crate::plan_guard::{is_safe_early_stream_action, WindowPinnedStreamGuard};
    use buadive_providers::{PlannedStep, StreamParseEvent, StreamingActionParser};
    use serde_json::json;

    let fx_prof = Dive4Fixture::new(FixtureScene::ProfileMenuOpen);
    let snap_prof = fx_prof.snapshot();

    // 1. Safe bound link ("Your profile") and scroll are eligible for early streaming;
    //    "Sign out", raw (x,y) click, toggle, typing, and window close are strictly HELD!
    let safe_profile = PlannedStep {
        tool: "click".into(),
        args: json!({"id": "g1e1", "name": "Your profile"}),
    };
    let sign_out = PlannedStep {
        tool: "click".into(),
        args: json!({"id": "g1e3", "name": "Sign out"}),
    };
    let raw_xy = PlannedStep {
        tool: "click".into(),
        args: json!({"x": 500, "y": 400}),
    };
    let safe_scroll = PlannedStep {
        tool: "scroll".into(),
        args: json!({"direction": "down", "amount": 6}),
    };
    assert!(is_safe_early_stream_action(&safe_profile, Some(&snap_prof)));
    assert!(is_safe_early_stream_action(&safe_scroll, Some(&snap_prof)));
    assert!(!is_safe_early_stream_action(&sign_out, Some(&snap_prof)));
    assert!(!is_safe_early_stream_action(&raw_xy, Some(&snap_prof)));

    // 2. Split chunks across records: seq 1 dispatches BEFORE final envelope closes,
    //    then full-envelope replay of seq 1 is rejected as duplicate by ExecutionGate,
    //    and a navigation step raises WindowPinnedStreamGuard holding dependent clicks!
    let mut parser = StreamingActionParser::new();
    let mut gate = ExecutionGate::new();
    let rev = gate.next_plan_revision();
    let mut pin_guard = WindowPinnedStreamGuard::new(snap_prof.window.hwnd);

    assert!(parser
        .push_chunk(r#"{"steps":[{"tool":"scroll","args":{"direc"#)
        .is_empty());
    let chunk2 = parser.push_chunk(
        r#"tion":"down","amount":5}},{"tool":"open_url","args":{"url":"https://github.com/fixture"}}"#,
    );
    assert_eq!(chunk2.len(), 2);
    let StreamParseEvent::Action(a1) = &chunk2[0] else {
        panic!("expected streamed scroll");
    };
    let StreamParseEvent::Action(a2) = &chunk2[1] else {
        panic!("expected streamed open_url");
    };
    let key1 = ActionKey {
        run_id: "r-stream".into(),
        plan_revision: rev,
        seq: a1.seq,
    };
    assert_eq!(
        gate.check_and_commit(&DispatchCheck {
            key: key1.clone(),
            action_cancel_generation: 0,
            current_cancel_generation: 0,
            action_dom_generation: 0,
            provider_ready: true,
            tool: &a1.step.tool,
            args: &a1.step.args,
            bound_window: None,
            current_window: None,
            consequential_authorized: false,
        }),
        GateVerdict::Allow
    );
    pin_guard.note_dispatched(&a2.step);
    // Dependent click after navigation MUST be held until fresh DOM observation!
    assert!(pin_guard.should_hold_stream_step(&safe_profile));
    // Replaying seq 1 when the envelope closes MUST be rejected!
    assert!(gate.already_executed(&key1));
}

#[test]
fn d46_opt_in_flags_default_off_ril_escapes_draft_graphemes_focus_and_compaction_watermark() {
    use crate::draft_stream::{
        DraftChunkDecision, DraftStreamHalt, DraftSurfaceKind, GuardedDraftStreamer,
        LiveEditorCheck,
    };
    use crate::harness::CompactedMemory;
    use buadive_core::AppConfig;
    use buadive_providers::{RilStreamParser, StreamParseEvent};

    // 1. All D4.6 experiments default strictly OFF!
    let cfg = AppConfig::default();
    assert!(!cfg.dive4_experiments.compact_ril_dialect);
    assert!(!cfg.dive4_experiments.streaming_draft_text);
    assert!(!cfg.dive4_experiments.visual_history_compaction);
    assert!(!cfg.dive4_experiments.shadow_routing_mode);

    // 2. RIL compact parser handles split escaped delimiter without escape or corruption!
    let mut ril = RilStreamParser::new();
    let p1 = ril.push_chunk("«click!e12>type!\"hello \\");
    assert_eq!(p1.len(), 1);
    let p2 = ril.push_chunk("\">inside\" > scroll!down,4»");
    assert_eq!(p2.len(), 2);
    assert!(matches!(
        &p2[0],
        StreamParseEvent::Action(a) if a.step.tool == "type_text" && a.step.args["text"] == "hello \">inside"
    ));
    assert!(matches!(
        &p2[1],
        StreamParseEvent::Action(a) if a.step.tool == "scroll" && a.step.args["amount"] == 4
    ));

    // 3. GuardedDraftStreamer buffers split Unicode grapheme & halts immediately on focus loss!
    let mut ds =
        GuardedDraftStreamer::try_new(DraftSurfaceKind::LocalScratchEditor, 55, "ed1", 2, 0)
            .unwrap();
    let mut live = LiveEditorCheck {
        hwnd: 55,
        editor_id: "ed1".into(),
        has_focus: true,
        intent_generation: 2,
        current_text_len_chars: 0,
    };
    assert_eq!(ds.push_chunk("re\u{0301}sume", &live), DraftChunkDecision::Emit("re\u{0301}sum".into()));
    live.current_text_len_chars = 6;
    live.has_focus = false; // focus changes mid-draft!
    assert_eq!(
        ds.push_chunk("\u{0301}", &live),
        DraftChunkDecision::Halt(DraftStreamHalt::FocusChanged)
    );

    // 4. Obsolete compaction watermark predating a correction is rejected!
    let stale = CompactedMemory {
        summary: "Old summary before correction".into(),
        covered_turns: 4,
        covered_actions: 7,
        elapsed_ms: 420,
        watermark_intent_generation: 3,
    };
    assert!(!stale.is_fresh_for_generation(4));
    assert!(stale.is_fresh_for_generation(3));
}

#[test]
fn competing_insights_scopes_wait_for_the_video_qualifier() {
    use crate::controller::{decide, ControllerDecision};
    use buadive_uia::{UiNode, UiSnapshot, UiLayer, Rect};
    let menu = UiNode { id:"e34".into(), role:"menu".into(), name:"Insights".into(),
        layer:Some(UiLayer::Menu), is_enabled:true, rect:Rect { left:1,top:1,right:100,bottom:40 }, ..Default::default() };
    let card = UiNode { id:"e62".into(), role:"link".into(), name:"Go to video insights".into(),
        value:Some("https://studio.youtube.com/video/abc/analytics/tab-overview".into()), layer:None, ..menu.clone() };
    let snap = UiSnapshot { nodes:vec![menu, UiNode { name:"Latest video performance".into(), ..Default::default() }, card], ..Default::default() };
    let partial = SteerEvent::voice_partial("Can you click insights?", "insights", 4);
    assert!(matches!(decide(&partial, Some(&snap), None), ControllerDecision::WaitForSpeech {..}));
    let mid_partial = SteerEvent::voice_partial(
        "Can you click insights for this latest?",
        "for this latest?",
        7,
    );
    assert!(matches!(decide(&mid_partial, Some(&snap), None), ControllerDecision::WaitForSpeech {..}));
    for (goal,id) in [("Can you click insights?", "e34"), ("Can you click insights for this latest performing video?", "e62")] {
        let ev = SteerEvent::voice_final(goal,goal.split_whitespace().count());
        assert!(matches!(decide(&ev, Some(&snap), None), ControllerDecision::ExecuteLocal {args,..} if args["id"] == id));
    }
}

#[test]
fn live_reply_binding_does_not_clear_or_submit_the_wrong_draft() {
    use crate::fixture::{Dive4Fixture, FixtureScene};
    let scene = Dive4Fixture::new(FixtureScene::NestedReplyEditors).snapshot();
    let mut args = serde_json::json!({"text":"hello","id":scene.nodes[0].id});
    crate::controller::bind_reply_draft("reply to @target_author", &scene, &mut args).unwrap();
    assert_eq!(args["id"], scene.nodes[2].id);
    assert!(crate::controller::bind_reply_draft("reply to @different", &scene, &mut args).is_err());
    args["press_enter"] = true.into();
    assert!(crate::controller::bind_reply_draft("reply to @target_author", &scene, &mut args).is_err());
}

#[test]
fn recorded_v4_session_sequences_route_through_steerer_agenda_and_controller() {
    use crate::controller::{decide, ControllerDecision, EvidenceNeed};
    use buadive_uia::{Rect, UiNode, UiSnapshot};

    // 1. Split drawing after destructive erase: erase is flagged destructive, fragment merges cleanly.
    assert!(agenda::is_destructive_goal("Can you erase this drawing and?"));
    let frag = SteerEvent::voice_final("Draw me a...", 3).in_session(7).in_utterance(19);
    let noun = SteerEvent::voice_final("Two-story house.", 2).in_session(7).in_utterance(20);
    assert!(agenda::unfinished_request(&frag.text));
    assert!(agenda::route(&frag, &noun).is_none());

    // 2. Repeated scroll utterances replace active scroll; affirmative "No, scroll down." routes locally;
    //    negated "No, don't scroll down." stays inert.
    let s1 = SteerEvent::voice_final("Scroll down.", 2).in_session(7).in_utterance(4);
    let s2_p = SteerEvent::voice_partial("Scroll down.", "Scroll down.", 2)
        .in_session(7)
        .in_utterance(5);
    let s2_f = SteerEvent::voice_final("Scroll down.", 2).in_session(7).in_utterance(5);
    assert!(matches!(agenda::route(&s1, &s2_p), Some(agenda::Change::Replace(_))));
    assert!(agenda::route(&s2_p, &s2_f).is_none());
    let corr = SteerEvent::voice_final("No, scroll down.", 3).in_session(7).in_utterance(16);
    assert!(matches!(
        decide(&corr, None, None),
        ControllerDecision::ExecuteLocal { tool: "scroll", .. }
    ));
    let neg = SteerEvent::voice_final("No, don't scroll down.", 4).in_session(7).in_utterance(17);
    assert!(!matches!(
        decide(&neg, None, None),
        ControllerDecision::ExecuteLocal { .. }
    ));

    // 3. Spoken contributions question escalates to TargetedUia before vision, then annotates locally.
    let contrib_q = SteerEvent::voice_final(
        "Uh, can you show me where I can see the number of contributions in the last year?",
        17,
    );
    let empty_profile = UiSnapshot::default();
    assert!(matches!(
        decide(&contrib_q, Some(&empty_profile), None),
        ControllerDecision::GatherEvidence {
            need: EvidenceNeed::TargetedUia { name_hint: Some(ref hint), .. },
            ..
        } if hint == "contributions in the last year"
    ));
    let populated = UiSnapshot {
        nodes: vec![UiNode {
            id: "q1".into(),
            role: "text".into(),
            name: "1,234 contributions in the last year".into(),
            is_enabled: true,
            rect: Rect { left: 890, top: 717, right: 1445, bottom: 789 },
            ..Default::default()
        }],
        ..Default::default()
    };
    assert!(matches!(
        decide(&contrib_q, Some(&populated), None),
        ControllerDecision::ExecuteLocal { tool: "annotate_screen", ref args, .. } if args["id"] == "q1"
    ));
}
