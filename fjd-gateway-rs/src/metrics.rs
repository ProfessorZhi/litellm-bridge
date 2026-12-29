use std::fmt::Write;
use std::sync::atomic::{AtomicI64, AtomicU64, Ordering};

const LATENCY_BUCKETS_US: [u64; 14] = [
    500,        // 0.0005s
    1_000,      // 0.001s
    2_500,      // 0.0025s
    5_000,      // 0.005s
    10_000,     // 0.01s
    25_000,     // 0.025s
    50_000,     // 0.05s
    100_000,    // 0.1s
    250_000,    // 0.25s
    500_000,    // 0.5s
    1_000_000,  // 1.0s
    2_500_000,  // 2.5s
    5_000_000,  // 5.0s
    10_000_000, // 10.0s
];

const LATENCY_BUCKET_LABELS: [&str; 14] = [
    "0.0005", "0.001", "0.0025", "0.005", "0.01", "0.025", "0.05", "0.1", "0.25", "0.5", "1.0",
    "2.5", "5.0", "10.0",
];

#[derive(Default)]
pub struct LatencyHist {
    buckets: [AtomicU64; 15], // 14 finite buckets + +Inf
    count: AtomicU64,
    sum_us: AtomicU64,
}

impl LatencyHist {
    pub fn observe_secs(&self, secs: f64) {
        let us = (secs.max(0.0) * 1_000_000.0) as u64;
        self.count.fetch_add(1, Ordering::Relaxed);
        self.sum_us.fetch_add(us, Ordering::Relaxed);
        for (idx, bound) in LATENCY_BUCKETS_US.iter().enumerate() {
            if us <= *bound {
                self.buckets[idx].fetch_add(1, Ordering::Relaxed);
            }
        }
        self.buckets[14].fetch_add(1, Ordering::Relaxed);
    }

    fn write_prom(&self, out: &mut String, metric: &str, stage: &str) {
        for (idx, le) in LATENCY_BUCKET_LABELS.iter().enumerate() {
            let v = self.buckets[idx].load(Ordering::Relaxed);
            let _ = writeln!(
                out,
                "{metric}_bucket{{stage=\"{stage}\",le=\"{le}\"}} {v}"
            );
        }
        let inf = self.buckets[14].load(Ordering::Relaxed);
        let _ = writeln!(out, "{metric}_bucket{{stage=\"{stage}\",le=\"+Inf\"}} {inf}");
        let sum_secs = self.sum_us.load(Ordering::Relaxed) as f64 / 1_000_000.0;
        let cnt = self.count.load(Ordering::Relaxed);
        let _ = writeln!(out, "{metric}_sum{{stage=\"{stage}\"}} {sum_secs:.6}");
        let _ = writeln!(out, "{metric}_count{{stage=\"{stage}\"}} {cnt}");
    }
}

#[derive(Default)]
pub struct Metrics {
    pub in_flight: AtomicI64,
    pub req_chat_2xx: AtomicU64,
    pub req_chat_4xx: AtomicU64,
    pub req_chat_5xx: AtomicU64,
    pub req_messages_2xx: AtomicU64,
    pub req_messages_4xx: AtomicU64,
    pub req_messages_5xx: AtomicU64,
    pub req_responses_2xx: AtomicU64,
    pub req_responses_4xx: AtomicU64,
    pub req_responses_5xx: AtomicU64,
    pub req_passthrough_total: AtomicU64,

    // Adapter stage latency histograms
    pub hist_preflight: LatencyHist,
    pub hist_tokenizer_prescreen: LatencyHist,
    pub hist_tokenizer_exact: LatencyHist,

    // Fine-grained patch event counters (low cardinality, fixed enums)
    pub ev_sanitize_cow_hit: AtomicU64,
    pub ev_sanitize_mutated: AtomicU64,
    pub ev_tools_mutated: AtomicU64,
    pub ev_params_stripped: AtomicU64,
    pub ev_json_keyword_injected: AtomicU64,
    pub ev_headroom_clamped: AtomicU64,
    pub ev_static_cap_clamped: AtomicU64,
    pub ev_tok_cache_hit: AtomicU64,
    pub ev_tok_cache_miss: AtomicU64,
    pub ev_tok_prescreen_skip: AtomicU64,
    pub ev_tok_exact_run: AtomicU64,
    pub ev_tok_fast_reject: AtomicU64,
    pub ev_ctx_limit_400: AtomicU64,
    pub ev_err_400001_translated: AtomicU64,
    pub ev_err_413001_translated: AtomicU64,
    pub ev_diag_written: AtomicU64,
    pub ev_body_zero_reserialize: AtomicU64,
    pub ev_body_reserialized: AtomicU64,
}

