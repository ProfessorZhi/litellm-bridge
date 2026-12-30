use std::path::Path;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Instant;

use moka::sync::Cache;
use serde_json::{Map, Value};
use tokenizers::Tokenizer;
use tokio::sync::Semaphore;
use tracing::{info, warn};

use crate::config::Config;
use crate::metrics::Metrics;

/// Compact 20-byte content-addressed chunk key: (char_len, 16-byte BLAKE3 digest).
/// Stores ZERO prompt text in RAM (~80 bytes/entry including moka metadata).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct ChunkKey {
    pub char_len: u32,
    pub blake3_16: [u8; 16],
}

impl ChunkKey {
    #[inline]
    pub fn from_chunk(text: &str) -> Self {
        let char_len = char_count(text) as u32;
        let digest = blake3::hash(text.as_bytes());
        let mut blake3_16 = [0u8; 16];
        blake3_16.copy_from_slice(&digest.as_bytes()[..16]);
        Self {
            char_len,
            blake3_16,
        }
    }
}

pub struct SharedTokenizerEngine {
    tokenizer: Option<Arc<Tokenizer>>,
    cache: Cache<ChunkKey, u32>,
    bpe_permits: Arc<Semaphore>,
    chunk_chars: usize,
    exact_miss_max_chars: usize,
    fast_reject_chars: usize,
    tokenizer_enabled: bool,
}

#[derive(Debug, Clone, Copy)]
pub struct TokenEstimate {
    pub tokens: u64,
    pub is_exact: bool,
}

impl SharedTokenizerEngine {
    pub fn new(cfg: &Config) -> Self {
        let tokenizer = if cfg.tokenizer_enabled {
            load_tokenizer(&cfg.tokenizer_path)
        } else {
            info!("TENCENT_MAAS_TOKENIZER_ENABLED=false; skipping DeepSeek tokenizer load");
            None
        };
        let cache = Cache::builder()
            .max_capacity(cfg.token_cache_max_entries)
            .build();
        Self {
            tokenizer,
            cache,
            bpe_permits: Arc::new(Semaphore::new(cfg.tokenizer_concurrency.max(1))),
            chunk_chars: cfg.token_chunk_chars.max(2048),
            exact_miss_max_chars: cfg.exact_miss_max_chars,
            fast_reject_chars: cfg.fast_reject_chars,
            tokenizer_enabled: cfg.tokenizer_enabled,
        }
    }

    pub fn is_loaded(&self) -> bool {
        self.tokenizer.is_some()
    }

    pub fn cache_entries(&self) -> u64 {
        self.cache.run_pending_tasks();
        self.cache.entry_count()
    }

