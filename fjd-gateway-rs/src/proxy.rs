use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::get;
use axum::{Json, Router};
use bytes::Bytes;
use serde_json::{json, Value};
use tracing::warn;

use crate::config::Config;
use crate::diag::spawn_write_diag;
use crate::error_map::{
    build_context_length_exceeded_response, build_redacted_shape, classify_upstream_error,
    should_log_400001_diag, EndpointKind, UpstreamErrorMatch,
};
use crate::metrics::Metrics;
use crate::sanitize::{
    apply_headroom_limit, apply_outbound_sanitization, clamp_token_limits, resolve_headroom_params,
    strip_oversized_openai_max_tokens,
};
use crate::tokenizer::{estimate_request_chars, SharedTokenizerEngine};

const MAX_ERROR_BODY_INSPECT_BYTES: usize = 256 * 1024;

pub struct AppState {
    pub cfg: Config,
    pub tokenizer: SharedTokenizerEngine,
    pub metrics: Arc<Metrics>,
    pub client: reqwest::Client,
}

impl AppState {
    pub fn build(cfg: Config) -> anyhow::Result<Arc<Self>> {
        let mut builder = reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(cfg.upstream_connect_timeout_secs))
            .pool_idle_timeout(Duration::from_secs(cfg.upstream_idle_timeout_secs))
            .pool_max_idle_per_host(64)
            .tcp_keepalive(Duration::from_secs(30));

        if let Some(ca_path) = &cfg.extra_ca_cert_path {
            let pem = std::fs::read(ca_path)?;
            let cert = reqwest::Certificate::from_pem(&pem)?;
            builder = builder.add_root_certificate(cert);
        }

        let client = builder.build()?;
        let tokenizer = SharedTokenizerEngine::new(&cfg);
        Ok(Arc::new(Self {
            cfg,
            tokenizer,
            metrics: Arc::new(Metrics::default()),
            client,
        }))
    }
}

struct InFlightGuard {
    metrics: Arc<Metrics>,
}

impl InFlightGuard {
    fn new(metrics: Arc<Metrics>) -> Self {
        metrics.in_flight.fetch_add(1, Ordering::Relaxed);
        Self { metrics }
    }
}

impl Drop for InFlightGuard {
    fn drop(&mut self) {
        self.metrics.in_flight.fetch_sub(1, Ordering::Relaxed);
    }
}

pub fn build_router(state: Arc<AppState>) -> Router {
    Router::new()
        .route("/healthz", get(healthz_handler))
        .route("/health/liveliness", get(healthz_handler))
        .route("/metrics", get(metrics_handler))
        .fallback(proxy_handler)
        .layer(axum::extract::DefaultBodyLimit::disable())
        .with_state(state)
}

async fn healthz_handler(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    Json(json!({
        "status": "ok",
        "adapter_enabled": state.cfg.adapter_enabled,
        "tokenizer_loaded": state.tokenizer.is_loaded(),
        "tokenizer_cache_entries": state.tokenizer.cache_entries(),
        "in_flight": state.metrics.in_flight.load(Ordering::Relaxed),
    }))
}

async fn metrics_handler(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let body = state
        .metrics
        .render_prometheus(state.tokenizer.cache_entries());
    (
        StatusCode::OK,
        [(
            http::header::CONTENT_TYPE,
            "text/plain; version=0.0.4; charset=utf-8",
        )],
        body,
    )
}

fn is_hop_by_hop_or_excluded_req_header(name: &HeaderName) -> bool {
    let s = name.as_str();
    matches!(
        s,
        "host"
            | "connection"
            | "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailers"
            | "transfer-encoding"
            | "upgrade"
            | "content-length"
            | "accept-encoding"
            | "x-fjd-keep-web-search"
    )
}

fn is_hop_by_hop_resp_header(name: &HeaderName) -> bool {
    let s = name.as_str();
    matches!(
        s,
        "connection"
            | "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailers"
            | "transfer-encoding"
            | "upgrade"
    )
}

fn resolve_keep_web_search(
    endpoint: EndpointKind,
    headers: &HeaderMap,
    cfg: &Config,
) -> bool {
    if let Some(val) = headers
        .get("x-fjd-keep-web-search")
        .and_then(|v| v.to_str().ok())
    {
        return !matches!(
            val.trim().to_ascii_lowercase().as_str(),
            "0" | "false" | "no" | "off"
        );
    }
    if !cfg.upstream_supports_web_search() {
        return false;
    }
    matches!(endpoint, EndpointKind::Messages | EndpointKind::Responses)
}

