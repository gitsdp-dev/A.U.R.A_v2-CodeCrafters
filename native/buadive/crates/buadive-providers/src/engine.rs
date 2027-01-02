//! Hybrid ProviderEngine for A.U.R.A. Screen Control.
//!
//! Supports the three provider modes requested by A.U.R.A.:
//! 1. Coding Agent CLIs (`Antigravity` via ACP, `Claude` via stream-json, `Codex` via app-server)
//!    using BUADive's real `byos/` transports.
//! 2. A.U.R.A.'s Gemini API key (via JSON-RPC `BridgeBackend` — key never enters Rust).
//! 3. Dedicated Screen-Control Gemini API key (via JSON-RPC `BridgeBackend` — key never enters Rust).
//!
//! Free-tier discipline: readiness probes, background pre-warm, and model-based
//! pre-compaction remain disabled so Gemini quota is never spent in the background.

use crate::bridge::{invoke_bridge, BridgeBackend, BridgeCallCounter};
use crate::byos::acp::WarmAcpClient;
use crate::byos::claude_stream::WarmClaudeClient;
use crate::byos::codex_app::WarmCodexClient;
use crate::readiness::{ReadinessCache, ReadinessKey};
use crate::types::{ProviderCapabilities, TurnDelta, TurnRequest, TurnResponse};
use anyhow::{anyhow, Result};
use buadive_core::{ByokConfig, NetworkMonitor, ProviderKind, ReasoningEffort};
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{mpsc, Mutex};

#[derive(Clone)]
pub struct ProviderEngine {
    isolated: bool,
    account: Option<uuid::Uuid>,
    readiness: ReadinessCache,
    network: NetworkMonitor,
    bridge: Arc<parking_lot::RwLock<Option<Arc<dyn BridgeBackend>>>>,
    active_task_id: Arc<parking_lot::RwLock<String>>,
    call_counter: Arc<BridgeCallCounter>,
    max_turns_per_task: Arc<AtomicU64>,
    last_model_used: Arc<parking_lot::RwLock<Option<String>>>,
    paused_flag: Arc<std::sync::atomic::AtomicBool>,
    cancelled_flag: Arc<std::sync::atomic::AtomicBool>,
    warm_acp: Arc<Mutex<HashMap<(ProviderKind, Option<uuid::Uuid>), Arc<WarmAcpClient>>>>,
    warm_codex: Arc<Mutex<HashMap<Option<uuid::Uuid>, Arc<WarmCodexClient>>>>,
    warm_claude: Arc<Mutex<HashMap<Option<uuid::Uuid>, Arc<WarmClaudeClient>>>>,
}

impl Default for ProviderEngine {
    fn default() -> Self {
        Self {
            // Enable CLI isolation by default so `agy`/`claude` skip user MCPs & heavy prompts.
            isolated: true,
            account: None,
            readiness: ReadinessCache::new(),
            network: NetworkMonitor::new(),
            bridge: Arc::new(parking_lot::RwLock::new(None)),
            active_task_id: Arc::new(parking_lot::RwLock::new(String::new())),
            call_counter: Arc::new(BridgeCallCounter::new()),
            max_turns_per_task: Arc::new(AtomicU64::new(12)),
            last_model_used: Arc::new(parking_lot::RwLock::new(None)),
            paused_flag: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            cancelled_flag: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            warm_acp: Arc::new(Mutex::new(HashMap::new())),
            warm_codex: Arc::new(Mutex::new(HashMap::new())),
            warm_claude: Arc::new(Mutex::new(HashMap::new())),
        }
    }
}

impl ProviderEngine {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn with_bridge(self, backend: Arc<dyn BridgeBackend>) -> Self {
        *self.bridge.write() = Some(backend);
        self
    }

    pub fn set_bridge(&self, backend: Arc<dyn BridgeBackend>) {
        *self.bridge.write() = Some(backend);
    }

    pub fn set_active_task_id(&self, task_id: impl Into<String>) {
        *self.active_task_id.write() = task_id.into();
    }

    pub fn active_task_id(&self) -> String {
        self.active_task_id.read().clone()
    }

