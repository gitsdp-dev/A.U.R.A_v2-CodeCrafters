//! Fast deterministic loopback integration tests for BUA Dive 2.0:
//! - Scoped ReadinessCache reuse across consecutive turns
//! - Incremental SSE JSONL action dispatch with zero duplicate replay & RunMetrics recording
//! - Safe refusal on unreachable endpoints (zero desktop/tool dispatch)
#![cfg(any(windows, target_os = "linux"))]

use buadive_agent::{AgentHarness, ToolExecutor};
use buadive_core::{
    AppConfig, ProviderKind, ReasoningEffort, SteeringHub, TraceEventKind, TraceStore,
    VerificationState,
};
use buadive_cursor::AppCatalog;
use buadive_providers::ProviderEngine;
use buadive_uia::UiaEngine;
use serde_json::json;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::Duration;

fn shared_uia() -> UiaEngine {
    static UIA: OnceLock<UiaEngine> = OnceLock::new();
    UIA.get_or_init(|| UiaEngine::start().expect("UiaEngine::start"))
        .clone()
}

async fn desktop_guard() -> tokio::sync::MutexGuard<'static, ()> {
    static LOCK: OnceLock<tokio::sync::Mutex<()>> = OnceLock::new();
    LOCK.get_or_init(|| tokio::sync::Mutex::new(())).lock().await
}
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpListener;

async fn read_http_request(stream: &mut BufReader<tokio::net::TcpStream>) -> String {
    let mut length = 0usize;
    loop {
        let mut line = String::new();
        let n = stream.read_line(&mut line).await.unwrap();
        if n == 0 || line.trim().is_empty() {
            break;
        }
        if let Some(v) = line.to_ascii_lowercase().strip_prefix("content-length:") {
            length = v.trim().parse().unwrap_or(0);
        }
    }
    let mut body = vec![0u8; length];
    if length > 0 {
        stream.read_exact(&mut body).await.unwrap();
    }
    String::from_utf8_lossy(&body).into_owned()
}

fn sse_chunk(delta: &str) -> String {
    let payload = json!({
        "id": "chatcmpl-dive2",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": { "content": delta },
            "finish_reason": null
        }]
    });
    format!("data: {}\n\n", payload)
}

