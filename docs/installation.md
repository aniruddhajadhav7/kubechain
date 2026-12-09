# KubeChain Installation Guide

This guide walks through installing KubeChain cleanly on a local Kubernetes (`kind`) cluster using **Helm**.

---

## 1. Prerequisites (macOS)

Install all required CLI tools:
```bash
brew install --cask docker
brew install kubectl kind helm python@3.12
```
Start **Docker Desktop** from `/Applications` and verify:
```bash
docker info
kubectl version --client
kind version
helm version
```

---

## 2. Automated One-Command Installation

To execute all steps automatically (creating `kind`, installing the CRD, building images, generating an ephemeral Secret, installing Helm, deploying Anvil via `BlockchainNode`, and verifying RPC):

```bash
./scripts/install-local.sh
```

---

## 3. Step-by-Step Manual Installation

### Step 1: Start `kind` and Create Namespaces
```bash
kind create cluster --config deploy/local/kind/kind-config.yaml
kubectl apply -f deploy/local/kind/namespaces.yaml
```

### Step 2: Install the `BlockchainNode` CRD
```bash
kubectl apply -f deploy/crds/blockchainnode-crd.yaml
kubectl get crd blockchainnodes.infra.kubechain.io
```

### Step 3: Build & Load Container Images
```bash
docker build -t kubechain-operator:latest -f operator/Dockerfile .
docker build -t kubechain-gateway:latest -f gateway/Dockerfile .
kind load docker-image kubechain-operator:latest --name kubechain-local
kind load docker-image kubechain-gateway:latest --name kubechain-local
```

### Step 4: Create an API Key Secret
Generate a local API key and store **only its SHA-256 hash** in Kubernetes:
```bash
export API_KEY="kc_local_$(openssl rand -hex 16)"
export KEY_HASH=$(python3 -c "import hashlib, os; print(hashlib.sha256(os.environ['API_KEY'].encode()).hexdigest())")

kubectl create secret generic kubechain-gateway-auth \
  -n kubechain-system \
  --from-literal=api-key-hashes="local-dev:${KEY_HASH}"
```

### Step 5: Install KubeChain via Helm
```bash
helm upgrade --install kubechain deploy/helm/kubechain \
  --namespace kubechain-system \
  --set gateway.auth.existingSecret=kubechain-gateway-auth
```
To use an **external Redis** instance instead of the in-cluster Redis deployment:
```bash
helm upgrade --install kubechain deploy/helm/kubechain \
  --namespace kubechain-system \
  --set redis.enabled=false \
  --set redis.externalHost=my-redis.example.internal \
  --set gateway.auth.existingSecret=kubechain-gateway-auth
```

### Step 6: Deploy an Anvil `BlockchainNode`
```bash
kubectl apply -f deploy/crds/samples/anvil-dev.yaml
kubectl get bcn -n kubechain-nodes
kubectl rollout status statefulset/anvil-dev-sts -n kubechain-nodes --timeout=120s
```

### Step 7: Send an Authenticated RPC Request
```bash
curl -X POST http://localhost:8000/v1/rpc \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${API_KEY}" \
  -d '{"jsonrpc":"2.0","method":"eth_chainId","params":[],"id":1}'
```

### Step 8: Open Grafana & Run Tests
Start the local observability stack:
```bash
docker compose -f docker-compose.yaml -f docker-compose.observability.yaml up -d
```
Open Grafana at [http://localhost:3000](http://localhost:3000) and Prometheus at [http://localhost:9090](http://localhost:9090).

Run the test suite:
```bash
pytest --rootdir=. tests/unit tests/integration/test_full_system_integration.py tests/e2e
```
