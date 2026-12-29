use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Map, Value};

use crate::config::Config;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EndpointKind {
    Chat,
    Messages,
    Responses,
    Passthrough,
}

impl EndpointKind {
    pub fn from_path(path: &str) -> Self {
        let trimmed = path.trim_end_matches('/');
        match trimmed {
            "/v1/chat/completions" | "/chat/completions" => Self::Chat,
            "/v1/messages" | "/messages" => Self::Messages,
            "/v1/responses" | "/responses" => Self::Responses,
            _ => Self::Passthrough,
        }
    }

    pub fn as_metric_label(self) -> &'static str {
        match self {
            Self::Chat => "chat",
            Self::Messages => "messages",
            Self::Responses => "responses",
            Self::Passthrough => "passthrough",
        }
    }

    pub fn is_adapted(self) -> bool {
        !matches!(self, Self::Passthrough)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UpstreamErrorMatch {
    None,
    ContextLimit400001,
    BodyTooLarge413001,
}

/// Exact port of `TencentMaaSAdapter.async_post_call_failure_hook` error matching.
pub fn classify_upstream_error(
    status: u16,
    body_text: &str,
    request_chars: usize,
    cfg: &Config,
) -> UpstreamErrorMatch {
    if status < 400 {
        return UpstreamErrorMatch::None;
    }
    let lower = body_text.to_ascii_lowercase();

    if status == 413
        || body_text.contains("413001")
        || lower.contains("request body too large")
    {
        return UpstreamErrorMatch::BodyTooLarge413001;
    }

    let has_400001 = body_text.contains("400001");
    let has_ctx_phrase = lower.contains("exceed the model context limit")
        || lower.contains("exceeds the model context limit")
        || lower.contains("model context limit")
        || lower.contains("maximum context length")
        || lower.contains("context_length_exceeded")
        || body_text.contains("超出模型上下文上限");

    let is_maas_400001_large_ctx = has_400001
        && lower.contains("internal maas component")
        && request_chars >= cfg.fallback_400001_min_chars;

    if (has_400001 && has_ctx_phrase)
        || lower.contains("exceed the model context limit")
        || lower.contains("exceeds the model context limit")
        || is_maas_400001_large_ctx
    {
        return UpstreamErrorMatch::ContextLimit400001;
    }

    UpstreamErrorMatch::None
}

pub fn should_log_400001_diag(body_text: &str) -> bool {
    body_text.contains("400001")
        || body_text
            .to_ascii_lowercase()
            .contains("internal maas component")
}

/// Build standard HTTP 400 `context_length_exceeded` JSON payload understood by
/// Claude Code (`/v1/messages`), Codex (`/v1/responses`), and OpenAI SDKs (`/v1/chat/completions`).
pub fn build_context_length_exceeded_response(endpoint: EndpointKind, message: String) -> Response {
    let payload = match endpoint {
        EndpointKind::Messages => json!({
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
                "message": message,
            }
        }),
        _ => json!({
            "error": {
                "message": message,
                "type": "invalid_request_error",
                "param": Value::Null,
                "code": "context_length_exceeded",
            }
        }),
    };
    (StatusCode::BAD_REQUEST, Json(payload)).into_response()
}

/// Build redacted request shape snapshot (zero prompt text, zero API keys) matching
/// `tencent_maas_adapter._build_redacted_shape`.
pub fn build_redacted_shape(
    root: &Map<String, Value>,
    endpoint: EndpointKind,
    upstream_base: &str,
    error_str: &str,
) -> Value {
    let mut msg_shapes = Vec::new();
    let messages_count = if let Some(Value::Array(msgs)) = root.get("messages") {
        for (idx, m) in msgs.iter().take(60).enumerate() {
            if let Some(obj) = m.as_object() {
                let mut keys: Vec<&str> = obj.keys().map(String::as_str).collect();
                keys.sort_unstable();
                let content = obj.get("content");
                let (content_type, content_len) = match content {
                    Some(Value::String(s)) => ("str", s.chars().count()),
                    Some(Value::Array(a)) => ("list", a.len()),
                    Some(Value::Null) | None => ("NoneType", 0),
                    Some(Value::Object(_)) => ("dict", 0),
                    Some(Value::Bool(_)) => ("bool", 0),
                    Some(Value::Number(_)) => ("num", 0),
                };
                let mut entry = json!({
                    "idx": idx,
                    "role": obj.get("role"),
                    "keys": keys,
                    "content_type": content_type,
                    "content_len": content_len,
                });
                if let Some(Value::Array(tcs)) = obj.get("tool_calls") {
                    if let Some(em) = entry.as_object_mut() {
                        em.insert("tool_calls_count".to_string(), json!(tcs.len()));
                        if let Some(tc0) = tcs.first().and_then(Value::as_object) {
                            let mut tc0_keys: Vec<&str> = tc0.keys().map(String::as_str).collect();
                            tc0_keys.sort_unstable();
                            em.insert("tc0_keys".to_string(), json!(tc0_keys));
                            if let Some(fn_obj) = tc0.get("function").and_then(Value::as_object) {
                                let mut fn_keys: Vec<&str> =
                                    fn_obj.keys().map(String::as_str).collect();
                                fn_keys.sort_unstable();
                                em.insert("tc0_fn_keys".to_string(), json!(fn_keys));
                            }
                        }
                    }
                }
                msg_shapes.push(entry);
            } else {
                msg_shapes.push(json!({"idx": idx, "type": "non_dict"}));
            }
        }
        msgs.len()
    } else {
        0
    };

    let mut tool_summary = Vec::new();
    let tools_count = if let Some(Value::Array(tools)) = root.get("tools") {
        for t in tools.iter().take(30) {
            if let Some(obj) = t.as_object() {
                let fn_obj = obj.get("function").and_then(Value::as_object);
                let mut fn_keys: Vec<&str> = fn_obj
                    .map(|f| f.keys().map(String::as_str).collect())
                    .unwrap_or_default();
                fn_keys.sort_unstable();
                tool_summary.push(json!({
                    "type": obj.get("type"),
                    "name": fn_obj.and_then(|f| f.get("name")),
                    "fn_keys": fn_keys,
                }));
            }
        }
        tools.len()
    } else {
        0
    };

    let mut top_keys: Vec<&str> = root.keys().map(String::as_str).collect();
    top_keys.sort_unstable();

    let err_trunc: String = error_str.chars().take(600).collect();
    let ts_cst = chrono::Utc::now()
        .with_timezone(&chrono::FixedOffset::east_opt(8 * 3600).unwrap())
        .to_rfc3339();

    json!({
        "ts": ts_cst,
        "model": root.get("model"),
        "call_type": endpoint.as_metric_label(),
        "api_base": upstream_base,
        "messages_count": messages_count,
        "messages_shape": msg_shapes,
        "tools_count": tools_count,
        "tools_summary": tool_summary,
        "top_level_keys": top_keys,
        "error": err_trunc,
    })
}
