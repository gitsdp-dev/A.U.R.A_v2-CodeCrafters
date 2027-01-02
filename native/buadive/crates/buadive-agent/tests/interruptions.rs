//! Manual desktop integration test. Use a temporary APPDATA and a built BUADIVE_TEST_EXE.
//! Only the sandbox window is observed. The model endpoint runs on loopback.
use buadive_agent::{AgentHarness, ToolExecutor};
use buadive_core::{AppConfig, ProviderKind, SteerEvent, SteeringHub, TraceStore};
use buadive_cursor::AppCatalog;
use buadive_providers::ProviderEngine;
use buadive_uia::UiaEngine;
use serde_json::{Value, json};
use std::{
    process::{Child, Command},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
    time::timeout,
};

struct Sandbox(Child);
impl Drop for Sandbox {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn event(n: u64, goal: &str) -> SteerEvent {
    SteerEvent::voice_final(goal, goal.split_whitespace().count())
        .in_session(123)
        .in_utterance(n)
}

#[derive(Clone, Copy, PartialEq)]
enum Scenario {
    Replan,
    MissedCue,
    Nested,
    #[cfg(target_os = "linux")]
    Ignored,
    #[cfg(target_os = "linux")]
    LegacyMarker,
    Discard,
    Stop,
    Quota,
    Malformed,
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "Starts a temporary desktop sandbox and a scripted loopback provider"]
async fn resume_discard_and_stop_during_interruptions() {
    let root = std::path::PathBuf::from(std::env::var_os("APPDATA").unwrap());
    assert!(
        root.file_name()
            .unwrap()
            .to_string_lossy()
            .starts_with("buadive-test-")
    );
    let state = root.join("sandbox.json");
    let _sandbox = Sandbox(
        Command::new(std::env::var_os("BUADIVE_TEST_EXE").unwrap())
            .args(["sandbox-window", "--state-file"])
            .arg(&state)
            .spawn()
            .unwrap(),
    );
    let hwnd = timeout(Duration::from_secs(10), async {
        loop {
            if let Some(hwnd) = std::fs::read(&state)
                .ok()
                .and_then(|data| serde_json::from_slice::<Value>(&data).ok())
                .and_then(|s| s["hwnd"].as_i64())
                .filter(|&h| h != 0)
            {
                break hwnd as isize;
            }
            tokio::time::sleep(Duration::from_millis(30)).await;
        }
    })
    .await
    .unwrap();
    for scenario in [
        Scenario::Replan,
        Scenario::MissedCue,
        Scenario::Nested,
        #[cfg(target_os = "linux")]
        Scenario::Ignored,
        #[cfg(target_os = "linux")]
        Scenario::LegacyMarker,
        Scenario::Discard,
        Scenario::Stop,
        Scenario::Quota,
        Scenario::Malformed,
    ] {
        exercise_interrupt(hwnd, scenario).await;
    }
}

async fn exercise_interrupt(hwnd: isize, scenario: Scenario) {
    let hub = SteeringHub::new();
    let traces = TraceStore::new();
    let mut trace = traces.subscribe();
    let mut rx = hub.subscribe();
    let harness = AgentHarness::new(
        ProviderEngine::new(),
        ToolExecutor::new(UiaEngine::start().unwrap(), None, AppCatalog::new_indexed()),
        traces,
        hub.clone(),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.byok.openai_base_url = format!("http://{}", listener.local_addr().unwrap());
    cfg.byok.openai_api_key = "sandbox".into();
    cfg.animate_cursor = false;

    let server = async {
        let requests = match scenario {
            Scenario::Replan => 4,
            Scenario::Nested => 5,
            Scenario::Discard => 3,
            #[cfg(target_os = "linux")]
            Scenario::Ignored | Scenario::LegacyMarker => 3,
            Scenario::Stop | Scenario::Malformed | Scenario::MissedCue => 2,
            Scenario::Quota => 1,
        };
        for n in 0..requests {
            let mut stream = BufReader::new(listener.accept().await.unwrap().0);
            let mut length = 0;
            loop {
                let mut line = String::new();
                assert!(stream.read_line(&mut line).await.unwrap() > 0);
                if line.trim().is_empty() {
                    break;
                }
                if let Some(v) = line.to_lowercase().strip_prefix("content-length: ") {
                    length = v.trim().parse().unwrap();
                }
            }
            let mut body = vec![0; length];
            stream.read_exact(&mut body).await.unwrap();
            let body: Value = serde_json::from_slice(&body).unwrap();
            let last_msg = body["messages"].as_array().and_then(|m| m.last()).unwrap();
            let prompt = last_msg["content"]
                .as_str()
                .or_else(|| last_msg["content"][0]["text"].as_str())
                .unwrap();
            let decision = match n {
                0 if scenario == Scenario::MissedCue => json!({"steps":[
                    {"tool":"wait","args":{"wait_for_exact":"Relay online","ms":150}},
                    {"tool":"list_apps","args":{"query":"calculator"}}
                ]}),
                1 if scenario == Scenario::MissedCue => {
                    assert!(prompt.contains("[UNMET CONDITION]"), "{prompt}");
                    json!({"done":"First item checked"})
                }
                0..=2 if scenario == Scenario::Replan => json!({"steps":[{"tool":"inspect","args":{}}]}),
                3 if scenario == Scenario::Replan => {
                    assert!(prompt.contains("[REPLAN]"), "missing strategy change after idle observations");
                    assert!(prompt.contains("Check the first item"));
                    json!({"done":"First item checked"})
                }
                _ if scenario == Scenario::Quota => json!(
                    "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h13m56s."
                ),
                _ if scenario == Scenario::Malformed => json!("not a JSON response"),
                0 => json!({"steps":[{"tool":"list_apps","args":{"query":"calculator"}},
                    {"tool":"wait","args":{"wait_for":"IMPOSSIBLE_TEST_MARKER","ms":30000}}]}),
                #[cfg(target_os = "linux")]
                1 if scenario == Scenario::Ignored => json!({"ignore": true}),
                #[cfg(target_os = "linux")]
                1 if scenario == Scenario::LegacyMarker => json!({"done":"IGNORE_SPEECH","quiet":true}),
                1 => {
                    assert!(prompt.contains("USER GOAL: Check the second item"));
                    assert!(prompt.contains("[SAME SESSION") && prompt.contains("Check the first item"),
                        "lost original instruction during detour");
                    match scenario {
                        Scenario::Nested => hub.send(event(3, "Check the third item")),
                        Scenario::Discard => hub.send(event(3, "Scratch that")),
                        Scenario::Stop => hub.request_cancel(),
                        _ => unreachable!(),
                    };
                    tokio::time::sleep(Duration::from_millis(100)).await;
                    continue;
                }
                2 if scenario == Scenario::Nested => {
                    assert!(prompt.contains("USER GOAL: Check the third item"));
                    assert!(prompt.contains("Check the second item") && prompt.contains("Check the first item"),
                        "nested detour lost earlier instructions");
                    json!({"steps":[{"tool":"done","args":{"summary":"Third item checked"}}]})
                }
                3 => {
                    assert!(
                        prompt.contains("[RESUMED TASK]")
                            && prompt.contains("GOAL: Check the second item")
                    );
                    json!({"done":"Second item checked"})
                }
                _ => {
                    assert!(
                        prompt.contains("[RESUMED TASK]")
                            && prompt.contains("GOAL: Check the first item")
                    );
                    assert!(prompt.contains("installed apps"), "lost list_apps progress");
                    json!({"done":"First item checked"})
                }
            };
            let content = decision
                .as_str()
                .map(str::to_owned)
                .unwrap_or_else(|| decision.to_string());
            let json = json!({"choices":[{"message":{"content":content}}]}).to_string();
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{}",
                json.len(),
                json
            );
            stream
                .get_mut()
                .write_all(response.as_bytes())
                .await
                .unwrap();
            if n == 0 && !matches!(scenario, Scenario::Replan | Scenario::MissedCue | Scenario::Quota | Scenario::Malformed) {
                while let Ok((_, e)) = trace.recv().await {
                    if e.title == "Tool: wait" {
                        hub.send(event(2, "Check the second item"));
                        break;
                    }
                }
            }
        }
    };
    let run = harness.run_with_events(
        event(1, "Check the first item"),
        cfg,
        Some(hwnd),
        None,
        &mut rx,
    );
    let (result, _) = timeout(Duration::from_secs(24), async { tokio::join!(run, server) })
        .await
        .unwrap();
    let result = result.unwrap();
    let run = harness.traces.latest_run().unwrap();
    if matches!(scenario, Scenario::Quota | Scenario::Malformed) {
        assert!(!result.success);
        assert_eq!(
            result.steps_taken,
            if scenario == Scenario::Quota { 1 } else { 2 }
        );
        if scenario == Scenario::Quota {
            assert!(result.summary.contains("Resets in 1h13m56s"));
            assert!(!run.events.iter().any(|e| e.title == "Parse Recovery"));
        } else {
            assert!(result.summary.contains("two unreadable plans"));
        }
        return;
    }
    if scenario == Scenario::Stop {
        assert!(!result.success);
        assert!(result.summary.contains("Cancelled"));
        assert!(!run.events.iter().any(|e| e.title == "Resuming task"));
        return;
    }
    assert!(result.success);
    assert_eq!(result.summary, "First item checked");
    assert_eq!(result.task_record.as_ref().unwrap().goal, "Check the first item",
        "detour replaced original task record");
    #[cfg(target_os = "linux")]
    if matches!(scenario, Scenario::Ignored | Scenario::LegacyMarker) {
        assert!(!run.events.iter().any(|e| e.title == "Interruption completed"));
        assert!(!result.history.iter().any(|turn| turn.summary.contains("IGNORE_SPEECH")));
        assert_eq!(harness.status().output_text, "First item checked");
    }
    if scenario == Scenario::MissedCue {
        assert!(run.events.iter().any(|e| e.title == "Tool: wait"));
        assert!(!run.events.iter().any(|e| e.title.contains("list_apps")));
        return;
    }
    if scenario == Scenario::Replan {
        assert_eq!(run.events.iter().filter(|e| e.title == "Replanning unfinished request").count(), 1);
        assert!(!run.events.iter().any(|e| e.title == "No progress"));
        return;
    }
    if scenario == Scenario::Discard {
        assert!(
            run.events
                .iter()
                .any(|e| e.title == "Discarded current task")
        );
        assert!(
            !run.events
                .iter()
                .any(|e| e.title == "Interruption completed")
        );
    }
    assert_eq!(
        run.events
            .iter()
            .filter(|e| e.title == "Resuming task")
            .count(),
        if scenario == Scenario::Nested { 2 } else { 1 }
    );
    assert_eq!(
        run.events
            .iter()
            .filter(|e| e.title == "Tool: list_apps")
            .count(),
        1
    );
}
