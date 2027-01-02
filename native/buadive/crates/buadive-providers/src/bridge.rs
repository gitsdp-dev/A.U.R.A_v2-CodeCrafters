//! A.U.R.A. JSON-RPC bridge provider.
//!
//! All model reasoning requests leave the Rust engine through this trait and are
//! answered by Python using A.U.R.A.'s existing Gemini client and model router.
//! No API key, HTTP client, or subscription CLI ever runs inside Rust.

use crate::types::{ChatImage, TurnRequest, TurnResponse};
use anyhow::Result;
use serde::{Deserialize, Serialize};
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Instant;

/// Serialized image payload sent from Rust to Python over JSON-RPC.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BridgeImage {
    pub mime_type: String,
    pub base64_data: String,
}

impl From<&ChatImage> for BridgeImage {
    fn from(img: &ChatImage) -> Self {
        Self {
            mime_type: img.mime_type.clone(),
            base64_data: img.base64_data.clone(),
        }
    }
}

/// Request sent to Python when the Rust agent loop genuinely needs reasoning.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BridgeTurnRequest {
    pub request_id: String,
    pub task_id: String,
    pub system_prompt: String,
    pub prompt: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub images: Vec<BridgeImage>,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub model_hint: String,
    #[serde(default)]
    pub effort: String,
    #[serde(default)]
    pub new_session: bool,
    #[serde(default)]
    pub turn_index: u64,
}

/// Decision reply returned from Python after Gemini responds.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BridgeTurnResponse {
    pub raw_text: String,
    #[serde(default)]
    pub thoughts: String,
    #[serde(default)]
    pub model_used: String,
    #[serde(default)]
    pub elapsed_ms: u64,
    #[serde(default)]
    pub quota_exhausted: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retry_after_s: Option<u64>,
}

/// Structured error returned by the bridge provider (e.g., quota exhausted or cancelled).
#[derive(Debug, Clone, thiserror::Error)]
#[error("{message}")]
pub struct BridgeError {
    pub code: String,
    pub message: String,
    pub retryable: bool,
    pub quota_exhausted: bool,
    pub retry_after_s: Option<u64>,
}

impl BridgeError {
    pub fn unavailable(message: impl Into<String>) -> Self {
        Self {
            code: "bridge_unavailable".into(),
            message: message.into(),
            retryable: false,
            quota_exhausted: false,
            retry_after_s: None,
        }
    }

    pub fn cancelled() -> Self {
        Self {
            code: "cancelled".into(),
            message: "Cancelled by user.".into(),
            retryable: false,
            quota_exhausted: false,
            retry_after_s: None,
        }
    }

    pub fn quota(message: impl Into<String>, retry_after_s: Option<u64>) -> Self {
        Self {
            code: "quota_exhausted".into(),
            message: message.into(),
            retryable: true,
            quota_exhausted: true,
            retry_after_s,
        }
    }

    pub fn remote(code: impl Into<String>, message: impl Into<String>, retryable: bool) -> Self {
        let code = code.into();
        let quota_exhausted = code == "quota_exhausted" || code == "rate_limited";
        Self {
            code,
            message: message.into(),
            retryable,
            quota_exhausted,
            retry_after_s: None,
        }
    }
}

pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Implemented by `aura-engine` to tunnel reasoning requests over stdio JSON-RPC.
pub trait BridgeBackend: Send + Sync {
    fn call_turn(&self, req: BridgeTurnRequest) -> BoxFuture<'_, Result<BridgeTurnResponse, BridgeError>>;
    fn cancel_task(&self, _task_id: &str) {}
}

/// Counts model calls per session/task so diagnostics always reflect real usage.
#[derive(Debug, Default)]
pub struct BridgeCallCounter {
    calls: AtomicU64,
    images_sent: AtomicU64,
}

impl BridgeCallCounter {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn record_call(&self, image_count: usize) -> u64 {
        if image_count > 0 {
            self.images_sent.fetch_add(image_count as u64, Ordering::Relaxed);
        }
        self.calls.fetch_add(1, Ordering::Relaxed) + 1
    }

    pub fn calls(&self) -> u64 {
        self.calls.load(Ordering::Relaxed)
    }

    pub fn images_sent(&self) -> u64 {
        self.images_sent.load(Ordering::Relaxed)
    }

    pub fn reset(&self) {
        self.calls.store(0, Ordering::Relaxed);
        self.images_sent.store(0, Ordering::Relaxed);
    }
}

pub fn build_bridge_request(
    request_id: String,
    task_id: String,
    req: &TurnRequest,
    turn_index: u64,
) -> BridgeTurnRequest {
    BridgeTurnRequest {
        request_id,
        task_id,
        system_prompt: req.system_prompt.clone(),
        prompt: req.prompt.clone(),
        images: req.images.iter().map(BridgeImage::from).collect(),
        model_hint: req.model.clone(),
        effort: req.effort.as_str().to_string(),
        new_session: req.new_session,
        turn_index,
    }
}

pub async fn invoke_bridge(
    backend: &Arc<dyn BridgeBackend>,
    task_id: &str,
    counter: &BridgeCallCounter,
    req: &TurnRequest,
) -> Result<TurnResponse> {
    let started = Instant::now();
    let turn_index = counter.record_call(req.images.len());
    let request_id = format!("mr-{}-{}", turn_index, uuid::Uuid::new_v4().simple());
    let bridge_req = build_bridge_request(request_id, task_id.to_string(), req, turn_index);
    let reply = backend.call_turn(bridge_req).await?;
    Ok(TurnResponse {
        raw_text: reply.raw_text,
        thoughts: reply.thoughts,
        elapsed_ms: if reply.elapsed_ms > 0 {
            reply.elapsed_ms
        } else {
            started.elapsed().as_millis() as u64
        },
        context: None,
    })
}
