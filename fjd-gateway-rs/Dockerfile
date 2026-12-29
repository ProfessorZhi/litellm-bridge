# Multi-stage build for fjd-gateway-rs (build context: repository root)
# Example: docker build -f fjd-gateway-rs/Dockerfile -t fjd-gateway-rs:0.1.0 .
FROM rust:1-slim-bookworm AS builder

WORKDIR /build
COPY fjd-gateway-rs/Cargo.toml fjd-gateway-rs/Cargo.lock ./
COPY fjd-gateway-rs/src ./src
COPY fjd-gateway-rs/tests ./tests

# Native C onig regex (faster DeepSeek BPE) + pure Rust rustls-webpki
RUN apt-get update && apt-get install -y --no-install-recommends build-essential pkg-config \
    && rm -rf /var/lib/apt/lists/* \
    && cargo build --release --bin fjd-maas-egress

FROM debian:bookworm-slim AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -r -u 10001 -s /usr/sbin/nologin egress

WORKDIR /app
COPY --from=builder /build/target/release/fjd-maas-egress /usr/local/bin/fjd-maas-egress
COPY litellm/proxy/hooks/deepseek_tokenizer.json /app/assets/deepseek_tokenizer.json
RUN mkdir -p /app/diag_logs && chown -R egress:egress /app

USER egress
EXPOSE 4010

ENV EGRESS_LISTEN_ADDR=0.0.0.0:4010 \
    UPSTREAM_BASE_URL=https://tokenhub.tencentmaas.com \
    DEEPSEEK_TOKENIZER_PATH=/app/assets/deepseek_tokenizer.json \
    TENCENT_MAAS_TOKEN_CACHE_MAX_ENTRIES=200000 \
    MAAS_DIAG_LOG_DIR=/app/diag_logs \
    RUST_LOG=info

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD curl -fsS http://127.0.0.1:4010/healthz >/dev/null || exit 1

ENTRYPOINT ["/usr/local/bin/fjd-maas-egress"]
