use parking_lot::RwLock;
use serde::{Deserialize, Serialize};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::sync::Arc;
use std::time::{Duration, Instant};

const DEGRADED_RTT_MS: u64 = 350;
const SEVERE_JITTER_MS: u64 = 280;
const PROBE_TIMEOUT_MS: u64 = 1400;
const FALLBACK_PROBE_TIMEOUT_MS: u64 = 2500;
const MAX_RTT_HISTORY: usize = 8;

/// Standard HTTPS hostnames used only when raw DNS-over-HTTPS IPs (`1.1.1.1:443`, `8.8.8.8:443`)
/// are blocked by an ISP, firewall, VPN, or IPv6-only/NAT64 network.
const DEFAULT_FALLBACK_HOSTS: &[&str] = &[
    "connectivitycheck.gstatic.com:443",
    "github.com:443",
];

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NetworkStatus {
    #[default]
    Unknown,
    Healthy {
        rtt_ms: u64,
    },
    Degraded {
        rtt_ms: u64,
        loss_pct: u8,
        detail: String,
    },
    Offline {
        detail: String,
    },
}

#[derive(Debug, Clone, Default)]
pub struct NetworkSnapshot {
    pub status: NetworkStatus,
    pub checked_at: Option<Instant>,
    pub consecutive_failures: u32,
    pub recent_rtts_ms: Vec<u64>,
}

impl NetworkSnapshot {
    pub fn is_offline(&self) -> bool {
        matches!(self.status, NetworkStatus::Offline { .. })
    }

    pub fn is_degraded(&self) -> bool {
        matches!(self.status, NetworkStatus::Degraded { .. })
    }

    pub fn is_healthy(&self) -> bool {
        matches!(self.status, NetworkStatus::Healthy { .. })
    }

    pub fn rtt_ms(&self) -> Option<u64> {
        match &self.status {
            NetworkStatus::Healthy { rtt_ms } | NetworkStatus::Degraded { rtt_ms, .. } => {
                Some(*rtt_ms)
            }
            _ => None,
        }
    }

    /// Compact badge for the Dynamic Notch & Companion header (returns `None` when healthy).
    pub fn notch_badge(&self) -> Option<String> {
        match &self.status {
            NetworkStatus::Offline { .. } => Some("No internet".into()),
            NetworkStatus::Degraded { rtt_ms, loss_pct, .. } => {
                if *loss_pct > 0 {
                    Some(format!("Unstable internet · {}ms", rtt_ms))
                } else {
                    Some(format!("Slow internet · {}ms", rtt_ms))
                }
            }
            _ => None,
        }
    }

