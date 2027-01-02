use crate::discovery::{account_env, command_for_provider, resolve_executable, spawn_cli_command};
use crate::types::{ContextFill, TurnDelta, TurnRequest, TurnResponse};
use anyhow::{anyhow, Context, Result};
use buadive_core::{ProviderKind, ReasoningEffort};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin};
use tokio::sync::{mpsc, oneshot, Mutex, Notify};

#[derive(Debug, Clone)]
struct StandbySession {
    system_prompt: String,
    session_id: String,
    model: String,
    effort: ReasoningEffort,
}

const ANTIGRAVITY_AGENT: &str = r#"---
name: buadive
description: BUA Dive desktop assistant
mainAgent: true
subagent: false
inheritCustomizations: false
inheritMcp: false
---

# Instructions
Follow the desktop assistant instructions provided by BUA Dive.
"#;

// A workspace agent opts out of prompt inheritance without redirecting the CLI's
// OAuth store or the GEMINI_HOME selected by account_env. Keep it alive for
// every session/new, including standby and compaction sessions.
enum AcpWorkspace {
    Default(PathBuf),
    IsolatedAntigravity(tempfile::TempDir),
}

impl AcpWorkspace {
    fn new(kind: &ProviderKind, isolated: bool) -> Result<Self> {
        if isolated && matches!(kind, ProviderKind::Antigravity) {
            let dir = tempfile::Builder::new().prefix("buadive-agy-").tempdir()?;
            let agents = dir.path().join(".agents/agents");
            std::fs::create_dir_all(&agents)?;
            std::fs::write(agents.join("buadive.md"), ANTIGRAVITY_AGENT)?;
            return Ok(Self::IsolatedAntigravity(dir));
        }
        let cwd = std::env::temp_dir().join("buadive-acp-cwd");
        std::fs::create_dir_all(&cwd)?;
        Ok(Self::Default(cwd))
    }

    fn path(&self) -> &Path {
        match self {
            Self::Default(cwd) => cwd,
            Self::IsolatedAntigravity(dir) => dir.path(),
        }
    }

    fn args(&self, kind: &ProviderKind) -> &'static [&'static str] {
        match self {
            Self::Default(_) => acp_spawn_args(kind),
            Self::IsolatedAntigravity(_) => &["acp", "--agent", "buadive"],
        }
    }
}

/// CLI subcommand arguments that launch each ACP-capable provider over stdio.
pub(crate) fn acp_spawn_args(kind: &ProviderKind) -> &'static [&'static str] {
    match kind {
        ProviderKind::Grok => &["agent", "--no-leader", "stdio"],
        _ => &["acp"],
    }
}

/// Non-interactive ACP authentication methods advertised or available for Grok.
/// Never returns `"grok.com"` because that triggers an interactive browser OAuth flow
/// that blocks headless stdio sessions.
pub(crate) fn grok_acp_auth_methods(
    init: &Value,
    env: &HashMap<String, String>,
) -> Vec<String> {
    let mut methods = Vec::new();
    let mut push_unique = |id: &str| {
        let trimmed = id.trim();
        if !trimmed.is_empty()
            && trimmed != "grok.com"
            && !methods.iter().any(|existing: &String| existing == trimmed)
        {
            methods.push(trimmed.to_string());
        }
    };

    if let Some(default_id) = init
        .pointer("/_meta/defaultAuthMethodId")
        .and_then(|v| v.as_str())
    {
        push_unique(default_id);
    }
    if let Some(arr) = init.get("authMethods").and_then(|v| v.as_array()) {
        for item in arr {
            if item.get("id").and_then(|v| v.as_str()) == Some("cached_token") {
                push_unique("cached_token");
            }
        }
    }
    let has_xai_api_key = env.iter().any(|(k, v)| {
        k.eq_ignore_ascii_case("XAI_API_KEY") && !v.trim().is_empty()
    });
    if has_xai_api_key {
        push_unique("xai.api_key");
    }
    methods
}

fn grok_advertises_auth(init: &Value) -> bool {
    init.get("authMethods")
        .and_then(|v| v.as_array())
        .is_some_and(|arr| !arr.is_empty())
}

/// Persistent warm JSON-RPC 2.0 ACP client (e.g. `agy acp`, `opencode acp`, `cursor-agent acp`,
/// `grok agent --no-leader stdio`).
/// Keeps the child process, auth, AND a pre-configured standby session warm for 0ms first-turn setup!
pub struct WarmAcpClient {
    kind: ProviderKind,
    workspace: AcpWorkspace,
    stdin: Arc<Mutex<ChildStdin>>,
    pending: Arc<Mutex<HashMap<u64, oneshot::Sender<Result<Value>>>>>,
    session_streams: Arc<Mutex<HashMap<String, mpsc::UnboundedSender<TurnDelta>>>>,
    next_id: AtomicU64,
    /// Tracks the JSON-RPC request ID of an in-flight `session/prompt` (0 = none).
    /// Cleared by the stdout reader thread when its response arrives — even if the caller dropped
    /// the turn future on user cancel/steer — so the next prompt never collides with a cancelling turn.
    inflight_prompt_id: Arc<AtomicU64>,
    prompt_done_notify: Arc<Notify>,
    child: Arc<Mutex<Option<Child>>>,
    active_session_id: Arc<Mutex<Option<String>>>,
    /// What the agent last reported about each session's size.
    session_fills: Arc<Mutex<HashMap<String, ContextFill>>>,
    /// Context window sizes reported per model ID (e.g. Grok `_meta.totalContextTokens`).
    model_context_windows: Arc<Mutex<HashMap<String, u64>>>,
    standby_session: Arc<Mutex<Option<StandbySession>>>,
    current_model: Arc<Mutex<String>>,
    current_effort: Arc<Mutex<ReasoningEffort>>,
    effort_config_id: Arc<Mutex<String>>,
    supports_sys_prompt_append: bool,
    supports_images: bool,
}

impl WarmAcpClient {
    pub async fn connect(kind: ProviderKind, account: Option<uuid::Uuid>) -> Result<Self> {
        Self::connect_with_isolation(kind, account, false).await
    }

    pub(crate) async fn connect_with_isolation(
        kind: ProviderKind,
        account: Option<uuid::Uuid>,
        isolated: bool,
    ) -> Result<Self> {
        let cmd_name = command_for_provider(&kind);
        let exe = resolve_executable(cmd_name)
            .ok_or_else(|| anyhow!("CLI '{}' not found in PATH", cmd_name))?;
        Self::launch(kind, exe, account, isolated).await
    }

