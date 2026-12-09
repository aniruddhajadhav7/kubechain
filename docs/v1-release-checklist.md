# KubeChain V1 Release Readiness Checklist

## 1. Software & Engineering Controls (Verified)
- [x] `BlockchainNode` OpenAPI v3 CRD schema validated ([deploy/crds/blockchainnode-crd.yaml](../deploy/crds/blockchainnode-crd.yaml))
- [x] Kopf Operator reconciler with drift detection, ownership protection, and transient retries ([operator/kubechain_operator/reconciler.py](../operator/kubechain_operator/reconciler.py))
- [x] Async FastAPI JSON-RPC 2.0 Gateway with zero-retry `eth_sendRawTransaction` ([gateway/router.py](../gateway/router.py))
- [x] Kubernetes `EndpointSlice` discovery & client-aware health monitoring ([node_manager/](../node_manager/))
- [x] SHA-256 hashed API key auth, key rotation, and zero hardcoded defaults ([gateway/auth.py](../gateway/auth.py))
- [x] Redis Token Bucket Compute-Unit rate limiter with fail-open/fail-closed policy ([gateway/rate_limiter.py](../gateway/rate_limiter.py))
- [x] Finality-gated deterministic Redis cache ([gateway/cache.py](../gateway/cache.py))
- [x] Prometheus metrics, 5 Grafana dashboards, 7 alert rules, and OpenTelemetry W3C tracing ([observability/](../observability/))
- [x] Non-root Dockerfiles (`UID 10001`) with all required internal packages ([gateway/Dockerfile](../gateway/Dockerfile), [operator/Dockerfile](../operator/Dockerfile))
- [x] Helm chart with zero hardcoded secrets & least-privilege RBAC ([deploy/helm/kubechain/](../deploy/helm/kubechain/))
- [x] Automated unit, full-system integration, and E2E scenario test suites passing (`66 passed`)

## 2. Live Environment Gates (Required Before Tagging `v1.0.0`)
- [ ] Run `helm lint deploy/helm/kubechain`
- [ ] Run `docker build` for both `operator/Dockerfile` and `gateway/Dockerfile`
- [ ] Execute `./scripts/install-local.sh` cleanly from scratch on `kind`
- [ ] Verify live `tests/integration/test_operator_kind.py`, `test_gateway_anvil.py`, `test_node_manager_anvil.py`
- [ ] Execute `k6` load suite (`./scripts/run-load-test.sh`) and record measured numbers in [docs/experiments/load-test-results.md](experiments/load-test-results.md)
- [ ] Execute Chaos Mesh experiments (`./scripts/run-chaos.sh`) and record recovery times in [docs/experiments/chaos-test-results.md](experiments/chaos-test-results.md)
