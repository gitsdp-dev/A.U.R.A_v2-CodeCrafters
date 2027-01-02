//! Persistent Rust sidecar for A.U.R.A., built on the vendored BUADive engine.
//!
//! Speaks versioned JSON-RPC lines (`aura-engine/1.0`) over stdin/stdout.
//! API keys never enter this process; reasoning requests leave over stdout as
//! `model_request` messages and return as `model_response` / `model_error`.
//!
//! Safety guarantees:
//! - On stdin EOF, parent-process exit, `cancel`, or `shutdown`, held keys and
//!   mouse buttons are released immediately via `emergency_release_all_inputs`.
//! - `cancel` runs directly on the stdin reader thread so it works even if an
//!   async task, Python, or Gemini is stalled.
//! - Consequential actions require explicit confirmation through the Python
//!   `ConfirmationBroker` (deny-by-default on timeout or error).
//! - Password fields are redacted from UI snapshots before leaving Rust.

mod protocol;

use anyhow::Result;
use buadive_agent::{
    run_sandbox_window_process, AgentHarness, ToolExecutor,
};
use buadive_core::{
    AppConfig, ProviderKind, ReasoningEffort, SteerEvent, SteerSignal, SteeringHub, TraceStore,
};
use buadive_cursor::{
    capture_cv_frame, emergency_release_all_inputs, held_inputs_count, set_accent_hex, AppCatalog,
    CursorAnimator, LumaFrame,
};
use buadive_providers::{
    command_for_provider, login_command_for_provider, login_info, resolve_executable,
    BoxFuture, BridgeBackend, BridgeError, BridgeTurnRequest, BridgeTurnResponse,
    ProviderEngine,
};
use buadive_uia::{UiNode, UiSnapshot, UiaEngine};
use buadive_voice::{classify_speech_signal, IncrementalWordSteerer};
use parking_lot::Mutex;
use protocol::{RpcMessage, RpcRequest, PROTOCOL_VERSION};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{self, BufRead, Write};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::oneshot;

const ENGINE_VERSION: &str = env!("CARGO_PKG_VERSION");

/// Thread-safe JSON-RPC line writer on stdout. All logs go strictly to stderr.
#[derive(Clone)]
struct StdoutWriter {
    lock: Arc<Mutex<io::Stdout>>,
}

impl StdoutWriter {
    fn new() -> Self {
        Self {
            lock: Arc::new(Mutex::new(io::stdout())),
        }
    }

    fn send(&self, msg: &RpcMessage) {
        let line = msg.to_json_line();
        let mut out = self.lock.lock();
        let _ = writeln!(out, "{line}");
        let _ = out.flush();
    }
}

/// Pending `model_request` and `confirmation_request` waiters resolved by stdin commands.
struct PendingRequests {
    model: Mutex<HashMap<String, oneshot::Sender<Result<BridgeTurnResponse, BridgeError>>>>,
    confirm: Mutex<HashMap<String, oneshot::Sender<bool>>>,
}

impl PendingRequests {
    fn new() -> Self {
        Self {
            model: Mutex::new(HashMap::new()),
            confirm: Mutex::new(HashMap::new()),
        }
    }

    fn cancel_all(&self) {
        for (_id, tx) in self.model.lock().drain() {
            let _ = tx.send(Err(BridgeError::cancelled()));
        }
        for (_id, tx) in self.confirm.lock().drain() {
            let _ = tx.send(false);
        }
    }

    fn resolve_model(&self, request_id: &str, result: Result<BridgeTurnResponse, BridgeError>) -> bool {
        if let Some(tx) = self.model.lock().remove(request_id) {
            tx.send(result).is_ok()
        } else {
            false
        }
    }

    fn resolve_confirm(&self, request_id: &str, approved: bool) -> bool {
        if let Some(tx) = self.confirm.lock().remove(request_id) {
            tx.send(approved).is_ok()
        } else {
            false
        }
    }
}

/// BridgeBackend that emits `model_request` over stdout and awaits `model_response` on stdin.
struct JsonRpcBridge {
    writer: StdoutWriter,
    pending: Arc<PendingRequests>,
    hub: SteeringHub,
}

impl BridgeBackend for JsonRpcBridge {
    fn call_turn(
        &self,
        req: BridgeTurnRequest,
    ) -> BoxFuture<'_, Result<BridgeTurnResponse, BridgeError>> {
        let writer = self.writer.clone();
        let pending = Arc::clone(&self.pending);
        let hub = self.hub.clone();
        Box::pin(async move {
            if hub.is_cancelled() {
                return Err(BridgeError::cancelled());
            }
            let (tx, rx) = oneshot::channel();
            let req_id = req.request_id.clone();
            let task_id = req.task_id.clone();
            pending.model.lock().insert(req_id.clone(), tx);

            let payload = serde_json::to_value(&req)
                .map_err(|e| BridgeError::unavailable(format!("Failed to encode model request: {e}")))?;
            writer.send(&RpcMessage::event("model_request", task_id, payload));

            tokio::select! {
                biased;
                _ = hub.cancelled() => {
                    pending.model.lock().remove(&req_id);
                    Err(BridgeError::cancelled())
                }
                res = tokio::time::timeout(Duration::from_secs(90), rx) => {
                    match res {
                        Ok(Ok(reply)) => reply,
                        Ok(Err(_)) => Err(BridgeError::cancelled()),
                        Err(_) => {
                            pending.model.lock().remove(&req_id);
                            Err(BridgeError::remote("model_timeout", "Timed out waiting for Gemini bridge response.", true))
                        }
                    }
                }
            }
        })
    }

    fn cancel_task(&self, _task_id: &str) {
        self.pending.cancel_all();
    }
}

