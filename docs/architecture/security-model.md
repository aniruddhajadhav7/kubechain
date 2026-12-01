# KubeChain Security Architecture & Threat Model

## 1. Threat Modeling & Attack Surface Overview

The KubeChain platform operates at the boundary between public Web3 client traffic and private Kubernetes cluster infrastructure. A robust defense-in-depth model prevents unauthorized cluster mutations, denial of service, and ledger poisoning.

```mermaid
flowchart TD
    subgraph UntrustedZone["Untrusted Zone (Public Internet)"]
        Attacker["Malicious Actor / DDoS"]
        LegitClient["Legitimate dApp Client"]
    end

    subgraph Perimeter["Perimeter Defense"]
        TLS["TLS Termination / Ingress"]
        SizeFilter["Request Size Limit (1MB)"]
        MethodFilter["RPC Method Blocklist"]
    end

    subgraph DataPlaneZone["Data Plane Security (Non-Root, Read-Only)"]
        AuthFilter["API Key Hashing (SHA-256)"]
        RateFilter["Compute Unit Rate Limiter"]
        Gateway["RPC Gateway (UID 10001)"]
    end

    subgraph ClusterInternal["Internal Cluster Security (Isolated Network)"]
        NetPol["Kubernetes NetworkPolicy"]
        Operator["Kopf Operator (Restricted RBAC)"]
        AnvilPods["Blockchain Workloads (UID 10001, Isolated)"]
    end

    Attacker -->|Malformed RPC / Exploits| TLS
    LegitClient --> TLS
    TLS --> SizeFilter
    SizeFilter --> MethodFilter
    MethodFilter --> AuthFilter
    AuthFilter --> RateFilter
    RateFilter --> Gateway
    Gateway -->|Only Allowed Port 8545| NetPol
    NetPol --> AnvilPods
    Operator -.->|Controls via K8s API only| AnvilPods
```

---

## 2. Principle of Least Privilege: Kubernetes RBAC

The KubeChain Operator is granted only the exact verbs and API groups necessary to reconcile `BlockchainNode` child resources. It holds zero cluster-admin permissions.

### ClusterRole Definition (`deploy/rbac/operator-role.yaml`)

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: kubechain-operator-role
rules:
  # 1. Custom Resource Definition Permissions
  - apiGroups: ["infra.kubechain.io"]
    resources: ["blockchainnodes"]
    verbs: ["get", "list", "watch", "update", "patch"]
  - apiGroups: ["infra.kubechain.io"]
    resources: ["blockchainnodes/status"]
    verbs: ["get", "update", "patch"]

  # 2. StatefulSet Management
  - apiGroups: ["apps"]
    resources: ["statefulsets"]
    verbs: ["get", "list", "watch", "create", "update", "patch", "delete"]

  # 3. Core Services and Pods
  - apiGroups: [""]
    resources: ["services"]
    verbs: ["get", "list", "watch", "create", "update", "patch", "delete"]
  - apiGroups: [""]
    resources: ["pods", "pods/status"]
    verbs: ["get", "list", "watch"]
  - apiGroups: [""]
    resources: ["persistentvolumeclaims"]
    verbs: ["get", "list", "watch"]

  # 4. PodDisruptionBudgets
  - apiGroups: ["policy"]
    resources: ["poddisruptionbudgets"]
    verbs: ["get", "list", "watch", "create", "update", "patch", "delete"]

  # 5. Events Emission
  - apiGroups: [""]
    resources: ["events"]
    verbs: ["create", "patch"]
