#!/usr/bin/env bash
set -euo pipefail
IMAGE="${1:-lhfcl/litellm-port:1.113.1}"
docker run --rm -i \
  -v "$(pwd)/tests/fork:/tmp/fork_tests:ro" \
  --entrypoint /app/.venv/bin/python3 \
  "$IMAGE" -m unittest -v /tmp/fork_tests/test_fork_customizations.py
