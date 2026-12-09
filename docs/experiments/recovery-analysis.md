# KubeChain Recovery & Reliability Analysis

## 1. Failure Modes & Recovery Mechanisms

| Failure Scenario | Detection Mechanism | Recovery Action | Expected Impact |
| :--- | :--- | :--- | :--- |
| **Node Pod Killed** | Kubernetes `EndpointSlice` watch (`ready=False`) + `NodeHealthMonitor` probe failure | StatefulSet controller recreates Pod; `EndpointSliceDiscovery` registers new Pod IP; `NodeHealthMonitor` marks `HEALTHY` after `recovery_threshold` | With `replicas >= 2`, idempotent reads fail over to healthy peer. With `replicas == 1`, requests return HTTP `503` until Pod passes `cast` readiness probe. |
| **High Upstream Latency (`>1500ms`)** | `NodeHealthMonitor` measures probe round-trip time | Backend classified `DEGRADED` and excluded from `BackendRegistry.get_eligible_urls()` | Traffic drains away from slow node until latency normalizes. |
| **Packet Loss / Socket Timeout** | HTTPX `TimeoutException` / `RequestError` in `RPCRouter` | `mark_failure()` increments consecutive failures; idempotent reads retry against another healthy backend; `eth_sendRawTransaction` **never** retries | Idempotent reads survive single-node loss; `eth_sendRawTransaction` returns HTTP `504`/`503` to avoid duplicate broadcast. |
| **Redis Outage / Partition** | `RedisError` / `ConnectionError` caught in `ComputeUnitRateLimiter` and `RPCCache` | Fail-open fallback (`RATE_LIMIT_FAIL_OPEN=true`): bypasses cache and rate limit, emits error metrics | Zero dropped RPC requests; temporary increase in upstream node load while cache is bypassed. |
| **Operator Pod Restart** | Kubernetes Deployment restarts operator Pod; `@kopf.on.startup` & 30s `@kopf.timer` resume | Reconciler compares desired `BlockchainNode` spec against existing owned child resources | Zero workload disruption; running Anvil StatefulSets continue serving traffic uninterrupted. |

---

## 2. Known Limitations

1. **Single-Replica Anvil Downtime**: Anvil does not form a multi-node consensus cluster. During single-replica `pod-kill`, `anvil-dev` is unavailable until Kubernetes schedules the replacement pod and `cast` probes succeed.
2. **State-Mutating Transactions (`eth_sendRawTransaction`)**: By design (ADR-003), `eth_sendRawTransaction` is never retried automatically; clients must handle resubmission if a backend drops mid-broadcast.
3. **Probe Interval Detection Window**: If a backend fails silently between active health probes (`HEALTH_PROBE_INTERVAL_SECONDS=5s`), up to 1 inline request may hit the failing backend before `RPCRouter` failover and `mark_failure()` exclude it.
