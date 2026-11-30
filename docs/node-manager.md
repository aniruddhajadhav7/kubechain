# KubeChain Node Discovery & Health Management (`node_manager/`)

The `node_manager` subsystem is responsible for discovering candidate blockchain RPC backends and continuously evaluating their blockchain-level eligibility to receive traffic.

---

## 1. Architecture & Separation of Concerns

```
Kubernetes EndpointSlice Watch / Static List
        |
        v
  BackendRegistry  <--- (Updates Pod Readiness & Endpoints)
        ^
        | (Active JSON-RPC Probes & Stale TTL Enforcement)
  NodeHealthMonitor  +  SyncMonitor (Client-Aware Capabilities)
        |
        v
  Gateway RPCRouter (Selects strictly from eligible HEALTHY backends)
```

### Core Modules
- [node_manager/models.py](../node_manager/models.py): Defines `HealthStatus`, `ClientType`, `ClientCapabilities`, `DiscoveredEndpoint`, `BackendRecord`, and `BackendRegistry`.
- [node_manager/config.py](../node_manager/config.py): `NodeManagerConfig` (`NODE_MANAGER_*` settings).
- [node_manager/discovery.py](../node_manager/discovery.py): `EndpointSliceDiscovery` (event-driven Kubernetes `discovery.k8s.io/v1` Watch with `resourceVersion` tracking and reconnect recovery) and `StaticDiscoveryProvider`.
- [node_manager/sync_monitor.py](../node_manager/sync_monitor.py): `SyncMonitor` implementing client-aware synchronization and block-lag checks.
- [node_manager/health_monitor.py](../node_manager/health_monitor.py): `NodeHealthMonitor` performing active JSON-RPC probing, recovery threshold enforcement, and stale-state expiration.

---

## 2. Client-Aware Health Semantics

| Client | `eth_syncing` Evaluated | Cross-Node Block Lag Evaluated | Rationale |
| :--- | :--- | :--- | :--- |
| `anvil` | No | No | Anvil is a standalone local dev node; independent instances do not share consensus state. |
| `geth` | Yes | Yes (when $\ge 2$ nodes) | Production execution client exposing real sync progress and peer head lag. |
| `besu` | Yes | Yes (when $\ge 2$ nodes) | Production execution client exposing real sync progress and peer head lag. |
| `nethermind` | Yes | Yes (when $\ge 2$ nodes) | Production execution client exposing real sync progress and peer head lag. |

---

## 3. Eligibility & Recovery Invariants

1. **Pod Readiness $\neq$ Blockchain Health**: EndpointSlice `conditions.ready` updates `record.pod_ready`, while newly discovered endpoints start as `UNREACHABLE` until an active JSON-RPC probe (`eth_chainId` + `eth_blockNumber`) succeeds.
2. **Stale-State Expiration**: Every `BackendRecord` tracks `last_checked_at`. If a monitor failure or partition prevents probing beyond `stale_state_ttl_seconds` (default `30s`), `is_eligible()` returns `False` so stale backends never receive traffic indefinitely.
3. **Controlled Recovery**: Backends recovering from `UNREACHABLE` or `DEGRADED` must pass `recovery_threshold` consecutive probes before rejoining `get_eligible_urls()`.