    /// Actionable prompt shown in the app when internet health degrades or drops.
    pub fn user_prompt(&self) -> Option<String> {
        match &self.status {
            NetworkStatus::Offline { .. } => Some(
                "No internet connection detected. Reconnect Wi-Fi/Ethernet — local controls and Stop still work."
                    .into(),
            ),
            NetworkStatus::Degraded { rtt_ms, loss_pct, detail } => Some(format!(
                "Internet looks weak (~{}ms{}). Cloud model steps may stall — {}.",
                rtt_ms,
                if *loss_pct > 0 {
                    format!(", {}% probe loss", loss_pct)
                } else {
                    String::new()
                },
                detail
            )),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FailureDiagnosis {
    Offline,
    WeakInternet,
    ProviderSlow,
    ProviderTimeout,
    QuotaExceeded,
    AuthRequired,
    InvalidModel,
    TransportError,
}

/// Classifies a live slow-turn wait (>5s) without falsely blaming Wi-Fi when the internet is fast!
pub fn diagnose_slow_turn(elapsed_ms: u64, model_label: &str, net: &NetworkSnapshot) -> String {
    let secs = (elapsed_ms / 1000).max(1);
    match &net.status {
        NetworkStatus::Offline { .. } => {
            "No internet connection · waiting for reconnect or click Stop".into()
        }
        NetworkStatus::Degraded { rtt_ms, .. } => {
            format!("Weak internet ({rtt_ms}ms) · {model_label} delayed ({secs}s)")
        }
        NetworkStatus::Healthy { rtt_ms } => {
            format!("Waiting on {model_label} ({secs}s · internet ok {rtt_ms}ms)")
        }
        NetworkStatus::Unknown => {
            format!("Waiting for {model_label} · over {secs} seconds")
        }
    }
}

/// Distinguishes quota, auth, invalid model, offline internet, weak internet, provider timeout,
/// and endpoint transport errors so users always get an accurate recovery message.
pub fn diagnose_provider_error(
    raw: &str,
    model_label: &str,
    provider_name: &str,
    net: &NetworkSnapshot,
) -> (FailureDiagnosis, String) {
    if raw.starts_with("OpenCode free-tier model ") {
        return (FailureDiagnosis::QuotaExceeded, raw.to_string());
    }
    if let Some(quota_msg) = detect_quota_or_rate_limit(raw, provider_name) {
        return (FailureDiagnosis::QuotaExceeded, quota_msg);
    }

    let low = raw.to_ascii_lowercase();
    // Only the status code itself: token counts and request ids can contain the same digits.
    let has_401 = low.split(|c: char| !c.is_ascii_alphanumeric()).any(|word| word == "401");
    if has_401 || [
        "unauthorized",
        "sign in",
        "not authenticated",
        "authentication required",
        "authenticate failed",
        "not logged in",
        "please log in",
        "please login",
        "login required",
        "invalid api key",
        "invalid_api_key",
        "api key not valid",
        "api_key_invalid",
        "api key is empty",
        "api key first",
        "missing api key",
        "no api key",
        "invalid x-api-key",
        "incorrect api key",
        "authentication failed",
        "authentication_error",
        "token expired",
    ]
    .iter()
    .any(|e| low.contains(e))
    {
        return (
            FailureDiagnosis::AuthRequired,
            format!("Sign in again or update credentials for {model_label} in Settings."),
        );
    }

    if low.contains("not found in path") {
        return (
            FailureDiagnosis::AuthRequired,
            format!("{provider_name} CLI is not installed. Install or connect {provider_name} in Settings."),
        );
    }

    if raw.starts_with("Install Node.js for the Codebuff SDK")
        || raw.starts_with("Install @codebuff/sdk")
    {
        return (FailureDiagnosis::AuthRequired, raw.to_string());
    }

    if low.contains("failed to spawn ") {
        return (
            FailureDiagnosis::InvalidModel,
            format!("{provider_name} CLI failed to start. Check {provider_name} in Settings."),
        );
    }

    if ["no longer available", "is not found for api version"].iter().any(|e| low.contains(e)) {
        return (
            FailureDiagnosis::InvalidModel,
            format!("{provider_name} no longer offers {model_label}. Choose another model in Settings."),
        );
    }

    if [
        "model not found",
        "unknown model",
        "invalid model",
        "unsupported model",
        "does not exist",
        "no model selected",
    ]
    .iter()
    .any(|e| low.contains(e))
    {
        return (
            FailureDiagnosis::InvalidModel,
            format!("{model_label} is unavailable. Choose a working model in Settings."),
        );
    }

    let is_timeout = ["timeout", "timed out", "deadline exceeded", "http 408"]
        .iter().any(|s| low.contains(s));
    let is_transport = [
        "network is unreachable",
        "connection refused",
        "connection reset",
        "dns error",
        "failed to connect",
        "error sending request",
        "no such host",
        "internet disconnected",
        "network error",
        "broken pipe",
        "unexpected eof",
        "codex turn stream closed unexpectedly",
        "claude stream-json turn channel closed",
        "rpc stream closed before response",
        "stream disconnected before completion",
        "connection was forcibly closed",
        "connection aborted",
        "temporary failure in name resolution",
        "server error (503",
        "server error (502",
        "server error (504",
        "http 503",
        "http 502",
        "http 504",
        "503 unavailable",
        "503 service unavailable",
        "502 bad gateway",
        "504 gateway timeout",
        "connection closed before message completed",
        "error trying to connect",
        "failed to lookup address",
    ]
    .iter()
    .any(|e| low.contains(e));

    if is_timeout || is_transport {
        return match &net.status {
            NetworkStatus::Offline { .. } => (
                FailureDiagnosis::Offline,
                "No internet connection. Check Wi-Fi or Ethernet and retry.".into(),
            ),
            NetworkStatus::Degraded { rtt_ms, .. } => (
                FailureDiagnosis::WeakInternet,
                format!(
                    "Weak internet connection (~{rtt_ms}ms) interrupted {model_label}. Check Wi-Fi and retry."
                ),
            ),
            NetworkStatus::Healthy { rtt_ms } if is_timeout => (
                FailureDiagnosis::ProviderTimeout,
                format!(
                    "{model_label} timed out (internet is healthy at {rtt_ms}ms). Retry or switch models in Settings."
                ),
            ),
            NetworkStatus::Healthy { .. } if low.contains("503") => (
                FailureDiagnosis::TransportError,
                format!(
                    "{provider_name} is overloaded right now. Retry in a moment or choose another model in Settings."
                ),
            ),
            NetworkStatus::Healthy { rtt_ms } => (
                FailureDiagnosis::TransportError,
                format!(
                    "Network error reaching {provider_name} (internet is healthy at {rtt_ms}ms). Check endpoint or retry."
                ),
            ),
            NetworkStatus::Unknown if is_timeout => (
                FailureDiagnosis::ProviderTimeout,
                "Model took too long. Check your connection or choose another model in Settings."
                    .into(),
            ),
            NetworkStatus::Unknown => (
                FailureDiagnosis::TransportError,
                "Network connection weak or unavailable. Check your internet and retry.".into(),
            ),
        };
    }

    if raw.starts_with("Codebuff request failed.") {
        return (FailureDiagnosis::InvalidModel, raw.to_string());
    }

    // "HTTP 403 Forbidden: reason" or structured CLI errors: the provider's own words say what to fix.
    let reason = raw
        .split_once("HTTP ")
        .and_then(|(_, r)| r.split_once(": "))
        .or_else(|| raw.split_once("Codex turn failed: "))
        .or_else(|| raw.split_once("Claude error: "))
        .or_else(|| raw.split_once("Provider error: "))
        .map(|(_, r)| r.trim());
    if let Some(reason) = reason.filter(|r| !r.is_empty()) {
        let short: String = reason.chars().take(200).collect();
        return (
            FailureDiagnosis::InvalidModel,
            format!("{model_label} unavailable. {provider_name} says: {short}"),
        );
    }

    (
        FailureDiagnosis::InvalidModel,
        format!("{model_label} unavailable. Choose a working model in Settings."),
    )
}

pub fn detect_quota_or_rate_limit(raw: &str, provider: &str) -> Option<String> {
    let lower = raw.to_ascii_lowercase();
    let label = if lower.contains("daily limit") {
        "daily limit reached"
    } else if [
        "quota reached",
        "quota exceeded",
        "quota exhausted",
        "insufficient_quota",
        "usage limit reached",
        "hit your usage limit",
        "exceeded your current quota",
        "credit balance is too low",
        "insufficient credits",
        "out of credits",
        "billing hard limit",
    ]
    .iter()
    .any(|p| lower.contains(p))
    {
        "quota reached"
    } else if [
        "rate limit reached",
        "rate limit exceeded",
        "rate_limit_exceeded",
        "too many requests",
        "http 429",
        "resource_exhausted",
    ]
    .iter()
    .any(|p| lower.contains(p))
    {
        "rate limited"
    } else {
        return None;
    };
    // Say which limit was hit when the provider does: waiting helps a per-minute one sooner.
    let which = [
        ("tokens per min", " (tokens per minute)"),
        ("tokens per day", " (tokens per day)"),
        ("requests per min", " (requests per minute)"),
        ("requests per day", " (requests per day)"),
    ]
    .into_iter()
    .find_map(|(said, shown)| (label == "rate limited" && lower.contains(said)).then_some(shown))
    .unwrap_or("");
    let reset = lower
        .split_once("resets in ")
        .and_then(|(_, s)| s.split_whitespace().next())
        .map(|s| s.trim_end_matches(['.', ',', '"']))
        .filter(|s| {
            s.len() <= 24
                && s.starts_with(|c: char| c.is_ascii_digit())
                && s.ends_with(['s', 'm', 'h', 'd'])
                && s.chars().all(|c| c.is_ascii_digit() || "smhd".contains(c))
        });
    Some(match reset {
        Some(delay) => {
            format!("{provider} {label}{which}. Resets in {delay}. Switch providers or retry later.")
        }
        None => format!("{provider} {label}{which}. Switch providers or retry later."),
    })
}

/// Low-overhead pure-Rust network health monitor.
/// Never spins when idle; probes on demand (or on slow turns / transport errors) using fast
/// non-blocking TCP connects to public anycast endpoints to separate local Wi-Fi issues from
/// slow cloud providers.
#[derive(Clone)]
pub struct NetworkMonitor {
    inner: Arc<RwLock<NetworkSnapshot>>,
    endpoints: Arc<Vec<SocketAddr>>,
    fallback_hosts: Arc<Vec<String>>,
    min_probe_interval: Duration,
}

impl Default for NetworkMonitor {
    fn default() -> Self {
        Self::new()
    }
}

impl NetworkMonitor {
    pub fn new() -> Self {
        Self::with_endpoints_and_fallback(
            vec![
                SocketAddr::new(IpAddr::V4(Ipv4Addr::new(1, 1, 1, 1)), 443),
                SocketAddr::new(IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8)), 443),
            ],
            DEFAULT_FALLBACK_HOSTS
                .iter()
                .map(|host| (*host).to_string())
                .collect(),
        )
    }

    pub fn with_endpoints(endpoints: Vec<SocketAddr>) -> Self {
        Self::with_endpoints_and_fallback(endpoints, Vec::new())
    }

    pub fn with_endpoints_and_fallback(
        endpoints: Vec<SocketAddr>,
        fallback_hosts: Vec<String>,
    ) -> Self {
        Self {
            inner: Arc::new(RwLock::new(NetworkSnapshot::default())),
            endpoints: Arc::new(endpoints),
            fallback_hosts: Arc::new(fallback_hosts),
            min_probe_interval: Duration::from_secs(4),
        }
    }

    pub fn snapshot(&self) -> NetworkSnapshot {
        self.inner.read().clone()
    }

    pub fn set_snapshot(&self, snap: NetworkSnapshot) {
        *self.inner.write() = snap;
    }

    /// Whether there is anything to probe; without it, "offline" means only "unknown".
    pub fn can_probe(&self) -> bool {
        !self.endpoints.is_empty() || !self.fallback_hosts.is_empty()
    }

    /// Checks whether a cached probe is still fresh, or runs a fast concurrent TCP probe.
    pub async fn probe(&self, force: bool) -> NetworkSnapshot {
        if !force {
            let snap = self.inner.read().clone();
            if snap
                .checked_at
                .is_some_and(|t| t.elapsed() < self.min_probe_interval)
            {
                return snap;
            }
        }

        let mut ok_rtts = Vec::new();
        let total = self.endpoints.len().max(1);
        let timeout = Duration::from_millis(PROBE_TIMEOUT_MS);

        let mut handles = Vec::with_capacity(self.endpoints.len());
        for &addr in self.endpoints.iter() {
            handles.push(tokio::spawn(async move { probe_tcp(addr, timeout).await }));
        }

        for h in handles {
            if let Ok(Some(rtt)) = h.await {
                ok_rtts.push(rtt);
            }
        }

        if ok_rtts.is_empty() && !self.fallback_hosts.is_empty() {
            let fallback_timeout = Duration::from_millis(FALLBACK_PROBE_TIMEOUT_MS);
            let fallback_total = self.fallback_hosts.len();
            let mut fallback_handles = Vec::with_capacity(fallback_total);
            for host in self.fallback_hosts.iter().cloned() {
                fallback_handles.push(tokio::spawn(async move {
                    probe_host(host, fallback_timeout).await
                }));
            }
            let mut fallback_rtts = Vec::new();
            for h in fallback_handles {
                if let Ok(Some(rtt)) = h.await {
                    fallback_rtts.push(rtt);
                }
            }
            if !fallback_rtts.is_empty() {
                return self.apply_probe_outcome(&fallback_rtts, fallback_total);
            }
        }

        self.apply_probe_outcome(&ok_rtts, total)
    }

    /// Pure deterministic classification used by both live probes and unit/arena tests.
    pub fn apply_probe_outcome(&self, ok_rtts: &[u64], total_probes: usize) -> NetworkSnapshot {
        let mut guard = self.inner.write();
        guard.checked_at = Some(Instant::now());

        if ok_rtts.is_empty() {
            guard.consecutive_failures = guard.consecutive_failures.saturating_add(1);
            guard.status = NetworkStatus::Offline {
                detail: "all connectivity probes timed out or failed".into(),
            };
            return guard.clone();
        }

        guard.consecutive_failures = 0;
        let best_rtt = *ok_rtts.iter().min().unwrap_or(&0);
        guard.recent_rtts_ms.push(best_rtt);
        if guard.recent_rtts_ms.len() > MAX_RTT_HISTORY {
            let drop_n = guard.recent_rtts_ms.len() - MAX_RTT_HISTORY;
            guard.recent_rtts_ms.drain(0..drop_n);
        }

        let failed = total_probes.saturating_sub(ok_rtts.len());
        let loss_pct = ((failed * 100) / total_probes.max(1)) as u8;
        let jitter = if guard.recent_rtts_ms.len() >= 2 {
            let min_h = *guard.recent_rtts_ms.iter().min().unwrap_or(&best_rtt);
            let max_h = *guard.recent_rtts_ms.iter().max().unwrap_or(&best_rtt);
            max_h.saturating_sub(min_h)
        } else {
            0
        };

        if best_rtt >= DEGRADED_RTT_MS || loss_pct > 0 || jitter >= SEVERE_JITTER_MS {
            let detail = if loss_pct > 0 {
                "packet loss detected".to_string()
            } else if best_rtt >= DEGRADED_RTT_MS {
                "high latency".to_string()
            } else {
                format!("unstable latency (jitter {}ms)", jitter)
            };
            guard.status = NetworkStatus::Degraded {
                rtt_ms: best_rtt,
                loss_pct,
                detail,
            };
        } else {
            guard.status = NetworkStatus::Healthy { rtt_ms: best_rtt };
        }
        guard.clone()
    }
}

async fn probe_tcp(addr: SocketAddr, timeout: Duration) -> Option<u64> {
    let t0 = Instant::now();
    match tokio::time::timeout(timeout, tokio::net::TcpStream::connect(addr)).await {
        Ok(Ok(_stream)) => Some(t0.elapsed().as_millis() as u64),
        _ => None,
    }
}

/// Resolves `host` and connects to at most one IPv4 and one IPv6 address concurrently so a
/// broken address family does not starve the working one.
async fn probe_host(host: String, timeout: Duration) -> Option<u64> {
    let deadline = Instant::now() + timeout;
    let resolved = tokio::time::timeout(timeout, tokio::net::lookup_host(host.as_str()))
        .await
        .ok()?
        .ok()?;
    let mut candidates = Vec::with_capacity(2);
    let mut has_v4 = false;
    let mut has_v6 = false;
    for addr in resolved {
        match addr {
            SocketAddr::V4(_) if !has_v4 => {
                has_v4 = true;
                candidates.push(addr);
            }
            SocketAddr::V6(_) if !has_v6 => {
                has_v6 = true;
                candidates.push(addr);
            }
            _ => {}
        }
        if has_v4 && has_v6 {
            break;
        }
    }
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() || candidates.is_empty() {
        return None;
    }
    if candidates.len() == 1 {
        return probe_tcp(candidates[0], remaining).await;
    }
    let (tx, mut rx) = tokio::sync::mpsc::channel(2);
    let mut tasks = Vec::with_capacity(candidates.len());
    for addr in candidates {
        let tx = tx.clone();
        tasks.push(tokio::spawn(async move {
            let _ = tx.send(probe_tcp(addr, remaining).await).await;
        }));
    }
    drop(tx);
    let mut best = None;
    while let Some(res) = rx.recv().await {
        if res.is_some() {
            best = res;
            break;
        }
    }
    for task in tasks {
        task.abort();
    }
    best
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn digits_401_inside_another_number_are_not_a_sign_in_error() {
        let net = NetworkSnapshot {
            status: NetworkStatus::Healthy { rtt_ms: 30 },
            ..Default::default()
        };
        let diagnose = |raw: &str| diagnose_provider_error(raw, "test-model", "OpenAI", &net);

        let (kind, msg) = diagnose("HTTP 400 Bad Request: maximum context length is 128000 tokens, but you requested 140125 tokens");
        assert_eq!(kind, FailureDiagnosis::InvalidModel);
        assert!(msg.contains("maximum context length"), "{msg}");
        // A dropped connection must stay retryable.
        let (kind, _) = diagnose("error sending request: connection reset (request id 7f4013b2)");
        assert_eq!(kind, FailureDiagnosis::TransportError);

        for raw in ["HTTP 401", "server error (401): denied", "status=401", "401"] {
            assert_eq!(diagnose(raw).0, FailureDiagnosis::AuthRequired, "{raw}");
        }
    }

    #[test]
    fn distinguishes_healthy_degraded_and_offline_networks() {
        let mon = NetworkMonitor::new();

        let healthy = mon.apply_probe_outcome(&[24, 31], 2);
        assert!(healthy.is_healthy());
        assert_eq!(healthy.rtt_ms(), Some(24));
        assert!(healthy.notch_badge().is_none());

        let slow_msg = diagnose_slow_turn(7200, "Gemini Helium", &healthy);
        assert!(slow_msg.contains("internet ok 24ms"));
        assert!(!slow_msg.contains("Weak internet"));

        let degraded = mon.apply_probe_outcome(&[480], 2);
        assert!(degraded.is_degraded());
        assert!(degraded.notch_badge().unwrap().contains("480ms"));
        let weak_msg = diagnose_slow_turn(6500, "Gemini Helium", &degraded);
        assert!(weak_msg.contains("Weak internet (480ms)"));

        let offline = mon.apply_probe_outcome(&[], 2);
        assert!(offline.is_offline());
        assert_eq!(offline.notch_badge().as_deref(), Some("No internet"));
        assert!(offline.user_prompt().unwrap().contains("local controls"));
    }

    #[test]
    fn provider_error_diagnosis_separates_quota_auth_offline_and_provider_timeout() {
        let healthy = NetworkSnapshot {
            status: NetworkStatus::Healthy { rtt_ms: 28 },
            ..Default::default()
        };
        let offline = NetworkSnapshot {
            status: NetworkStatus::Offline { detail: "down".into() },
            ..Default::default()
        };
        let degraded = NetworkSnapshot {
            status: NetworkStatus::Degraded {
                rtt_ms: 520,
                loss_pct: 50,
                detail: "packet loss".into(),
            },
            ..Default::default()
        };

        // Quota never blames Wi-Fi even if offline
        let (kind, msg) = diagnose_provider_error(
            "Quota reached. Resets in 20m.",
            "Gemini Helium",
            "Antigravity",
            &offline,
        );
        assert_eq!(kind, FailureDiagnosis::QuotaExceeded);
        assert!(msg.contains("Resets in 20m"));

        // A rate limit says which limit it was
        let (_, msg) = diagnose_provider_error(
            "HTTP 429 Too Many Requests: Tokens per minute limit exceeded - too many tokens processed.",
            "inkling-2-small",
            "OpenAI (BYOK)",
            &healthy,
        );
        assert_eq!(msg, "OpenAI (BYOK) rate limited (tokens per minute). Switch providers or retry later.");

        for reason in [
            "Codex turn stream closed unexpectedly",
            "Claude stream-json turn channel closed",
            "RPC stream closed before response 8",
            "stream disconnected before completion",
            "HTTP 408 Request Timeout",
            "deadline exceeded",
        ] {
            let (kind, _) = diagnose_provider_error(reason, "test", "CLI", &degraded);
            assert_eq!(kind, FailureDiagnosis::WeakInternet, "{reason}");
        }
        let (kind, _) = diagnose_provider_error("HTTP 401 unauthorized: stream disconnected before completion", "test", "CLI", &degraded);
        assert_eq!(kind, FailureDiagnosis::AuthRequired);

        // Timeout with healthy internet blames provider, NOT internet
        let (kind, msg) = diagnose_provider_error("request timed out", "Gemini Helium", "Antigravity", &healthy);
        assert_eq!(kind, FailureDiagnosis::ProviderTimeout);
        assert!(msg.contains("internet is healthy at 28ms"));

        // Timeout with weak internet warns about weak internet
        let (kind, msg) = diagnose_provider_error("request timed out", "Gemini Helium", "Antigravity", &degraded);
        assert_eq!(kind, FailureDiagnosis::WeakInternet);
        assert!(msg.contains("520ms"));

        // Transport failure when offline clearly reports No internet
        let (kind, msg) = diagnose_provider_error("connection refused", "Gemini Helium", "Antigravity", &offline);
        assert_eq!(kind, FailureDiagnosis::Offline);
        assert!(msg.contains("No internet"));

        // Auth failure directs user to Settings
        let (kind, msg) = diagnose_provider_error("HTTP 401 unauthorized", "Codex", "Codex", &healthy);
        assert_eq!(kind, FailureDiagnosis::AuthRequired);
        assert!(msg.contains("Settings"));

        // OpenAI 429 insufficient_quota reports quota reached, not generic rate limiting
        let (kind, msg) = diagnose_provider_error(
            "HTTP 429 Too Many Requests: insufficient_quota: You exceeded your current quota",
            "gpt-5-mini",
            "OpenAI",
            &healthy,
        );
        assert_eq!(kind, FailureDiagnosis::QuotaExceeded);
        assert!(msg.contains("quota reached"), "{msg}");

        // Anthropic HTTP 400 low credit balance reports quota reached, not invalid model
        let (kind, msg) = diagnose_provider_error(
            "HTTP 400 Bad Request: invalid_request_error: Your credit balance is too low to access the Anthropic API.",
            "claude-sonnet-4-6",
            "Anthropic",
            &healthy,
        );
        assert_eq!(kind, FailureDiagnosis::QuotaExceeded);
        assert!(msg.contains("quota reached"), "{msg}");

        // Gemini HTTP 400 invalid API key reports auth required, not invalid model
        let (kind, msg) = diagnose_provider_error(
            "HTTP 400 Bad Request: INVALID_ARGUMENT: API key not valid. Please pass a valid API key.",
            "gemini-2.5-flash",
            "Gemini",
            &healthy,
        );
        assert_eq!(kind, FailureDiagnosis::AuthRequired);
        assert!(msg.contains("Settings"), "{msg}");

        // A retired model and other refusals say what the provider answered
        let (kind, msg) = diagnose_provider_error(
            "HTTP 404 Not Found: This model models/gemini-2.5-flash is no longer available to new users.",
            "2.5 flash",
            "Gemini",
            &healthy,
        );
        assert_eq!(kind, FailureDiagnosis::InvalidModel);
        assert_eq!(msg, "Gemini no longer offers 2.5 flash. Choose another model in Settings.");
        let (_, msg) = diagnose_provider_error(
            "HTTP 403 Forbidden: Your project has been denied access.",
            "Gemini Helium",
            "Gemini",
            &healthy,
        );
        assert_eq!(msg, "Gemini Helium unavailable. Gemini says: Your project has been denied access.");

        let (kind, msg) = diagnose_provider_error(
            "HTTP 503 Service Unavailable: UNAVAILABLE: This model is currently experiencing high demand.",
            "Gemini Helium",
            "Gemini",
            &healthy,
        );
        assert_eq!(kind, FailureDiagnosis::TransportError);
        assert!(msg.starts_with("Gemini is overloaded right now."), "{msg}");

        // Gateway 503 with custom wording still diagnoses as transport/offline
        let (kind, _) = diagnose_provider_error(
            "HTTP 503 Service Unavailable: upstream overloaded",
            "gpt-5-mini",
            "OpenAI",
            &offline,
        );
        assert_eq!(kind, FailureDiagnosis::Offline);
    }

    #[test]
    fn cli_auth_missing_binary_and_structured_errors_do_not_misreport_invalid_model() {
        let healthy = NetworkSnapshot {
            status: NetworkStatus::Healthy { rtt_ms: 25 },
            ..Default::default()
        };

        for raw in [
            "Antigravity ACP authenticate failed — run `agy login`",
            "Grok ACP authenticate failed — run `grok login` or set XAI_API_KEY",
            "Authentication required",
            "Not logged in",
            "Enter a Codebuff API key first",
        ] {
            let (kind, msg) = diagnose_provider_error(raw, "Gemini Helium", "Antigravity", &healthy);
            assert_eq!(kind, FailureDiagnosis::AuthRequired, "{raw}");
            assert!(msg.contains("Sign in again or update credentials"), "{raw} -> {msg}");
        }

        let (kind, msg) = diagnose_provider_error(
            "CLI 'agy' not found in PATH",
            "Gemini Helium",
            "Antigravity",
            &healthy,
        );
        assert_eq!(kind, FailureDiagnosis::AuthRequired);
        assert!(msg.contains("CLI is not installed"), "{msg}");
        assert!(!msg.contains("Choose a working model"), "{msg}");

        let (kind, msg) = diagnose_provider_error(
            "Install @codebuff/sdk in ~/.buadive/freebuff (see README)",
            "google/gemini-3.1-flash-lite",
            "Freebuff",
            &healthy,
        );
        assert_eq!(kind, FailureDiagnosis::AuthRequired);
        assert!(msg.contains("@codebuff/sdk"), "{msg}");

        let (kind, msg) = diagnose_provider_error(
            "failed to spawn grok agent --no-leader stdio",
            "grok-4.6",
            "Grok",
            &healthy,
        );
        assert_eq!(kind, FailureDiagnosis::InvalidModel);
        assert!(msg.contains("CLI failed to start"), "{msg}");

        for (raw, provider, expected) in [
            ("Codex turn failed: workspace access paused", "Codex", "workspace access paused"),
            ("Claude error: organization blocked", "Claude Code", "organization blocked"),
            ("Provider error: unsupported parameter", "OpenAI", "unsupported parameter"),
        ] {
            let (kind, msg) = diagnose_provider_error(raw, "demo-model", provider, &healthy);
            assert_eq!(kind, FailureDiagnosis::InvalidModel, "{raw}");
            assert!(msg.contains(&format!("{provider} says: {expected}")), "{raw} -> {msg}");
        }
    }

    #[tokio::test]
    async fn local_tcp_probe_measures_loopback_health_without_external_network() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let accept = tokio::spawn(async move {
            let _ = listener.accept().await;
        });

        let mon = NetworkMonitor::with_endpoints(vec![addr]);
        let snap = mon.probe(true).await;
        let _ = accept.await;
        assert!(snap.is_healthy(), "expected healthy loopback probe, got {:?}", snap.status);
    }

