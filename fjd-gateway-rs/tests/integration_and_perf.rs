use std::path::PathBuf;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Instant;

use axum::body::Body;
use axum::http::{Method, Request, StatusCode};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde_json::{json, Value};
use tokio::net::TcpListener;
use tokio::sync::Mutex;
use tower::ServiceExt;

use fjd_maas_egress::config::Config;
use fjd_maas_egress::proxy::{build_router, AppState};
use fjd_maas_egress::sanitize::{
    apply_headroom_limit, apply_outbound_sanitization, clamp_token_limits, resolve_headroom_params,
    strip_oversized_openai_max_tokens, TOOL_RESULT_IMAGE_BOUNDARY, TOOL_RESULT_IMAGE_PLACEHOLDER,
    TOOL_RESULT_MEDIA_BOUNDARY, TOOL_RESULT_MEDIA_PLACEHOLDER,
};
use fjd_maas_egress::tokenizer::estimate_request_chars;

#[derive(Clone, Default)]
struct CapturedUpstream {
    last_path: Arc<Mutex<String>>,
    last_body: Arc<Mutex<Option<Value>>>,
    last_auth: Arc<Mutex<Option<String>>>,
}

async fn spawn_mock_upstream() -> (String, CapturedUpstream) {
    let captured = CapturedUpstream::default();
    let cap_echo = captured.clone();
    let cap_msg = captured.clone();
    let cap_resp = captured.clone();

    let app = Router::new()
        .route(
            "/v1/chat/completions",
            post(move |headers: axum::http::HeaderMap, body: axum::body::Bytes| {
                let cap = cap_echo.clone();
                async move {
                    *cap.last_path.lock().await = "/v1/chat/completions".to_string();
                    *cap.last_auth.lock().await = headers
                        .get("authorization")
                        .and_then(|v| v.to_str().ok())
                        .map(String::from);
                    let parsed: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
                    *cap.last_body.lock().await = Some(parsed.clone());

                    // Trigger simulated upstream errors by sentinel model name
                    match parsed.get("model").and_then(Value::as_str) {
                        Some("trigger-400001-ctx") => (
                            StatusCode::BAD_REQUEST,
                            Json(json!({
                                "error": {
                                    "code": "400001",
                                    "message": "InvalidParameter: prompt exceed the model context limit"
                                }
                            })),
                        )
                            .into_response(),
                        Some("trigger-400001-internal") => (
                            StatusCode::BAD_REQUEST,
                            Json(json!({
                                "error": {
                                    "code": "400001",
                                    "message": "internal MaaS component error"
                                }
                            })),
                        )
                            .into_response(),
                        Some("trigger-413001") => (
                            StatusCode::PAYLOAD_TOO_LARGE,
                            Json(json!({
                                "error": {
                                    "code": "413001",
                                    "message": "request body too large"
                                }
                            })),
                        )
                            .into_response(),
                        Some("trigger-sse") => {
                            let chunks = vec![
                                Ok::<_, std::io::Error>(bytes::Bytes::from(
                                    "data: {\"id\":\"1\",\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n",
                                )),
                                Ok(bytes::Bytes::from("data: [DONE]\n\n")),
                            ];
                            let stream = futures_util::stream::iter(chunks);
                            axum::response::Response::builder()
                                .status(StatusCode::OK)
                                .header("content-type", "text/event-stream")
                                .body(Body::from_stream(stream))
                                .unwrap()
                        }
                        _ => (
                            StatusCode::OK,
                            Json(json!({"id": "ok", "echo_model": parsed.get("model")})),
                        )
                            .into_response(),
                    }
                }
            }),
        )
        .route(
            "/v1/messages",
            post(move |body: axum::body::Bytes| {
                let cap = cap_msg.clone();
                async move {
                    *cap.last_path.lock().await = "/v1/messages".to_string();
                    let parsed: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
                    *cap.last_body.lock().await = Some(parsed.clone());
                    if parsed.get("model").and_then(Value::as_str) == Some("trigger-400001-ctx") {
                        return (
                            StatusCode::BAD_REQUEST,
                            Json(json!({
                                "type": "error",
                                "error": {
                                    "type": "invalid_request_error",
                                    "code": "400001",
                                    "message": "Input tokens (1017709) plus max_tokens (32000) total 1049709, which exceeds the model context limit 1048576. Please shorten the input messages or reduce max_tokens."
                                }
                            })),
                        )
                            .into_response();
                    }
                    (StatusCode::OK, Json(json!({"id": "msg_ok"}))).into_response()
                }
            }),
        )
        .route(
            "/v1/responses",
            post(move |body: axum::body::Bytes| {
                let cap = cap_resp.clone();
                async move {
                    *cap.last_path.lock().await = "/v1/responses".to_string();
                    let parsed: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
                    *cap.last_body.lock().await = Some(parsed);
                    (StatusCode::OK, Json(json!({"id": "resp_ok"}))).into_response()
                }
            }),
        )
        .route("/v1/models", get(|| async { Json(json!({"data": []})) }))
        .layer(axum::extract::DefaultBodyLimit::disable());

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    (format!("http://{addr}"), captured)
}