    /// Estimate input tokens using the exact 3-tier strategy from tencent_maas_adapter.py,
    /// backed by a single global lock-free TinyLFU cache shared across all LiteLLM workers.
    pub async fn estimate_input_tokens(
        &self,
        root: &Map<String, Value>,
        chars: usize,
        safe_threshold: Option<u64>,
        metrics: &Metrics,
    ) -> TokenEstimate {
        if self.fast_reject_chars > 0 && chars > self.fast_reject_chars {
            metrics.ev_tok_fast_reject.fetch_add(1, Ordering::Relaxed);
            return TokenEstimate {
                tokens: (chars / 3) as u64,
                is_exact: false,
            };
        }
        if !self.tokenizer_enabled {
            return TokenEstimate {
                tokens: (chars / 3) as u64,
                is_exact: false,
            };
        }
        let Some(tok) = self.tokenizer.as_ref().map(Arc::clone) else {
            return TokenEstimate {
                tokens: (chars / 3) as u64,
                is_exact: false,
            };
        };

        let t0 = Instant::now();
        let (borrowed_parts, owned_tools, overhead) = collect_request_parts(root);
        let mut all_parts: Vec<&str> = borrowed_parts;
        if let Some(ref ts) = owned_tools {
            if !ts.is_empty() {
                all_parts.push(ts.as_str());
            }
        }
        if all_parts.is_empty() {
            return TokenEstimate {
                tokens: (chars / 3) as u64,
                is_exact: false,
            };
        }

        // Zero-copy slice chunking: 0 String allocations on cache hits!
        let chunks = split_parts_into_chunks(&all_parts, self.chunk_chars);
        let mut hit_tokens: u64 = 0;
        let mut hit_count: u64 = 0;
        let mut miss_items: Vec<(String, ChunkKey, usize)> = Vec::new();
        let mut miss_chars: usize = 0;

        for chunk in chunks {
            let key = ChunkKey::from_chunk(chunk);
            if let Some(cached) = self.cache.get(&key) {
                hit_tokens += cached as u64;
                hit_count += 1;
            } else {
                let clen = key.char_len as usize;
                miss_chars += clen;
                miss_items.push((chunk.to_owned(), key, clen));
            }
        }

        if hit_count > 0 {
            metrics
                .ev_tok_cache_hit
                .fetch_add(hit_count, Ordering::Relaxed);
        }
        if !miss_items.is_empty() {
            metrics
                .ev_tok_cache_miss
                .fetch_add(miss_items.len() as u64, Ordering::Relaxed);
        }

        if miss_items.is_empty() {
            metrics
                .hist_tokenizer_exact
                .observe_secs(t0.elapsed().as_secs_f64());
            return TokenEstimate {
                tokens: hit_tokens + overhead,
                is_exact: true,
            };
        }

        // Acquire bounded BPE concurrency permit so giant cold payloads cannot starve runtime
        let _permit = self.bpe_permits.acquire().await.ok();

        let exact_miss_cap = self.exact_miss_max_chars;
        let cache_clone = self.cache.clone();

        // Run BPE on Tokio blocking pool (pure Rust, zero Python GIL, bounded concurrency)
        let result = tokio::task::spawn_blocking(move || {
            // Tier 2: Stratified 6x8KB cold pre-screen (+12% cushion)
            if let Some(safe) = safe_threshold {
                if exact_miss_cap > 0 && miss_chars > exact_miss_cap {
                    let upper_miss = sample_miss_chunks_upper_bound(&tok, &miss_items, miss_chars);
                    let est_upper = hit_tokens + upper_miss + overhead;
                    if est_upper <= safe {
                        return (est_upper, true);
                    }
                }
            }

            // Tier 3: Exact chunk-by-chunk streaming BPE + populate global shared cache
            let mut exact_miss_tokens: u64 = 0;
            for (text, key, _) in &miss_items {
                let n = encode_fast_len(&tok, text);
                exact_miss_tokens += n as u64;
                cache_clone.insert(*key, n);
            }
            (hit_tokens + exact_miss_tokens + overhead, false)
        })
        .await;

        match result {
            Ok((total, was_prescreen)) => {
                if was_prescreen {
                    metrics
                        .ev_tok_prescreen_skip
                        .fetch_add(1, Ordering::Relaxed);
                    metrics
                        .hist_tokenizer_prescreen
                        .observe_secs(t0.elapsed().as_secs_f64());
                } else {
                    metrics.ev_tok_exact_run.fetch_add(1, Ordering::Relaxed);
                    metrics
                        .hist_tokenizer_exact
                        .observe_secs(t0.elapsed().as_secs_f64());
                }
                TokenEstimate {
                    tokens: total,
                    is_exact: !was_prescreen,
                }
            }
            Err(_) => TokenEstimate {
                tokens: (chars / 3) as u64,
                is_exact: false,
            },
        }
    }
}