    #[tokio::test]
    async fn falls_back_to_hostname_probes_when_raw_ip_endpoints_fail() {
        // Closed port to simulate blocked raw-IP DoH endpoints (e.g. 1.1.1.1:443 / 8.8.8.8:443)
        let closed_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let closed_addr = closed_listener.local_addr().unwrap();
        drop(closed_listener);

        let fallback_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let fallback_port = fallback_listener.local_addr().unwrap().port();
        let accept = tokio::spawn(async move {
            let _ = fallback_listener.accept().await;
        });

        let mon = NetworkMonitor::with_endpoints_and_fallback(
            vec![closed_addr],
            vec![format!("localhost:{fallback_port}")],
        );
        let snap = mon.probe(true).await;
        let _ = accept.await;
        assert!(
            snap.is_healthy(),
            "expected healthy status via hostname fallback, got {:?}",
            snap.status
        );
        assert!(snap.notch_badge().is_none());
    }

    #[tokio::test]
    async fn reports_offline_when_both_primary_and_fallback_probes_fail() {
        let closed_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let closed_addr = closed_listener.local_addr().unwrap();
        drop(closed_listener);

        let mon = NetworkMonitor::with_endpoints_and_fallback(
            vec![closed_addr],
            vec![closed_addr.to_string()],
        );
        let snap = mon.probe(true).await;
        assert!(snap.is_offline(), "expected offline when all probes fail, got {:?}", snap.status);
    }

    #[tokio::test]
    async fn primary_probes_do_not_penalize_health_with_unused_fallback_hosts() {
        let primary_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let primary_addr = primary_listener.local_addr().unwrap();
        let accept = tokio::spawn(async move {
            let _ = primary_listener.accept().await;
        });

        let closed_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let closed_addr = closed_listener.local_addr().unwrap();
        drop(closed_listener);

        let mon = NetworkMonitor::with_endpoints_and_fallback(
            vec![primary_addr],
            vec![closed_addr.to_string()],
        );
        let snap = mon.probe(true).await;
        let _ = accept.await;
        assert!(
            snap.is_healthy(),
            "expected healthy primary probe without fallback penalty, got {:?}",
            snap.status
        );
    }
}
