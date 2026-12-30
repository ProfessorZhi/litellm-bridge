use std::env;
use std::path::PathBuf;

#[derive(Debug, Clone)]
pub struct Config {
    pub listen_addr: String,
    pub upstream_base_url: String,
    pub tokenizer_path: PathBuf,
    pub adapter_enabled: bool,
    pub tokenizer_enabled: bool,
    pub dynamic_headroom_enabled: bool,
    pub allow_web_search_upstream: Option<bool>,
    pub max_input_tokens: u64,
    pub context_window: u64,
    pub headroom_margin: u64,
    pub min_output_tokens: u64,
    pub implicit_max_output_tokens: u64,
    pub implicit_inject_cap: u64,
    pub omit_oversized_max_tokens_threshold: u64,
    pub max_completion_tokens_cap: u64,
    pub max_body_bytes: usize,
    pub fast_reject_chars: usize,
    pub fallback_400001_min_chars: usize,
    pub token_cache_max_entries: u64,
    pub token_chunk_chars: usize,
    pub exact_miss_max_chars: usize,
    pub tokenizer_concurrency: usize,
    pub diag_log_dir: Option<PathBuf>,
    pub upstream_connect_timeout_secs: u64,
    pub upstream_idle_timeout_secs: u64,
    pub extra_ca_cert_path: Option<PathBuf>,
}

impl Default for Config {
    fn default() -> Self {
        let default_tok = {
            let repo_tok = PathBuf::from("../litellm/proxy/hooks/deepseek_tokenizer.json");
            if repo_tok.is_file() {
                repo_tok
            } else {
                PathBuf::from("assets/deepseek_tokenizer.json")
            }
        };
        Self {
            listen_addr: "0.0.0.0:4010".to_string(),
            upstream_base_url: "https://tokenhub.tencentmaas.com".to_string(),
            tokenizer_path: default_tok,
            adapter_enabled: true,
            tokenizer_enabled: true,
            dynamic_headroom_enabled: true,
            allow_web_search_upstream: None,
            max_input_tokens: 1_040_000,
            context_window: 1_048_576,
            headroom_margin: 81_920,
            min_output_tokens: 4_096,
            implicit_max_output_tokens: 0,
            implicit_inject_cap: 65_536,
            omit_oversized_max_tokens_threshold: 131_072,
            max_completion_tokens_cap: 0,
            max_body_bytes: 12_000_000,
            fast_reject_chars: 4_500_000,
            fallback_400001_min_chars: 1_800_000,
            token_cache_max_entries: 200_000,
            token_chunk_chars: 16_384,
            exact_miss_max_chars: 262_144,
            tokenizer_concurrency: 2,
            diag_log_dir: None,
            upstream_connect_timeout_secs: 15,
            upstream_idle_timeout_secs: 600,
            extra_ca_cert_path: None,
        }
    }
}

