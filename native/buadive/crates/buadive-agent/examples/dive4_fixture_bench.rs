//! Controlled Dive 4 fixture replay benchmark producing 80-trial JSONL for `dive4_check` (D4.0–D4.6).
//!
//! Runs all 4 warm local scenarios x 20 numbered trials through the REAL production
//! `IncrementalWordSteerer` -> `controller::decide_with_context` -> `ExecutionGate` ->
//! `Dive4Fixture` sink and independent monotonic observer (never touching the real desktop).
//! Note: this measures the Rust harness & decision/gate/fixture path with scripted partial arrival
//! timings; live microphone WAV replay on hardware is graded separately per `docs/dive4-validation.md`.
use anyhow::{Context, Result};
use buadive_agent::{
    controller::{decide_with_context, ControllerDecision},
    fixture::{Dive4Fixture, FixtureScene, FIXTURE_HWND},
    gate::{ActionKey, DispatchCheck, ExecutionGate, GateVerdict},
    task_record::VerifiedScrollTarget,
};
use buadive_core::{SteerEvent, VerificationState};
use buadive_voice::{IncrementalWordSteerer, SteerDecision};
use serde_json::json;
use std::io::Write;
use std::path::PathBuf;
use std::time::Instant;

const TRIALS: usize = 20;