```

*Note*: The Gateway service account has **zero** Kubernetes RBAC permissions. It cannot list, read, or mutate any Kubernetes API resources.

---

## 3. JSON-RPC Attack Surface & Method Filtering

Blockchain nodes provide administrative and debug methods that must **never** be exposed via a public or tenant-facing RPC gateway.

### Dangerous Methods Blocklist (Enforced by Gateway Router)
The Gateway explicitly rejects the following methods with JSON-RPC error `-32601` (Method not found):
- Administrative: `admin_*` (e.g., `admin_addPeer`, `admin_nodeInfo`, `admin_datadir`)
- Key Management: `personal_*` (e.g., `personal_unlockAccount`, `personal_newAccount`)
- Mining & Consensus: `miner_*`, `engine_*`
- Debug & Profiling: `debug_*` (e.g., `debug_traceTransaction`, `debug_dumpBlock`)
- Anvil Developer Specific: `anvil_*` (e.g., `anvil_setBalance`, `anvil_impersonateAccount`, `anvil_mine`)

### Safe Method Allowlist
- Queries: `eth_chainId`, `net_version`, `eth_blockNumber`, `eth_gasPrice`, `eth_getBalance`, `eth_getStorageAt`, `eth_getTransactionCount`, `eth_getBlockTransactionCountByHash`, `eth_getBlockTransactionCountByNumber`, `eth_getCode`, `eth_call`, `eth_estimateGas`, `eth_getBlockByHash`, `eth_getBlockByNumber`, `eth_getTransactionByHash`, `eth_getTransactionReceipt`
- Filter & Logs: `eth_getLogs` (with enforced maximum block range, e.g., $\Delta \le 5000$)
- Transactions: `eth_sendRawTransaction` (validated as valid hex string)

---

## 4. Container & Pod Security Standards

Both the Operator, Gateway, and Node pods comply with the Kubernetes **Restricted Pod Security Standard**:

```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  fsGroup: 10001
  seccompProfile:
    type: RuntimeDefault
containers:
  - name: workload
    securityContext:
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop:
          - ALL
    volumeMounts:
      - name: tmp-volume
        mountPath: /tmp
```

---

## 5. Authentication, Rate Limiting & Cache Security (Implemented in Phase 5)

- **Hashed API Key Store (`gateway/auth.py`)**:
  - Zero hardcoded demo credentials in configuration defaults (`AUTH_API_KEYS=""`).
  - Plaintext keys supplied via environment are hashed immediately with SHA-256 (`hash_api_key`) and discarded; verification uses `hmac.compare_digest` in constant time.
  - Supports key expiration (`expires_at`), immediate revocation (`revoke_key`), and zero-downtime rotation (`rotate_key` with configurable grace period).
  - Raw API keys are **never** logged or included in Prometheus metric labels.
- **Redis Token Bucket Rate Limiting (`gateway/rate_limiter.py`)**:
  - Atomic Lua script (`TOKEN_BUCKET_LUA`) enforces steady-state Compute Units/sec (`RATE_LIMIT_COMPUTE_UNITS_PER_SECOND`), burst capacity (`RATE_LIMIT_BURST_CAPACITY`), per-key quota overrides, and method-specific limits.
  - Redis outage fallback is explicitly configurable via `RATE_LIMIT_FAIL_OPEN` (`true` for fail-open availability, `false` for strict fail-closed `503`).
- **Finality-Gated Redis Caching (`gateway/cache.py`)**:
  - Chain-aware keys (`kubechain:cache:<chain_id>:<method>:<sha256(canonical_params)>`).
  - Mutable tags (`latest`, `pending`, `safe`, `finalized`) and non-deterministic methods (`eth_call`, `eth_getBalance`, `eth_blockNumber`, `eth_sendRawTransaction`) are **never** cached.
  - Block and transaction receipt caching requires `block_number <= latest_known_block - CACHE_FINALITY_DEPTH`.

---

## 6. Network Isolation via Kubernetes NetworkPolicies

To prevent lateral movement within the cluster, `NetworkPolicies` isolate blockchain node workloads so they only accept traffic originating from the KubeChain Gateway within the target namespace.

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: kubechain-node-isolation
  namespace: default
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: kubechain-node
  policyTypes:
    - Ingress
  ingress:
    # Allow traffic ONLY from the KubeChain Gateway pods
    - from:
        - podSelector:
            matchLabels:
              app.kubernetes.io/name: kubechain-gateway
      ports:
        - protocol: TCP
          port: 8545
```