    async fn launch(
        kind: ProviderKind,
        exe: PathBuf,
        account: Option<uuid::Uuid>,
        isolated: bool,
    ) -> Result<Self> {
        let workspace = AcpWorkspace::new(&kind, isolated)?;
        let env = account_env(&kind, account)?;
        let args = workspace.args(&kind);
        let mut cmd = spawn_cli_command(&exe, args);
        cmd.current_dir(workspace.path())
            .env_clear()
            .envs(&env)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        #[cfg(windows)]
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW

        let mut child = cmd
            .spawn()
            .with_context(|| format!("failed to spawn {} {}", exe.display(), args.join(" ")))?;
        let stdin = Arc::new(Mutex::new(child.stdin.take().unwrap()));
        let stdout = child.stdout.take().unwrap();

        let pending: Arc<Mutex<HashMap<u64, oneshot::Sender<Result<Value>>>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let session_streams: Arc<Mutex<HashMap<String, mpsc::UnboundedSender<TurnDelta>>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let inflight_prompt_id = Arc::new(AtomicU64::new(0));
        let prompt_done_notify = Arc::new(Notify::new());
        let active_session_id: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
        let session_fills: Arc<Mutex<HashMap<String, ContextFill>>> =
            Arc::new(Mutex::new(HashMap::new()));

        // Background stdout reader dispatching JSON-RPC responses, per-session streaming
        // `session/update` notifications, and rejecting unsolicited native tool permissions.
        let pending_bg = Arc::clone(&pending);
        let streams_bg = Arc::clone(&session_streams);
        let active_sid_bg = Arc::clone(&active_session_id);
        let stdin_bg = Arc::clone(&stdin);
        let inflight_bg = Arc::clone(&inflight_prompt_id);
        let notify_bg = Arc::clone(&prompt_done_notify);
        let fills_bg = Arc::clone(&session_fills);
        tokio::spawn(async move {
            let mut lines = BufReader::new(stdout).lines();
            while let Ok(Some(line)) = lines.next_line().await {
                let trimmed = line.trim();
                if !trimmed.starts_with('{') {
                    continue;
                }
                let Ok(msg) = serde_json::from_str::<Value>(trimmed) else {
                    continue;
                };

                // Server -> client RPC request (e.g. session/request_permission): deny cleanly so agy never runs shell/file tools itself!
                if let (Some(req_id), Some(method)) = (msg.get("id"), msg.get("method").and_then(|m| m.as_str())) {
                    if method == "session/request_permission" {
                        let reject_option = msg
                            .pointer("/params/options")
                            .and_then(|o| o.as_array())
                            .and_then(|arr| {
                                arr.iter()
                                    .find(|opt| {
                                        opt.get("kind").and_then(|k| k.as_str()) == Some("reject_once")
                                    })
                                    .and_then(|opt| opt.get("optionId").and_then(|v| v.as_str()))
                            });
                        let result = if let Some(opt_id) = reject_option {
                            json!({ "outcome": { "outcome": "selected", "optionId": opt_id } })
                        } else {
                            json!({ "outcome": { "outcome": "cancelled" } })
                        };
                        let resp = json!({ "jsonrpc": "2.0", "id": req_id, "result": result });
                        let mut guard = stdin_bg.lock().await;
                        let _ = guard.write_all(format!("{}\n", resp).as_bytes()).await;
                        let _ = guard.flush().await;
                    }
                    continue;
                }

                // Response to our request
                if let Some(id) = msg.get("id").and_then(|v| v.as_u64()) {
                    if inflight_bg
                        .compare_exchange(id, 0, Ordering::SeqCst, Ordering::SeqCst)
                        .is_ok()
                    {
                        notify_bg.notify_waiters();
                    }
                    if let Some(tx) = pending_bg.lock().await.remove(&id) {
                        if let Some(err) = msg.get("error") {
                            let emsg = err
                                .get("message")
                                .and_then(|m| m.as_str())
                                .unwrap_or("ACP error");
                            let err_name = err
                                .pointer("/data/errorName")
                                .and_then(|v| v.as_str())
                                .unwrap_or("");
                            let full = if err_name.is_empty() {
                                emsg.to_string()
                            } else {
                                format!("{emsg} [{err_name}]")
                            };
                            let _ = tx.send(Err(anyhow!("{}", full)));
                        } else {
                            let _ = tx.send(Ok(msg.get("result").cloned().unwrap_or(Value::Null)));
                        }
                    }
                    continue;
                }

                // Notification: session/update (routed strictly by `params.sessionId` so a concurrent
                // background pre-compaction sidecar session NEVER mixes chunks into the main session!)
                if msg.get("method").and_then(|m| m.as_str()) == Some("session/update") {
                    let update = msg
                        .pointer("/params/update")
                        .or_else(|| msg.get("params"));
                    let msg_sid = msg
                        .pointer("/params/sessionId")
                        .or_else(|| msg.pointer("/params/update/sessionId"))
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string());
                    if let Some(upd) = update {
                        let kind = upd
                            .get("sessionUpdate")
                            .or_else(|| upd.get("type"))
                            .and_then(|v| v.as_str())
                            .unwrap_or("");
                        if kind == "usage_update" {
                            if let (Some(sid), Some(fill)) = (&msg_sid, context_fill(upd)) {
                                fills_bg.lock().await.insert(sid.clone(), fill);
                            }
                        }
                        let text = upd
                            .pointer("/content/text")
                            .and_then(|v| v.as_str())
                            .unwrap_or("");
                        if !text.is_empty() {
                            let target_sid = match msg_sid {
                                Some(s) => Some(s),
                                None => active_sid_bg.lock().await.clone(),
                            };
                            if let Some(sid) = target_sid {
                                if let Some(tx) = streams_bg.lock().await.get(&sid) {
                                    if kind == "agent_thought_chunk" {
                                        let _ = tx.send(TurnDelta::Thought(text.to_string()));
                                    } else if kind == "agent_message_chunk" {
                                        let _ = tx.send(TurnDelta::Text(text.to_string()));
                                    }
                                }
                            }
                        }
                    }
                }
            }

            // Fail any remaining waiters if child exited
            inflight_bg.store(0, Ordering::SeqCst);
            notify_bg.notify_waiters();
            let mut guard = pending_bg.lock().await;
            for (_, tx) in guard.drain() {
                let _ = tx.send(Err(anyhow!("ACP process exited")));
            }
        });

        let default_effort_id = if matches!(kind, ProviderKind::Grok) {
            "reasoning_effort"
        } else {
            "thought_level"
        };
        let mut client = Self {
            kind: kind.clone(),
            workspace,
            stdin,
            pending,
            session_streams,
            next_id: AtomicU64::new(1),
            inflight_prompt_id,
            prompt_done_notify,
            child: Arc::new(Mutex::new(Some(child))),
            active_session_id,
            session_fills,
            model_context_windows: Arc::new(Mutex::new(HashMap::new())),
            standby_session: Arc::new(Mutex::new(None)),
            current_model: Arc::new(Mutex::new(String::new())),
            current_effort: Arc::new(Mutex::new(ReasoningEffort::Low)),
            effort_config_id: Arc::new(Mutex::new(default_effort_id.to_string())),
            supports_sys_prompt_append: false,
            supports_images: true,
        };