fn load_tokenizer(path: &Path) -> Option<Arc<Tokenizer>> {
    if !path.is_file() {
        warn!(
            path = %path.display(),
            "deepseek_tokenizer.json not found; falling back to char heuristic"
        );
        return None;
    }
    let t0 = Instant::now();
    match Tokenizer::from_file(path) {
        Ok(tok) => {
            info!(
                path = %path.display(),
                vocab_size = tok.get_vocab_size(true),
                elapsed_ms = t0.elapsed().as_millis(),
                "loaded shared DeepSeek BPE tokenizer"
            );
            Some(Arc::new(tok))
        }
        Err(err) => {
            warn!(
                path = %path.display(),
                error = %err,
                "failed to load deepseek_tokenizer.json; falling back to char heuristic"
            );
            None
        }
    }
}

#[inline]
pub fn char_count(s: &str) -> usize {
    if s.is_ascii() {
        s.len()
    } else {
        s.chars().count()
    }
}

#[inline]
fn encode_fast_len(tok: &Tokenizer, text: &str) -> u32 {
    match tok.encode_fast(text, false) {
        Ok(enc) => enc.len() as u32,
        Err(_) => (char_count(text) / 3) as u32,
    }
}

fn slice_first_chars(s: &str, max_chars: usize) -> &str {
    if s.is_ascii() {
        let end = s.len().min(max_chars);
        &s[..end]
    } else {
        match s.char_indices().nth(max_chars) {
            Some((byte_idx, _)) => &s[..byte_idx],
            None => s,
        }
    }
}

fn sample_miss_chunks_upper_bound(
    tok: &Tokenizer,
    miss_items: &[(String, ChunkKey, usize)],
    miss_chars: usize,
) -> u64 {
    let n_items = miss_items.len();
    if n_items == 0 {
        return 0;
    }
    let sample_count = n_items.min(6);
    let mut s_chars: usize = 0;
    let mut s_toks: u64 = 0;

    if sample_count == n_items {
        for (text, _, _) in miss_items {
            let sl = slice_first_chars(text, 8192);
            s_chars += char_count(sl);
            s_toks += encode_fast_len(tok, sl) as u64;
        }
    } else {
        for k in 0..sample_count {
            let idx = (k * (n_items - 1)) / (sample_count - 1).max(1);
            let sl = slice_first_chars(&miss_items[idx].0, 8192);
            s_chars += char_count(sl);
            s_toks += encode_fast_len(tok, sl) as u64;
        }
    }

    if s_chars == 0 {
        return (miss_chars / 3) as u64;
    }
    let rate = s_toks as f64 / s_chars as f64;
    ((miss_chars as f64) * rate * 1.12) as u64 + 64
}

pub fn split_parts_into_chunks<'a>(parts: &[&'a str], chunk_chars: usize) -> Vec<&'a str> {
    let mut chunks = Vec::with_capacity(parts.len());
    for &p in parts {
        if p.is_empty() {
            continue;
        }
        if p.is_ascii() {
            if p.len() <= chunk_chars {
                chunks.push(p);
            } else {
                let bytes = p.as_bytes();
                let mut i = 0;
                while i < bytes.len() {
                    let end = (i + chunk_chars).min(bytes.len());
                    chunks.push(&p[i..end]);
                    i = end;
                }
            }
        } else {
            let mut start_byte = 0usize;
            let mut count = 0usize;
            for (byte_idx, _) in p.char_indices() {
                if count == chunk_chars {
                    chunks.push(&p[start_byte..byte_idx]);
                    start_byte = byte_idx;
                    count = 0;
                }
                count += 1;
            }
            if start_byte < p.len() {
                chunks.push(&p[start_byte..]);
            }
        }
    }
    chunks
}

/// Exact port of Python `_estimate_json_obj_chars(val, depth=0)` (zero-allocation approximate JSON char len).
pub fn estimate_json_obj_chars(val: &Value, depth: usize) -> usize {
    if depth > 8 {
        return 4;
    }
    match val {
        Value::Null => 4,
        Value::String(s) => char_count(s) + 2,
        Value::Number(_) | Value::Bool(_) => 6,
        Value::Array(arr) => {
            let mut total = 2usize;
            for item in arr {
                total += estimate_json_obj_chars(item, depth + 1) + 1;
            }
            total
        }
        Value::Object(map) => {
            let mut total = 2usize;
            for (k, v) in map {
                total += char_count(k) + 4 + estimate_json_obj_chars(v, depth + 1);
            }
            total
        }
    }
}

