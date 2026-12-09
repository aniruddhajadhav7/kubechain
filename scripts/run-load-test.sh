#!/usr/bin/env bash
# Run k6 load tests across 10, 25, 50, and 100 RPS against KubeChain Gateway.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
K6_SCRIPT="${REPO_ROOT}/tests/load/rpc-load.js"
GATEWAY_URL="${GATEWAY_URL:-http://localhost:8000/v1/rpc}"
DURATION="${DURATION:-30s}"
API_KEY="${API_KEY:-}"

if ! command -v k6 >/dev/null 2>&1; then
  echo "ERROR: 'k6' is not installed."
  echo "Install on macOS via: brew install k6"
  exit 1
fi

for rate in 10 25 50 100; do
  echo "=== Running k6 load test at ${rate} req/s for ${DURATION} ==="
  GATEWAY_URL="${GATEWAY_URL}" API_KEY="${API_KEY}" RATE="${rate}" DURATION="${DURATION}" \
    k6 run "${K6_SCRIPT}"
done