        let init = client
            .request(
                "initialize",
                json!({
                    "protocolVersion": 1,
                    "clientCapabilities": { "fs": { "readTextFile": false, "writeTextFile": false } },
                    "clientInfo": { "name": "BUADive-Computer", "title": "BUADive-Computer", "version": "0.1.0" }
                }),
                Duration::from_secs(15),
            )
            .await?;

        client.supports_sys_prompt_append = init
            .pointer("/agentCapabilities/_meta/antigravity/systemPrompt/append")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        client.supports_images = init
            .pointer("/agentCapabilities/promptCapabilities/image")
            .and_then(|v| v.as_bool())
            .unwrap_or(true);
        client
            .record_model_context_windows(init.pointer("/_meta/modelState/availableModels"))
            .await;

        if matches!(kind, ProviderKind::Antigravity) {
            client
                .request(
                    "authenticate",
                    json!({ "methodId": "oauth-personal" }),
                    Duration::from_secs(15),
                )
                .await
                .context("Antigravity ACP authenticate failed — run `agy login`")?;
        } else if matches!(kind, ProviderKind::Grok) {
            let candidates = grok_acp_auth_methods(&init, &env);
            if candidates.is_empty() {
                if grok_advertises_auth(&init) {
                    client.shutdown().await;
                    return Err(anyhow!(
                        "Grok CLI is not authenticated — run `grok login` or set XAI_API_KEY"
                    ));
                }
            } else {
                let mut last_err = None;
                for method_id in candidates {
                    match client
                        .request(
                            "authenticate",
                            json!({ "methodId": method_id }),
                            Duration::from_secs(15),
                        )
                        .await
                    {
                        Ok(_) => {
                            last_err = None;
                            break;
                        }
                        Err(e) => last_err = Some(e),
                    }
                }
                if let Some(err) = last_err {
                    client.shutdown().await;
                    return Err(err.context(
                        "Grok ACP authenticate failed — run `grok login` or set XAI_API_KEY",
                    ));
                }
            }
        }