const IMAGE_BLOCK_EST_CHARS: usize = 6_000;
const IMAGE_BLOCK_EST_TOKENS: u64 = 2_000;

#[inline]
fn is_image_block(map: &Map<String, Value>) -> bool {
    map.get("type")
        .and_then(Value::as_str)
        .is_some_and(|t| matches!(t, "image_url" | "image" | "input_image"))
}

/// Exact port of Python `_estimate_value_chars(val, depth=0)`.
pub fn estimate_value_chars(val: &Value, depth: usize) -> usize {
    if depth > 4 {
        return 0;
    }
    match val {
        Value::Null => 0,
        Value::String(s) => char_count(s),
        Value::Array(arr) => arr
            .iter()
            .map(|item| estimate_value_chars(item, depth + 1))
            .sum(),
        Value::Object(map) => {
            if is_image_block(map) {
                return IMAGE_BLOCK_EST_CHARS;
            }
            let mut total = 0usize;
            for key in [
                "text",
                "content",
                "output",
                "arguments",
                "thinking",
                "reasoning",
                "reasoning_content",
                "summary",
                "encrypted_content",
                "input_text",
                "output_text",
            ] {
                if let Some(v) = map.get(key) {
                    total += estimate_value_chars(v, depth + 1);
                }
            }
            if let Some(inp) = map.get("input") {
                total += estimate_json_obj_chars(inp, 0);
            }
            if let Some(Value::Object(fn_obj)) = map.get("function") {
                if let Some(Value::String(args)) = fn_obj.get("arguments") {
                    total += char_count(args);
                }
            }
            if let Some(Value::Array(tcs)) = map.get("tool_calls") {
                for tc in tcs {
                    total += estimate_value_chars(tc, depth + 1);
                }
            }
            total
        }
        _ => 0,
    }
}

pub fn estimate_extra_overhead_chars(root: &Map<String, Value>) -> usize {
    let mut chars = 0usize;
    for field in ["instructions", "system"] {
        if let Some(val) = root.get(field) {
            match val {
                Value::String(s) => chars += char_count(s),
                Value::Array(_) => chars += estimate_value_chars(val, 0),
                _ => {}
            }
        }
    }
    if let Some(Value::Array(tools)) = root.get("tools") {
        if !tools.is_empty() {
            chars += estimate_json_obj_chars(&Value::Array(tools.clone()), 0);
        }
    }
    chars
}

/// Exact port of Python `_estimate_request_chars(kwargs)`.
pub fn estimate_request_chars(root: &Map<String, Value>) -> usize {
    let mut chars = match root.get("messages") {
        Some(v @ Value::Array(_)) => estimate_value_chars(v, 0),
        _ => 0,
    };
    if chars == 0 {
        if let Some(raw_input) = root.get("input") {
            match raw_input {
                Value::String(s) => chars = char_count(s),
                Value::Array(_) => chars = estimate_value_chars(raw_input, 0),
                _ => {}
            }
        }
    }
    // Zero-clone overhead estimation for tools
    for field in ["instructions", "system"] {
        if let Some(val) = root.get(field) {
            match val {
                Value::String(s) => chars += char_count(s),
                Value::Array(_) => chars += estimate_value_chars(val, 0),
                _ => {}
            }
        }
    }
    if let Some(val @ Value::Array(tools)) = root.get("tools") {
        if !tools.is_empty() {
            chars += estimate_json_obj_chars(val, 0);
        }
    }
    chars
}