use axum::response::IntoResponse;

fn test_config(upstream: String) -> Config {
    let mut cfg = Config::default();
    cfg.upstream_base_url = upstream;
    cfg.allow_web_search_upstream = Some(true);
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let repo_tok = manifest_dir
        .parent()
        .unwrap_or(&manifest_dir)
        .join("litellm")
        .join("proxy")
        .join("hooks")
        .join("deepseek_tokenizer.json");
    cfg.tokenizer_path = if repo_tok.is_file() {
        repo_tok
    } else {
        manifest_dir.join("assets").join("deepseek_tokenizer.json")
    };
    cfg
}

#[test]
fn test_sanitize_hoist_media_and_thinking_and_tools_parity() {
    // 1. Consecutive tool messages with image_url + mixed media
    let mut obj = json!({
        "model": "deepseek-v4.1-flash-1214",
        "context_management": {"mode": "auto"},
        "response_format": {"type": "json_object"},
        "tools": [
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "web_search_20250305", "name": "web_search"},
            {"type": "code_interpreter"}
        ],
        "messages": [
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "   "},
                {"type": "thinking", "thinking": "keep me"},
                {"type": "thinking", "thinking": "", "signature": "sig_ok"},
                {"type": "text", "text": "calling tools"}
            ]},
            {"role": "tool", "tool_call_id": "t1", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}
            ]},
            {"role": "tool", "tool_call_id": "t2", "content": [
                {"type": "text", "text": "done"}
            ]}
        ]
    });
    let map = obj.as_object_mut().unwrap();
    let res = apply_outbound_sanitization(map, false);
    assert!(res.mutated);
    assert!(res.params_stripped);
    assert!(res.tools_mutated);
    assert!(res.json_keyword_injected);
    assert!(res.messages_mutated);

    assert!(map.get("context_management").is_none());
    // Chat completions drops web_search AND code_interpreter, keeps function
    let tools = map["tools"].as_array().unwrap();
    assert_eq!(tools.len(), 1);
    assert_eq!(tools[0]["type"], "function");

    // JSON keyword injected as leading system message
    let msgs = map["messages"].as_array().unwrap();
    assert_eq!(msgs[0]["role"], "system");
    assert!(msgs[0]["content"].as_str().unwrap().contains("JSON"));

    // Empty unsigned thinking dropped, signed & non-empty kept
    let asst_blocks = msgs[1]["content"].as_array().unwrap();
    assert_eq!(asst_blocks.len(), 3);

    // Consecutive tool run: t1 replaced with placeholder, t2 intact, hoisted user message AFTER t2
    assert_eq!(msgs[2]["role"], "tool");
    assert_eq!(msgs[2]["content"], TOOL_RESULT_IMAGE_PLACEHOLDER);
    assert_eq!(msgs[3]["role"], "tool");
    assert_eq!(msgs[4]["role"], "user");
    let hoisted = msgs[4]["content"].as_array().unwrap();
    assert_eq!(hoisted[0]["text"], TOOL_RESULT_IMAGE_BOUNDARY);
    assert_eq!(hoisted[1]["type"], "image_url");

    // 2. Mixed media (file + image_url) uses MEDIA placeholder & boundary
    let mut mixed = json!({
        "messages": [
            {"role": "tool", "tool_call_id": "t3", "content": [
                {"type": "file", "file": {"file_data": "abc"}}
            ]}
        ]
    });
    apply_outbound_sanitization(mixed.as_object_mut().unwrap(), true);
    let m2 = mixed["messages"].as_array().unwrap();
    assert_eq!(m2[0]["content"], TOOL_RESULT_MEDIA_PLACEHOLDER);
    assert_eq!(m2[1]["content"][0]["text"], TOOL_RESULT_MEDIA_BOUNDARY);
}