        Ok(client)
    }

    async fn record_model_context_windows(&self, available: Option<&Value>) {
        let Some(arr) = available.and_then(|v| v.as_array()) else {
            return;
        };
        let mut windows = self.model_context_windows.lock().await;
        for item in arr {
            let Some(id) = item
                .get("modelId")
                .or_else(|| item.get("id"))
                .and_then(|v| v.as_str())
            else {
                continue;
            };
            if let Some(tokens) = item
                .pointer("/_meta/totalContextTokens")
                .and_then(|v| v.as_u64())
                .filter(|n| *n > 0)
            {
                windows.insert(id.to_string(), tokens);
            }
        }
    }

    pub(crate) fn is_isolated(&self) -> bool {
        matches!(self.workspace, AcpWorkspace::IsolatedAntigravity(_))
    }

    pub async fn is_alive(&self) -> bool {
        let mut guard = self.child.lock().await;
        if let Some(child) = guard.as_mut() {
            matches!(child.try_wait(), Ok(None))
        } else {
            false
        }
    }

    pub async fn request(&self, method: &str, params: Value, timeout: Duration) -> Result<Value> {
        self.request_inner(method, params, timeout, method == "session/prompt")
            .await
    }

    async fn request_inner(
        &self,
        method: &str,
        params: Value,
        timeout: Duration,
        track_as_active_prompt: bool,
    ) -> Result<Value> {
        let id = self.next_id.fetch_add(1, Ordering::SeqCst);
        let is_prompt = track_as_active_prompt;
        if is_prompt {
            self.inflight_prompt_id.store(id, Ordering::SeqCst);
        }
        let (tx, rx) = oneshot::channel();
        self.pending.lock().await.insert(id, tx);

        let payload = json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params
        });
        {
            let mut guard = self.stdin.lock().await;
            if let Err(e) = guard.write_all(format!("{}\n", payload).as_bytes()).await {
                if is_prompt {
                    let _ = self.inflight_prompt_id.compare_exchange(id, 0, Ordering::SeqCst, Ordering::SeqCst);
                    self.prompt_done_notify.notify_waiters();
                }
                self.pending.lock().await.remove(&id);
                return Err(e.into());
            }
            if let Err(e) = guard.flush().await {
                if is_prompt {
                    let _ = self.inflight_prompt_id.compare_exchange(id, 0, Ordering::SeqCst, Ordering::SeqCst);
                    self.prompt_done_notify.notify_waiters();
                }
                self.pending.lock().await.remove(&id);
                return Err(e.into());
            }
        }

        match tokio::time::timeout(timeout, rx).await {
            Ok(Ok(res)) => res,
            Ok(Err(_)) => Err(anyhow!("ACP waiter dropped for {}", method)),
            Err(_) => {
                self.pending.lock().await.remove(&id);
                if is_prompt {
                    // Inform the server to cancel the timed-out prompt, and if it hung, tear down
                    // the wedged child process so ProviderEngine auto-reconnects cleanly on retry.
                    if let Some(sid) = self.active_session_id.lock().await.clone() {
                        let _ = tokio::time::timeout(
                            Duration::from_millis(400),
                            self.notify("session/cancel", json!({ "sessionId": sid })),
                        )
                        .await;
                    }
                    self.inflight_prompt_id.store(0, Ordering::SeqCst);
                    self.prompt_done_notify.notify_waiters();
                    self.shutdown().await;
                }
                Err(anyhow!("ACP request '{}' timed out after {:?}", method, timeout))
            }
        }
    }

    pub async fn notify(&self, method: &str, params: Value) -> Result<()> {
        let payload = json!({
            "jsonrpc": "2.0",
            "method": method,
            "params": params
        });
        let mut guard = self.stdin.lock().await;
        guard.write_all(format!("{}\n", payload).as_bytes()).await?;
        guard.flush().await?;
        Ok(())
    }

    /// Whether a session is open for the next turn to continue.
    pub async fn has_conversation(&self) -> bool {
        self.active_session_id.lock().await.is_some()
    }

    pub async fn cancel_active_turn(&self) {
        // Fire `session/cancel` asynchronously so mid-way Stop or voice redirect never stalls on
        // the cancelled turn. Trailing chunks are dropped by `session_streams`.
        //
        // OpenCode keeps its session: the redirected turn belongs to the same conversation, and a
        // new session for each cancel loses its history and fills the user's session list.
        // `send_turn` waits for the cancelled prompt to end, and moves to another session only if
        // it does not. Other providers detach at once and pop the pre-warmed `standby_session`.
        let prev_sid = if matches!(self.kind, ProviderKind::OpenCode) {
            self.active_session_id.lock().await.clone()
        } else {
            let detached = self.active_session_id.lock().await.take();
            self.inflight_prompt_id.store(0, Ordering::SeqCst);
            self.prompt_done_notify.notify_waiters();
            detached
        };
        if let Some(session_id) = prev_sid {
            self.session_streams.lock().await.remove(&session_id);
            let payload = json!({
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": { "sessionId": session_id }
            });
            let stdin = Arc::clone(&self.stdin);
            tokio::spawn(async move {
                let _ = tokio::time::timeout(Duration::from_millis(250), async move {
                    let mut guard = stdin.lock().await;
                    let _ = guard.write_all(format!("{}\n", payload).as_bytes()).await;
                    let _ = guard.flush().await;
                })
                .await;
            });
        }
    }

    async fn wait_for_inflight_drain(&self, max_wait: Duration) -> bool {
        let deadline = Instant::now() + max_wait;
        while self.inflight_prompt_id.load(Ordering::SeqCst) != 0 {
            let Some(rem) = deadline.checked_duration_since(Instant::now()) else {
                return false;
            };
            let notified = self.prompt_done_notify.notified();
            if self.inflight_prompt_id.load(Ordering::SeqCst) == 0 {
                return true;
            }
            if tokio::time::timeout(rem, notified).await.is_err() {
                return self.inflight_prompt_id.load(Ordering::SeqCst) == 0;
            }
        }
        true
    }

    /// Pre-creates and configures a fresh ACP session while idle so the next voice/text command
    /// skips `session/new` + `session/set_model` + `set_config_option` (~1.2s saved per task!).
    pub async fn prewarm_session(
        &self,
        model: &str,
        effort: ReasoningEffort,
        system_prompt: &str,
    ) -> Result<()> {
        let inferred = infer_effort_from_model(model).unwrap_or(effort);
        if let Some(ref existing) = *self.standby_session.lock().await {
            if existing.model == model && existing.effort == inferred && existing.system_prompt == system_prompt {
                return Ok(());
            }
        }
        let (sid, _) = self
            .create_configured_session(model, effort, system_prompt, false)
            .await?;
        *self.standby_session.lock().await = Some(StandbySession {
            system_prompt: system_prompt.to_owned(),
            session_id: sid,
            model: model.to_string(),
            effort: inferred,
        });
        Ok(())
    }

    async fn create_configured_session(
        &self,
        model: &str,
        effort: ReasoningEffort,
        system_prompt: &str,
        update_active_state: bool,
    ) -> Result<(String, Value)> {
        let mut params = json!({
            "cwd": self.workspace.path().to_string_lossy(),
            "mcpServers": []
        });
        if matches!(self.kind, ProviderKind::Antigravity)
            && self.supports_sys_prompt_append
            && !system_prompt.is_empty()
        {
            params["_meta"] = json!({
                "antigravity": {
                    "systemPrompt": {
                        "append": system_prompt
                    }
                }
            });
        }

        let sess = self
            .request("session/new", params, Duration::from_secs(20))
            .await?;
        let sid = sess
            .get("sessionId")
            .and_then(|v| v.as_str())
            .ok_or_else(|| anyhow!("ACP session/new returned no sessionId"))?
            .to_string();
        self.record_model_context_windows(sess.pointer("/models/availableModels"))
            .await;

        self.apply_model_and_effort(&sid, model, effort, &sess, update_active_state)
            .await?;
        Ok((sid, sess))
    }

    fn format_initial_prompt(&self, system_prompt: &str, prompt: &str) -> String {
        if !self.supports_sys_prompt_append && !system_prompt.is_empty() {
            if matches!(self.kind, ProviderKind::Grok) {
                format!(
                    "Do not call CLI or MCP tools; output only the requested response.\n{}\n\n{}",
                    system_prompt, prompt
                )
            } else {
                format!("{}\n\n{}", system_prompt, prompt)
            }
        } else {
            prompt.to_string()
        }
    }

    /// Runs an isolated, non-blocking sidecar prompt on a separate ACP `sessionId` over the same
    /// already-authenticated ACP process (used for background pre-compaction while the main session
    /// keeps executing). Never touches `active_session_id`, `standby_session`, or `inflight_prompt_id`.
    pub async fn run_sidecar_prompt(
        &self,
        model: &str,
        effort: ReasoningEffort,
        system_prompt: &str,
        prompt: &str,
    ) -> Result<String> {
        let (sid, _) = self
            .create_configured_session(model, effort, system_prompt, false)
            .await?;
        let prompt_text = self.format_initial_prompt(system_prompt, prompt);

        let (local_tx, mut local_rx) = mpsc::unbounded_channel::<TurnDelta>();
        self.session_streams
            .lock()
            .await
            .insert(sid.clone(), local_tx);

        let collector = tokio::spawn(async move {
            let mut text = String::new();
            while let Some(d) = local_rx.recv().await {
                if let TurnDelta::Text(t) = d {
                    text.push_str(&t);
                }
            }
            text
        });

        let turn_res = self
            .request_inner(
                "session/prompt",
                json!({
                    "sessionId": sid,
                    "prompt": [{ "type": "text", "text": prompt_text }]
                }),
                Duration::from_secs(20),
                false,
            )
            .await;

        self.session_streams.lock().await.remove(&sid);
        let mut text = collector.await.unwrap_or_default();

        match turn_res {
            Ok(res_val) => {
                if text.trim().is_empty() {
                    if let Some(fallback) = res_val.get("text").and_then(|v| v.as_str()) {
                        text = fallback.to_string();
                    }
                }
                Ok(text.trim().to_string())
            }
            Err(e) => Err(e),
        }
    }

    pub async fn send_turn(
        &self,
        req: &TurnRequest,
        delta_tx: Option<mpsc::UnboundedSender<TurnDelta>>,
    ) -> Result<TurnResponse> {
        let started = Instant::now();

        // If a previous prompt is still cancelling on the active session, wait briefly for it to
        // drain. If it still hasn't settled, seamlessly rotate to a fresh/standby session instead
        // of hitting "the running prompt is being cancelled; wait for it to finish".
        let mut force_new_session = req.new_session;
        if !force_new_session && self.inflight_prompt_id.load(Ordering::SeqCst) != 0 {
            let drained = self.wait_for_inflight_drain(Duration::from_millis(850)).await;
            if !drained {
                tracing::info!("Previous ACP prompt still cancelling after 850ms; rotating to fresh session cleanly");
                force_new_session = true;
            }
        }

        let mut attempts = 0usize;
        loop {
            attempts += 1;
            let need_new = force_new_session || self.active_session_id.lock().await.is_none();
            let session_id = if need_new {
                let inferred = infer_effort_from_model(&req.model).unwrap_or(req.effort);
                let popped = {
                    let mut guard = self.standby_session.lock().await;
                    if guard
                        .as_ref()
                        .is_some_and(|st| st.model == req.model && st.effort == inferred && st.system_prompt == req.system_prompt)
                    {
                        guard.take().map(|st| st.session_id)
                    } else {
                        None
                    }
                };

                let sid = if let Some(ready_sid) = popped {
                    tracing::debug!("Using pre-warmed standby ACP session {} (0ms setup!)", ready_sid);
                    *self.current_model.lock().await = req.model.clone();
                    *self.current_effort.lock().await = inferred;
                    ready_sid
                } else {
                    let (sid, _) = self
                        .create_configured_session(&req.model, req.effort, &req.system_prompt, true)
                        .await?;
                    sid
                };
                *self.active_session_id.lock().await = Some(sid.clone());
                sid
            } else {
                let sid = self.active_session_id.lock().await.clone().unwrap();
                let model_changed = *self.current_model.lock().await != req.model;
                let effort_changed = *self.current_effort.lock().await != req.effort;
                if model_changed || effort_changed {
                    self.apply_model_and_effort(&sid, &req.model, req.effort, &Value::Null, true)
                        .await?;
                }
                sid
            };

            let mut content_blocks = Vec::new();
            let prompt_text = if need_new {
                self.format_initial_prompt(&req.system_prompt, &req.prompt)
            } else {
                req.prompt.clone()
            };
            content_blocks.push(json!({ "type": "text", "text": prompt_text }));

            if self.supports_images {
                for img in &req.images {
                    content_blocks.push(json!({
                        "type": "image",
                        "mimeType": img.mime_type,
                        "data": img.base64_data
                    }));
                }
            }

            let (local_tx, mut local_rx) = mpsc::unbounded_channel::<TurnDelta>();
            self.session_streams
                .lock()
                .await
                .insert(session_id.clone(), local_tx);
            let delta_fwd = delta_tx.clone();

            let collector = tokio::spawn(async move {
                let mut text = String::new();
                let mut thoughts = String::new();
                while let Some(d) = local_rx.recv().await {
                    match &d {
                        TurnDelta::Thought(t) => thoughts.push_str(t),
                        TurnDelta::Text(t) => text.push_str(t),
                    }
                    if let Some(ref ext) = delta_fwd {
                        let _ = ext.send(d);
                    }
                }
                (text, thoughts)
            });

            let turn_res = self
                .request(
                    "session/prompt",
                    json!({
                        "sessionId": session_id,
                        "prompt": content_blocks
                    }),
                    if matches!(req.effort, ReasoningEffort::None | ReasoningEffort::Low)
                        && req.images.is_empty()
                    {
                        Duration::from_secs(22)
                    } else {
                        Duration::from_secs(45)
                    },
                )
                .await;

            // Close local stream for this session so collector finishes cleanly
            self.session_streams.lock().await.remove(&session_id);
            let (mut text, thoughts) = collector.await.unwrap_or_default();

            match turn_res {
                Ok(res_val) => {
                    if text.trim().is_empty() {
                        if let Some(fallback) = res_val.get("text").and_then(|v| v.as_str()) {
                            text = fallback.to_string();
                        }
                    }
                    let context = match self.session_fills.lock().await.get(&session_id).copied() {
                        Some(fill) => Some(fill),
                        None => {
                            let model_id = res_val
                                .pointer("/_meta/modelId")
                                .and_then(|v| v.as_str())
                                .unwrap_or(&req.model);
                            let window = self.model_context_windows.lock().await.get(model_id).copied();
                            prompt_result_context_fill(&res_val, window)
                        }
                    };
                    return Ok(TurnResponse {
                        raw_text: text,
                        thoughts,
                        elapsed_ms: started.elapsed().as_millis() as u64,
                        context,
                    });
                }
                Err(err) if attempts < 3 && is_session_busy_or_cancelling(&err) => {
                    tracing::warn!(
                        "ACP session busy/cancelling on attempt {} ({}); recovering cleanly",
                        attempts,
                        err
                    );
                    if attempts == 1 {
                        // First retry: briefly wait for cancellation to settle on same session
                        let drained = self.wait_for_inflight_drain(Duration::from_millis(350)).await;
                        if !drained {
                            tokio::time::sleep(Duration::from_millis(200)).await;
                        }
                    } else {
                        // Second retry: switch seamlessly to a fresh/standby ACP session
                        force_new_session = true;
                        self.inflight_prompt_id.store(0, Ordering::SeqCst);
                    }
                    continue;
                }
                Err(err) => {
                    if matches!(self.kind, ProviderKind::OpenCode) {
                        let low = format!("{err:#}").to_ascii_lowercase();
                        if low.contains("provider.free-limit") || low.contains("free usage limit") {
                            let chosen = if req.model.trim().is_empty() {
                                "opencode/big-pickle"
                            } else {
                                req.model.trim()
                            };
                            return Err(anyhow!(
                                "OpenCode free-tier model '{chosen}' hit its temporary free limit. Select one of your connected OpenCode models (e.g. opencode-go/* or your configured provider) in Settings → Model."
                            ));
                        }
                    }
                    return Err(err);
                }
            }
        }
    }

    async fn apply_model_and_effort(
        &self,
        session_id: &str,
        model: &str,
        effort: ReasoningEffort,
        sess_info: &Value,
        update_active_state: bool,
    ) -> Result<()> {
        let base_family = strip_effort_suffix(model);
        let inferred_effort = infer_effort_from_model(model).unwrap_or(effort);

        // Build candidate combined modelId when the caller passed a clean base model like "gemini-helium".
        // Antigravity variants only exist for low/medium/high/xhigh, so None maps to -low for the model ID.
        let has_explicit_suffix = infer_effort_from_model(model).is_some();
        let model_effort_str = if inferred_effort == ReasoningEffort::None {
            "low"
        } else {
            inferred_effort.as_str()
        };
        let combined_id = if !has_explicit_suffix
            && matches!(self.kind, ProviderKind::Antigravity)
            && !base_family.contains("orchestrator")
        {
            format!("{}-{}", base_family, model_effort_str)
        } else {
            model.to_string()
        };

        let current_model_in_sess = sess_info
            .pointer("/models/currentModelId")
            .and_then(|v| v.as_str())
            .or_else(|| {
                sess_info
                    .get("configOptions")
                    .and_then(|v| v.as_array())
                    .and_then(|arr| {
                        arr.iter().find_map(|opt| {
                            let cat = opt.get("category").and_then(|c| c.as_str()).unwrap_or("");
                            let id = opt.get("id").and_then(|c| c.as_str()).unwrap_or("");
                            if cat == "model" || id == "model" {
                                opt.get("currentValue").and_then(|c| c.as_str())
                            } else {
                                None
                            }
                        })
                    })
            })
            .unwrap_or("");

        if !model.is_empty() && model != "default" && current_model_in_sess != combined_id {
            if matches!(self.kind, ProviderKind::OpenCode) {
                // OpenCode ACP selects models strictly via `session/set_config_option("model", ...)`
                // (never `session/set_model`). Preserve exact model IDs (e.g. `opencode-go/gpt-6-luna`).
                let exact = self
                    .request(
                        "session/set_config_option",
                        json!({ "sessionId": session_id, "configId": "model", "value": model }),
                        Duration::from_secs(6),
                    )
                    .await;
                if exact.is_err() && base_family != model {
                    self.request(
                        "session/set_config_option",
                        json!({ "sessionId": session_id, "configId": "model", "value": base_family }),
                        Duration::from_secs(6),
                    )
                    .await
                    .map_err(|e| anyhow!("Model {model} unavailable in OpenCode. Choose a working model in Settings. {e}"))?;
                } else {
                    exact.map_err(|e| anyhow!("Model {model} unavailable in OpenCode. Choose a working model in Settings. {e}"))?;
                }
            } else {
                // Try combined variant modelId first (e.g. "gemini-helium-low" / "gemini-4-neon-medium")
                let direct = self
                    .request(
                        "session/set_model",
                        json!({ "sessionId": session_id, "modelId": combined_id }),
                        Duration::from_secs(8),
                    )
                    .await;

                // Fall back to base modelId or config option `model` (e.g. Orchestrator or newer ACP schemas)
                if direct.is_err() {
                    let base_direct = if combined_id != base_family {
                        self.request(
                            "session/set_model",
                            json!({ "sessionId": session_id, "modelId": base_family }),
                            Duration::from_secs(6),
                        )
                        .await
                    } else {
                        Err(anyhow!("skip"))
                    };
                    if base_direct.is_err() {
                        self.request(
                            "session/set_config_option",
                            json!({ "sessionId": session_id, "configId": "model", "value": base_family }),
                            Duration::from_secs(6),
                        )
                        .await
                        .map_err(|e| anyhow!("Model {model} unavailable. Choose a working model in Settings. {e}"))?;
                    }
                }
            }
        }

        // Apply thought_level / reasoning effort ONLY if the server advertises it (OpenCode v2.6 does not)
        let effort_opt = sess_info
            .get("configOptions")
            .and_then(|v| v.as_array())
            .and_then(|arr| {
                arr.iter().find_map(|opt| {
                    let cat = opt.get("category").and_then(|c| c.as_str()).unwrap_or("");
                    let id = opt.get("id").and_then(|c| c.as_str()).unwrap_or("");
                    if cat == "thought_level" || id.contains("thought") || id.contains("effort") {
                        let cur = opt
                            .get("currentValue")
                            .and_then(|c| c.as_str())
                            .unwrap_or("")
                            .to_string();
                        let values: Vec<String> = opt
                            .get("options")
                            .and_then(|v| v.as_array())
                            .map(|opts| {
                                opts.iter()
                                    .filter_map(|o| o.get("value").and_then(|v| v.as_str()))
                                    .map(|s| s.to_string())
                                    .collect()
                            })
                            .unwrap_or_default();
                        Some((id.to_string(), cur, values))
                    } else {
                        None
                    }
                })
            });
        let (effort_id, current_effort_val, effort_values, should_set_effort) = match effort_opt {
            Some((id, cur, vals)) => {
                *self.effort_config_id.lock().await = id.clone();
                (id, cur, vals, true)
            }
            None => (
                self.effort_config_id.lock().await.clone(),
                String::new(),
                Vec::new(),
                !matches!(self.kind, ProviderKind::OpenCode),
            ),
        };
        let target_effort_val = if inferred_effort == ReasoningEffort::None {
            effort_values
                .iter()
                .find(|v| matches!(v.to_ascii_lowercase().as_str(), "none" | "off" | "minimal"))
                .map(|s| s.as_str())
                .unwrap_or("low")
        } else if inferred_effort == ReasoningEffort::XHigh
            && !effort_values.is_empty()
            && !effort_values
                .iter()
                .any(|v| matches!(v.to_ascii_lowercase().as_str(), "xhigh" | "max"))
        {
            "high"
        } else {
            inferred_effort.as_str()
        };

        if should_set_effort
            && !base_family.contains("orchestrator")
            && !current_effort_val.eq_ignore_ascii_case(target_effort_val)
        {
            let set_res = self
                .request(
                    "session/set_config_option",
                    json!({
                        "sessionId": session_id,
                        "configId": effort_id,
                        "value": target_effort_val
                    }),
                    Duration::from_secs(5),
                )
                .await;
            if set_res.is_err()
                && target_effort_val == "xhigh"
                && !current_effort_val.eq_ignore_ascii_case("high")
            {
                let _ = self
                    .request(
                        "session/set_config_option",
                        json!({
                            "sessionId": session_id,
                            "configId": effort_id,
                            "value": "high"
                        }),
                        Duration::from_secs(5),
                    )
                    .await;
            }
        }

        if update_active_state {
            *self.current_model.lock().await = if matches!(self.kind, ProviderKind::OpenCode) {
                model.to_string()
            } else {
                base_family.to_string()
            };
            *self.current_effort.lock().await = inferred_effort;
        }
        Ok(())
    }

    pub async fn shutdown(&self) {
        if let Some(mut child) = self.child.lock().await.take() {
            let _ = child.kill().await;
        }
    }
}