/// Redact password/secret input values from UI nodes before sending over JSON-RPC.
fn is_password_node(node: &UiNode) -> bool {
    let role = node.role.to_ascii_lowercase();
    if role.contains("password") || role.contains("securetext") {
        return true;
    }
    let name = node.name.to_ascii_lowercase();
    [
        "password",
        "passcode",
        "passphrase",
        "pin code",
        "security code",
        "one-time code",
        "verification code",
        "api key",
        "secret key",
        "access token",
        "private key",
        "cvv",
        "cvc",
    ]
    .iter()
    .any(|kw| name.contains(kw))
}

fn redact_snapshot_in_place(snap: &mut UiSnapshot) {
    for node in &mut snap.nodes {
        if is_password_node(node) {
            if let Some(ref mut val) = node.value {
                if !val.is_empty() {
                    *val = "[REDACTED]".to_string();
                }
            }
        }
    }
}

fn snapshot_to_json(snap: &UiSnapshot, max_nodes: usize) -> Value {
    let mut redacted = snap.clone();
    redact_snapshot_in_place(&mut redacted);
    let nodes: Vec<Value> = redacted
        .nodes
        .iter()
        .take(max_nodes.max(1))
        .map(|n| {
            json!({
                "id": n.id,
                "role": n.role,
                "name": n.name,
                "value": n.value,
                "rect": {
                    "x": n.rect.left,
                    "y": n.rect.top,
                    "w": n.rect.width(),
                    "h": n.rect.height(),
                },
                "focused": n.has_focus,
                "enabled": n.is_enabled,
            })
        })
        .collect();
    json!({
        "window": {
            "hwnd": redacted.window.hwnd,
            "title": redacted.window.title,
            "process": redacted.window.process_name,
            "class": redacted.window.class_name,
            "rect": {
                "x": redacted.window.rect.left,
                "y": redacted.window.rect.top,
                "w": redacted.window.rect.width(),
                "h": redacted.window.rect.height(),
            }
        },
        "total_nodes": redacted.nodes.len(),
        "returned_nodes": nodes.len(),
        "compact_text": redacted.to_compact_prompt(max_nodes.max(1)),
        "capture_ms": redacted.captured_ms,
        "nodes": nodes,
    })
}

struct Telemetry {
    requests: AtomicU64,
    errors: AtomicU64,
    cancellations: AtomicU64,
    uia_snapshots: AtomicU64,
    last_uia_us: AtomicU64,
    diffs: AtomicU64,
    last_diff_us: AtomicU64,
    local_routes: AtomicU64,
    confirmations_requested: AtomicU64,
    confirmations_denied: AtomicU64,
}

impl Default for Telemetry {
    fn default() -> Self {
        Self {
            requests: AtomicU64::new(0),
            errors: AtomicU64::new(0),
            cancellations: AtomicU64::new(0),
            uia_snapshots: AtomicU64::new(0),
            last_uia_us: AtomicU64::new(0),
            diffs: AtomicU64::new(0),
            last_diff_us: AtomicU64::new(0),
            local_routes: AtomicU64::new(0),
            confirmations_requested: AtomicU64::new(0),
            confirmations_denied: AtomicU64::new(0),
        }
    }
}

impl Telemetry {
    fn snapshot(&self, uptime_ms: u64, providers: &ProviderEngine) -> Value {
        json!({
            "uptime_ms": uptime_ms,
            "requests": self.requests.load(Ordering::Relaxed),
            "errors": self.errors.load(Ordering::Relaxed),
            "cancellations": self.cancellations.load(Ordering::Relaxed),
            "uia_snapshots": self.uia_snapshots.load(Ordering::Relaxed),
            "last_uia_us": self.last_uia_us.load(Ordering::Relaxed),
            "diffs": self.diffs.load(Ordering::Relaxed),
            "last_diff_us": self.last_diff_us.load(Ordering::Relaxed),
            "local_routes": self.local_routes.load(Ordering::Relaxed),
            "confirmations_requested": self.confirmations_requested.load(Ordering::Relaxed),
            "confirmations_denied": self.confirmations_denied.load(Ordering::Relaxed),
            "model_calls": providers.model_calls(),
            "images_sent": providers.images_sent(),
            "held_inputs": held_inputs_count(),
        })
    }
}

