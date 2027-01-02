//! A model may plan nothing while the user is still speaking. The model endpoint runs on loopback.
use buadive_agent::{AgentHarness, ToolExecutor};
use buadive_core::{AppConfig, ProviderKind, SteerEvent, SteeringHub, TraceStore};
use buadive_cursor::AppCatalog;
use buadive_providers::ProviderEngine;
use buadive_uia::UiaEngine;
use serde_json::{Value, json};
use std::time::Duration;
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
    time::timeout,
};

/// Starting several UI Automation engines at once fails, so the tests share one.
fn shared_uia() -> UiaEngine {
    static UIA: std::sync::OnceLock<UiaEngine> = std::sync::OnceLock::new();
    UIA.get_or_init(|| UiaEngine::start().unwrap()).clone()
}

#[tokio::test(flavor = "multi_thread")]
async fn empty_plan_waits_for_the_rest_of_the_sentence() {
    let hub = SteeringHub::new();
    let mut rx = hub.subscribe();
    let harness = AgentHarness::new(
        ProviderEngine::new(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        TraceStore::new(),
        hub.clone(),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.byok.openai_base_url = format!("http://{}", listener.local_addr().unwrap());
    cfg.byok.openai_api_key = "test".into();
    cfg.animate_cursor = false;

    let server = async {
        // Two empty plans in a row used to end the run as "unreadable".
        for n in 0..3 {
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
            let prompt = body["messages"].as_array().unwrap().last().unwrap()["content"].to_string();
            let content = if n < 2 {
                json!({"thought":"Waiting for the rest.","steps":[]}).to_string()
            } else {
                assert!(prompt.contains("Check the second item"), "{prompt}");
                json!({"done":"Second item checked"}).to_string()
            };
            let json = json!({"choices":[{"message":{"content":content}}]}).to_string();
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{}",
                json.len(),
                json
            );
            stream.get_mut().write_all(response.as_bytes()).await.unwrap();
            if n == 0 {
                tokio::time::sleep(Duration::from_millis(200)).await;
                hub.send(SteerEvent::voice_final("Check the second item", 4).in_session(1).in_utterance(1));
            }
        }
    };
    // An invalid window keeps the test from reading the real desktop.
    let run = harness.run_with_events(
        SteerEvent::voice_partial("Check the", "Check the", 2).in_session(1).in_utterance(1),
        cfg, Some(-1), None, &mut rx,
    );
    let result = timeout(Duration::from_secs(15), async {
        tokio::select! {
            result = run => result,
            _ = async { server.await; std::future::pending::<()>().await } => unreachable!(),
        }
    }).await.unwrap().unwrap();
    assert!(result.success, "{}", result.summary);
    assert_eq!(result.summary, "Second item checked");
    let trace = harness.traces.latest_run().unwrap();
    assert!(!trace.events.iter().any(|e| e.title == "Parse Recovery"));
}

/// Free Gemini keys allow few requests a day, so half a sentence must not use one.
#[tokio::test(flavor = "multi_thread")]
async fn a_gemini_key_gets_one_request_for_the_whole_sentence() {
    let hub = SteeringHub::new();
    let mut rx = hub.subscribe();
    let harness = AgentHarness::new(
        ProviderEngine::new(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        TraceStore::new(),
        hub.clone(),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::GeminiByok;
    cfg.model = "gemini-3.5-flash-lite".into();
    cfg.byok.gemini_base_url = format!("http://{}", listener.local_addr().unwrap());
    cfg.byok.gemini_api_key = "test".into();
    cfg.byok.gemini_free_key = true;
    cfg.animate_cursor = false;

    let speech = async {
        for text in ["Check the second", "Check the second item and"] {
            tokio::time::sleep(Duration::from_millis(300)).await;
            hub.send(SteerEvent::voice_partial(text, text, 3).in_session(1).in_utterance(1));
        }
        tokio::time::sleep(Duration::from_millis(300)).await;
        hub.send(SteerEvent::voice_final("Check the second item and tell me", 7).in_session(1).in_utterance(1));
    };
    let server = async {
        let mut requests = 0;
        loop {
            let mut stream = BufReader::new(listener.accept().await.unwrap().0);
            requests += 1;
            assert_eq!(requests, 1, "one sentence must use one request");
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
            let prompt = body["contents"].to_string();
            assert!(prompt.contains("Check the second item and tell me"), "{prompt}");
            assert!(!prompt.contains("LIVE PARTIAL SPEECH"), "{prompt}");
            assert!(prompt.matches("[LIVE USER STEER]").count() <= 1, "{prompt}");
            let text = json!({"done":"Second item checked"}).to_string();
            let json = json!({"candidates":[{"content":{"parts":[{"text":text}]}}]}).to_string();
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{}",
                json.len(),
                json
            );
            stream.get_mut().write_all(response.as_bytes()).await.unwrap();
        }
    };
    // An invalid window keeps the test from reading the real desktop.
    let run = harness.run_with_events(
        SteerEvent::voice_partial("Check the", "Check the", 2).in_session(1).in_utterance(1),
        cfg, Some(-1), None, &mut rx,
    );
    let result = timeout(Duration::from_secs(15), async {
        tokio::select! {
            result = run => result,
            _ = async { tokio::join!(speech, server) } => unreachable!(),
        }
    }).await.unwrap().unwrap();
    assert!(result.success, "{}", result.summary);
    assert_eq!(result.summary, "Second item checked");
}