#[cfg_attr(target_os = "linux", ignore = "Needs isolated display and session bus")]
#[tokio::test(flavor = "multi_thread")]
async fn streams_jsonl_actions_once_reuses_readiness_cache_and_records_metrics() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let request_count = Arc::new(AtomicUsize::new(0));
    let req_counter_srv = Arc::clone(&request_count);

    // Mock OpenAI SSE server serving 2 consecutive turns:
    // Turn 1: streams strict JSONL `list_apps` (seq 1) -> waits 80ms -> streams `done` (seq 2).
    // Turn 2: verifies ReadinessCache was already warm (no preflight probe!) and completes cleanly.
    let server = tokio::spawn(async move {
        for turn in 0..2 {
            let (sock, _) = listener.accept().await.unwrap();
            let mut reader = BufReader::new(sock);
            let _body = read_http_request(&mut reader).await;
            req_counter_srv.fetch_add(1, Ordering::SeqCst);

            let mut sock = reader.into_inner();
            let headers = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n";
            sock.write_all(headers.as_bytes()).await.unwrap();

            if turn == 0 {
                // Chunk 1: thought + seq 1 (`list_apps` — read-only, safe for early streaming dispatch!)
                let c1 = sse_chunk(
                    "{\"thought\":\"Checking installed calculator apps\"}\n{\"seq\":1,\"op\":\"list_apps\",\"args\":{\"query\":\"calc\"}}\n",
                );
                sock.write_all(c1.as_bytes()).await.unwrap();
                sock.flush().await.unwrap();

                // Brief gap simulating remaining LLM generation while seq 1 runs concurrently!
                tokio::time::sleep(Duration::from_millis(80)).await;

                // Chunk 2: seq 2 (`done`)
                let c2 = sse_chunk(
                    "{\"seq\":2,\"op\":\"done\",\"args\":{\"summary\":\"Listed installed calculator apps.\"}}\n",
                );
                sock.write_all(c2.as_bytes()).await.unwrap();
            } else {
                let c = sse_chunk("{\"done\":\"Second turn completed from warm readiness cache.\"}");
                sock.write_all(c.as_bytes()).await.unwrap();
            }
            sock.write_all(b"data: [DONE]\n\n").await.unwrap();
            sock.flush().await.unwrap();
        }
    });

    let hub = SteeringHub::new();
    let traces = TraceStore::new();
    let providers = ProviderEngine::new();
    let harness = AgentHarness::new(
        providers.clone(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces.clone(),
        hub.clone(),
    );

    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.model = "dive2-loopback-test".into();
    cfg.reasoning_effort = ReasoningEffort::Low;
    cfg.byok.openai_base_url = format!("http://{addr}");
    cfg.byok.openai_api_key = "test-key".into();
    cfg.animate_cursor = false;
    cfg.streaming_execution = true;
    cfg.network_health_monitoring = false;

    // Turn 1: streams `list_apps` before HTTP response finishes and NEVER replays seq 1!
    let out1 = harness
        .run_task("List installed calculator apps", cfg.clone(), None)
        .await
        .unwrap();
    assert!(out1.success, "Turn 1 failed: {}", out1.summary);
    assert!(
        out1.summary.contains("Listed installed calculator apps"),
        "unexpected Turn 1 summary: {}",
        out1.summary
    );

    let run1 = traces.get_run(&out1.run_id).unwrap();
    let streamed_count = run1
        .events
        .iter()
        .filter(|e| e.kind == TraceEventKind::StreamAction && e.tool_name.as_deref() == Some("list_apps"))
        .count();
    let replayed_count = run1
        .events
        .iter()
        .filter(|e| e.kind == TraceEventKind::ToolCall && e.tool_name.as_deref() == Some("list_apps"))
        .count();
    assert_eq!(streamed_count, 1, "expected seq 1 to dispatch once during streaming");
    assert_eq!(replayed_count, 0, "seq 1 must NEVER replay after full response arrives");
    assert_eq!(run1.metrics.streamed_actions, 1);
    assert!(run1.metrics.first_output_ms.is_some());
    assert!(run1.metrics.first_valid_command_ms.is_some());
    assert!(run1.metrics.first_dispatch_ms.is_some());
    assert!(run1.metrics.first_effect_ms.is_some());
    assert_eq!(run1.metrics.verification_state, VerificationState::Verified);

    // ReadinessCache must now hold a warm entry for this exact scope!
    let account = cfg.account_id(&cfg.provider);
    let scoped = providers.for_account(account);
    assert!(
        scoped.is_ready_cached(
            &cfg.provider,
            cfg.api(),
            &cfg.model,
            cfg.reasoning_effort,
            cfg.codex_fast_enabled(),
            Duration::from_secs(60),
        ),
        "Turn 1 completion must populate scoped ReadinessCache"
    );

    // Turn 2: consecutive command hits cached readiness (total HTTP requests across 2 turns == 2, not 3+!)
    let out2 = harness
        .run_task("Summarize what you just checked", cfg.clone(), None)
        .await
        .unwrap();
    assert!(out2.success, "Turn 2 failed: {}", out2.summary);
    assert_eq!(
        request_count.load(Ordering::SeqCst),
        2,
        "ReadinessCache reuse must avoid redundant preflight HTTP requests"
    );

    // Changing model must miss ReadinessCache immediately
    assert!(!scoped.is_ready_cached(
        &cfg.provider,
        cfg.api(),
        "different-model-v2",
        cfg.reasoning_effort,
        cfg.codex_fast_enabled(),
        Duration::from_secs(60),
    ));

    server.await.unwrap();
}

