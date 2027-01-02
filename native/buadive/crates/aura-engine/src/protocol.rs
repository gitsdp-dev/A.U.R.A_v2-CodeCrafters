//! Versioned JSON-RPC wire protocol for `aura-engine` (`aura-engine/1.0`).
//! Every message carries `protocol` and `task_id`.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub const PROTOCOL_VERSION: &str = "aura-engine/1.0";

/// Incoming request from Python over stdin (one JSON line).
#[derive(Debug, Clone, Deserialize)]
pub struct RpcRequest {
    #[serde(default)]
    pub protocol: String,
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub task_id: String,
    pub method: String,
    #[serde(default)]
    pub params: Value,
}

/// Outgoing response/event from Rust over stdout (one JSON line).
#[derive(Debug, Clone, Serialize)]
pub struct RpcMessage {
    pub protocol: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    pub task_id: String,
    #[serde(rename = "type")]
    pub kind: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ok: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub method: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub data: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<RpcErrorBody>,
}

#[derive(Debug, Clone, Serialize)]
pub struct RpcErrorBody {
    pub code: String,
    pub message: String,
    #[serde(default)]
    pub retryable: bool,
}

impl RpcMessage {
    pub fn response_ok(id: String, task_id: String, data: Value) -> Self {
        Self {
            protocol: PROTOCOL_VERSION,
            id: Some(id),
            task_id,
            kind: "response",
            ok: Some(true),
            method: None,
            data: Some(data),
            error: None,
        }
    }

    pub fn response_err(
        id: String,
        task_id: String,
        code: impl Into<String>,
        message: impl Into<String>,
        retryable: bool,
    ) -> Self {
        Self {
            protocol: PROTOCOL_VERSION,
            id: Some(id),
            task_id,
            kind: "response",
            ok: Some(false),
            method: None,
            data: None,
            error: Some(RpcErrorBody {
                code: code.into(),
                message: message.into(),
                retryable,
            }),
        }
    }

    pub fn event(method: &'static str, task_id: impl Into<String>, data: Value) -> Self {
        Self {
            protocol: PROTOCOL_VERSION,
            id: None,
            task_id: task_id.into(),
            kind: method,
            ok: None,
            method: Some(method),
            data: Some(data),
            error: None,
        }
    }

    pub fn to_json_line(&self) -> String {
        serde_json::to_string(self)
            .unwrap_or_else(|e| json!({"protocol": PROTOCOL_VERSION, "type": "error", "task_id": "", "error": {"code": "serialize_failed", "message": e.to_string()}}).to_string())
    }
}
