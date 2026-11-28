# KubeChain Kubernetes Operator & BlockchainNode CRD (Phase 2)

This document details the **Control Plane** implementation for KubeChain: the `BlockchainNode` Custom Resource Definition, deterministic Kubernetes resource builders, Kopf reconciliation engine, least-privilege RBAC, and live validation procedures.

---

## 1. Custom Resource Definition (`BlockchainNode`)

- **Manifest**: [deploy/crds/blockchainnode-crd.yaml](../deploy/crds/blockchainnode-crd.yaml)
- **Pydantic Schema**: [api/v1alpha1/models.py](../api/v1alpha1/models.py)
- **API**: `infra.kubechain.io/v1alpha1` (`kind: BlockchainNode`, shortName: `bcn`)
- **Subresources**: `status` and `scale` (enabling `kubectl scale bcn/<name> --replicas=N`)

### Supported `spec` Fields
- `chain`: `ethereum`, `polygon`, `arbitrum`, `local-anvil`
- `network`: Network identifier (e.g., `anvil-dev`, `sepolia`, `mainnet`)
- `client`: `anvil`, `geth`, `besu`, `nethermind`
- `replicas`: Integer `1..32` (default `1`)
- `image`: `{ repository, tag, pullPolicy }`
- `rpcPort`: TCP port `1024..65535` (default `8545`)
- `storage`: `{ enabled, storageClassName, size }` (`^[0-9]+(Mi|Gi|Ti)$`, default `10Gi`)
- `resources`: `{ requests: { cpu, memory }, limits: { cpu, memory } }`
- `healthCheck`: `{ intervalSeconds, timeoutSeconds, maxBlockLag }`

---

## 2. Architecture & Resource Builders

Resource construction is strictly isolated from controller/reconciliation logic in `operator/kubechain_operator/resources/`:

| Module | Child Resource | Naming Convention | Purpose |
| :--- | :--- | :--- | :--- |
| [configmap.py](../operator/kubechain_operator/resources/configmap.py) | `ConfigMap` | `<name>-config` | Stores chain, network, client, port, and health thresholds |
| [service.py](../operator/kubechain_operator/resources/service.py) | `Service` (Headless) | `<name>-internal` | Stable StatefulSet pod DNS (`<pod>.<name>-internal.<ns>.svc`) |
| [service.py](../operator/kubechain_operator/resources/service.py) | `Service` (ClusterIP) | `<name>-rpc` | Internal JSON-RPC service endpoint |
| [pdb.py](../operator/kubechain_operator/resources/pdb.py) | `PodDisruptionBudget` | `<name>-pdb` | Protects availability (`maxUnavailable: 1`) |
| [network_policy.py](../operator/kubechain_operator/resources/network_policy.py) | `NetworkPolicy` | `<name>-netpol` | Restricts RPC ingress to Gateway and peer pods |
| [statefulset.py](../operator/kubechain_operator/resources/statefulset.py) | `StatefulSet` | `<name>-sts` | Manages node pods, non-root security context, `cast` probes, and PVCs |

Every child resource receives deterministic labels (`app.kubernetes.io/managed-by: kubechain-operator`, `infra.kubechain.io/cr-name: <name>`) and an `ownerReference` pointing to the parent `BlockchainNode`.

---

## 3. Reconciliation Engine & Safety Invariants

Implemented in [operator/kubechain_operator/reconciler.py](../operator/kubechain_operator/reconciler.py) and [operator/kubechain_operator/controller.py](../operator/kubechain_operator/controller.py):

1. **Observe & Validate**: `@kopf.on.create`, `@kopf.on.update`, and a 30-second `@kopf.timer` trigger reconciliation. Invalid specs raise `kopf.PermanentError` immediately.
2. **Ownership Protection**: Before patching any existing resource, `is_owned_by()` verifies the `ownerReference` matches the parent `BlockchainNode` UID. User-managed resources are never overwritten (`ReconciliationError`).
3. **Drift Detection**: Compares live specs (replicas, container image/args/ports/resources, service ports/selector, ConfigMap data) while ignoring server-assigned defaults.
4. **Transient Retries**: Kubernetes `ApiException` with HTTP `409`, `429`, or `5xx` raises `kopf.TemporaryError(delay=10)`. Unexpected API errors are logged and propagated.
5. **Status Conditions**: Updates `.status.phase` (`Creating`, `Running`, `Degraded`), `observedGeneration`, `readyReplicas`, and `Ready`/`Degraded` conditions.
6. **Observability**: Exposes Prometheus metrics on `:9090` (`kubechain_operator_reconcile_total`, `kubechain_operator_reconcile_duration_seconds`, `kubechain_operator_managed_nodes_phase`).

---

## 4. Live Cluster Validation Steps (on `kind`)

Once Docker Desktop is running and `kind` + `helm` are installed:

```bash
# 1. Start the local kind cluster and namespaces
./scripts/local-up.sh

# 2. Build and load the operator image into kind
docker build -t kubechain-operator:latest -f operator/Dockerfile .
kind load docker-image kubechain-operator:latest --name kubechain-local

# 3. Apply the BlockchainNode CRD, RBAC, and Operator Deployment
kubectl apply -f deploy/crds/blockchainnode-crd.yaml
kubectl apply -f deploy/rbac/operator-rbac.yaml
kubectl apply -f deploy/operator/deployment.yaml
kubectl rollout status deployment/kubechain-operator -n kubechain-system --timeout=120s

# 4. Create a BlockchainNode resource
kubectl apply -f deploy/crds/samples/anvil-dev.yaml
kubectl get bcn -n kubechain-nodes

# 5. Verify expected child resources are created
kubectl get configmap,svc,pdb,networkpolicy,statefulset,pods -n kubechain-nodes

# 6. Delete the managed Pod and verify StatefulSet recovery
kubectl delete pod anvil-dev-sts-0 -n kubechain-nodes
kubectl wait --for=condition=Ready pod/anvil-dev-sts-0 -n kubechain-nodes --timeout=120s

# 7. Scale the BlockchainNode resource and verify StatefulSet updates
kubectl scale bcn/anvil-dev -n kubechain-nodes --replicas=2
kubectl get statefulset anvil-dev-sts -n kubechain-nodes

# 8. Run live Kubernetes integration tests
.venv/bin/pytest -m integration tests/integration/test_operator_kind.py
```
