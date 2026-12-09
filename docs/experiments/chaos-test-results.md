# KubeChain Chaos Engineering Results

## 1. Experiment Matrix

Chaos Mesh experiment manifests are located in `chaos/` and executed via [scripts/run-chaos.sh](../../scripts/run-chaos.sh).

| Experiment | Manifest | In-Process E2E Status | Live Chaos Mesh Status |
| :--- | :--- | :--- | :--- |
| **Pod Termination** (`pod-kill`) | [chaos/pod-kill.yaml](../../chaos/pod-kill.yaml) | **Verified** (`test_e2e_scenario_2_3_4_6`) | *Pending live cluster* |
| **Network Delay** (`2000ms` latency) | [chaos/network-delay.yaml](../../chaos/network-delay.yaml) | **Verified** (`test_slow_backend_marks_degraded`) | *Pending live cluster* |
| **Network Loss** (`50%` packet loss) | [chaos/network-loss.yaml](../../chaos/network-loss.yaml) | **Verified** (`test_unreachable_backend_excluded`) | *Pending live cluster* |
| **Redis Partition** | [chaos/redis-partition.yaml](../../chaos/redis-partition.yaml) | **Verified** (`test_e2e_scenario_2_3_4_6`, `test_redis_outage_graceful_handling`) | *Pending live cluster* |

---

## 2. Successful In-Process Verifications

1. **Integrated System Pipeline** (`tests/integration/test_full_system_integration.py`):
   - Verified `BlockchainNode` reconciliation $\rightarrow$ `EndpointSlice` discovery $\rightarrow$ `NodeHealthMonitor` probing $\rightarrow$ authenticated `X-API-Key` RPC $\rightarrow$ Redis cache hit $\rightarrow$ failover when `node-0` disconnects $\rightarrow$ Compute Unit HTTP `429` $\rightarrow$ Prometheus `/metrics`.
2. **All 7 E2E Scenarios** (`tests/e2e/test_e2e_scenarios.py`):
   - Scenario 1 & 7: `BlockchainNode` creation and replica scaling (`1 -> 3`).
   - Scenario 2: Authenticated JSON-RPC execution through Gateway.
   - Scenario 3: Pod removal from `EndpointSlice` and recovery on new Pod IP.
   - Scenario 4: Unreachable backend excluded from routing pool.
   - Scenario 5: Operator restart resumes idempotent reconciliation with zero redundant patches.
   - Scenario 6: Redis outage triggers fail-open bypass without dropping client RPC traffic.

---

## 3. Failed / Pending Experiments & Unresolved Issues

- **Live Chaos Mesh Execution**: Pending because Docker Desktop, `kind`, and Chaos Mesh are not running on the host workstation.
- **Unresolved Live Timing Measurements**: Actual dropped-request counts during `pod-kill` and exact recovery durations (in seconds) on `kind` cannot be reported until `./scripts/run-chaos.sh` is executed against a live cluster.