struct EngineState {
    started: Instant,
    writer: StdoutWriter,
    hub: SteeringHub,
    traces: TraceStore,
    providers: ProviderEngine,
    uia: UiaEngine,
    apps: AppCatalog,
    pending: Arc<PendingRequests>,
    telemetry: Arc<Telemetry>,
    steerer: Mutex<IncrementalWordSteerer>,
    last_cv_frame: Mutex<Option<LumaFrame>>,
    active_task_id: Mutex<Option<String>>,
    active_provider: Mutex<ProviderKind>,
    task_running: Arc<AtomicBool>,
    shutting_down: Arc<AtomicBool>,
    overlay: Mutex<Option<CursorAnimator>>,
}

impl EngineState {
    fn new(writer: StdoutWriter) -> Result<Arc<Self>> {
        let hub = SteeringHub::new();
        let traces = TraceStore::new_persistent();
        let pending = Arc::new(PendingRequests::new());
        let telemetry = Arc::new(Telemetry::default());
        let bridge = Arc::new(JsonRpcBridge {
            writer: writer.clone(),
            pending: Arc::clone(&pending),
            hub: hub.clone(),
        });
        let providers = ProviderEngine::new().with_bridge(bridge);
        let uia = UiaEngine::start()?;
        let apps = AppCatalog::new_indexed();

        Ok(Arc::new(Self {
            started: Instant::now(),
            writer,
            hub,
            traces,
            providers,
            uia,
            apps,
            pending,
            telemetry,
            steerer: Mutex::new(IncrementalWordSteerer::new(3)),
            last_cv_frame: Mutex::new(None),
            active_task_id: Mutex::new(None),
            active_provider: Mutex::new(ProviderKind::GeminiByok),
            task_running: Arc::new(AtomicBool::new(false)),
            shutting_down: Arc::new(AtomicBool::new(false)),
            overlay: Mutex::new(None),
        }))
    }

    fn build_harness(&self, task_id: String, show_overlay: bool) -> AgentHarness {
        let cursor = if show_overlay {
            let mut slot = self.overlay.lock();
            if slot.is_none() {
                if let Ok(anim) = CursorAnimator::start(self.hub.clone(), true) {
                    *slot = Some(anim);
                }
            }
            slot.clone()
        } else {
            None
        };

        let executor = ToolExecutor::new(self.uia.clone(), cursor, self.apps.clone());
        let writer = self.writer.clone();
        let pending = Arc::clone(&self.pending);
        let telemetry = Arc::clone(&self.telemetry);
        let hub = self.hub.clone();

        AgentHarness::new(
            self.providers.clone(),
            executor,
            self.traces.clone(),
            self.hub.clone(),
        )
        .with_confirm_handler(move |title, target, reason| {
            if hub.is_cancelled() {
                return false;
            }
            telemetry.confirmations_requested.fetch_add(1, Ordering::Relaxed);
            let req_id = format!("cfm-{}", uuid::Uuid::new_v4().simple());
            let (tx, rx) = oneshot::channel();
            pending.confirm.lock().insert(req_id.clone(), tx);
            writer.send(&RpcMessage::event(
                "confirmation_request",
                task_id.clone(),
                json!({
                    "request_id": req_id,
                    "title": title,
                    "target": target,
                    "reason": reason,
                }),
            ));
            let approved = rx
                .blocking_recv_timeout_compat(Duration::from_secs(60))
                .unwrap_or(false);
            if !approved {
                telemetry.confirmations_denied.fetch_add(1, Ordering::Relaxed);
                pending.confirm.lock().remove(&req_id);
            }
            approved
        })
    }

    fn emergency_cancel(&self, rt: &tokio::runtime::Handle, reason: &str) {
        self.telemetry.cancellations.fetch_add(1, Ordering::Relaxed);
        self.providers.set_control_flags(false, true);
        self.hub.set_paused(false);
        self.hub.request_cancel();
        let _ = emergency_release_all_inputs();
        self.pending.cancel_all();
        if let Some(anim) = self.overlay.lock().as_ref() {
            anim.hide();
        }
        let active_provider = self.active_provider.lock().clone();
        let providers = self.providers.clone();
        rt.spawn(async move {
            providers.cancel_inflight(&active_provider).await;
        });
        let tid = self.active_task_id.lock().clone().unwrap_or_default();
        self.writer.send(&RpcMessage::event(
            "progress",
            tid,
            json!({
                "state": "cancelled",
                "paused": false,
                "message": reason,
                "model_calls": self.providers.model_calls(),
            }),
        ));
    }

    fn shutdown_overlay(&self) {
        if let Some(anim) = self.overlay.lock().take() {
            anim.shutdown();
        }
    }
}

/// Helper to block on a tokio `oneshot::Receiver` with a timeout inside the
/// synchronous `confirm_handler` callback (runs on `AgentHarness` worker/blocking context).
trait OneshotBlockingTimeout<T> {
    fn blocking_recv_timeout_compat(self, timeout: Duration) -> Option<T>;
}