fn build_upstream_url(base: &str, path_and_query: &str) -> String {
    let base_trimmed = base.trim_end_matches('/');
    if path_and_query.starts_with('/') {
        format!("{base_trimmed}{path_and_query}")
    } else {
        format!("{base_trimmed}/{path_and_query}")
    }
}

async fn proxy_handler(State(state): State<Arc<AppState>>, req: Request) -> Response {
    let _guard = InFlightGuard::new(Arc::clone(&state.metrics));

    let method = req.method().clone();
    let uri = req.uri().clone();
    let path = uri.path().to_string();
    let path_and_query = uri
        .path_and_query()
        .map(|pq| pq.as_str().to_string())
        .unwrap_or_else(|| path.clone());
    let headers = req.headers().clone();

    let endpoint = if method == Method::POST {
        EndpointKind::from_path(&path)
    } else {
        EndpointKind::Passthrough
    };

    let upstream_url = build_upstream_url(&state.cfg.upstream_base_url, &path_and_query);

    if !endpoint.is_adapted() || !state.cfg.adapter_enabled {
        return forward_passthrough(&state, method, &upstream_url, &headers, req.into_body()).await;
    }

    // Read request body with hard physical size shield (+1 byte to detect overflow)
    let limit = if state.cfg.max_body_bytes > 0 {
        state.cfg.max_body_bytes.saturating_add(1)
    } else {
        64 * 1024 * 1024
    };
    let raw_body = match axum::body::to_bytes(req.into_body(), limit).await {
        Ok(b) => b,
        Err(_) => {
            state
                .metrics
                .ev_ctx_limit_400
                .fetch_add(1, Ordering::Relaxed);
            state.metrics.record_status(endpoint.as_metric_label(), 400);
            let limit_mb = state.cfg.max_body_bytes as f64 / 1_000_000.0;
            return build_context_length_exceeded_response(
                endpoint,
                format!(
                    "prompt is too long: request body too large (> {limit_mb:.1} MB limit). \
                     Please reduce attachment/input size or compact the conversation."
                ),
            );
        }
    };

    if state.cfg.max_body_bytes > 0 && raw_body.len() > state.cfg.max_body_bytes {
        state
            .metrics
            .ev_ctx_limit_400
            .fetch_add(1, Ordering::Relaxed);
        state.metrics.record_status(endpoint.as_metric_label(), 400);
        let body_mb = raw_body.len() as f64 / 1_000_000.0;
        let limit_mb = state.cfg.max_body_bytes as f64 / 1_000_000.0;
        return build_context_length_exceeded_response(
            endpoint,
            format!(
                "prompt is too long: request body too large (~{body_mb:.1} MB > {limit_mb:.1} MB limit). \
                 Please reduce attachment/input size or compact the conversation."
            ),
        );
    }

    let t_pre = Instant::now();
    let mut parsed_root_for_diag: Option<serde_json::Map<String, Value>> = None;
    let mut request_chars: usize = 0;
    let mut body_mutated = false;

    let outbound_body: Bytes = match serde_json::from_slice::<Value>(&raw_body) {
        Ok(Value::Object(mut root)) => {
            request_chars = estimate_request_chars(&root);

            // 1. Char-level body size guard (matches Python _check_input_token_limit_fast)
            if state.cfg.max_body_bytes > 0 && request_chars > state.cfg.max_body_bytes {
                state
                    .metrics
                    .ev_ctx_limit_400
                    .fetch_add(1, Ordering::Relaxed);
                state.metrics.record_status(endpoint.as_metric_label(), 400);
                let chars_mb = request_chars as f64 / 1_000_000.0;
                let limit_mb = state.cfg.max_body_bytes as f64 / 1_000_000.0;
                return build_context_length_exceeded_response(
                    endpoint,
                    format!(
                        "prompt is too long: request body too large (~{chars_mb:.1} MB > {limit_mb:.1} MB limit). \
                         Please reduce attachment/input size or compact the conversation."
                    ),
                );
            }

            // 2. DoS shield: > fast_reject_chars -> immediate 400 without BPE
            if state.cfg.fast_reject_chars > 0 && request_chars > state.cfg.fast_reject_chars {
                let est_toks = request_chars / 3;
                state
                    .metrics
                    .ev_tok_fast_reject
                    .fetch_add(1, Ordering::Relaxed);
                state
                    .metrics
                    .ev_ctx_limit_400
                    .fetch_add(1, Ordering::Relaxed);
                state.metrics.record_status(endpoint.as_metric_label(), 400);
                return build_context_length_exceeded_response(
                    endpoint,
                    format!(
                        "prompt is too long: this model's maximum context length is 1048576 tokens \
                         (estimated ~{est_toks} tokens from {request_chars} chars). \
                         Please compact the conversation or shorten the input."
                    ),
                );
            }

            // 3. Input token limit check (boundary zone >= 2.4M chars)
            let mut exact_input: Option<u64> = None;
            let mut prescreen_upper: Option<u64> = None;
            if state.cfg.max_input_tokens > 0 && request_chars >= 2_400_000 {
                let safe_limit = state.cfg.max_input_tokens.saturating_sub(65_536);
                let est = state
                    .tokenizer
                    .estimate_input_tokens(&root, request_chars, Some(safe_limit), &state.metrics)
                    .await;
                if est.tokens > state.cfg.max_input_tokens {
                    state
                        .metrics
                        .ev_ctx_limit_400
                        .fetch_add(1, Ordering::Relaxed);
                    state.metrics.record_status(endpoint.as_metric_label(), 400);
                    return build_context_length_exceeded_response(
                        endpoint,
                        format!(
                            "prompt is too long: this model's maximum context length is 1048576 tokens \
                             (estimated {} tokens). Please compact the conversation or shorten the input.",
                            est.tokens
                        ),
                    );
                }
                if est.is_exact {
                    exact_input = Some(est.tokens);
                } else {
                    prescreen_upper = Some(est.tokens);
                }
            }

            // 4. Static max_completion_tokens cap (optional env) & omit oversized (>131k) OpenAI max_tokens
            if state.cfg.max_completion_tokens_cap > 0
                && clamp_token_limits(&mut root, state.cfg.max_completion_tokens_cap)
            {
                state
                    .metrics
                    .ev_static_cap_clamped
                    .fetch_add(1, Ordering::Relaxed);
                body_mutated = true;
            }
            if strip_oversized_openai_max_tokens(
                &mut root,
                matches!(endpoint, EndpointKind::Messages),
                state.cfg.omit_oversized_max_tokens_threshold,
            ) {
                body_mutated = true;
            }

            // 5. Dynamic output headroom clamp
            // Never over-clamp using a fuzzy +12% prescreen upper bound: only skip exact BPE
            // when even the conservative upper bound fits comfortably within (budget - max_requested).
            if state.cfg.dynamic_headroom_enabled {
                if let Some((budget, min_output, max_requested, is_implicit)) =
                    resolve_headroom_params(&root, &state.cfg)
                {
                    if (((request_chars as u64).saturating_mul(3)) / 4).saturating_add(max_requested) > budget {
                        let safe_headroom = budget.saturating_sub(max_requested);
                        let maybe_toks = if let Some(t) = exact_input {
                            Some(t)
                        } else if prescreen_upper.is_some_and(|u| u <= safe_headroom) {
                            None
                        } else {
                            let est = state
                                .tokenizer
                                .estimate_input_tokens(
                                    &root,
                                    request_chars,
                                    Some(safe_headroom),
                                    &state.metrics,
                                )
                                .await;
                            if est.tokens <= safe_headroom {
                                None
                            } else {
                                Some(est.tokens)
                            }
                        };
                        if let Some(toks) = maybe_toks {
                            let available = min_output.max(budget.saturating_sub(toks));
                            if max_requested > available
                                && apply_headroom_limit(
                                    &mut root,
                                    available,
                                    min_output,
                                    is_implicit,
                                    state.cfg.implicit_inject_cap,
                                )
                            {
                                state
                                    .metrics
                                    .ev_headroom_clamped
                                    .fetch_add(1, Ordering::Relaxed);
                                body_mutated = true;
                            }
                        }
                    }
                }
            }

            // 6. Single-pass outbound sanitization (COW-aware)
            let keep_web_search = resolve_keep_web_search(endpoint, &headers, &state.cfg);
            let san = apply_outbound_sanitization(&mut root, keep_web_search);
            if san.messages_mutated {
                state
                    .metrics
                    .ev_sanitize_mutated
                    .fetch_add(1, Ordering::Relaxed);
            } else if root.contains_key("messages") {
                state
                    .metrics
                    .ev_sanitize_cow_hit
                    .fetch_add(1, Ordering::Relaxed);
            }
            if san.tools_mutated {
                state
                    .metrics
                    .ev_tools_mutated
                    .fetch_add(1, Ordering::Relaxed);
            }
            if san.params_stripped {
                state
                    .metrics
                    .ev_params_stripped
                    .fetch_add(1, Ordering::Relaxed);
            }
            if san.json_keyword_injected {
                state
                    .metrics
                    .ev_json_keyword_injected
                    .fetch_add(1, Ordering::Relaxed);
            }
            if san.mutated {
                body_mutated = true;
            }

            let out = if body_mutated {
                state
                    .metrics
                    .ev_body_reserialized
                    .fetch_add(1, Ordering::Relaxed);
                match serde_json::to_vec(&root) {
                    Ok(v) => Bytes::from(v),
                    Err(_) => raw_body,
                }
            } else {
                state
                    .metrics
                    .ev_body_zero_reserialize
                    .fetch_add(1, Ordering::Relaxed);
                raw_body
            };

            if state.cfg.diag_log_dir.is_some() {
                parsed_root_for_diag = Some(root);
            }
            out
        }
        _ => raw_body,
    };

    state
        .metrics
        .hist_preflight
        .observe_secs(t_pre.elapsed().as_secs_f64());

    // 7. Forward to upstream with HTTP/2 connection pooling & zero-copy SSE streaming
    let mut up_req = state.client.request(method, &upstream_url);
    for (k, v) in headers.iter() {
        if !is_hop_by_hop_or_excluded_req_header(k) {
            up_req = up_req.header(k, v);
        }
    }
    up_req = up_req.header("accept-encoding", "identity");
    up_req = up_req.body(outbound_body);

    let up_resp = match up_req.send().await {
        Ok(r) => r,
        Err(err) => {
            warn!(error = %err, url = %upstream_url, "upstream request failed");
            state.metrics.record_status(endpoint.as_metric_label(), 502);
            return (
                StatusCode::BAD_GATEWAY,
                Json(json!({
                    "error": {
                        "message": format!("fjd-maas-egress upstream error: {err}"),
                        "type": "upstream_connection_error",
                    }
                })),
            )
                .into_response();
        }
    };

    let status = up_resp.status();
    let status_u16 = status.as_u16();

    // Fast path: 2xx (and 1xx/3xx) -> ZERO-COPY streaming directly back to LiteLLM
    if status_u16 < 400 {
        state
            .metrics
            .record_status(endpoint.as_metric_label(), status_u16);
        let mut resp_builder = Response::builder().status(status);
        for (k, v) in up_resp.headers().iter() {
            if !is_hop_by_hop_resp_header(k) {
                resp_builder = resp_builder.header(k, v);
            }
        }
        resp_builder = resp_builder.header("x-fjd-egress", "1");
        if body_mutated {
            resp_builder = resp_builder.header("x-fjd-egress-mutated", "1");
        }
        let body = Body::from_stream(up_resp.bytes_stream());
        return resp_builder.body(body).unwrap_or_else(|_| {
            (StatusCode::INTERNAL_SERVER_ERROR, "response build error").into_response()
        });
    }

    // Error path (>= 400): inspect bounded error body for 400001 / 413001 normalization
    let up_headers = up_resp.headers().clone();
    let err_bytes = read_bounded_error_bytes(up_resp, MAX_ERROR_BODY_INSPECT_BYTES).await;
    let err_text = String::from_utf8_lossy(&err_bytes);

    if should_log_400001_diag(&err_text) {
        if let (Some(diag_dir), Some(root)) = (&state.cfg.diag_log_dir, &parsed_root_for_diag) {
            let record = build_redacted_shape(
                root,
                endpoint,
                &state.cfg.upstream_base_url,
                &err_text,
            );
            spawn_write_diag(diag_dir.clone(), record, Arc::clone(&state.metrics));
        }
    }

    match classify_upstream_error(status_u16, &err_text, request_chars, &state.cfg) {
        UpstreamErrorMatch::ContextLimit400001 => {
            state
                .metrics
                .ev_err_400001_translated
                .fetch_add(1, Ordering::Relaxed);
            state.metrics.record_status(endpoint.as_metric_label(), 400);
            let snippet: String = err_text.chars().take(260).collect();
            return build_context_length_exceeded_response(
                endpoint,
                format!(
                    "prompt is too long: this model's maximum context length was exceeded ({snippet}). \
                     Please compact the conversation or shorten the input."
                ),
            );
        }
        UpstreamErrorMatch::BodyTooLarge413001 => {
            state
                .metrics
                .ev_err_413001_translated
                .fetch_add(1, Ordering::Relaxed);
            state.metrics.record_status(endpoint.as_metric_label(), 400);
            let snippet: String = err_text.chars().take(260).collect();
            return build_context_length_exceeded_response(
                endpoint,
                format!(
                    "prompt is too long: this model's maximum context length was exceeded ({snippet}). \
                     Please compact the conversation or shorten the input."
                ),
            );
        }
        UpstreamErrorMatch::None => {}
    }

    state
        .metrics
        .record_status(endpoint.as_metric_label(), status_u16);
    let mut resp_builder = Response::builder().status(status);
    for (k, v) in up_headers.iter() {
        if !is_hop_by_hop_resp_header(k) && k != http::header::CONTENT_LENGTH {
            resp_builder = resp_builder.header(k, v);
        }
    }
    resp_builder = resp_builder.header("x-fjd-egress", "1");
    resp_builder = resp_builder.header(
        http::header::CONTENT_LENGTH,
        HeaderValue::from_str(&err_bytes.len().to_string())
            .unwrap_or_else(|_| HeaderValue::from_static("0")),
    );
    resp_builder.body(Body::from(err_bytes)).unwrap_or_else(|_| {
        (StatusCode::INTERNAL_SERVER_ERROR, "response build error").into_response()
    })
}