impl Config {
    pub fn from_env() -> Self {
        let mut cfg = Self::default();
        if let Ok(v) = env::var("EGRESS_LISTEN_ADDR") {
            let v = v.trim();
            if !v.is_empty() {
                cfg.listen_addr = v.to_string();
            }
        }
        if let Ok(v) = env::var("UPSTREAM_BASE_URL") {
            let v = v.trim().trim_end_matches('/');
            if !v.is_empty() {
                cfg.upstream_base_url = v.to_string();
            }
        }
        if let Ok(v) = env::var("DEEPSEEK_TOKENIZER_PATH") {
            let v = v.trim();
            if !v.is_empty() {
                cfg.tokenizer_path = PathBuf::from(v);
            }
        }
        cfg.adapter_enabled = env_bool("TENCENT_MAAS_ADAPTER_ENABLED", cfg.adapter_enabled);
        cfg.tokenizer_enabled = env_bool("TENCENT_MAAS_TOKENIZER_ENABLED", cfg.tokenizer_enabled);
        cfg.dynamic_headroom_enabled = env_bool(
            "TENCENT_MAAS_DYNAMIC_HEADROOM_ENABLED",
            cfg.dynamic_headroom_enabled,
        );
        if let Ok(v) = env::var("TENCENT_MAAS_ALLOW_WEB_SEARCH_UPSTREAM") {
            let s = v.trim().to_ascii_lowercase();
            if !s.is_empty() {
                cfg.allow_web_search_upstream =
                    Some(!matches!(s.as_str(), "0" | "false" | "no" | "off"));
            }
        }
        cfg.max_input_tokens = env_u64("TENCENT_MAAS_MAX_INPUT_TOKENS", cfg.max_input_tokens);
        cfg.context_window = env_u64("TENCENT_MAAS_CONTEXT_WINDOW", cfg.context_window);
        cfg.headroom_margin = env_u64("TENCENT_MAAS_HEADROOM_MARGIN", cfg.headroom_margin);
        cfg.min_output_tokens = env_u64("TENCENT_MAAS_MIN_OUTPUT_TOKENS", cfg.min_output_tokens);
        cfg.implicit_max_output_tokens = env_u64(
            "TENCENT_MAAS_IMPLICIT_MAX_OUTPUT_TOKENS",
            cfg.implicit_max_output_tokens,
        );
        cfg.implicit_inject_cap = env_u64(
            "TENCENT_MAAS_IMPLICIT_INJECT_CAP",
            cfg.implicit_inject_cap,
        );
        cfg.omit_oversized_max_tokens_threshold = env_u64(
            "TENCENT_MAAS_OMIT_OVERSIZED_MAX_TOKENS_THRESHOLD",
            cfg.omit_oversized_max_tokens_threshold,
        );
        cfg.max_completion_tokens_cap = env_u64(
            "TENCENT_MAAS_MAX_COMPLETION_TOKENS",
            cfg.max_completion_tokens_cap,
        );
        cfg.max_body_bytes = env_usize("TENCENT_MAAS_MAX_BODY_BYTES", cfg.max_body_bytes);
        cfg.fast_reject_chars = env_usize("TENCENT_MAAS_FAST_REJECT_CHARS", cfg.fast_reject_chars);
        cfg.fallback_400001_min_chars = env_usize(
            "TENCENT_MAAS_400001_FALLBACK_MIN_CHARS",
            cfg.fallback_400001_min_chars,
        );
        cfg.token_cache_max_entries = env_u64(
            "TENCENT_MAAS_TOKEN_CACHE_MAX_ENTRIES",
            cfg.token_cache_max_entries,
        );
        cfg.token_chunk_chars =
            env_usize("TENCENT_MAAS_TOKEN_CHUNK_CHARS", cfg.token_chunk_chars).max(2048);
        cfg.exact_miss_max_chars =
            env_usize("TENCENT_MAAS_EXACT_MISS_MAX_CHARS", cfg.exact_miss_max_chars);
        cfg.tokenizer_concurrency =
            env_usize("TENCENT_MAAS_TOKENIZER_CONCURRENCY", cfg.tokenizer_concurrency).max(1);

        if let Ok(v) = env::var("MAAS_DIAG_LOG_DIR") {
            let v = v.trim();
            if !v.is_empty() {
                cfg.diag_log_dir = Some(PathBuf::from(v));
            }
        }
        cfg.upstream_connect_timeout_secs = env_u64(
            "UPSTREAM_CONNECT_TIMEOUT_SECS",
            cfg.upstream_connect_timeout_secs,
        )
        .max(1);
        cfg.upstream_idle_timeout_secs = env_u64(
            "UPSTREAM_IDLE_TIMEOUT_SECS",
            cfg.upstream_idle_timeout_secs,
        )
        .max(10);
        if let Ok(v) = env::var("EXTRA_CA_CERT_PATH") {
            let v = v.trim();
            if !v.is_empty() {
                cfg.extra_ca_cert_path = Some(PathBuf::from(v));
            }
        }
        cfg
    }

    /// Whether the configured upstream supports native `web_search` on `/v1/messages` and `/v1/responses`.
    /// Matches Python `_supports_anthropic_web_search`: TokenHub CN allows it; TokenHub Intl does not.
    pub fn upstream_supports_web_search(&self) -> bool {
        if let Some(override_flag) = self.allow_web_search_upstream {
            return override_flag;
        }
        let lower = self.upstream_base_url.to_ascii_lowercase();
        lower.contains("tokenhub.tencentmaas.com") && !lower.contains("tokenhub-intl")
    }
}

fn env_bool(key: &str, default: bool) -> bool {
    match env::var(key) {
        Ok(v) => !matches!(
            v.trim().to_ascii_lowercase().as_str(),
            "0" | "false" | "no" | "off"
        ),
        Err(_) => default,
    }
}

fn env_u64(key: &str, default: u64) -> u64 {
    env::var(key)
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(default)
}

fn env_usize(key: &str, default: usize) -> usize {
    env::var(key)
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .unwrap_or(default)
}