impl<T> OneshotBlockingTimeout<T> for oneshot::Receiver<T> {
    fn blocking_recv_timeout_compat(mut self, timeout: Duration) -> Option<T> {
        let deadline = Instant::now() + timeout;
        loop {
            match self.try_recv() {
                Ok(v) => return Some(v),
                Err(oneshot::error::TryRecvError::Closed) => return None,
                Err(oneshot::error::TryRecvError::Empty) => {
                    if Instant::now() >= deadline {
                        return None;
                    }
                    std::thread::sleep(Duration::from_millis(20));
                }
            }
        }
    }
}

fn current_dpi_scale_pct() -> u32 {
    #[cfg(windows)]
    unsafe {
        let dpi = windows::Win32::UI::HiDpi::GetDpiForSystem();
        if dpi > 0 {
            return ((dpi as f64 / 96.0) * 100.0).round() as u32;
        }
    }
    100
}

fn spawn_parent_watchdog(parent_pid: u32, state: Arc<EngineState>) {
    #[cfg(windows)]
    std::thread::Builder::new()
        .name("aura-parent-watch".into())
        .spawn(move || {
            use windows::Win32::Foundation::CloseHandle;
            use windows::Win32::System::Threading::{
                OpenProcess, WaitForSingleObject, INFINITE, PROCESS_SYNCHRONIZE,
            };
            unsafe {
                if let Ok(handle) = OpenProcess(PROCESS_SYNCHRONIZE, false, parent_pid) {
                    let _ = WaitForSingleObject(handle, INFINITE);
                    let _ = CloseHandle(handle);
                    if !state.shutting_down.load(Ordering::Relaxed) {
                        eprintln!("[aura-engine] parent PID {parent_pid} exited; releasing inputs and exiting");
                        state.hub.request_cancel();
                        let _ = emergency_release_all_inputs();
                        state.pending.cancel_all();
                        state.shutdown_overlay();
                        std::process::exit(0);
                    }
                }
            }
        })
        .ok();
    #[cfg(not(windows))]
    let _ = (parent_pid, state);
}