/// The size of a session from an ACP `usage_update`: the tokens it holds and its model's window.
fn context_fill(update: &Value) -> Option<ContextFill> {
    let used = update.get("used").and_then(Value::as_u64).filter(|n| *n > 0)?;
    let window = update.get("size").and_then(Value::as_u64).filter(|n| *n > 0);
    Some(ContextFill { used, window })
}

/// Token usage reported directly on a `session/prompt` result (e.g. Grok `_meta.totalTokens`).
fn prompt_result_context_fill(result: &Value, window: Option<u64>) -> Option<ContextFill> {
    let used = result
        .pointer("/_meta/totalTokens")
        .or_else(|| result.pointer("/_meta/usage/totalTokens"))
        .and_then(Value::as_u64)
        .filter(|n| *n > 0)?;
    Some(ContextFill { used, window })
}

fn is_session_busy_or_cancelling(err: &anyhow::Error) -> bool {
    let msg = format!("{err:#}").to_ascii_lowercase();
    msg.contains("being cancelled")
        || msg.contains("being canceled")
        || msg.contains("wait for it to finish")
        || msg.contains("already running")
        || msg.contains("prompt in progress")
        || msg.contains("can't add this prompt")
}

fn strip_effort_suffix(model: &str) -> &str {
    for suf in ["-low", "-medium", "-high", "-xhigh"] {
        if let Some(base) = model.strip_suffix(suf) {
            return base;
        }
    }
    model
}