    pub fn set_max_turns_per_task(&self, max_turns: u64) {
        self.max_turns_per_task.store(max_turns.max(1), Ordering::Relaxed);
    }

    pub fn max_turns_per_task(&self) -> u64 {
        self.max_turns_per_task.load(Ordering::Relaxed)
    }

    pub fn model_calls(&self) -> u64 {
        self.call_counter.calls()
    }

    pub fn images_sent(&self) -> u64 {
        self.call_counter.images_sent()
    }

    pub fn reset_call_counters(&self) {
        self.call_counter.reset();
    }

    pub fn set_control_flags(&self, paused: bool, cancelled: bool) {
        self.paused_flag.store(paused, Ordering::SeqCst);
        self.cancelled_flag.store(cancelled, Ordering::SeqCst);
    }

    pub fn set_paused(&self, paused: bool) {
        self.paused_flag.store(paused, Ordering::SeqCst);
    }

    pub fn set_cancelled(&self, cancelled: bool) {
        self.cancelled_flag.store(cancelled, Ordering::SeqCst);
    }

    pub fn with_cli_isolation(mut self, enabled: bool) -> Self {
        self.isolated = enabled;
        self
    }

    pub fn for_account(&self, account: Option<uuid::Uuid>) -> Self {
        Self {
            isolated: self.isolated,
            account,
            readiness: self.readiness.clone(),
            network: self.network.clone(),
            bridge: self.bridge.clone(),
            active_task_id: self.active_task_id.clone(),
            call_counter: self.call_counter.clone(),
            max_turns_per_task: self.max_turns_per_task.clone(),
            last_model_used: self.last_model_used.clone(),
            paused_flag: self.paused_flag.clone(),
            cancelled_flag: self.cancelled_flag.clone(),
            warm_acp: self.warm_acp.clone(),
            warm_codex: self.warm_codex.clone(),
            warm_claude: self.warm_claude.clone(),
        }
    }

    pub fn set_startup_notify<F>(&self, _f: F)
    where
        F: Fn() + Send + Sync + 'static,
    {
    }

    pub fn startup_status(&self) -> Option<String> {
        None
    }

    pub fn startup_status_for(&self, _kind: &ProviderKind) -> Option<String> {
        None
    }