fn run_trial(case: &str, trial: usize) -> Result<serde_json::Value> {
    let t0 = Instant::now();
    // Deterministic simulated audio cue & trailing speech timestamps (ms since playback start),
    // with the real Rust harness executing on the monotonic clock on top of `cue_ms + asr_offset`.
    let (cue_ms, speech_end_ms, asr_partial_delay_ms, scene, partials, seed_scroll) = match case {
        "open_prefix" => (
            800u64,
            2800u64,
            260u64,
            FixtureScene::VideoTabReady,
            vec![
                "Open YouTube and show",
                "Open YouTube and show me the next thing while I keep talking.",
            ],
            false,
        ),
        "scroll_prefix" => (
            750u64,
            2650u64,
            220u64,
            FixtureScene::ArticleFocused,
            vec![
                "Scroll down.",
                "Scroll down a bit and leave it there while I read this line.",
            ],
            false,
        ),
        "more_down" => (
            450u64,
            1150u64,
            190u64,
            FixtureScene::SwitcherPopupOpen {
                mirrored: trial % 2 == 0,
            },
            vec!["More down."],
            true,
        ),
        "profile" => (
            500u64,
            1250u64,
            200u64,
            FixtureScene::ProfileMenuOpen,
            vec!["Click my profile."],
            false,
        ),
        other => anyhow::bail!("unknown case {other}"),
    };

    let mut fx = Dive4Fixture::new(scene);
    let mut steerer = IncrementalWordSteerer::new(3);
    let mut gate = ExecutionGate::new();

    // Seed verified scroll context ONLY for `more_down`, before timing begins!
    let verified_scroll = if seed_scroll {
        let mirrored = trial % 2 == 0;
        let popup_left = if mirrored { 260 } else { 1420 };
        Some(VerifiedScrollTarget {
            hwnd: FIXTURE_HWND,
            document_url: None,
            left: popup_left,
            top: 180,
            right: popup_left + 320,
            bottom: 564,
            point_x: popup_left + 160,
            point_y: 372,
            last_direction: "down".into(),
            visible_rows: vec!["Channel 0".into(), "Channel 1".into()],
            opener_name: Some("Accounts".into()),
            generation: fx.generation(),
            verified_at_ms: 0,
            consecutive_unchanged: 0,
        })
    } else {
        None
    };

    // Advance background animation tick on `more_down` to verify it NEVER counts as an effect.
    if seed_scroll {
        fx.advance_background_animation();
    }

    let intent_base_ms = cue_ms + asr_partial_delay_ms;
    let mut intent_ms = None;
    let mut dispatch_ms = None;
    let mut effect_ms = None;
    let mut verified_ms = None;
    let mut effect_name = String::new();
    let mut planner_calls = 0usize;
    let provider_images = 0usize;
    let mut dispatched = false;

    for (idx, hyp) in partials.iter().enumerate() {
        let is_last = idx + 1 == partials.len();
        let ev = if !dispatched {
            let (dec, sig) = steerer.on_partial_adaptive(hyp, false);
            match dec {
                SteerDecision::EmitPartial {
                    full,
                    delta,
                    word_count,
                    ..
                } => SteerEvent::voice_partial(full, delta, word_count)
                    .in_session(1)
                    .in_utterance(1)
                    .with_revision(steerer.revision())
                    .with_signal(sig),
                _ if is_last => {
                    let fin = steerer
                        .finalize_utterance(hyp)
                        .context("expected final utterance")?;
                    SteerEvent::voice_final(fin.full, fin.word_count)
                        .in_session(1)
                        .in_utterance(1)
                        .with_revision(fin.revision)
                }
                _ => continue,
            }
        } else {
            // Trailing speech after first clause already dispatched (must NOT replay!)
            let Some(fin) = steerer.finalize_utterance(hyp) else {
                continue;
            };
            SteerEvent::utterance_end(fin.full, fin.word_count, fin.revision)
                .in_session(1)
                .in_utterance(1)
        };

        if dispatched {
            continue;
        }

        let snap = fx.snapshot();
        let intent_now = intent_base_ms + t0.elapsed().as_millis() as u64;
        intent_ms.get_or_insert(intent_now);

        match decide_with_context(&ev, Some(&snap), None, verified_scroll.as_ref()) {
            ControllerDecision::ExecuteLocal { tool, args, .. } => {
                let rev = gate.next_plan_revision();
                let verdict = gate.check_and_commit(&DispatchCheck {
                    key: ActionKey {
                        run_id: format!("{case}-{trial}"),
                        plan_revision: rev,
                        seq: 1,
                    },
                    action_cancel_generation: 0,
                    current_cancel_generation: 0,
                    action_dom_generation: gate.dom_generation(),
                    provider_ready: true,
                    tool,
                    args: &args,
                    bound_window: None,
                    current_window: None,
                    consequential_authorized: false,
                });
                if verdict == GateVerdict::Allow {
                    let disp_now = intent_base_ms + t0.elapsed().as_millis() as u64;
                    dispatch_ms = Some(disp_now);
                    let (_aid, eff, st) = fx
                        .apply_input(FIXTURE_HWND, tool, &args)
                        .map_err(|e| anyhow::anyhow!(e))?;
                    let eff_now = intent_base_ms + t0.elapsed().as_millis() as u64;
                    if let Some(e) = eff {
                        effect_ms = Some(eff_now);
                        effect_name = e;
                    }
                    if st == VerificationState::Verified {
                        verified_ms = Some(intent_base_ms + t0.elapsed().as_millis() as u64);
                    }
                    dispatched = true;
                }
            }
            ControllerDecision::ConsultPlanner { .. } => {
                planner_calls += 1;
            }
            _ => {}
        }
    }

    let targets: Vec<String> = fx.inputs.into_iter().map(|i| i.target).collect();
    Ok(json!({
        "case": case,
        "trial": trial,
        "cue_ms": cue_ms,
        "speech_end_ms": speech_end_ms,
        "intent_ms": intent_ms.unwrap_or(0),
        "dispatch_ms": dispatch_ms.unwrap_or(0),
        "effect_ms": effect_ms.unwrap_or(0),
        "verified_ms": verified_ms.unwrap_or(0),
        "targets": targets,
        "effect": effect_name,
        "planner_calls": planner_calls,
        "provider_images": provider_images
    }))
}

fn main() -> Result<()> {
    let out_path = std::env::args_os()
        .nth(1)
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("target/dive4-fixture-warm.jsonl"));
    if let Some(parent) = out_path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let mut file = std::fs::File::create(&out_path)?;
    for case in ["open_prefix", "scroll_prefix", "more_down", "profile"] {
        for trial in 1..=TRIALS {
            let row = run_trial(case, trial)?;
            writeln!(file, "{}", row)?;
        }
    }
    println!("Wrote 80 Dive 4 fixture trials to {}", out_path.display());
    Ok(())
}
