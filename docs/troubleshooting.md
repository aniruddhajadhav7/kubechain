# KubeChain Troubleshooting Guide

---

## 1. `ImagePullBackOff` on `kind` for `kubechain-operator` or `kubechain-gateway`
**Symptom**: Pods in `kubechain-system` fail with `ErrImagePull` or `ImagePullBackOff`.  
**Cause**: Images built locally on Docker are not automatically visible inside `kind` nodes.  
**Fix**:
```bash
kind load docker-image kubechain-operator:latest --name kubechain-local
kind load docker-image kubechain-gateway:latest --name kubechain-local
kubectl rollout restart deployment/kubechain-operator deployment/kubechain-gateway -n kubechain-system
```

## 2. Gateway `/readyz` Returns `503 Service Unavailable`
**Symptom**: `/healthz` returns `200`, but `/readyz` returns `503 {"status": "not_ready", "healthy_backends": 0}`.  
**Cause**: No backend passed blockchain health checks (`eth_chainId` + `eth_blockNumber`).  
**Diagnosis**:
```bash
kubectl get pods,svc -n kubechain-nodes
kubectl logs -n kubechain-system deployment/kubechain-gateway --tail=100
```
Ensure `UPSTREAM_BACKEND_URLS` (or EndpointSlice discovery) points to a running `anvil-dev-rpc` service with matching `CHAIN_ID=31337`.

## 3. Gateway Returns `401 Unauthorized`
**Symptom**: Requests fail with `{"error":{"code":-32003,"message":"Missing API key credential."}}` or `"Invalid or expired API key."`.  
**Cause**: `AUTH_ENABLED=true` is active and either no `X-API-Key` header was sent or `kubechain-gateway-auth` Secret is missing/mismatched.  
**Fix**: Verify the Secret in `kubechain-system` contains the SHA-256 hex digest of your key.

## 4. Operator Logs Ownership Conflict (`ReconciliationError`)
**Symptom**: Operator refuses to patch a Service or StatefulSet.  
**Cause**: A pre-existing resource with the same name lacks an `ownerReference` pointing to the `BlockchainNode` CR. KubeChain intentionally refuses to overwrite user-managed resources.  
**Fix**: Delete or rename the conflicting manual resource so the operator can recreate it cleanly.

## 5. Slow Python / `pytest` Execution on macOS `~/Desktop`
**Symptom**: `pytest` or `mypy` stalls with `TimeoutError: [Errno 60] Operation timed out` inside `.venv/`.  
**Cause**: macOS iCloud Drive Desktop Sync offloads files inside `~/Desktop/Kubechain/.venv/`.  
**Fix**: Create your virtual environment outside iCloud-synced `Desktop/` (e.g. `~/.cache/kubechain-venv`):
```bash
python3 -m venv ~/.cache/kubechain-venv
~/.cache/kubechain-venv/bin/pip install -e ".[dev]"
```
