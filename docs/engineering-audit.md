# KubeChain V1 Engineering & Security Audit Report

**Audit Scope**: Complete repository, control plane (`operator/`), data plane (`gateway/`), node discovery/health (`node_manager/`), Helm packaging, CI/CD, container security, RBAC, and documentation.  
**Audit Standard**: Staff Platform Engineer & Distributed Systems Review.

---

## 1. Executive Summary

An independent review of KubeChain V1 identified **1 Critical**, **1 High**, and **2 Medium** defects in container packaging, Kubernetes EndpointSlice discovery wiring, RBAC, and StatefulSet drift normalization. All 4 defects were fixed and covered by regression tests during this audit.

No TODOs, stubbed handlers, hardcoded demo credentials, or unsafe transaction retry paths were found. However, **live Kubernetes (`kind`), Helm, `k6`, and Chaos Mesh executions remain pending** because Docker Desktop, `kind`, `helm`, and `k6` are not installed/running on the review workstation.

---

## 2. Classified Findings & Resolutions

### CRITICAL-01: Gateway Dockerfile Missing `node_manager/` Package & Incomplete Wheel Build Context
- **Location**: [gateway/Dockerfile](../../gateway/Dockerfile), [operator/Dockerfile](../../operator/Dockerfile)
- **Technical Explanation**: `gateway/health.py` and `gateway/config.py` import `node_manager`, and `pyproject.toml` declares `packages = ["core", "api", "operator/kubechain_operator", "gateway", "node_manager"]`. Neither `Dockerfile` copied all packages into the `builder` stage for `pip install .`, and `gateway/Dockerfile` omitted `COPY node_manager/` in `runtime`.
- **Potential Impact**: `docker build` and container startup (`uvicorn gateway.app:app`) would fail with `ModuleNotFoundError: No module named 'node_manager'`.
- **Fix Applied**: Updated both `Dockerfiles` to copy all workspace packages into `builder` for clean wheel installation, and explicitly copied `node_manager/` into `gateway/Dockerfile`'s non-root `runtime` stage.
- **Verification**: [tests/unit/test_helm_and_ci.py](../../tests/unit/test_helm_and_ci.py) (`test_dockerfiles_include_required_runtime_packages`). Live `docker build` pending Docker daemon startup.

### HIGH-01: `DiscoveryMode.KUBERNETES` Not Wired in Gateway App & Missing Read-Only RBAC
- **Location**: [gateway/app.py](../../gateway/app.py), [deploy/helm/kubechain/templates/rbac.yaml](../../deploy/helm/kubechain/templates/rbac.yaml)
- **Technical Explanation**: `DiscoveryMode.KUBERNETES` was defined in `gateway/config.py`, but `GatewayState.start_background_tasks()` only invoked `StaticBackendDiscovery` or `DNSBackendDiscovery`, never initializing `EndpointSliceDiscovery`. Additionally, the `kubechain-gateway` ServiceAccount lacked read-only `discovery.k8s.io/endpointslices` permissions.
- **Potential Impact**: Deploying with `GATEWAY_DISCOVERY_MODE=kubernetes` silently fell back to static URLs, and in-cluster EndpointSlice watching would fail with `403 Forbidden`.
- **Fix Applied**: Wired `K8sEndpointSliceAPIAdapter` + `EndpointSliceDiscovery` in `GatewayState.start_background_tasks()` / `stop_background_tasks()` when `DiscoveryMode.KUBERNETES` is active, and added a strictly read-only (`get`, `list`, `watch`) `ClusterRole` + `ClusterRoleBinding` for `kubechain-gateway` in `rbac.yaml` (preserving zero write permissions).
- **Verification**: Unit tests cover `EndpointSliceDiscovery`; live in-cluster watch pending `kind` deployment.

### MEDIUM-01: StatefulSet False Drift Loop on Server-Injected `resources.claims`
- **Location**: [operator/kubechain_operator/reconciler.py](../../operator/kubechain_operator/reconciler.py) (`_has_drift`)
- **Technical Explanation**: `kubernetes_asyncio` `V1ResourceRequirements.to_dict()` returns `"claims": None` alongside `"requests"` and `"limits"`. Direct dictionary equality (`ec.get("resources") != dc.get("resources")`) would always evaluate `True` against a live API server, triggering unnecessary StatefulSet patches every 30 seconds.
- **Potential Impact**: Perpetual reconciliation churn and unnecessary API server write traffic.
- **Fix Applied**: Added `_normalize_resources()` comparing only `"requests"` and `"limits"`.
- **Verification**: Added `test_no_false_drift_on_server_injected_none_resource_fields` in [tests/unit/test_operator_reconciler.py](../../tests/unit/test_operator_reconciler.py).

### MEDIUM-02: Cache Finality Reference Included Unhealthy Backends
- **Location**: [gateway/app.py](../../gateway/app.py) (`_latest_known_block`)
- **Technical Explanation**: `_latest_known_block()` computed `max(block_height)` across all `BackendRecord` entries regardless of `HealthStatus`. A `DEGRADED` or `UNREACHABLE` node reporting a corrupted/stale block height could skew `latest_known_block` used by `RPCCache` finality checks.
- **Potential Impact**: Premature caching of unfinalized blocks or receipts if a degraded node reports an inflated height.
- **Fix Applied**: Restricted `_latest_known_block()` to `rec.status == HealthStatus.HEALTHY`.
- **Verification**: Covered by `tests/unit/test_security_and_cache.py` and `tests/unit/test_observability.py`.

---

## 3. Cleanliness & Security Checks

- **TODOs / Stubs / Dead Code**: None found across `core/`, `api/`, `operator/`, `gateway/`, `node_manager/`, `deploy/`, `scripts/`.
- **Hardcoded Credentials**: None found in `core/config.py`, `.env.example`, or `deploy/helm/kubechain/values.yaml`.
- **Retry Safety**: Confirmed `eth_sendRawTransaction` has `retriable=False` (`max_attempts=1`), strictly 0 retries.
- **Container Security**: Operator and Gateway run as non-root `UID 10001` with `readOnlyRootFilesystem: true` and `capabilities.drop: ["ALL"]`.
- **Label Consistency**: Verified `app.kubernetes.io/name` (`kubechain-node`, `kubechain-gateway`, `kubechain-operator`, `redis`) and `app.kubernetes.io/managed-by: kubechain-operator` match across Operator builders, Helm templates, NetworkPolicies, Chaos Mesh manifests, and `node_manager` selectors.

---

## 4. Public Release Assessment

**Honest Assessment**: **Not yet ready for a public `v1.0.0` release tag — ready for `v0.1.0-rc1` (Pre-Release / Engineering Preview).**

**Why**:
1. **Software, architecture, and automated in-process tests are solid** (66 unit/integration/E2E tests passing after fixes, Ruff clean, zero hardcoded secrets, all critical/high code defects resolved).
2. **However, live cluster execution has not yet been performed** on this workstation (`docker` daemon stopped, `kind`, `helm`, and `k6` not installed). Before tagging `v1.0.0`, a maintainer must execute `./scripts/install-local.sh`, `helm lint`, live `kind` pod-kill recovery, and `k6` load tests and record the measured results in `docs/experiments/`.
