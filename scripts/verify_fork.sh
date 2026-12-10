#!/usr/bin/env bash
set -euo pipefail
IMAGE="${1:-lhfcl/litellm-port:1.113.1}"
docker run --rm -i \
  -v "$(pwd)/tests/fork:/tmp/fork_tests:ro" \
  --entrypoint /app/.venv/bin/python3 \
  "$IMAGE" -m unittest discover -s /tmp/fork_tests -v

if [ -n "${LITELLM_LIVE_URL:-}" ] && [ -n "${LITELLM_MASTER_KEY:-}" ]; then
  python3 scripts/verify_fork_live.py
fi