async fn forward_passthrough(
    state: &Arc<AppState>,
    method: Method,
    upstream_url: &str,
    headers: &HeaderMap,
    body: Body,
) -> Response {
    state.metrics.record_status("passthrough", 200);
    let raw = match axum::body::to_bytes(body, 64 * 1024 * 1024).await {
        Ok(b) => b,
        Err(_) => return (StatusCode::PAYLOAD_TOO_LARGE, "payload too large").into_response(),
    };
    let mut up_req = state.client.request(method, upstream_url);
    for (k, v) in headers.iter() {
        if !is_hop_by_hop_or_excluded_req_header(k) {
            up_req = up_req.header(k, v);
        }
    }
    up_req = up_req.header("accept-encoding", "identity").body(raw);
    match up_req.send().await {
        Ok(up_resp) => {
            let status = up_resp.status();
            let mut resp_builder = Response::builder().status(status);
            for (k, v) in up_resp.headers().iter() {
                if !is_hop_by_hop_resp_header(k) {
                    resp_builder = resp_builder.header(k, v);
                }
            }
            resp_builder = resp_builder.header("x-fjd-egress", "1");
            resp_builder
                .body(Body::from_stream(up_resp.bytes_stream()))
                .unwrap_or_else(|_| {
                    (StatusCode::INTERNAL_SERVER_ERROR, "response build error").into_response()
                })
        }
        Err(err) => (
            StatusCode::BAD_GATEWAY,
            format!("fjd-maas-egress passthrough upstream error: {err}"),
        )
            .into_response(),
    }
}

async fn read_bounded_error_bytes(resp: reqwest::Response, max_bytes: usize) -> Bytes {
    use futures_util::StreamExt;
    let mut stream = resp.bytes_stream();
    let mut buf = Vec::with_capacity(4096);
    while let Some(Ok(chunk)) = stream.next().await {
        let remaining = max_bytes.saturating_sub(buf.len());
        if remaining == 0 {
            break;
        }
        let take = chunk.len().min(remaining);
        buf.extend_from_slice(&chunk[..take]);
    }
    Bytes::from(buf)
}
