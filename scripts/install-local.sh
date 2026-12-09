#!/usr/bin/env bash
# End-to-end clean local installation of KubeChain on kind using Helm.

set -euo pipefail

CLUSTER_NAME="kubechain-local"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "=== KubeChain Clean Local Installation (kind + Helm) ==="

for cmd in docker kubectl kind helm python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "ERROR: Required tool '${cmd}' is not installed."
    echo "See docs/installation.md for macOS installation instructions."
    exit 1
  fi
done

if ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker daemon is not running. Start Docker Desktop and retry."
  exit 1
fi

# 1. Start kind cluster
if ! kind get clusters | grep -qx "${CLUSTER_NAME}"; then
  echo "[1/7] Creating kind cluster '${CLUSTER_NAME}'..."
  kind create cluster --config "${REPO_ROOT}/deploy/local/kind/kind-config.yaml"
else
  echo "[1/7] Using existing kind cluster '${CLUSTER_NAME}'."
fi
kubectl config use-context "kind-${CLUSTER_NAME}"

# 2. Create namespaces & install CRD
echo "[2/7] Applying namespaces and BlockchainNode CRD..."
kubectl apply -f "${REPO_ROOT}/deploy/local/kind/namespaces.yaml"
kubectl apply -f "${REPO_ROOT}/deploy/crds/blockchainnode-crd.yaml"

# 3. Build and load container images into kind
echo "[3/7] Building and loading Operator and Gateway images into kind..."
docker build -t kubechain-operator:latest -f "${REPO_ROOT}/operator/Dockerfile" "${REPO_ROOT}"
docker build -t kubechain-gateway:latest -f "${REPO_ROOT}/gateway/Dockerfile" "${REPO_ROOT}"
kind load docker-image kubechain-operator:latest --name "${CLUSTER_NAME}"
kind load docker-image kubechain-gateway:latest --name "${CLUSTER_NAME}"

# 4. Provision ephemeral local API key Secret (never hardcoded in Helm values)
LOCAL_API_KEY="${KUBECHAIN_LOCAL_API_KEY:-$(python3 -c 'import secrets; print("kc_local_" + secrets.token_hex(16))')}"
LOCAL_KEY_HASH="$(python3 -c "import hashlib; print(hashlib.sha256('${LOCAL_API_KEY}'.encode()).hexdigest())")"

echo "[4/7] Creating Kubernetes Secret 'kubechain-gateway-auth' in kubechain-system..."
kubectl create secret generic kubechain-gateway-auth \
  --namespace kubechain-system \
  --from-literal=api-key-hashes="local-dev:${LOCAL_KEY_HASH}" \
  --dry-run=client -o yaml | kubectl apply -f -

# 5. Install KubeChain Helm Chart
echo "[5/7] Installing KubeChain Helm release..."
helm upgrade --install kubechain "${REPO_ROOT}/deploy/helm/kubechain" \
  --namespace kubechain-system \
  --set gateway.auth.existingSecret=kubechain-gateway-auth \
  --set gateway.upstreamBackendUrls="http://anvil-dev-rpc.kubechain-nodes.svc.cluster.local:8545"

kubectl rollout status deployment/kubechain-operator -n kubechain-system --timeout=120s
kubectl rollout status deployment/kubechain-redis -n kubechain-system --timeout=120s

# 6. Create BlockchainNode resource (Anvil backend)
echo "[6/7] Applying BlockchainNode sample CR..."
kubectl apply -f "${REPO_ROOT}/deploy/crds/samples/anvil-dev.yaml"
kubectl rollout status statefulset/anvil-dev-sts -n kubechain-nodes --timeout=120s
kubectl rollout status deployment/kubechain-gateway -n kubechain-system --timeout=120s

# 7. Verify JSON-RPC request through the Gateway
echo "[7/7] Sending authenticated eth_chainId request to http://localhost:8000/v1/rpc..."
curl -fsS -X POST http://localhost:8000/v1/rpc \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${LOCAL_API_KEY}" \
  -d '{"jsonrpc":"2.0","method":"eth_chainId","params":[],"id":1}'
echo ""
echo "=== KubeChain installation complete ==="
echo "Local API Key (ephemeral): ${LOCAL_API_KEY}"