#[test]
fn test_clamp_token_limits_and_thinking_budget() {
    let mut obj = json!({
        "max_tokens": 65536,
        "thinking": {"type": "enabled", "budget_tokens": 32768}
    });
    assert!(clamp_token_limits(obj.as_object_mut().unwrap(), 16384));
    assert_eq!(obj["max_tokens"], 16384);
    assert_eq!(obj["thinking"]["budget_tokens"], 15360);

    // Very small cap (<= 2048) strips thinking completely
    let mut obj2 = json!({
        "max_tokens": 8192,
        "thinking": {"type": "enabled", "budget_tokens": 4096}
    });
    assert!(clamp_token_limits(obj2.as_object_mut().unwrap(), 2048));
    assert_eq!(obj2["max_tokens"], 2048);
    assert!(obj2.get("thinking").is_none());
}

#[test]
fn test_implicit_headroom_inject_cap_and_taper() {
    let mut cfg = Config::default();
    assert_eq!(cfg.headroom_margin, 81_920);
    assert_eq!(cfg.implicit_max_output_tokens, 0);
    assert_eq!(cfg.implicit_inject_cap, 65_536);
    assert_eq!(cfg.omit_oversized_max_tokens_threshold, 131_072);

    // Default omitted max_tokens returns None (Tencent MaaS natively handles omitted up to >1.02M)
    let req_omitted = json!({
        "model": "deepseek-v4-flash-openai",
        "messages": [{"role": "user", "content": "hi"}]
    });
    assert!(resolve_headroom_params(req_omitted.as_object().unwrap(), &cfg).is_none());

    // Oversized OpenAI max_tokens=384000 is omitted; <=131072 and Anthropic are preserved
    let mut oa_384k = json!({"model": "deepseek-v4-flash-openai", "max_tokens": 384000});
    assert!(strip_oversized_openai_max_tokens(oa_384k.as_object_mut().unwrap(), false, cfg.omit_oversized_max_tokens_threshold));
    assert!(oa_384k.get("max_tokens").is_none());

    let mut anth_384k = json!({"model": "deepseek-v4-flash-anthropic", "max_tokens": 384000});
    assert!(!strip_oversized_openai_max_tokens(anth_384k.as_object_mut().unwrap(), true, cfg.omit_oversized_max_tokens_threshold));
    assert_eq!(anth_384k["max_tokens"], 384000);

    // `reasoning` field and vision image blocks are counted without counting raw base64
    let ri_req = json!({
        "messages": [
            {"role": "assistant", "reasoning": "thought ".repeat(20_000), "content": "ok"},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": format!("data:image/png;base64,{}", "A".repeat(200_000))}},
                {"type": "input_image", "image_url": format!("data:image/png;base64,{}", "B".repeat(200_000))}
            ]}
        ]
    });
    let ri_chars = estimate_request_chars(ri_req.as_object().unwrap());
    assert!(ri_chars >= 172_000 && ri_chars < 250_000, "unexpected ri_chars={ri_chars}");

    // When implicit_max_output_tokens is explicitly enabled via env (384000), caps at 65536 and tapers near 1M
    cfg.implicit_max_output_tokens = 384_000;
    let mut req_640k = json!({
        "model": "deepseek-v4-flash-openai",
        "messages": [{"role": "user", "content": "hi"}]
    });
    let map = req_640k.as_object_mut().unwrap();
    let (budget, min_out, max_req, is_imp) = resolve_headroom_params(map, &cfg).unwrap();
    assert!(is_imp);
    assert_eq!(budget, 1_048_576 - 81_920);
    assert_eq!(max_req, 384_000);
    let avail = min_out.max(budget.saturating_sub(640_565));
    assert!(max_req > avail);
    assert!(apply_headroom_limit(map, avail, min_out, is_imp, cfg.implicit_inject_cap));
    assert_eq!(map["max_tokens"], 65_536);

    let mut req_950k = json!({
        "model": "deepseek-v4-flash-openai",
        "messages": [{"role": "user", "content": "hi"}]
    });
    let map3 = req_950k.as_object_mut().unwrap();
    let avail3 = min_out.max(budget.saturating_sub(950_000));
    assert_eq!(avail3, 1_048_576 - 81_920 - 950_000);
    assert!(apply_headroom_limit(map3, avail3, min_out, true, cfg.implicit_inject_cap));
    assert_eq!(map3["max_tokens"], 16_656);
}

