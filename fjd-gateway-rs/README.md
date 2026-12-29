# fjd-maas-egress

Standalone Rust outbound adapter proxy + global shared DeepSeek BPE tokenizer cache for Tencent MaaS (`tokenhub.tencentmaas.com`).

## Why a standalone egress sidecar?

1. **Zero merge conflicts with upstream `BerriAI/litellm`**: Lives completely outside LiteLLM source code and stays compatible when upstream finishes migrating to pure Rust `litellm-gateway`.
2. **Fault isolation**: Bounded single-process Rust binary (`mem_limit: 512m`), decoupled from LiteLLM workers so model-provider adaptations can never OOM or stall the main gateway.
3. **Shared tokenizer + global TinyLFU cache**: Replaces `6 × 62 MB = 372 MB` duplicated Python tokenizers and 6 unshared per-worker LRUs (observed `39.8%` hit rate) with **1 shared `Arc<Tokenizer>` (`~62 MB`) + 1 lock-free `moka` BLAKE3 chunk cache** (`>95%` multi-turn hit rate across all workers).
4. **Zero-copy fast paths**: Clean requests bypass JSON re-serialization completely; `2xx` responses (including SSE streams) stream zero-copy directly back to LiteLLM.
5. **Tiny native `/metrics`**: `< 2 KB`, `< 0.5 ms` atomic Prometheus exposition.

## Local Build & Verification

```powershell
cargo test --release -- --nocapture
python scripts/parity_vs_python.py
```

## Zero-Risk Production Canary Rollout

1. Build and start `fjd-maas-egress` on the `litellm_default` Docker network (`docker compose up -d`).
2. Verify `curl -sS http://127.0.0.1:4010/healthz` shows `"status":"ok","tokenizer_loaded":true`.
3. **Canary 1 single deployment** in LiteLLM UI/DB: change its `api_base` from `https://tokenhub.tencentmaas.com/v1` to `http://fjd-maas-egress:4010/v1` (or `http://fjd-maas-egress:4010` for Anthropic `/v1/messages`).
   - Because `tencent_maas_adapter.py`'s `_is_tencent_maas()` matches `tencentmaas.com`, migrated deployments automatically bypass duplicate outbound sanitization in Python!
4. Observe `http://127.0.0.1:4010/metrics` (`tok_cache_hit` ratio, `headroom_clamped`, `preflight` latency).
5. **Instant 1-second rollback**: revert `api_base` back to `https://tokenhub.tencentmaas.com[/v1]`.
6. Once all DeepSeek/MaaS deployments point to `fjd-maas-egress`, set `TENCENT_MAAS_TOKENIZER_ENABLED=false` in LiteLLM `.env` to drop all 6 Python tokenizer copies (`-372 MB`).