fn infer_effort_from_model(model: &str) -> Option<ReasoningEffort> {
    let l = model.to_ascii_lowercase();
    if l.ends_with("-xhigh") || l.contains("(xhigh)") {
        Some(ReasoningEffort::XHigh)
    } else if l.ends_with("-high") || l.contains("(high)") {
        Some(ReasoningEffort::High)
    } else if l.ends_with("-medium") || l.contains("(medium)") {
        Some(ReasoningEffort::Medium)
    } else if l.ends_with("-low") || l.contains("(low)") {
        Some(ReasoningEffort::Low)
    } else {
        None
    }
}

#[cfg(test)]
#[test]
fn isolation_uses_a_private_workspace_agent_only_for_antigravity() -> Result<()> {
    let default = AcpWorkspace::new(&ProviderKind::Antigravity, false)?;
    assert_eq!(default.args(&ProviderKind::Antigravity), ["acp"]);
    for kind in [ProviderKind::Cursor, ProviderKind::Kiro, ProviderKind::OpenCode] {
        assert_eq!(AcpWorkspace::new(&kind, true)?.args(&kind), ["acp"]);
    }
    assert_eq!(
        AcpWorkspace::new(&ProviderKind::Grok, false)?.args(&ProviderKind::Grok),
        ["agent", "--no-leader", "stdio"]
    );
    let workspace = AcpWorkspace::new(&ProviderKind::Antigravity, true)?;
    assert_eq!(
        workspace.args(&ProviderKind::Antigravity),
        ["acp", "--agent", "buadive"]
    );
    let path = workspace.path().join(".agents/agents/buadive.md");
    let agent = std::fs::read_to_string(&path)?;
    for line in [
        "name: buadive",
        "mainAgent: true",
        "inheritCustomizations: false",
        "inheritMcp: false",
    ] {
        assert!(agent.lines().any(|l| l == line), "missing {line}");
    }
    drop(workspace);
    assert!(!path.exists());
    Ok(())
}