/// Zero-copy walk of arbitrary JSON structures (e.g. Anthropic `tool_use.input` dicts).
fn collect_json_strings<'a>(val: &'a Value, out: &mut Vec<&'a str>, depth: usize) {
    if depth > 8 {
        return;
    }
    match val {
        Value::String(s) => {
            if !s.is_empty() {
                out.push(s.as_str());
            }
        }
        Value::Array(arr) => {
            for item in arr {
                collect_json_strings(item, out, depth + 1);
            }
        }
        Value::Object(map) => {
            for (k, v) in map {
                if !k.is_empty() {
                    out.push(k.as_str());
                }
                collect_json_strings(v, out, depth + 1);
            }
        }
        _ => {}
    }
}

/// Exact port of Python `_collect_text_fragments(val, out, depth=0)` with zero-copy `&str` borrowing.
fn collect_text_fragments<'a>(
    val: &'a Value,
    out: &mut Vec<&'a str>,
    depth: usize,
    image_count: &mut u64,
) {
    if depth > 6 {
        return;
    }
    match val {
        Value::String(s) => {
            if !s.is_empty() {
                out.push(s.as_str());
            }
        }
        Value::Array(arr) => {
            for item in arr {
                collect_text_fragments(item, out, depth + 1, image_count);
            }
        }
        Value::Object(map) => {
            if is_image_block(map) {
                *image_count += 1;
                return;
            }
            for key in [
                "role",
                "name",
                "text",
                "content",
                "output",
                "arguments",
                "thinking",
                "reasoning",
                "reasoning_content",
                "summary",
                "input_text",
                "output_text",
            ] {
                if let Some(v) = map.get(key) {
                    collect_text_fragments(v, out, depth + 1, image_count);
                }
            }
            if let Some(inp) = map.get("input") {
                collect_json_strings(inp, out, 0);
            }
            if let Some(Value::Object(fn_obj)) = map.get("function") {
                if let Some(v) = fn_obj.get("name") {
                    collect_text_fragments(v, out, depth + 1, image_count);
                }
                if let Some(v) = fn_obj.get("arguments") {
                    collect_text_fragments(v, out, depth + 1, image_count);
                }
            }
            if let Some(tcs @ Value::Array(_)) = map.get("tool_calls") {
                collect_text_fragments(tcs, out, depth + 1, image_count);
            }
        }
        _ => {}
    }
}

fn collect_request_parts<'a>(root: &'a Map<String, Value>) -> (Vec<&'a str>, Option<String>, u64) {
    let mut parts = Vec::new();
    let mut owned_tools: Option<String> = None;
    let mut overhead: u64 = 0;
    let mut image_count: u64 = 0;

    if let Some(msgs_val @ Value::Array(msgs)) = root.get("messages") {
        if !msgs.is_empty() {
            overhead += (msgs.len() as u64) * 4;
            collect_text_fragments(msgs_val, &mut parts, 0, &mut image_count);
        }
    } else if let Some(raw_input) = root.get("input") {
        match raw_input {
            Value::String(s) => {
                overhead += 4;
                if !s.is_empty() {
                    parts.push(s.as_str());
                }
            }
            Value::Array(arr) if !arr.is_empty() => {
                overhead += (arr.len() as u64) * 4;
                collect_text_fragments(raw_input, &mut parts, 0, &mut image_count);
            }
            _ => {}
        }
    }

    for field in ["instructions", "system"] {
        if let Some(val) = root.get(field) {
            if !val.is_null() {
                overhead += 4;
                collect_text_fragments(val, &mut parts, 0, &mut image_count);
            }
        }
    }

    if image_count > 0 {
        overhead += image_count * IMAGE_BLOCK_EST_TOKENS;
    }

    if let Some(tools_val @ Value::Array(tools)) = root.get("tools") {
        if !tools.is_empty() {
            overhead += (tools.len() as u64) * 8;
            if let Ok(serialized) = serde_json::to_string(tools_val) {
                owned_tools = Some(serialized);
            }
        }
    }

    (parts, owned_tools, overhead)
}