    pub fn cli_startup_label(kind: &ProviderKind) -> Option<&'static str> {
        match kind {
            ProviderKind::Antigravity => Some("Starting Antigravity CLI…"),
            ProviderKind::Codex => Some("Starting Codex CLI…"),
            ProviderKind::Claude => Some("Starting Claude Code CLI…"),
            _ => None,
        }
    }

    pub async fn is_cli_warm(&self, kind: &ProviderKind) -> bool {
        match kind {
            ProviderKind::Codex => self.warm_codex.lock().await.contains_key(&self.account),
            ProviderKind::Claude => self.warm_claude.lock().await.contains_key(&self.account),
            ProviderKind::Antigravity => self
                .warm_acp
                .lock()
                .await
                .contains_key(&(kind.clone(), self.account)),
            _ => self.bridge.read().is_some(),
        }
    }

    pub fn capabilities(kind: &ProviderKind) -> ProviderCapabilities {
        match kind {
            ProviderKind::Antigravity | ProviderKind::Codex | ProviderKind::Claude => {
                ProviderCapabilities {
                    supports_streaming_actions: true,
                    supports_sidecar_compaction: false,
                    supports_persistent_session: true,
                }
            }
            _ => ProviderCapabilities {
                supports_streaming_actions: false,
                supports_sidecar_compaction: false,
                supports_persistent_session: true,
            },
        }
    }

    pub fn with_network_monitor(mut self, monitor: NetworkMonitor) -> Self {
        self.network = monitor;
        self
    }

    pub fn network_monitor(&self) -> &NetworkMonitor {
        &self.network
    }

    pub fn connection_generation(&self, _kind: &ProviderKind) -> u64 {
        0
    }

    pub fn readiness_key(
        &self,
        kind: &ProviderKind,
        byok: &ByokConfig,
        model: &str,
        effort: ReasoningEffort,
        _codex_fast: bool,
    ) -> ReadinessKey {
        ReadinessKey::build(kind.clone(), self.account, byok, model, effort, 0)
    }

    pub fn is_ready_cached(
        &self,
        _kind: &ProviderKind,
        _byok: &ByokConfig,
        _model: &str,
        _effort: ReasoningEffort,
        _codex_fast: bool,
        _ttl: Duration,
    ) -> bool {
        true
    }

    pub fn mark_ready(
        &self,
        kind: &ProviderKind,
        byok: &ByokConfig,
        model: &str,
        effort: ReasoningEffort,
        codex_fast: bool,
        latency_ms: u64,
    ) {
        let key = self.readiness_key(kind, byok, model, effort, codex_fast);
        self.readiness.mark_ready(key, latency_ms);
    }

    pub fn invalidate_readiness(&self, kind: &ProviderKind) {
        self.readiness.invalidate_account(kind, self.account);
    }

    pub async fn ensure_ready<F>(
        &self,
        _kind: &ProviderKind,
        _byok: &ByokConfig,
        _model: &str,
        _effort: ReasoningEffort,
        _codex_fast: bool,
        _ttl: Duration,
        _validate_reply: F,
    ) -> Result<(u64, bool), String>
    where
        F: Fn(&str) -> bool + Send + Sync,
    {
        Ok((0, true))
    }

    pub async fn disconnect(&self, kind: &ProviderKind) {
        match kind {
            ProviderKind::Codex => {
                if let Some(c) = self.warm_codex.lock().await.remove(&self.account) {
                    c.shutdown().await;
                }
            }
            ProviderKind::Claude => {
                if let Some(c) = self.warm_claude.lock().await.remove(&self.account) {
                    c.shutdown().await;
                }
            }
            ProviderKind::Antigravity => {
                if let Some(c) = self.warm_acp.lock().await.remove(&(kind.clone(), self.account)) {
                    c.shutdown().await;
                }
            }
            _ => {}
        }
    }

    pub async fn warm_up_session(
        &self,
        _kind: ProviderKind,
        _model: &str,
        _effort: ReasoningEffort,
        _system_prompt: &str,
    ) -> Result<()> {
        Ok(())
    }

    pub async fn warm_up(&self, _kind: ProviderKind) -> Result<()> {
        Ok(())
    }

    pub async fn compact_context(
        &self,
        _kind: &ProviderKind,
        _byok: &ByokConfig,
        _model: &str,
        _system_prompt: &str,
        _prompt: &str,
    ) -> Result<Option<String>> {
        Ok(None)
    }

    pub fn take_handover(&self) -> Option<String> {
        self.last_model_used.write().take()
    }

    async fn get_or_connect_acp(&self, kind: ProviderKind) -> Result<Arc<WarmAcpClient>> {
        let mut guard = self.warm_acp.lock().await;
        let key = (kind.clone(), self.account);
        if let Some(existing) = guard.get(&key) {
            if existing.is_alive().await {
                return Ok(Arc::clone(existing));
            }
        }
        let client = Arc::new(WarmAcpClient::connect_with_isolation(kind, self.account, self.isolated).await?);
        guard.insert(key, Arc::clone(&client));
        Ok(client)
    }

    async fn get_or_connect_codex(&self) -> Result<Arc<WarmCodexClient>> {
        let mut guard = self.warm_codex.lock().await;
        if let Some(existing) = guard.get(&self.account) {
            if existing.is_alive().await {
                return Ok(Arc::clone(existing));
            }
        }
        let client = Arc::new(WarmCodexClient::connect(self.account).await?);
        guard.insert(self.account, Arc::clone(&client));
        Ok(client)
    }

    async fn get_or_create_claude(&self) -> Result<Arc<WarmClaudeClient>> {
        let mut guard = self.warm_claude.lock().await;
        if let Some(existing) = guard.get(&self.account) {
            return Ok(Arc::clone(existing));
        }
        let client = Arc::new(WarmClaudeClient::new(self.account)?.with_isolation(self.isolated));
        guard.insert(self.account, Arc::clone(&client));
        Ok(client)
    }

    pub async fn send_turn(
        &self,
        kind: &ProviderKind,
        _byok: &ByokConfig,
        req: &TurnRequest,
        delta_tx: Option<mpsc::UnboundedSender<TurnDelta>>,
    ) -> Result<TurnResponse> {
        // Hard pause/cancel barrier: never invoke a model or CLI while paused or cancelled.
        while self.paused_flag.load(Ordering::SeqCst) {
            if self.cancelled_flag.load(Ordering::SeqCst) {
                return Err(anyhow!("Cancelled by user."));
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        if self.cancelled_flag.load(Ordering::SeqCst) {
            return Err(anyhow!("Cancelled by user."));
        }

        let cap = self.max_turns_per_task.load(Ordering::Relaxed);
        if self.call_counter.calls() >= cap {
            return Err(anyhow!(
                "Model turn limit reached ({cap} calls for this task). Stopping to protect quota."
            ));
        }

        // Coding Agent CLI modes (Antigravity / Claude Code / Codex) run via BUADive's real BYOS transports.
        let result = match kind {
            ProviderKind::Antigravity => {
                self.call_counter.record_call(req.images.len());
                let client = self.get_or_connect_acp(ProviderKind::Antigravity).await?;
                client.send_turn(req, delta_tx).await
            }
            ProviderKind::Claude => {
                self.call_counter.record_call(req.images.len());
                let client = self.get_or_create_claude().await?;
                client.send_turn(req, delta_tx).await
            }
            ProviderKind::Codex => {
                self.call_counter.record_call(req.images.len());
                let client = self.get_or_connect_codex().await?;
                client.send_turn(req, delta_tx).await
            }
            _ => {
                // Gemini API Key modes (`aura_gemini` and `dedicated_gemini`) go through Python JSON-RPC bridge.
                let backend = self
                    .bridge
                    .read()
                    .clone()
                    .ok_or_else(|| anyhow!("No A.U.R.A. Gemini bridge provider is attached."))?;
                let task_id = self.active_task_id.read().clone();
                let reply = invoke_bridge(&backend, &task_id, &self.call_counter, req).await?;
                if let Some(tx) = delta_tx {
                    if !reply.thoughts.is_empty() {
                        let _ = tx.send(TurnDelta::Thought(reply.thoughts.clone()));
                    }
                    if !reply.raw_text.is_empty() {
                        let _ = tx.send(TurnDelta::Text(reply.raw_text.clone()));
                    }
                }
                Ok(reply)
            }
        };

        // Never return a stale model decision after the user pressed Stop while waiting.
        if self.cancelled_flag.load(Ordering::SeqCst) {
            return Err(anyhow!("Cancelled by user."));
        }
        // Hold any completed reply if the user pressed Pause mid-turn!
        while self.paused_flag.load(Ordering::SeqCst) {
            if self.cancelled_flag.load(Ordering::SeqCst) {
                return Err(anyhow!("Cancelled by user."));
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        result
    }

    pub async fn cancel_inflight(&self, kind: &ProviderKind) {
        match kind {
            ProviderKind::Antigravity => {
                if let Some(c) = self.warm_acp.lock().await.get(&(kind.clone(), self.account)).cloned() {
                    c.cancel_active_turn().await;
                }
            }
            ProviderKind::Claude => {
                if let Some(c) = self.warm_claude.lock().await.get(&self.account).cloned() {
                    c.cancel_active_turn().await;
                }
            }
            ProviderKind::Codex => {
                if let Some(c) = self.warm_codex.lock().await.get(&self.account).cloned() {
                    c.cancel_active_turn().await;
                }
            }
            _ => {}
        }
        let backend = self.bridge.read().clone();
        let task_id = self.active_task_id.read().clone();
        if let Some(b) = backend {
            b.cancel_task(&task_id);
        }
    }

    pub async fn shutdown_all(&self) {
        for (_k, c) in self.warm_acp.lock().await.drain() {
            c.shutdown().await;
        }
        for (_k, c) in self.warm_claude.lock().await.drain() {
            c.shutdown().await;
        }
        for (_k, c) in self.warm_codex.lock().await.drain() {
            c.shutdown().await;
        }
        let backend = self.bridge.read().clone();
        let task_id = self.active_task_id.read().clone();
        if let Some(b) = backend {
            b.cancel_task(&task_id);
        }
    }
}
