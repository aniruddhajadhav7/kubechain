#!/usr/bin/env bash
# Apply a Chaos Mesh experiment, probe the Gateway during fault injection, and measure recovery.

set -euo pipefail

EXPERIMENT_FILE="${1:-}"
GATEWAY_URL="${GATEWAY_URL:-http://localhost:8000/v1/rpc}"
PROBE_SECONDS="${PROBE_SECONDS:-30}"

if [[ -z "${EXPERIMENT_FILE}" || ! -f "${EXPERIMENT_FILE}" ]]; then
  echo "Usage: $0 <path-to-chaos-manifest.yaml>"
  exit 1
fi

for cmd in kubectl python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "ERROR: '${cmd}' is required."
    exit 1
  fi
done

echo "=== Applying Chaos Experiment: ${EXPERIMENT_FILE} ==="
kubectl apply -f "${EXPERIMENT_FILE}"

cleanup() {
  echo "=== Cleaning up Chaos Experiment ==="
  kubectl delete -f "${EXPERIMENT_FILE}" --ignore-not-found=true
}
trap cleanup EXIT

echo "Probing ${GATEWAY_URL} for ${PROBE_SECONDS}s to measure errors and recovery..."
python3 - <<PY
import json, time, urllib.request

url = "${GATEWAY_URL}"
duration = int("${PROBE_SECONDS}")
end = time.time() + duration
ok, fail = 0, 0
first_fail, recovered_at = None, None

while time.time() < end:
    req = urllib.request.Request(
        url,
        data=json.dumps({"jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 1}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.status == 200:
                ok += 1
                if first_fail is not None and recovered_at is None:
                    recovered_at = time.time()
            else:
                fail += 1
                if first_fail is None:
                    first_fail = time.time()
    except Exception:
        fail += 1
        if first_fail is None:
            first_fail = time.time()
    time.sleep(1.0)

print(f"Summary: total={ok+fail}, ok={ok}, failed={fail}")
if first_fail and recovered_at:
    print(f"Measured recovery window: {recovered_at - first_fail:.2f}s")
PY