#[cfg(test)]
#[test]
fn grok_auth_method_selection_never_picks_interactive_browser_login() {
    let empty_env = HashMap::new();
    let mut key_env = HashMap::new();
    key_env.insert("xai_api_key".into(), "xai-test".into());

    // Signed out, no API key -> empty (caller fails fast instead of hanging on grok.com OAuth).
    let signed_out = json!({
        "authMethods": [{ "id": "grok.com", "name": "Grok" }],
        "_meta": { "defaultAuthMethodId": null }
    });
    assert!(grok_acp_auth_methods(&signed_out, &empty_env).is_empty());
    assert!(grok_advertises_auth(&signed_out));

    // Signed out with XAI_API_KEY in env (case-insensitive) -> xai.api_key.
    assert_eq!(
        grok_acp_auth_methods(&signed_out, &key_env),
        vec!["xai.api_key"]
    );

    // Signed in via `grok login` -> cached_token first, then xai.api_key fallback if set.
    let signed_in = json!({
        "authMethods": [
            { "id": "cached_token", "name": "cached_token" },
            { "id": "grok.com", "name": "Grok" }
        ],
        "_meta": { "defaultAuthMethodId": "cached_token" }
    });
    assert_eq!(
        grok_acp_auth_methods(&signed_in, &empty_env),
        vec!["cached_token"]
    );
    assert_eq!(
        grok_acp_auth_methods(&signed_in, &key_env),
        vec!["cached_token", "xai.api_key"]
    );
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::byos::claude_stream::tests::python_shim;

    /// An ACP server that answers each prompt with its session's id. A prompt containing `HANG`
    /// stays open until it is cancelled.
    const MOCK_ACP: &str = r#"
import json, sys
def send(message):
    sys.stdout.write(json.dumps(dict(message, jsonrpc="2.0")) + "\n")
    sys.stdout.flush()
sessions, held = 0, {}
for line in sys.stdin:
    message = json.loads(line)
    method, ident, params = message.get("method"), message.get("id"), message.get("params", {})
    session = params.get("sessionId")
    if method == "session/new":
        sessions += 1
        send({"id": ident, "result": {"sessionId": "ses_%d" % sessions}})
    elif method == "session/prompt":
        hang = "HANG" in params["prompt"][0]["text"]
        kind = "agent_thought_chunk" if hang else "agent_message_chunk"
        update = {"sessionUpdate": kind, "content": {"type": "text", "text": session}}
        send({"method": "session/update", "params": {"sessionId": session, "update": update}})
        usage = {"sessionUpdate": "usage_update", "used": 1200, "size": 200000}
        send({"method": "session/update", "params": {"sessionId": session, "update": usage}})
        if hang:
            held[session] = ident
        else:
            send({"id": ident, "result": {"stopReason": "end_turn"}})
    elif method == "session/cancel":
        if session in held:
            send({"id": held.pop(session), "result": {"stopReason": "cancelled"}})
    elif ident is not None:
        send({"id": ident, "result": {}})
"#;

    pub(crate) async fn mock_client(kind: ProviderKind, dir: &Path) -> Result<WarmAcpClient> {
        let script = dir.join("acp_mock.py");
        std::fs::write(&script, MOCK_ACP)?;
        WarmAcpClient::launch(kind, python_shim(&script), None, false).await
    }

    fn turn(prompt: &str, new_session: bool) -> TurnRequest {
        TurnRequest {
            system_prompt: "You can use the computer.".into(),
            prompt: prompt.into(),
            images: vec![],
            model: "demo".into(),
            effort: ReasoningEffort::Low,
            codex_fast: false,
            new_session,
        }
    }

    #[tokio::test]
    async fn a_turn_reports_how_full_its_session_is() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let client = mock_client(ProviderKind::OpenCode, dir.path()).await?;
        let reply = client.send_turn(&turn("open the browser", true), None).await?;
        assert_eq!(reply.context, Some(ContextFill { used: 1200, window: Some(200000) }));
        client.shutdown().await;
        Ok(())
    }

    #[tokio::test]
    async fn only_opencode_keeps_its_session_when_a_turn_is_cancelled() -> Result<()> {
        for (kind, after_cancel) in [(ProviderKind::OpenCode, "ses_1"), (ProviderKind::Cursor, "ses_2")] {
            let dir = tempfile::tempdir()?;
            let client = Arc::new(mock_client(kind.clone(), dir.path()).await?);
            let first = client.send_turn(&turn("open the browser", true), None).await?;
            assert_eq!(first.raw_text, "ses_1", "{kind:?}");

            // Stop, or a voice redirect, part way through the next turn.
            let (tx, mut rx) = mpsc::unbounded_channel();
            let running = tokio::spawn({
                let client = Arc::clone(&client);
                async move { client.send_turn(&turn("HANG", false), Some(tx)).await }
            });
            rx.recv().await.context("the turn never started")?;
            running.abort();
            client.cancel_active_turn().await;

            let next = client.send_turn(&turn("search for rust", false), None).await?;
            assert_eq!(next.raw_text, after_cancel, "{kind:?}");
            client.shutdown().await;
        }
        Ok(())
    }

    #[tokio::test]
    async fn grok_acp_authenticates_uses_reasoning_effort_streams_and_respects_image_capability() -> Result<()> {
        const MOCK_GROK_ACP: &str = r#"
import json, sys
def send(message):
    sys.stdout.write(json.dumps(dict(message, jsonrpc="2.0")) + "\n")
    sys.stdout.flush()
authed = False
sessions = 0
effort_seen = []
for line in sys.stdin:
    msg = json.loads(line)
    method, ident, params = msg.get("method"), msg.get("id"), msg.get("params", {})
    if method == "initialize":
        send({"id": ident, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"promptCapabilities": {"image": False}},
            "authMethods": [{"id": "cached_token"}, {"id": "grok.com"}],
            "_meta": {
                "defaultAuthMethodId": "cached_token",
                "modelState": {
                    "currentModelId": "grok-4.6",
                    "availableModels": [{"modelId": "grok-4.6", "_meta": {"totalContextTokens": 500000}}]
                }
            }
        }})
    elif method == "authenticate":
        if params.get("methodId") == "cached_token":
            authed = True
            send({"id": ident, "result": {}})
        else:
            send({"id": ident, "error": {"code": -32602, "message": "unsupported auth method"}})
    elif method == "session/new":
        if not authed:
            send({"id": ident, "error": {"code": -32000, "message": "Authentication required"}})
        else:
            sessions += 1
            send({"id": ident, "result": {
                "sessionId": f"grok_ses_{sessions}",
                "models": {"currentModelId": "grok-4.6", "availableModels": [{"modelId": "grok-4.6", "_meta": {"totalContextTokens": 500000}}]},
                "configOptions": [
                    {"id": "model", "category": "model", "currentValue": "grok-4.6", "options": [{"value": "grok-4.6"}]},
                    {"id": "reasoning_effort", "category": "thought_level", "currentValue": "high", "options": [{"value": "xhigh"}, {"value": "high"}, {"value": "medium"}, {"value": "low"}]}
                ]
            }})
    elif method == "session/set_config_option":
        if params.get("configId") != "reasoning_effort":
            send({"id": ident, "error": {"code": -32602, "message": "unknown config option"}})
        else:
            effort_seen.append(params.get("value"))
            send({"id": ident, "result": {}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        blocks = [b.get("type") for b in params.get("prompt", [])]
        send({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "plan"}}}})
        reply = f"{sid}|efforts={','.join(effort_seen)}|blocks={','.join(blocks)}"
        send({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}})
        send({"id": ident, "result": {"stopReason": "end_turn", "_meta": {"modelId": "grok-4.6", "totalTokens": 240}}})
    elif ident is not None:
        send({"id": ident, "result": {}})