#[tokio::test]
async fn test_proxy_zero_reserialize_sse_and_web_search_policy() {
    let (upstream, cap) = spawn_mock_upstream().await;
    let state = AppState::build(test_config(upstream)).unwrap();
    let app = build_router(Arc::clone(&state));

    // Clean chat request -> zero reserialize, header forwarded
    let clean_body = r#"{"model":"deepseek-v4.1-flash-1214","messages":[{"role":"user","content":"hello"}]}"#;
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .header("authorization", "Bearer sk-test-token")
                .body(Body::from(clean_body))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.headers().get("x-fjd-egress").unwrap(), "1");
    assert!(resp.headers().get("x-fjd-egress-mutated").is_none());
    assert_eq!(
        cap.last_auth.lock().await.as_deref(),
        Some("Bearer sk-test-token")
    );
    assert_eq!(state.metrics.ev_body_zero_reserialize.load(Ordering::Relaxed), 1);

    // Anthropic /v1/messages keeps web_search but strips code_interpreter
    let anthropic_body = json!({
        "model": "deepseek-v4.1-flash-1214",
        "messages": [{"role": "user", "content": "search news"}],
        "tools": [
            {"type": "web_search_20250305", "name": "web_search"},
            {"type": "code_interpreter"}
        ]
    });
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/messages")
                .header("content-type", "application/json")
                .body(Body::from(anthropic_body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.headers().get("x-fjd-egress-mutated").unwrap(), "1");
    let fwd = cap.last_body.lock().await.clone().unwrap();
    let fwd_tools = fwd["tools"].as_array().unwrap();
    assert_eq!(fwd_tools.len(), 1);
    assert_eq!(fwd_tools[0]["type"], "web_search_20250305");

    // SSE zero-copy streaming pass-through
    let sse_req = json!({
        "model": "trigger-sse",
        "stream": true,
        "messages": [{"role": "user", "content": "hi"}]
    });
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(sse_req.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    assert!(resp
        .headers()
        .get("content-type")
        .unwrap()
        .to_str()
        .unwrap()
        .contains("text/event-stream"));
    let sse_bytes = axum::body::to_bytes(resp.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let sse_str = String::from_utf8_lossy(&sse_bytes);
    assert!(sse_str.contains("data: [DONE]"));
}

#[tokio::test]
async fn test_error_translation_and_fast_reject_and_diag() {
    let (upstream, _cap) = spawn_mock_upstream().await;
    let tmp_diag = std::env::temp_dir().join(format!("fjd_egress_diag_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp_diag);
    let mut cfg = test_config(upstream);
    cfg.diag_log_dir = Some(tmp_diag.clone());
    cfg.fallback_400001_min_chars = 50; // low threshold for test

    let state = AppState::build(cfg).unwrap();
    let app = build_router(Arc::clone(&state));

    // 1. OpenAI 400001 -> standard context_length_exceeded + redacted diag
    let body = json!({
        "model": "trigger-400001-ctx",
        "messages": [{"role": "user", "content": "SECRET_USER_PROMPT_MUST_NOT_LEAK_IN_DIAG"}]
    });
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    let b = axum::body::to_bytes(resp.into_body(), 64 * 1024).await.unwrap();
    let v: Value = serde_json::from_slice(&b).unwrap();
    assert_eq!(v["error"]["code"], "context_length_exceeded");
    assert!(v["error"]["message"]
        .as_str()
        .unwrap()
        .contains("prompt is too long"));

    // 2. Anthropic /v1/messages 400001 -> Anthropic error envelope
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/messages")
                .header("content-type", "application/json")
                .body(Body::from(body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    let b = axum::body::to_bytes(resp.into_body(), 64 * 1024).await.unwrap();
    let v: Value = serde_json::from_slice(&b).unwrap();
    assert_eq!(v["type"], "error");
    assert_eq!(v["error"]["code"], "context_length_exceeded");
    assert!(v["error"]["message"]
        .as_str()
        .unwrap()
        .contains("prompt is too long"));

    // 2b. Anthropic tool_use.input arbitrary keys (old_string/new_string/command) must be counted!
    let tool_use_req = json!({
        "model": "deepseek-v4-pro-anthropic",
        "messages": [{
            "role": "assistant",
            "content": [{
                "type": "tool_use",
                "id": "toolu_1",
                "name": "Edit",
                "input": {
                    "file_path": "/src/gateway.rs",
                    "old_string": "alpha ".repeat(10_000),
                    "new_string": "beta ".repeat(10_000),
                }
            }]
        }]
    });
    let tu_chars = estimate_request_chars(tool_use_req.as_object().unwrap());
    assert!(tu_chars >= 110_000, "tool_use.input chars must be counted, got {tu_chars}");

    // 3. Large payload internal MaaS component 400001 -> context_length_exceeded
    let big_msg = "x".repeat(120);
    let body_internal = json!({
        "model": "trigger-400001-internal",
        "messages": [{"role": "user", "content": big_msg}]
    });
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(body_internal.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    let b = axum::body::to_bytes(resp.into_body(), 64 * 1024).await.unwrap();
    let v: Value = serde_json::from_slice(&b).unwrap();
    assert_eq!(v["error"]["code"], "context_length_exceeded");

    // 4. 413001 -> context_length_exceeded
    let body_413 = json!({
        "model": "trigger-413001",
        "messages": [{"role": "user", "content": "hi"}]
    });
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(body_413.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    let b = axum::body::to_bytes(resp.into_body(), 64 * 1024).await.unwrap();
    let v: Value = serde_json::from_slice(&b).unwrap();
    assert_eq!(v["error"]["code"], "context_length_exceeded");

    // 5. Verify redacted diagnostic snapshot has NO prompt text leaked (poll up to 2s for async flush)
    let mut diag_path = None;
    for _ in 0..100 {
        if let Ok(rd) = std::fs::read_dir(&tmp_diag) {
            if let Some(entry) = rd.filter_map(|e| e.ok()).next() {
                if std::fs::metadata(entry.path()).map(|m| m.len() > 0).unwrap_or(false) {
                    diag_path = Some(entry.path());
                    break;
                }
            }
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    let diag_path = diag_path.expect("expected non-empty 400001 diagnostic file");
    let diag_text = std::fs::read_to_string(diag_path).unwrap();
    assert!(!diag_text.contains("SECRET_USER_PROMPT_MUST_NOT_LEAK_IN_DIAG"));
    assert!(diag_text.contains("trigger-400001"));
    let _ = std::fs::remove_dir_all(&tmp_diag);

    // 6. Lightweight /metrics check (< 8 KB, < 5ms)
    let t0 = Instant::now();
    let resp = app
        .clone()
        .oneshot(Request::builder().uri("/metrics").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let mbytes = axum::body::to_bytes(resp.into_body(), 64 * 1024).await.unwrap();
    assert!(mbytes.len() < 8192, "metrics must stay tiny (<8KB), got {}", mbytes.len());
    assert!(t0.elapsed().as_millis() < 50);
}

#[tokio::test]
async fn test_shared_deepseek_tokenizer_3_5mb_perf_and_cache_hit_redlines() {
    let (upstream, cap) = spawn_mock_upstream().await;
    let state = AppState::build(test_config(upstream)).unwrap();
    assert!(
        state.tokenizer.is_loaded(),
        "assets/deepseek_tokenizer.json must load cleanly"
    );
    let app = build_router(Arc::clone(&state));

    // Build realistic ~2.7M-char multi-turn coding conversation (~750k-850k tokens, under 1.04M limit)
    let mut msgs = Vec::with_capacity(92);
    for i in 0..92 {
        let block = format!(
            "Turn {i}: pub async fn handle_stream_request_{i}(ctx: &Context, payload: &[u8]) -> Result<Response, Error> {{ /* 处理请求与指标统计 {i} */ }}\n"
        )
        .repeat(230);
        msgs.push(json!({"role": if i % 2 == 0 { "user" } else { "assistant" }, "content": block}));
    }

    let req_obj = json!({
        "model": "deepseek-v4.1-flash-1214",
        "max_tokens": 65536,
        "thinking": {"type": "enabled", "budget_tokens": 32768},
        "messages": msgs,
    });
    let chars = estimate_request_chars(req_obj.as_object().unwrap());
    assert!(chars > 2_400_000 && chars < 3_500_000, "chars={chars}");

    // Turn 1: Cold ~2.6M-char payload (triggers boundary tokenizer + prescreen/exact)
    let t1 = Instant::now();
    let resp1 = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(req_obj.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let dt1_ms = t1.elapsed().as_secs_f64() * 1000.0;
    let st1 = resp1.status();
    let b1 = axum::body::to_bytes(resp1.into_body(), 64 * 1024).await.unwrap();
    assert_eq!(st1, StatusCode::OK, "unexpected status {st1}: {}", String::from_utf8_lossy(&b1));
    println!(
        "[PERF] Turn 1 (cold {chars} chars): {dt1_ms:.1} ms | cache_entries={}",
        state.tokenizer.cache_entries()
    );

    // Force an exact run by raising max_tokens so prescreen does NOT skip, populating cache
    let mut req_exact = req_obj.clone();
    req_exact["max_tokens"] = json!(350000);
    let t_exact_cold = Instant::now();
    let resp_ec = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(req_exact.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let dt_ec_ms = t_exact_cold.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(resp_ec.status(), StatusCode::OK);
    let fwd_exact = cap.last_body.lock().await.clone().unwrap();
    let clamped_max = fwd_exact["max_tokens"].as_u64().unwrap();
    assert!(
        clamped_max < 350000,
        "expected dynamic headroom clamp below 350000, got {clamped_max}"
    );
    let hits_before = state.metrics.ev_tok_cache_hit.load(Ordering::Relaxed);
    let misses_before = state.metrics.ev_tok_cache_miss.load(Ordering::Relaxed);

    // Turn 2: Append 1 new user turn (simulating another LiteLLM worker hitting the SAME shared egress!)
    req_exact["messages"]
        .as_array_mut()
        .unwrap()
        .push(json!({"role": "user", "content": "Follow-up question: summarize the diff."}));
    let t_warm = Instant::now();
    let resp_warm = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(req_exact.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let dt_warm_ms = t_warm.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(resp_warm.status(), StatusCode::OK);

    let hits_delta = state.metrics.ev_tok_cache_hit.load(Ordering::Relaxed) - hits_before;
    let misses_delta = state.metrics.ev_tok_cache_miss.load(Ordering::Relaxed) - misses_before;
    let hit_ratio = hits_delta as f64 / ((hits_delta + misses_delta).max(1) as f64);
    println!(
        "[PERF] Exact cold={dt_ec_ms:.1}ms -> Warm multi-worker turn={dt_warm_ms:.1}ms | \
         chunk_hits={hits_delta} misses={misses_delta} hit_rate={:.1}% | clamped_max_tokens={clamped_max}",
        hit_ratio * 100.0
    );
    assert!(
        hit_ratio > 0.95,
        "shared cache hit rate across turns must exceed 95%, got {:.1}%",
        hit_ratio * 100.0
    );
    assert!(
        dt_warm_ms < 500.0,
        "warm ~2.6M-char multi-turn must finish in <500ms, got {dt_warm_ms:.1}ms"
    );

    // Exact BPE rejection when real tokens > 1,040,000 (dense ~3.9M chars)
    let mut over_msgs = req_obj["messages"].as_array().unwrap().clone();
    for i in 92..140 {
        let block = format!(
            "Turn {i}: pub async fn handle_stream_request_{i}(ctx: &Context, payload: &[u8]) -> Result<Response, Error> {{ /* 处理请求与指标统计 {i} */ }}\n"
        )
        .repeat(230);
        over_msgs.push(json!({"role": "user", "content": block}));
    }
    let over_body = json!({
        "model": "deepseek-v4.1-flash-1214",
        "messages": over_msgs
    });
    let t_over = Instant::now();
    let resp_over = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(over_body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let dt_over_ms = t_over.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(resp_over.status(), StatusCode::BAD_REQUEST);
    let over_bytes = axum::body::to_bytes(resp_over.into_body(), 64 * 1024).await.unwrap();
    let over_json: Value = serde_json::from_slice(&over_bytes).unwrap();
    assert_eq!(over_json["error"]["code"], "context_length_exceeded");
    println!(
        "[PERF] Real BPE >1.04M token reject (reusing cached prefix!): {dt_over_ms:.1} ms | msg={}",
        over_json["error"]["message"]
    );

    // 4.6M-char DoS fast-reject (<250ms without touching BPE!)
    let dos_body = json!({
        "model": "deepseek-v4.1-flash-1214",
        "messages": [{"role": "user", "content": "a".repeat(4_600_000)}]
    });
    let t_dos = Instant::now();
    let resp_dos = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/v1/chat/completions")
                .header("content-type", "application/json")
                .body(Body::from(dos_body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let dt_dos_ms = t_dos.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(resp_dos.status(), StatusCode::BAD_REQUEST);
    println!("[PERF] 4.6M-char DoS fast-reject: {dt_dos_ms:.1} ms");
    assert!(dt_dos_ms < 250.0, "DoS fast-reject took {dt_dos_ms:.1}ms");
}
