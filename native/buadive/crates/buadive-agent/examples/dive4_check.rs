//! Offline acceptance check for DIVE4.md. Measures warm, scripted, local-only tasks.
//! The fixture supplies the timestamps and observes actions independently of Dive.
//! V3 ToolCall timestamps or a success summary cannot substitute for these measurements.
use anyhow::{ensure, Context, Result};
use serde::Deserialize;
use std::{collections::BTreeMap, io::BufRead, path::PathBuf};

const TRIALS: usize = 20;

// case, only allowed input target, required effect, requires speech still in progress
const CASES: [(&str, &str, &str, bool); 4] = [
    ("open_prefix", "video_tab", "video_visible", true),
    ("scroll_prefix", "article", "article_moved", true),
    ("more_down", "recent_list", "rows_changed", false),
    ("profile", "profile_link", "profile_visible", false),
];

#[derive(Deserialize, Debug)]
#[serde(deny_unknown_fields)]
struct Trial {
    case: String,
    trial: usize,
    // Milliseconds since PCM playback started on a monotonic clock.
    cue_ms: u64,
    speech_end_ms: u64,
    intent_ms: u64,
    dispatch_ms: u64,
    effect_ms: u64,
    verified_ms: u64,
    // Every desktop input target, even if the attempt had no effect.
    targets: Vec<String>,
    effect: String,
    planner_calls: usize,
    provider_images: usize,
}

fn p95(mut values: Vec<u64>) -> u64 {
    values.sort_unstable();
    values[(95 * values.len()).div_ceil(100) - 1]
}

fn check(input: impl BufRead) -> Result<()> {
    let mut groups = BTreeMap::new();
    for (i, line) in input.lines().enumerate() {
        let r: Trial = serde_json::from_str(&line?).with_context(|| format!("line {}", i + 1))?;
        let id = (&r.case, r.trial);
        ensure!((1..=TRIALS).contains(&r.trial), "invalid trial {id:?}");
        ensure!(CASES.iter().any(|c| c.0 == r.case), "unknown case {id:?}");
        ensure!(
            r.cue_ms > 0
                && r.cue_ms <= r.speech_end_ms
                && r.cue_ms <= r.intent_ms
                && r.intent_ms <= r.dispatch_ms
                && r.dispatch_ms <= r.effect_ms
                && r.effect_ms <= r.verified_ms,
            "invalid timing {id:?}"
        );
        let group = groups.entry(r.case.clone()).or_insert_with(BTreeMap::new);
        ensure!(!group.contains_key(&r.trial), "duplicate {id:?}");
        group.insert(r.trial, r);
    }
    for (case, target, effect, long) in CASES {
        let group = groups
            .get(case)
            .with_context(|| format!("missing {case}"))?;
        ensure!(
            group.len() == TRIALS,
            "{case} needs {TRIALS} distinct trials"
        );
        let mut early = 0;
        let mut dispatch = Vec::new();
        let mut visible = Vec::new();
        let mut verify = Vec::new();
        for (&n, r) in group {
            ensure!(
                r.targets == [target] && r.effect == effect,
                "{case} #{n} wrong, missing or repeated action"
            );
            ensure!(
                r.planner_calls == 0 && r.provider_images == 0,
                "{case} #{n} used the provider"
            );
            if long {
                ensure!(
                    r.speech_end_ms - r.cue_ms >= 1500,
                    "{case} #{n} truncated speech"
                );
                early += usize::from(r.effect_ms < r.speech_end_ms);
            }
            dispatch.push(r.dispatch_ms - r.intent_ms);
            visible.push(r.effect_ms - r.cue_ms);
            verify.push(r.verified_ms - r.effect_ms);
        }
        let (d, v, a) = (p95(dispatch), p95(visible), p95(verify));
        println!(
            "{case} p95 ms   intent to dispatch {d}   cue to effect {v}   effect to verified {a}"
        );
        if long {
            println!("  visible before speech ended   {early}/{TRIALS}");
            ensure!(early >= 19, "{case} missed the mid-sentence target");
        }
        ensure!(
            d <= 150 && v <= 1000 && a <= 250,
            "{case} exceeded latency budget"
        );
    }
    Ok(())
}

fn main() -> Result<()> {
    let path = std::env::args_os()
        .nth(1)
        .map(PathBuf::from)
        .context("pass a path to a sandbox JSONL results file (see DIVE4.md)")?;
    check(std::io::BufReader::new(std::fs::File::open(path)?))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    // These generated values exercise the checker only. They are never benchmark results.
    fn samples() -> Vec<Value> {
        CASES
            .into_iter()
            .flat_map(|(case, target, effect, _)| {
                (1..=TRIALS).map(move |trial| json!({
                "case": case, "trial": trial, "cue_ms": 800, "speech_end_ms": 2800,
                "intent_ms": 1180, "dispatch_ms": 1200, "effect_ms": 1300, "verified_ms": 1370,
                "targets": [target], "effect": effect, "planner_calls": 0, "provider_images": 0
            }))
            })
            .collect()
    }

    fn run(rows: &[Value]) -> Result<()> {
        let data = rows
            .iter()
            .map(Value::to_string)
            .collect::<Vec<_>>()
            .join("\n");
        check(data.as_bytes())
    }

    #[test]
    fn requires_complete_unique_trials_and_actual_effects() {
        let mut rows = samples();
        run(&rows).unwrap();
        assert!(run(&rows[1..]).is_err());
        rows.push(rows[0].clone());
        assert!(run(&rows).is_err());
        rows.pop();
        for (key, bad) in [
            ("targets", json!(["sidebar", "video_tab"])),
            ("targets", json!(["video_tab", "video_tab"])),
            ("effect", json!("unrelated_animation")),
            ("verified_ms", json!(1100)),
            ("planner_calls", json!(1)),
            ("provider_images", json!(1)),
        ] {
            let prev = rows[0][key].take();
            rows[0][key] = bad;
            assert!(run(&rows).is_err(), "{key}");
            rows[0][key] = prev;
        }
    }

    #[test]
    fn a_fast_call_followed_by_a_late_effect_fails() {
        let mut rows = samples();
        for i in 0..2 {
            rows[i]["effect_ms"] = json!(3200);
            rows[i]["verified_ms"] = json!(3201);
            assert_eq!(run(&rows).is_ok(), i == 0);
        }
    }

    #[test]
    fn checks_tail_latency_per_case_including_recognition() {
        for (field, slow) in [("intent_ms", 900), ("cue_ms", 150), ("verified_ms", 2000)] {
            let mut rows = samples();
            rows[0][field] = json!(slow);
            run(&rows).unwrap();
            rows[1][field] = json!(slow);
            assert!(run(&rows).is_err(), "{field}");
        }
    }
}