fn handle_request(state: Arc<EngineState>, rt: &tokio::runtime::Handle, req: RpcRequest) {
    state.telemetry.requests.fetch_add(1, Ordering::Relaxed);
    if !req.protocol.is_empty() && req.protocol != PROTOCOL_VERSION {
        state.telemetry.errors.fetch_add(1, Ordering::Relaxed);
        state.writer.send(&RpcMessage::response_err(
            req.id,
            req.task_id,
            "protocol_mismatch",
            format!("Expected {PROTOCOL_VERSION}, got {}", req.protocol),
            false,
        ));
        return;
    }

    match req.method.as_str() {
        "ping" | "health" => {
            let uptime_ms = state.started.elapsed().as_millis() as u64;
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({
                    "engine": "aura-engine (BUADive Rust)",
                    "version": ENGINE_VERSION,
                    "protocol": PROTOCOL_VERSION,
                    "pid": std::process::id(),
                    "dpi_scale_pct": current_dpi_scale_pct(),
                    "task_running": state.task_running.load(Ordering::Relaxed),
                    "active_task_id": state.active_task_id.lock().clone(),
                    "telemetry": state.telemetry.snapshot(uptime_ms, &state.providers),
                }),
            ));
        }

        // Fast-path: cancel executes synchronously on the stdin reader thread!
        "cancel" => {
            let reason = req.params["reason"].as_str().unwrap_or("Stopped by user.");
            state.emergency_cancel(rt, reason);
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"cancelled": true, "paused": false, "held_inputs": held_inputs_count()}),
            ));
        }

        "pause" => {
            state.providers.set_paused(true);
            state.hub.set_paused(true);
            state.hub.request_takeover();
            let _ = emergency_release_all_inputs();
            let tid = state.active_task_id.lock().clone().unwrap_or_default();
            state.writer.send(&RpcMessage::event(
                "progress",
                tid,
                json!({
                    "state": "paused",
                    "paused": true,
                    "message": "Paused — click Resume to continue or Stop to cancel.",
                    "model_calls": state.providers.model_calls(),
                }),
            ));
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"paused": true}),
            ));
        }

        "resume" => {
            state.providers.set_paused(false);
            state.hub.set_paused(false);
            state.hub.resume_takeover();
            let tid = state.active_task_id.lock().clone().unwrap_or_default();
            state.writer.send(&RpcMessage::event(
                "progress",
                tid,
                json!({
                    "state": "running",
                    "paused": false,
                    "message": "Resumed.",
                    "model_calls": state.providers.model_calls(),
                }),
            ));
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"paused": false}),
            ));
        }

        "approve" => {
            let rid = req.params["request_id"].as_str().unwrap_or("");
            let resolved = state.pending.resolve_confirm(rid, true);
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"resolved": resolved, "approved": true}),
            ));
        }

        "deny" => {
            let rid = req.params["request_id"].as_str().unwrap_or("");
            let resolved = state.pending.resolve_confirm(rid, false);
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"resolved": resolved, "approved": false}),
            ));
        }

        "model_response" => {
            let rid = req.params["request_id"].as_str().unwrap_or("");
            let reply = BridgeTurnResponse {
                raw_text: req.params["raw_text"].as_str().unwrap_or("").to_string(),
                thoughts: req.params["thoughts"].as_str().unwrap_or("").to_string(),
                model_used: req.params["model_used"].as_str().unwrap_or("").to_string(),
                elapsed_ms: req.params["elapsed_ms"].as_u64().unwrap_or(0),
                quota_exhausted: req.params["quota_exhausted"].as_bool().unwrap_or(false),
                retry_after_s: req.params["retry_after_s"].as_u64(),
            };
            let resolved = state.pending.resolve_model(rid, Ok(reply));
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"resolved": resolved}),
            ));
        }

        "model_error" => {
            let rid = req.params["request_id"].as_str().unwrap_or("");
            let code = req.params["code"].as_str().unwrap_or("model_error");
            let message = req.params["message"].as_str().unwrap_or("Model call failed.");
            let retryable = req.params["retryable"].as_bool().unwrap_or(false);
            let retry_after_s = req.params["retry_after_s"].as_u64();
            let err = if code == "quota_exhausted" || code == "rate_limited" {
                BridgeError::quota(message, retry_after_s)
            } else {
                BridgeError::remote(code, message, retryable)
            };
            let resolved = state.pending.resolve_model(rid, Err(err));
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"resolved": resolved}),
            ));
        }

        "steer" => {
            let text = req.params["text"].as_str().unwrap_or("").trim().to_string();
            let is_final = req.params["is_final"].as_bool().unwrap_or(true);
            let source = req.params["source"].as_str().unwrap_or("text");
            let words = text.split_whitespace().count();
            let signal = classify_speech_signal(&text);

            // Free-tier discipline: partial speech goes strictly to local stop/hold/router
            // and never triggers a Gemini call.
            if signal == SteerSignal::Stop {
                state.emergency_cancel(rt, "Stopped by voice/text steer.");
                state.writer.send(&RpcMessage::response_ok(
                    req.id,
                    req.task_id,
                    json!({"signal": "stop", "forwarded_to_model": false}),
                ));
                return;
            }
            if signal == SteerSignal::Hold {
                state.providers.set_paused(true);
                state.hub.set_paused(true);
                state.hub.request_takeover();
                let _ = emergency_release_all_inputs();
                state.writer.send(&RpcMessage::response_ok(
                    req.id,
                    req.task_id,
                    json!({"signal": "hold", "paused": true, "forwarded_to_model": false}),
                ));
                return;
            }
            if !is_final {
                let (dec, sig) = state.steerer.lock().on_partial_adaptive(&text, true);
                state.writer.send(&RpcMessage::response_ok(
                    req.id,
                    req.task_id,
                    json!({
                        "signal": format!("{sig:?}").to_ascii_lowercase(),
                        "decision": format!("{dec:?}"),
                        "forwarded_to_model": false,
                    }),
                ));
                return;
            }

            let ev = if source == "voice" {
                SteerEvent::voice_final(&text, words).with_signal(signal)
            } else {
                SteerEvent::text_final(&text, words).with_signal(signal)
            };
            state.hub.send(ev);
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({
                    "signal": format!("{signal:?}").to_ascii_lowercase(),
                    "forwarded_to_model": true,
                }),
            ));
        }

        "local_route" => {
            state.telemetry.local_routes.fetch_add(1, Ordering::Relaxed);
            let t0 = Instant::now();
            let text = req.params["text"].as_str().unwrap_or("");
            let signal = classify_speech_signal(text);
            let direct = buadive_voice::audience::direct_request(text);
            let elapsed_us = t0.elapsed().as_micros() as u64;
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({
                    "signal": format!("{signal:?}").to_ascii_lowercase(),
                    "handled_locally": direct || matches!(signal, SteerSignal::Stop | SteerSignal::Hold | SteerSignal::DirectLocal),
                    "direct_request": direct,
                    "elapsed_us": elapsed_us,
                    "model_calls": 0,
                }),
            ));
        }

        "uia_dump" => {
            let max_nodes = req.params["max_nodes"].as_u64().unwrap_or(60) as usize;
            let state_c = Arc::clone(&state);
            rt.spawn(async move {
                let t0 = Instant::now();
                match state_c.uia.snapshot_foreground(max_nodes).await {
                    Ok(snap) => {
                        let us = t0.elapsed().as_micros() as u64;
                        state_c.telemetry.uia_snapshots.fetch_add(1, Ordering::Relaxed);
                        state_c.telemetry.last_uia_us.store(us, Ordering::Relaxed);
                        let mut data = snapshot_to_json(&snap, max_nodes);
                        data["elapsed_us"] = json!(us);
                        state_c.writer.send(&RpcMessage::response_ok(req.id, req.task_id, data));
                    }
                    Err(e) => {
                        state_c.telemetry.errors.fetch_add(1, Ordering::Relaxed);
                        state_c.writer.send(&RpcMessage::response_err(
                            req.id,
                            req.task_id,
                            "uia_failed",
                            format!("{e:#}"),
                            true,
                        ));
                    }
                }
            });
        }

        "list_windows" => {
            let state_c = Arc::clone(&state);
            rt.spawn(async move {
                match state_c.uia.list_windows().await {
                    Ok(windows) => {
                        let list: Vec<Value> = windows
                            .into_iter()
                            .map(|w| {
                                json!({
                                    "hwnd": w.hwnd,
                                    "title": w.title,
                                    "process": w.process_name,
                                    "class": w.class_name,
                                    "rect": {"x": w.rect.left, "y": w.rect.top, "w": w.rect.width(), "h": w.rect.height()},
                                })
                            })
                            .collect();
                        state_c.writer.send(&RpcMessage::response_ok(
                            req.id,
                            req.task_id,
                            json!({"windows": list}),
                        ));
                    }
                    Err(e) => {
                        state_c.telemetry.errors.fetch_add(1, Ordering::Relaxed);
                        state_c.writer.send(&RpcMessage::response_err(
                            req.id,
                            req.task_id,
                            "list_windows_failed",
                            format!("{e:#}"),
                            true,
                        ));
                    }
                }
            });
        }

        "capture_diff" => {
            let t0 = Instant::now();
            match capture_cv_frame(None) {
                Ok(frame) => {
                    let prev = state.last_cv_frame.lock().replace(frame.clone());
                    let us = t0.elapsed().as_micros() as u64;
                    state.telemetry.diffs.fetch_add(1, Ordering::Relaxed);
                    state.telemetry.last_diff_us.store(us, Ordering::Relaxed);
                    let delta = prev.as_ref().map(|p| frame.diff(p));
                    state.writer.send(&RpcMessage::response_ok(
                        req.id,
                        req.task_id,
                        json!({
                            "hwnd": frame.hwnd,
                            "elapsed_us": us,
                            "has_previous": prev.is_some(),
                            "changed_tiles": delta.map_or(0, |d| d.changed_tiles),
                            "dirty_mask": delta.map_or(0u64, |d| d.dirty_mask),
                            "global_mad": delta.map_or(0.0, |d| d.global_mad),
                            "edge_mad": delta.map_or(0.0, |d| d.edge_mad),
                            "is_visual_change": delta.is_some_and(|d| d.is_visual_change()),
                            "is_settled": delta.is_none_or(|d| d.is_settled()),
                        }),
                    ));
                }
                Err(e) => {
                    state.telemetry.errors.fetch_add(1, Ordering::Relaxed);
                    state.writer.send(&RpcMessage::response_err(
                        req.id,
                        req.task_id,
                        "capture_diff_failed",
                        format!("{e:#}"),
                        true,
                    ));
                }
            }
        }

        "set_theme" => {
            let color = req.params["color"].as_str().unwrap_or("");
            let applied = set_accent_hex(color);
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"applied": applied, "color": color}),
            ));
        }

        "probe_providers" => {
            let check_login = req.params["check_login"].as_bool().unwrap_or(true);
            let state_c = Arc::clone(&state);
            rt.spawn(async move {
                let mut results = Vec::new();
                for kind in [
                    ProviderKind::Antigravity,
                    ProviderKind::Claude,
                    ProviderKind::Codex,
                ] {
                    let cmd = command_for_provider(&kind);
                    let path = resolve_executable(cmd);
                    let installed = path.is_some();
                    let signed_in = if check_login {
                        if let Some(ref exe) = path {
                            login_info(&kind, exe, None).await.map(|v| v.0)
                        } else {
                            None
                        }
                    } else {
                        None
                    };
                    results.push(json!({
                        "id": kind.id(),
                        "label": kind.display_name(),
                        "command": cmd,
                        "installed": installed,
                        "path": path.map(|p| p.to_string_lossy().into_owned()),
                        "signed_in": signed_in,
                        "login_command": login_command_for_provider(&kind),
                    }));
                }
                state_c.writer.send(&RpcMessage::response_ok(
                    req.id,
                    req.task_id,
                    json!({"providers": results}),
                ));
            });
        }

        "start_task" => {
            if state.task_running.swap(true, Ordering::SeqCst) {
                state.writer.send(&RpcMessage::response_err(
                    req.id,
                    req.task_id,
                    "busy",
                    "Another task is already running. Steer or cancel it first.",
                    false,
                ));
                return;
            }
            let goal = req.params["goal"].as_str().unwrap_or("").trim().to_string();
            if goal.is_empty() {
                state.task_running.store(false, Ordering::SeqCst);
                state.writer.send(&RpcMessage::response_err(
                    req.id,
                    req.task_id,
                    "invalid_goal",
                    "Task goal must not be empty.",
                    false,
                ));
                return;
            }
            let max_turns = req.params["max_turns"].as_u64().unwrap_or(12).clamp(1, 30);
            let show_overlay = req.params["show_overlay"].as_bool().unwrap_or(false);
            let pinned_hwnd = req.params["pinned_hwnd"].as_i64().map(|v| v as isize);
            let provider_mode = req.params["provider_mode"]
                .as_str()
                .unwrap_or("aura_gemini")
                .to_ascii_lowercase();
            let coding_agent = req.params["coding_agent"]
                .as_str()
                .unwrap_or("antigravity")
                .to_ascii_lowercase();
            let effort_str = req.params["reasoning_effort"]
                .as_str()
                .unwrap_or("none")
                .to_ascii_lowercase();
            if let Some(color) = req.params["theme_color"].as_str() {
                set_accent_hex(color);
            }
            let provider_kind = if provider_mode == "coding_agent" {
                match coding_agent.as_str() {
                    "claude" | "claude-code" => ProviderKind::Claude,
                    "codex" => ProviderKind::Codex,
                    _ => ProviderKind::Antigravity,
                }
            } else {
                ProviderKind::GeminiByok
            };
            let effort = match effort_str.as_str() {
                "low" => ReasoningEffort::Low,
                "medium" => ReasoningEffort::Medium,
                "high" => ReasoningEffort::High,
                _ => ReasoningEffort::None,
            };
            let model_hint = req.params["model"].as_str().unwrap_or("").trim().to_string();
            let model_name = if model_hint.is_empty() {
                if provider_mode == "coding_agent" {
                    String::new()
                } else {
                    "gemini".to_string()
                }
            } else {
                model_hint
            };
            let task_id = if req.task_id.is_empty() {
                format!("task-{}", uuid::Uuid::new_v4().simple())
            } else {
                req.task_id.clone()
            };

            *state.active_task_id.lock() = Some(task_id.clone());
            *state.active_provider.lock() = provider_kind.clone();
            state.providers.set_control_flags(false, false);
            state.providers.reset_call_counters();
            state.providers.set_active_task_id(&task_id);
            state.providers.set_max_turns_per_task(max_turns);

            // Acknowledge start immediately so Python stays responsive.
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                task_id.clone(),
                json!({
                    "started": true,
                    "task_id": task_id,
                    "max_turns": max_turns,
                    "provider_mode": provider_mode,
                    "provider": provider_kind.id(),
                }),
            ));

            let state_c = Arc::clone(&state);
            rt.spawn(async move {
                let mut cfg = AppConfig::load();
                cfg.provider = provider_kind.clone();
                cfg.model = model_name;
                cfg.reasoning_effort = effort;
                cfg.max_steps = max_turns as usize;
                cfg.local_reflex_enabled = false;
                cfg.realtime_mode = true;
                cfg.cli_isolation = true;
                cfg.speculative_thought_nav = true;
                cfg.cursor_glide_ms = 0;
                cfg.animate_cursor = show_overlay;

                let harness = state_c.build_harness(task_id.clone(), show_overlay);
                // Stream live BUADive step progress to A.U.R.A.'s floating always-on-top overlay.
                let mut trace_rx = state_c.traces.subscribe();
                let fwd_writer = state_c.writer.clone();
                let fwd_tid = task_id.clone();
                let fwd_providers = state_c.providers.clone();
                let fwd_hub = state_c.hub.clone();
                let fwd_task = tokio::spawn(async move {
                    while let Ok((_run_id, ev)) = trace_rx.recv().await {
                        if fwd_hub.is_cancelled() {
                            break;
                        }
                        let title = ev.title.trim();
                        if title.is_empty() {
                            continue;
                        }
                        let paused = fwd_hub.is_paused();
                        fwd_writer.send(&RpcMessage::event(
                            "progress",
                            fwd_tid.clone(),
                            json!({
                                "state": if paused { "paused" } else { "running" },
                                "paused": paused,
                                "step": ev.step,
                                "message": title,
                                "model_calls": fwd_providers.model_calls(),
                            }),
                        ));
                    }
                });

                state_c.writer.send(&RpcMessage::event(
                    "progress",
                    task_id.clone(),
                    json!({
                        "state": "running",
                        "paused": false,
                        "step": 0,
                        "message": "Starting task",
                        "goal": goal,
                        "model_calls": 0,
                    }),
                ));

                let started = Instant::now();
                let res = harness.run_task(&goal, cfg, pinned_hwnd).await;
                fwd_task.abort();
                let elapsed_ms = started.elapsed().as_millis() as u64;
                let model_calls = state_c.providers.model_calls();
                let images_sent = state_c.providers.images_sent();
                let was_cancelled = state_c.hub.is_cancelled();
                let _ = emergency_release_all_inputs();
                state_c.task_running.store(false, Ordering::SeqCst);
                *state_c.active_task_id.lock() = None;
                state_c.providers.set_active_task_id("");
                state_c.providers.set_paused(false);

                match res {
                    Ok(outcome) => {
                        state_c.writer.send(&RpcMessage::event(
                            "result",
                            task_id,
                            json!({
                                "ok": outcome.success && !was_cancelled,
                                "summary": if was_cancelled { "Stopped by user.".to_string() } else { outcome.summary },
                                "elapsed_ms": elapsed_ms,
                                "model_calls": model_calls,
                                "images_sent": images_sent,
                                "cancelled": was_cancelled,
                            }),
                        ));
                    }
                    Err(e) => {
                        state_c.telemetry.errors.fetch_add(1, Ordering::Relaxed);
                        state_c.writer.send(&RpcMessage::event(
                            "error",
                            task_id,
                            json!({
                                "code": if state_c.hub.is_cancelled() { "cancelled" } else { "task_failed" },
                                "message": format!("{e:#}"),
                                "elapsed_ms": elapsed_ms,
                                "model_calls": model_calls,
                                "images_sent": images_sent,
                            }),
                        ));
                    }
                }
            });
        }

        "query_state" => {
            let uptime_ms = state.started.elapsed().as_millis() as u64;
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({
                    "task_running": state.task_running.load(Ordering::Relaxed),
                    "active_task_id": state.active_task_id.lock().clone(),
                    "cancelled": state.hub.is_cancelled(),
                    "held": state.hub.is_paused(),
                    "model_calls": state.providers.model_calls(),
                    "images_sent": state.providers.images_sent(),
                    "held_inputs": held_inputs_count(),
                    "recent_runs": state.traces.runs().len(),
                    "telemetry": state.telemetry.snapshot(uptime_ms, &state.providers),
                }),
            ));
        }

        "clear_history" => {
            let cleared = state.traces.clear().is_ok();
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"cleared": cleared}),
            ));
        }

        "shutdown" => {
            state.shutting_down.store(true, Ordering::Relaxed);
            state.emergency_cancel(rt, "Engine shutting down.");
            state.shutdown_overlay();
            state.writer.send(&RpcMessage::response_ok(
                req.id,
                req.task_id,
                json!({"shutdown": true}),
            ));
            std::process::exit(0);
        }

        other => {
            state.telemetry.errors.fetch_add(1, Ordering::Relaxed);
            state.writer.send(&RpcMessage::response_err(
                req.id,
                req.task_id,
                "unknown_method",
                format!("Unknown method: {other}"),
                false,
            ));
        }
    }
}