"#;
        let dir = tempfile::tempdir()?;
        let script = dir.path().join("grok_acp_mock.py");
        std::fs::write(&script, MOCK_GROK_ACP)?;
        let client = WarmAcpClient::launch(ProviderKind::Grok, python_shim(&script), None, false).await?;

        let mut req = TurnRequest {
            system_prompt: "You are a desktop assistant.".into(),
            prompt: "say OK".into(),
            images: vec![crate::types::ChatImage {
                mime_type: "image/png".into(),
                base64_data: "AAAA".into(),
            }],
            model: "grok-4.6".into(),
            effort: ReasoningEffort::Low,
            codex_fast: false,
            new_session: true,
        };
        let first = client.send_turn(&req, None).await?;
        assert_eq!(first.raw_text, "grok_ses_1|efforts=low|blocks=text");
        assert_eq!(first.thoughts, "plan");
        assert_eq!(first.context, Some(ContextFill { used: 240, window: Some(500_000) }));

        // Turn 2 reuses the same warm session and switches effort via `reasoning_effort` (not `thought_level`).
        req.new_session = false;
        req.effort = ReasoningEffort::Medium;
        let second = client.send_turn(&req, None).await?;
        assert_eq!(second.raw_text, "grok_ses_1|efforts=low,medium|blocks=text");

        // Sidecar prompt runs on a separate session without clobbering active_session_id.
        let sidecar = client
            .run_sidecar_prompt("grok-4.6", ReasoningEffort::Low, "Summarize.", "history")
            .await?;
        assert!(sidecar.starts_with("grok_ses_2|"), "unexpected sidecar reply: {sidecar}");
        assert!(client.has_conversation().await);
        let third = client.send_turn(&req, None).await?;
        assert!(third.raw_text.starts_with("grok_ses_1|"), "main session should stay grok_ses_1: {}", third.raw_text);

        client.shutdown().await;
        Ok(())
    }

    #[tokio::test]
    #[ignore = "Spawns the locally installed grok CLI over ACP"]
    async fn live_grok_acp_connects_and_prewarms_session() -> Result<()> {
        let started = Instant::now();
        match WarmAcpClient::connect(ProviderKind::Grok, None).await {
            Ok(client) => {
                assert!(client.is_alive().await, "grok ACP process should stay alive");
                client
                    .prewarm_session("grok-4.6", ReasoningEffort::Low, "You are a desktop assistant.")
                    .await?;
                assert!(client.is_alive().await, "grok ACP process should remain warm after prewarm");
                eprintln!(
                    "live grok ACP connect + prewarm succeeded in {}ms",
                    started.elapsed().as_millis()
                );
                client.shutdown().await;
            }
            Err(err) => {
                let msg = format!("{err:#}");
                assert!(
                    msg.contains("not authenticated"),
                    "unexpected live grok ACP error: {msg}"
                );
                assert!(
                    started.elapsed() < Duration::from_secs(5),
                    "signed-out grok ACP should fail fast, took {:?}",
                    started.elapsed()
                );
                eprintln!(
                    "live grok ACP failed fast when signed out in {}ms: {msg}",
                    started.elapsed().as_millis()
                );
            }
        }
        Ok(())
    }
}