#[cfg_attr(target_os = "linux", ignore = "Needs isolated display and session bus")]
#[tokio::test(flavor = "multi_thread")]
async fn unreachable_endpoint_blocks_local_launch_with_clear_network_diagnosis() {
    let hub = SteeringHub::new();
    let traces = TraceStore::new();
    let harness = AgentHarness::new(
        ProviderEngine::new(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces.clone(),
        hub,
    );

    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.model = "offline-test".into();
    cfg.byok.openai_base_url = "http://127.0.0.1:1/v1".into();
    cfg.byok.openai_api_key = "test-key".into();
    cfg.animate_cursor = false;
    cfg.network_health_monitoring = false;
    // Allow hardware wheel scroll against whatever foreground window is active in CI/desktop.
    cfg.pointer_independent_mode = false;

    let out = harness
        .run_task("Open Calculator", cfg, None)
        .await
        .unwrap();
    assert!(!out.success, "unreachable provider must not report success");
    let run = traces.get_run(&out.run_id).unwrap();
    assert!(
        run.events
            .iter()
            .all(|e| !matches!(e.kind, TraceEventKind::ToolCall | TraceEventKind::StreamAction)),
        "zero desktop actions may dispatch when readiness fails"
    );
    assert!(
        out.summary.contains("Network") || out.summary.contains("connect") || out.summary.contains("unreachable"),
        "expected network diagnosis, got: {}",
        out.summary
    );
}

#[cfg_attr(target_os = "linux", ignore = "Needs isolated display and session bus")]
#[tokio::test(flavor = "multi_thread")]
async fn warm_mini_actions_execute_locally_with_zero_model_calls_and_fast_latency() {
    let _guard = desktop_guard().await;
    let hub = SteeringHub::new();
    let traces = TraceStore::new();
    let providers = ProviderEngine::new();
    let harness = AgentHarness::new(
        providers.clone(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces.clone(),
        hub,
    );

    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.model = "dive2-mini-bench".into();
    cfg.reasoning_effort = ReasoningEffort::Low;
    cfg.byok.openai_base_url = "http://127.0.0.1:1/v1".into();
    cfg.byok.openai_api_key = "test-key".into();
    cfg.animate_cursor = false;
    cfg.network_health_monitoring = false;
    // Allow hardware wheel scroll against whatever foreground window is active in CI/desktop.
    cfg.pointer_independent_mode = false;

    // Seed warm ReadinessCache (simulating an active GUI session where readiness is already verified)
    let account = cfg.account_id(&cfg.provider);
    providers.for_account(account).mark_ready(
        &cfg.provider,
        cfg.api(),
        &cfg.model,
        cfg.reasoning_effort,
        cfg.codex_fast_enabled(),
        42,
    );

    // Measure real local mini-action latency on Windows without assuming the arbitrary
    // foreground desktop window happens to be mid-scroll in both directions.
    for (cmd, expected_tool) in [
        ("Page down", "hotkey"),
        ("Page up", "hotkey"),
        ("Press escape", "hotkey"),
    ] {
        let out = harness.run_task(cmd, cfg.clone(), None).await.unwrap();
        assert!(out.success, "mini-action '{}' failed: {}", cmd, out.summary);
        let run = traces.get_run(&out.run_id).unwrap();
        assert_eq!(run.metrics.model_calls, 0, "mini-action '{}' must use 0 model calls", cmd);
        assert_eq!(run.metrics.local_actions, 1);
        assert!(
            run.events
                .iter()
                .any(|e| e.kind == TraceEventKind::ToolCall && e.tool_name.as_deref() == Some(expected_tool)),
            "expected local tool '{}' for '{}'",
            expected_tool,
            cmd
        );
        eprintln!(
            "[MINI-ACTION BENCH] \"{}\" -> {} in {} ms (exec={} ms, model_calls={})",
            cmd,
            expected_tool,
            out.total_ms,
            run.metrics.execution_ms.unwrap_or(0),
            run.metrics.model_calls
        );
    }

    // With a Gemini key, a local command runs without asking the model first. This one can't be reached.
    let mut gemini = cfg.clone();
    gemini.provider = ProviderKind::GeminiByok;
    gemini.byok.gemini_base_url = "http://127.0.0.1:1".into();
    gemini.byok.gemini_api_key = "test-key".into();
    gemini.byok.gemini_free_key = true;
    let out = harness.run_task("Press escape", gemini, None).await.unwrap();
    assert!(out.success, "{}", out.summary);
    assert_eq!(traces.get_run(&out.run_id).unwrap().metrics.model_calls, 0);

    // Verified local scroll dispatches locally first (and honestly escalates only if the
    // arbitrary foreground window did not move visible UIA rows).
    let scroll_out = harness.run_task("Scroll down", cfg.clone(), None).await.unwrap();
    let scroll_run = traces.get_run(&scroll_out.run_id).unwrap();
    assert_eq!(scroll_run.metrics.local_actions, 1, "expected local scroll attempt");
    assert!(
        scroll_run
            .events
            .iter()
            .any(|e| e.kind == TraceEventKind::ToolCall && e.tool_name.as_deref() == Some("scroll")),
        "expected local scroll tool call"
    );
    assert!(
        scroll_run
            .events
            .iter()
            .any(|e| e.kind == TraceEventKind::ToolResult && e.duration_ms.is_some()),
        "expected timed local scroll result"
    );
}

#[cfg_attr(target_os = "linux", ignore = "Needs isolated display and session bus")]
#[tokio::test(flavor = "multi_thread")]
async fn mid_way_stop_redirect_and_tool_interruption_complete_in_milliseconds() {
    let _guard = desktop_guard().await;
    use buadive_core::SteerEvent;
    use std::time::Instant;

    // ── 1. Mid-turn Stop while provider HTTP stream is stalled ──────────────────────────
    let listener1 = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr1 = listener1.local_addr().unwrap();
    let stream_started1 = Arc::new(tokio::sync::Notify::new());
    let stream_started1_srv = Arc::clone(&stream_started1);
    let srv1 = tokio::spawn(async move {
        if let Ok((sock, _)) = listener1.accept().await {
            let mut reader = BufReader::new(sock);
            let _ = read_http_request(&mut reader).await;
            let mut sock = reader.into_inner();
            let headers = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n";
            let _ = sock.write_all(headers.as_bytes()).await;
            let _ = sock.write_all(sse_chunk("{\"thought\":\"working").as_bytes()).await;
            let _ = sock.flush().await;
            stream_started1_srv.notify_one();
            tokio::time::sleep(Duration::from_secs(10)).await;
        }
    });

    let hub1 = SteeringHub::new();
    let traces1 = TraceStore::new();
    let providers1 = ProviderEngine::new();
    let harness1 = AgentHarness::new(
        providers1.clone(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces1.clone(),
        hub1.clone(),
    );
    let mut cfg1 = AppConfig::default();
    cfg1.provider = ProviderKind::OpenAiByok;
    cfg1.model = "dive2-interrupt-bench".into();
    cfg1.byok.openai_base_url = format!("http://{addr1}");
    cfg1.byok.openai_api_key = "test-key".into();
    cfg1.animate_cursor = false;
    cfg1.network_health_monitoring = false;
    providers1.for_account(cfg1.account_id(&cfg1.provider)).mark_ready(
        &cfg1.provider,
        cfg1.api(),
        &cfg1.model,
        cfg1.reasoning_effort,
        cfg1.codex_fast_enabled(),
        15,
    );

    let stop_sent_at = Arc::new(parking_lot::Mutex::new(None::<Instant>));
    let stop_slot = Arc::clone(&stop_sent_at);
    let hub1_cancel = hub1.clone();
    tokio::spawn(async move {
        stream_started1.notified().await;
        tokio::time::sleep(Duration::from_millis(30)).await;
        *stop_slot.lock() = Some(Instant::now());
        hub1_cancel.request_cancel();
    });
    let out1 = harness1
        .run_task("Analyze the entire screen carefully", cfg1, None)
        .await
        .unwrap();
    let stop_total_ms = stop_sent_at.lock().unwrap().elapsed().as_millis() as u64;
    let run1 = traces1.get_run(&out1.run_id).unwrap();
    let ack_ms = run1.metrics.cancel_ack_ms.unwrap_or(9999);
    eprintln!(
        "[INTERRUPT BENCH 1] Mid-turn Stop: cancel_ack={} ms | full_exit={} ms",
        ack_ms, stop_total_ms
    );
    assert!(!out1.success && out1.summary.contains("Cancelled"));
    assert!(ack_ms < 50, "cancel_ack_ms was {} ms (expected <50ms)", ack_ms);
    assert!(stop_total_ms < 180, "mid-turn Stop exit took {} ms (expected <180ms)", stop_total_ms);
    srv1.abort();

    // ── 2. Mid-turn voice redirect to instant local mini-action ("Actually scratch that, scroll down")
    let listener2 = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr2 = listener2.local_addr().unwrap();
    let stream_started2 = Arc::new(tokio::sync::Notify::new());
    let stream_started2_srv = Arc::clone(&stream_started2);
    let srv2 = tokio::spawn(async move {
        if let Ok((sock, _)) = listener2.accept().await {
            let mut reader = BufReader::new(sock);
            let _ = read_http_request(&mut reader).await;
            let mut sock = reader.into_inner();
            let headers = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n";
            let _ = sock.write_all(headers.as_bytes()).await;
            let _ = sock.write_all(sse_chunk("{\"thought\":\"thinking slowly").as_bytes()).await;
            let _ = sock.flush().await;
            stream_started2_srv.notify_one();
            tokio::time::sleep(Duration::from_secs(10)).await;
        }
    });

    let hub2 = SteeringHub::new();
    let traces2 = TraceStore::new();
    let providers2 = ProviderEngine::new();
    let harness2 = AgentHarness::new(
        providers2.clone(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces2.clone(),
        hub2.clone(),
    );
    let mut cfg2 = AppConfig::default();
    cfg2.provider = ProviderKind::OpenAiByok;
    cfg2.model = "dive2-interrupt-bench".into();
    cfg2.byok.openai_base_url = format!("http://{addr2}");
    cfg2.byok.openai_api_key = "test-key".into();
    cfg2.animate_cursor = false;
    cfg2.network_health_monitoring = false;
    providers2.for_account(cfg2.account_id(&cfg2.provider)).mark_ready(
        &cfg2.provider,
        cfg2.api(),
        &cfg2.model,
        cfg2.reasoning_effort,
        cfg2.codex_fast_enabled(),
        15,
    );

    let redir_sent_at = Arc::new(parking_lot::Mutex::new(None::<Instant>));
    let redir_slot = Arc::clone(&redir_sent_at);
    let hub2_steer = hub2.clone();
    tokio::spawn(async move {
        stream_started2.notified().await;
        tokio::time::sleep(Duration::from_millis(30)).await;
        *redir_slot.lock() = Some(Instant::now());
        hub2_steer.send(
            SteerEvent::voice_final("Actually scratch that, press escape", 5)
                .in_session(77)
                .in_utterance(2),
        );
    });
    let mut rx2 = hub2.subscribe();
    let init2 = SteerEvent::voice_final("Analyze the entire screen carefully", 5)
        .in_session(77)
        .in_utterance(1);
    let out2 = harness2
        .run_with_events(init2, cfg2, None, None, &mut rx2)
        .await
        .unwrap();
    let redir_ms = redir_sent_at.lock().unwrap().elapsed().as_millis() as u64;
    let run2 = traces2.get_run(&out2.run_id).unwrap();
    eprintln!(
        "[INTERRUPT BENCH 2] Mid-turn redirect -> local hotkey: {} ms (local_actions={}, model_calls={})",
        redir_ms, run2.metrics.local_actions, run2.metrics.model_calls
    );
    assert!(out2.success, "mid-turn redirect failed: {}", out2.summary);
    assert_eq!(run2.metrics.local_actions, 1);
    assert!(
        run2.events
            .iter()
            .any(|e| e.kind == TraceEventKind::ToolCall && e.tool_name.as_deref() == Some("hotkey")),
        "expected redirected local hotkey action"
    );
    assert!(redir_ms < 250, "mid-turn redirect took {} ms (expected <250ms)", redir_ms);
    srv2.abort();

    // ── 3. Mid-tool interruption during a 10-second `wait` -> instant local `hotkey(Escape)`
    let listener3 = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr3 = listener3.local_addr().unwrap();
    let srv3 = tokio::spawn(async move {
        if let Ok((sock, _)) = listener3.accept().await {
            let mut reader = BufReader::new(sock);
            let _ = read_http_request(&mut reader).await;
            let mut sock = reader.into_inner();
            let body = json!({
                "choices": [{
                    "message": {
                        "content": "{\"tool\":\"wait\",\"args\":{\"ms\":10000}}"
                    }
                }]
            })
            .to_string();
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = sock.write_all(resp.as_bytes()).await;
            let _ = sock.flush().await;
        }
    });

    let hub3 = SteeringHub::new();
    let traces3 = TraceStore::new();
    let mut trace_rx3 = traces3.subscribe();
    let providers3 = ProviderEngine::new();
    let harness3 = AgentHarness::new(
        providers3.clone(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces3.clone(),
        hub3.clone(),
    );
    let mut cfg3 = AppConfig::default();
    cfg3.provider = ProviderKind::OpenAiByok;
    cfg3.model = "dive2-interrupt-bench".into();
    cfg3.byok.openai_base_url = format!("http://{addr3}");
    cfg3.byok.openai_api_key = "test-key".into();
    cfg3.animate_cursor = false;
    cfg3.network_health_monitoring = false;
    providers3.for_account(cfg3.account_id(&cfg3.provider)).mark_ready(
        &cfg3.provider,
        cfg3.api(),
        &cfg3.model,
        cfg3.reasoning_effort,
        cfg3.codex_fast_enabled(),
        15,
    );

    let tool_int_at = Arc::new(parking_lot::Mutex::new(None::<Instant>));
    let tool_slot = Arc::clone(&tool_int_at);
    let hub3_steer = hub3.clone();
    tokio::spawn(async move {
        while let Ok((_, ev)) = trace_rx3.recv().await {
            if ev.title == "Tool: wait" {
                tokio::time::sleep(Duration::from_millis(60)).await;
                *tool_slot.lock() = Some(Instant::now());
                hub3_steer.send(
                    SteerEvent::voice_final("Actually scratch that, press escape", 5)
                        .in_session(88)
                        .in_utterance(2),
                );
                break;
            }
        }
    });
    let mut rx3 = hub3.subscribe();
    let init3 = SteerEvent::voice_final("Wait for something slow", 4)
        .in_session(88)
        .in_utterance(1);
    let out3 = harness3
        .run_with_events(init3, cfg3, None, None, &mut rx3)
        .await
        .unwrap();
    let tool_int_ms = tool_int_at.lock().unwrap().elapsed().as_millis() as u64;
    let run3 = traces3.get_run(&out3.run_id).unwrap();
    eprintln!(
        "[INTERRUPT BENCH 3] Mid-wait(10s) interrupt -> local Escape: {} ms (local_actions={})",
        tool_int_ms, run3.metrics.local_actions
    );
    assert!(out3.success, "mid-tool interrupt failed: {}", out3.summary);
    assert!(
        run3.events
            .iter()
            .any(|e| e.kind == TraceEventKind::ToolCall && e.tool_name.as_deref() == Some("hotkey")),
        "expected redirected local hotkey action"
    );
    assert!(tool_int_ms < 250, "mid-tool interrupt took {} ms (expected <250ms)", tool_int_ms);
    srv3.abort();
}

#[cfg_attr(target_os = "linux", ignore = "Needs isolated display and session bus")]
#[tokio::test(flavor = "multi_thread")]
async fn offline_first_turn_retries_and_recovers_without_desktop_actions() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let monitor = buadive_core::NetworkMonitor::with_endpoints(vec![]);
    let providers = ProviderEngine::new().with_network_monitor(monitor);
    let hub = SteeringHub::new();
    let traces = TraceStore::new();
    let harness = AgentHarness::new(
        providers,
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces.clone(),
        hub,
    );
    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.model = "recovery-test".into();
    cfg.byok.openai_base_url = format!("http://{addr}");
    cfg.byok.openai_api_key = "test-key".into();
    cfg.network_health_monitoring = true;
    let server = tokio::spawn(async move {
        for attempt in 0..2 {
            let (sock, _) = listener.accept().await.unwrap();
            let mut reader = BufReader::new(sock);
            read_http_request(&mut reader).await;
            let mut sock = reader.into_inner();
            if attempt == 0 {
                sock.write_all(b"HTTP/1.1 503 Unavailable\r\nConnection: close\r\n\r\nnetwork is unreachable").await.unwrap();
            } else {
                let chunk = sse_chunk(r#"{"done":"Connection recovered."}"#);
                let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n{chunk}data: [DONE]\n\n");
                sock.write_all(reply.as_bytes()).await.unwrap();
            }
        }
    });
    let out = tokio::time::timeout(Duration::from_secs(15),
        harness.run_task("Explain what a keyboard is", cfg, None)).await.unwrap().unwrap();
    assert!(out.success, "{}", out.summary);
    server.await.unwrap();
    let run = traces.get_run(&out.run_id).unwrap();
    assert_eq!(run.events.iter().filter(|e| e.title == "Network retry").count(), 1);
    assert!(!run.events.iter().any(|e| e.kind == TraceEventKind::ToolCall));
    assert!(harness.status().offline_retry.is_none());
}

/// Runs a 30-step plan, says `follow_up` during the first step, and returns the steps that ran and
/// the second model request.
async fn steps_run_after(follow_up: &str) -> (usize, String) {
    let _guard = desktop_guard().await;
    const STEPS: usize = 30;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let requests = Arc::new(parking_lot::Mutex::new(Vec::<String>::new()));
    let seen = Arc::clone(&requests);
    let server = tokio::spawn(async move {
        while let Ok((sock, _)) = listener.accept().await {
            let mut reader = BufReader::new(sock);
            let request = read_http_request(&mut reader).await;
            let first = {
                let mut seen = seen.lock();
                seen.push(request);
                seen.len() == 1
            };
            let content = if first {
                let steps = vec![json!({"tool": "hotkey", "args": {"keys": "escape"}}); STEPS];
                json!({"thought": "Working through the checklist", "steps": steps})
            } else {
                json!({"done": "Finished"})
            };
            let body = json!({"choices": [{"message": {"content": content.to_string()}}]}).to_string();
            let mut sock = reader.into_inner();
            let _ = sock.write_all(format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{body}",
                body.len()
            ).as_bytes()).await;
        }
    });

    let hub = SteeringHub::new();
    let traces = TraceStore::new();
    let mut trace_rx = traces.subscribe();
    let providers = ProviderEngine::new();
    let harness = AgentHarness::new(
        providers.clone(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces.clone(),
        hub.clone(),
    );
    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.model = "queued-actions".into();
    cfg.byok.openai_base_url = format!("http://{addr}");
    cfg.byok.openai_api_key = "test-key".into();
    cfg.animate_cursor = false;
    cfg.network_health_monitoring = false;
    // Allow hardware wheel scroll against whatever foreground window is active in CI/desktop.
    cfg.pointer_independent_mode = false;
    providers.for_account(cfg.account_id(&cfg.provider)).mark_ready(
        &cfg.provider, cfg.api(), &cfg.model, cfg.reasoning_effort,
        cfg.codex_fast_enabled(),
        15,
    );

    let steer = hub.clone();
    let words = follow_up.split_whitespace().count();
    let event = buadive_core::SteerEvent::voice_final(follow_up, words).in_session(91).in_utterance(2);
    tokio::spawn(async move {
        while let Ok((_, ev)) = trace_rx.recv().await {
            if ev.title == "Tool: hotkey" {
                steer.send(event);
                break;
            }
        }
    });
    let mut rx = hub.subscribe();
    let goal = buadive_core::SteerEvent::voice_final("Work through the checklist carefully", 5)
        .in_session(91)
        .in_utterance(1);
    let out = harness.run_with_events(goal, cfg, None, None, &mut rx).await.unwrap();
    server.abort();
    assert!(out.success, "{}", out.summary);
    let run = traces.get_run(&out.run_id).unwrap();
    let ran = run.events.iter()
        .filter(|e| e.kind == TraceEventKind::ToolCall && e.tool_name.as_deref() == Some("hotkey"))
        .count();
    let second = requests.lock().get(1).cloned().unwrap_or_default();
    (ran, second)
}

#[cfg_attr(target_os = "linux", ignore = "Needs isolated display and session bus")]
#[tokio::test(flavor = "multi_thread")]
async fn a_change_stops_queued_steps_but_an_added_clause_does_not() {
    let (ran, request) = steps_run_after("use blue for the boxes").await;
    eprintln!("[QUEUE] change: {ran} of 30 steps ran");
    assert!(ran < 30, "a change must stop the queued steps");
    assert!(request.contains("use blue for the boxes") && request.contains("planned steps were not run"));

    let (ran, request) = steps_run_after("and use blue for the boxes").await;
    eprintln!("[QUEUE] added clause: {ran} of 30 steps ran");
    assert_eq!(ran, 30, "an added clause must not stop the queued steps");
    assert!(request.contains("use blue for the boxes"));
}

#[cfg_attr(target_os = "linux", ignore = "Needs isolated display and session bus")]
#[tokio::test(flavor = "multi_thread")]
async fn streamed_actions_pair_results_and_split_drawing_merges_without_ghost_task() {
    let _guard = desktop_guard().await;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let requests = Arc::new(parking_lot::Mutex::new(Vec::<String>::new()));
    let seen = Arc::clone(&requests);

    let server = tokio::spawn(async move {
        for turn in 0..2 {
            let (sock, _) = listener.accept().await.unwrap();
            let mut reader = BufReader::new(sock);
            let body = read_http_request(&mut reader).await;
            seen.lock().push(body);
            let mut sock = reader.into_inner();
            let headers = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n";
            sock.write_all(headers.as_bytes()).await.unwrap();
            if turn == 0 {
                let c1 = sse_chunk(
                    "{\"seq\":1,\"op\":\"list_apps\",\"args\":{\"query\":\"paint\"}}\n",
                );
                sock.write_all(c1.as_bytes()).await.unwrap();
                sock.flush().await.unwrap();
                tokio::time::sleep(Duration::from_millis(60)).await;
                // Counts as putting something on the canvas, so the `done` below is accepted,
                // and it only touches the clipboard.
                let c2 = sse_chunk(
                    "{\"seq\":2,\"op\":\"clipboard_write\",\"args\":{\"text\":\"Two-story house\"}}\n",
                );
                sock.write_all(c2.as_bytes()).await.unwrap();
            } else {
                let c = sse_chunk("{\"done\":\"Drew the two-story house.\"}");
                sock.write_all(c.as_bytes()).await.unwrap();
            }
            sock.write_all(b"data: [DONE]\n\n").await.unwrap();
            sock.flush().await.unwrap();
        }
    });

    let hub = SteeringHub::new();
    let traces = TraceStore::new();
    let providers = ProviderEngine::new();
    let harness = AgentHarness::new(
        providers.clone(),
        ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed()),
        traces.clone(),
        hub.clone(),
    );

    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.model = "dive41-loopback".into();
    cfg.reasoning_effort = ReasoningEffort::Low;
    cfg.byok.openai_base_url = format!("http://{addr}");
    cfg.byok.openai_api_key = "test-key".into();
    cfg.animate_cursor = false;
    cfg.streaming_execution = true;
    cfg.network_health_monitoring = false;
    providers.for_account(cfg.account_id(&cfg.provider)).mark_ready(
        &cfg.provider,
        cfg.api(),
        &cfg.model,
        cfg.reasoning_effort,
        cfg.codex_fast_enabled(),
        15,
    );

    let steer = hub.clone();
    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(80)).await;
        steer.send(
            buadive_core::SteerEvent::voice_final("Two-story house.", 2)
                .in_session(55)
                .in_utterance(2),
        );
    });

    let mut rx = hub.subscribe();
    let start = buadive_core::SteerEvent::voice_final("Draw me a...", 3)
        .in_session(55)
        .in_utterance(1);
    let out = tokio::time::timeout(
        Duration::from_secs(15),
        harness.run_with_events(start, cfg, None, None, &mut rx),
    )
    .await
    .unwrap()
    .unwrap();
    server.await.unwrap();

    assert!(out.success, "split drawing failed: {}", out.summary);
    let seen_reqs = requests.lock();
    assert_eq!(seen_reqs.len(), 2, "expected turn 1 plan + turn 2 completion");
    assert!(
        seen_reqs[0].contains("Draw me a Two-story house."),
        "merged goal missing from request: {}",
        seen_reqs[0]
    );

    let run = traces.get_run(&out.run_id).unwrap();
    assert!(
        !run.events.iter().any(|e| e.title == "Paused task" || e.title == "Resuming task"),
        "split drawing must not stack or resume a ghost task"
    );
    let stream_calls = run
        .events
        .iter()
        .filter(|e| e.kind == TraceEventKind::StreamAction)
        .count();
    let stream_results = run
        .events
        .iter()
        .filter(|e| e.kind == TraceEventKind::ToolResult && e.title.starts_with("Stream"))
        .count();
    assert_eq!(stream_calls, 1, "expected 1 StreamAction");
    assert_eq!(stream_results, 1, "every StreamAction must emit a paired ToolResult with timing");
    assert!(
        run.events
            .iter()
            .find(|e| e.kind == TraceEventKind::ToolResult && e.title.starts_with("Stream"))
            .and_then(|e| e.duration_ms)
            .is_some(),
        "streamed ToolResult must record duration_ms"
    );
}

#[cfg_attr(target_os = "linux", ignore = "Needs isolated display and session bus")]
#[tokio::test(flavor = "multi_thread")]
async fn a_model_switch_hands_over_and_a_relaunch_continues_the_session() {
    let _desktop = desktop_guard().await;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let requests = Arc::new(parking_lot::Mutex::new(Vec::<String>::new()));
    let seen = Arc::clone(&requests);
    let switched = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let flip = Arc::clone(&switched);

    let server = tokio::spawn(async move {
        loop {
            let (sock, _) = listener.accept().await.unwrap();
            let mut reader = BufReader::new(sock);
            let body = read_http_request(&mut reader).await;
            let count = {
                let mut seen = seen.lock();
                seen.push(body.clone());
                seen.len()
            };
            // Model B is picked while model A is answering the first request.
            let reply = if count == 1 {
                flip.store(true, Ordering::SeqCst);
                r#"{"steps":[{"tool":"list_apps","args":{"query":"calc"}}]}"#
            } else if body.contains("[HANDOFF NOTES]") {
                "NOTES: the user wants the calculator apps listed; the list is read."
            } else {
                r#"{"done":"Listed installed calculator apps."}"#
            };
            let mut sock = reader.into_inner();
            let headers = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n";
            sock.write_all(headers.as_bytes()).await.unwrap();
            sock.write_all(sse_chunk(reply).as_bytes()).await.unwrap();
            sock.write_all(b"data: [DONE]\n\n").await.unwrap();
            sock.flush().await.unwrap();
        }
    });

    let dir = std::env::temp_dir().join(format!("buadive-chain-e2e-{}", uuid::Uuid::new_v4()));
    let harness = |dir: &std::path::Path| {
        let mut executor = ToolExecutor::new(shared_uia(), None, AppCatalog::new_indexed());
        executor.memory = buadive_core::MemoryStore::in_dir(dir.to_path_buf());
        let mut harness = AgentHarness::new(ProviderEngine::new(), executor, TraceStore::new(), SteeringHub::new());
        harness.persist_session = true;
        harness
    };
    let mut cfg = AppConfig::default();
    cfg.provider = ProviderKind::OpenAiByok;
    cfg.model = "model-a".into();
    cfg.reasoning_effort = ReasoningEffort::Low;
    cfg.byok.openai_base_url = format!("http://{addr}");
    cfg.byok.openai_api_key = "test-key".into();
    cfg.animate_cursor = false;
    cfg.streaming_execution = false;
    cfg.network_health_monitoring = false;

    let settings_cfg = cfg.clone();
    let first = harness(&dir).with_live_settings(move || {
        let mut now = settings_cfg.clone();
        if switched.load(Ordering::SeqCst) {
            now.model = "model-b".into();
        }
        now
    });
    let out = first.run_task("List installed calculator apps", cfg.clone(), None).await.unwrap();
    assert!(out.success, "{}", out.summary);
    {
        let bodies = requests.lock();
        assert_eq!(bodies.len(), 3, "step, handoff notes, then the new model");
        // The old model writes the notes on its own conversation.
        assert!(bodies[1].contains("\"model-a\"") && bodies[1].contains("[HANDOFF NOTES]"));
        let handed = &bodies[2];
        assert!(handed.contains("\"model-b\""), "{handed}");
        assert!(handed.contains("PROVIDER CONTEXT HANDOFF") && handed.contains("▸ list_apps"), "{handed}");
        assert!(handed.contains("the list is read"), "{handed}");
    }

    // A new harness stands for a relaunched app.
    cfg.model = "model-b".into();
    let relaunched = harness(&dir);
    let saved = relaunched.load_session().expect("saved session");
    let mut events = relaunched.hub.subscribe();
    let input = buadive_core::SteerEvent::text_final("What did I ask you before?", 6);
    let again = relaunched
        .run_with_events(input, cfg, None, Some(&saved), &mut events)
        .await
        .unwrap();
    assert!(again.success, "{}", again.summary);
    {
        let bodies = requests.lock();
        let restored = bodies.last().unwrap();
        assert!(restored.contains("RESTORED SESSION") && restored.contains("List installed calculator apps"), "{restored}");
    }
    assert!(dir.join("session-summaries.md").exists());
    relaunched.forget_session();
    assert!(relaunched.load_session().is_none());

    server.abort();
    let _ = std::fs::remove_dir_all(dir);
}