impl Metrics {
    pub fn record_status(&self, endpoint: &str, status: u16) {
        let counter = match (endpoint, status / 100) {
            ("chat", 2) => &self.req_chat_2xx,
            ("chat", 4) => &self.req_chat_4xx,
            ("chat", _) => &self.req_chat_5xx,
            ("messages", 2) => &self.req_messages_2xx,
            ("messages", 4) => &self.req_messages_4xx,
            ("messages", _) => &self.req_messages_5xx,
            ("responses", 2) => &self.req_responses_2xx,
            ("responses", 4) => &self.req_responses_4xx,
            ("responses", _) => &self.req_responses_5xx,
            _ => &self.req_passthrough_total,
        };
        counter.fetch_add(1, Ordering::Relaxed);
    }

    pub fn render_prometheus(&self, cache_entries: u64) -> String {
        let mut out = String::with_capacity(4096);
        out.push_str("# HELP fjd_egress_in_flight_requests Active in-flight HTTP requests\n");
        out.push_str("# TYPE fjd_egress_in_flight_requests gauge\n");
        let _ = writeln!(
            out,
            "fjd_egress_in_flight_requests {}",
            self.in_flight.load(Ordering::Relaxed)
        );

        out.push_str(
            "# HELP fjd_egress_tokenizer_cache_entries Entries in global shared BLAKE3 token cache\n",
        );
        out.push_str("# TYPE fjd_egress_tokenizer_cache_entries gauge\n");
        let _ = writeln!(out, "fjd_egress_tokenizer_cache_entries {cache_entries}");

        out.push_str("# HELP fjd_egress_requests_total Total requests by endpoint and status class\n");
        out.push_str("# TYPE fjd_egress_requests_total counter\n");
        let reqs = [
            ("chat", "2xx", &self.req_chat_2xx),
            ("chat", "4xx", &self.req_chat_4xx),
            ("chat", "5xx", &self.req_chat_5xx),
            ("messages", "2xx", &self.req_messages_2xx),
            ("messages", "4xx", &self.req_messages_4xx),
            ("messages", "5xx", &self.req_messages_5xx),
            ("responses", "2xx", &self.req_responses_2xx),
            ("responses", "4xx", &self.req_responses_4xx),
            ("responses", "5xx", &self.req_responses_5xx),
            ("passthrough", "all", &self.req_passthrough_total),
        ];
        for (ep, sc, ctr) in reqs {
            let _ = writeln!(
                out,
                "fjd_egress_requests_total{{endpoint=\"{ep}\",status_class=\"{sc}\"}} {}",
                ctr.load(Ordering::Relaxed)
            );
        }

        out.push_str("# HELP fjd_egress_events_total Egress adapter optimization and guard events\n");
        out.push_str("# TYPE fjd_egress_events_total counter\n");
        let events = [
            ("sanitize_cow_hit", &self.ev_sanitize_cow_hit),
            ("sanitize_mutated", &self.ev_sanitize_mutated),
            ("tools_mutated", &self.ev_tools_mutated),
            ("params_stripped", &self.ev_params_stripped),
            ("json_keyword_injected", &self.ev_json_keyword_injected),
            ("headroom_clamped", &self.ev_headroom_clamped),
            ("static_cap_clamped", &self.ev_static_cap_clamped),
            ("tok_cache_hit", &self.ev_tok_cache_hit),
            ("tok_cache_miss", &self.ev_tok_cache_miss),
            ("tok_prescreen_skip", &self.ev_tok_prescreen_skip),
            ("tok_exact_run", &self.ev_tok_exact_run),
            ("tok_fast_reject", &self.ev_tok_fast_reject),
            ("ctx_limit_400", &self.ev_ctx_limit_400),
            ("err_400001_translated", &self.ev_err_400001_translated),
            ("err_413001_translated", &self.ev_err_413001_translated),
            ("diag_written", &self.ev_diag_written),
            ("body_zero_reserialize", &self.ev_body_zero_reserialize),
            ("body_reserialized", &self.ev_body_reserialized),
        ];
        for (ev, ctr) in events {
            let _ = writeln!(
                out,
                "fjd_egress_events_total{{event=\"{ev}\"}} {}",
                ctr.load(Ordering::Relaxed)
            );
        }

        out.push_str(
            "# HELP fjd_egress_stage_duration_seconds Execution latency of Rust egress stages\n",
        );
        out.push_str("# TYPE fjd_egress_stage_duration_seconds histogram\n");
        self.hist_preflight
            .write_prom(&mut out, "fjd_egress_stage_duration_seconds", "preflight");
        self.hist_tokenizer_prescreen.write_prom(
            &mut out,
            "fjd_egress_stage_duration_seconds",
            "tokenizer_prescreen",
        );
        self.hist_tokenizer_exact.write_prom(
            &mut out,
            "fjd_egress_stage_duration_seconds",
            "tokenizer_exact",
        );

        out
    }
}