fn main() -> Result<()> {
    // All tracing goes strictly to stderr so stdout carries pure JSON-RPC lines.
    tracing_subscriber::fmt()
        .with_writer(io::stderr)
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "warn".into()),
        )
        .init();

    #[cfg(windows)]
    unsafe {
        let _ = windows::Win32::UI::HiDpi::SetProcessDpiAwarenessContext(
            windows::Win32::UI::HiDpi::DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
        );
    }

    let args: Vec<String> = std::env::args().collect();
    if let Some(cmd) = args.get(1).map(String::as_str) {
        match cmd {
            "uia-helper" => {
                let rt = tokio::runtime::Builder::new_current_thread().enable_all().build()?;
                return rt.block_on(buadive_uia::run_uia_helper_stdio());
            }
            "sandbox-window" => {
                let state_path = args
                    .get(2)
                    .map(std::path::PathBuf::from)
                    .unwrap_or_else(|| std::env::temp_dir().join("aura-sandbox-state.json"));
                return run_sandbox_window_process(&state_path);
            }
            "uia-dump" => {
                let rt = tokio::runtime::Builder::new_current_thread().enable_all().build()?;
                let uia = UiaEngine::start()?;
                let snap = rt.block_on(uia.snapshot_foreground(60))?;
                println!("{}", serde_json::to_string_pretty(&snapshot_to_json(&snap, 60))?);
                return Ok(());
            }
            "--version" | "-V" => {
                println!("aura-engine {ENGINE_VERSION} ({PROTOCOL_VERSION})");
                return Ok(());
            }
            _ => {}
        }
    }

    // Optional --parent-pid <pid> for automatic orphan cleanup on Windows.
    let mut parent_pid: Option<u32> = None;
    let mut i = 1;
    while i < args.len() {
        if args[i] == "--parent-pid" {
            if let Some(val) = args.get(i + 1).and_then(|v| v.parse::<u32>().ok()) {
                parent_pid = Some(val);
            }
            i += 2;
        } else {
            i += 1;
        }
    }

    let rt = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()?;
    let writer = StdoutWriter::new();
    let state = EngineState::new(writer.clone())?;

    if let Some(pid) = parent_pid {
        spawn_parent_watchdog(pid, Arc::clone(&state));
    }

    writer.send(&RpcMessage::event(
        "ready",
        "",
        json!({
            "engine": "aura-engine",
            "version": ENGINE_VERSION,
            "protocol": PROTOCOL_VERSION,
            "pid": std::process::id(),
            "dpi_scale_pct": current_dpi_scale_pct(),
        }),
    ));

    let stdin = io::stdin();
    for line in stdin.lock().lines() {
        let Ok(raw) = line else {
            break;
        };
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            continue;
        }
        match serde_json::from_str::<RpcRequest>(trimmed) {
            Ok(req) => handle_request(Arc::clone(&state), rt.handle(), req),
            Err(e) => {
                state.telemetry.errors.fetch_add(1, Ordering::Relaxed);
                writer.send(&RpcMessage::response_err(
                    String::new(),
                    String::new(),
                    "invalid_json",
                    format!("Malformed JSON-RPC request: {e}"),
                    false,
                ));
            }
        }
    }

    // Stdin closed (parent exited or crashed): release all held inputs and exit cleanly!
    state.shutting_down.store(true, Ordering::Relaxed);
    let _ = emergency_release_all_inputs();
    state.pending.cancel_all();
    state.shutdown_overlay();
    Ok(())
}
