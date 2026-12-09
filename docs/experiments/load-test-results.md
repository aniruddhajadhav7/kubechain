# KubeChain Load Test Results

## 1. Test Environment & Hardware

- **Host OS**: macOS (Darwin arm64, Apple Silicon)
- **Target Cluster**: `kind` (`kubechain-local`, 1 control-plane + 1 worker)
- **Load Generator**: `k6` ([tests/load/rpc-load.js](../../tests/load/rpc-load.js)) via [scripts/run-load-test.sh](../../scripts/run-load-test.sh)
- **Traffic Mix**: Equal rotation of `eth_chainId` (cacheable), `eth_blockNumber` (uncached), and `eth_getBlockByNumber("latest", false)` (uncached)

---

## 2. Measured Throughput & Latency Matrix

> **Status: Pending Live Execution**. `k6`, `kind`, and Docker Desktop are not running on the host during Phase 7 authoring. No synthetic or fabricated numbers are reported below.

| Target Rate | Duration | Measured Throughput | p50 Latency | p95 Latency | p99 Latency | Error % | Cache Hit Ratio | Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `10 req/s` | `30s` | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | Pending live run |
| `25 req/s` | `30s` | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | Pending live run |
| `50 req/s` | `30s` | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | Pending live run |
| `100 req/s` | `30s` | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | *Pending* | Pending live run |

---

## 3. How to Execute & Record Measurements

1. Install `k6` on macOS:
   ```bash
   brew install k6
   ```
2. Start the local `kind` cluster, Redis, and Gateway:
   ```bash
   ./scripts/local-up.sh
   docker compose up -d
   ```
3. Run the load suite:
   ```bash
   API_KEY=<your-configured-key> DURATION=30s ./scripts/run-load-test.sh
   ```
4. Inspect backend distribution and cache hit ratio in Grafana (`04-gateway-performance.json`) or `/metrics`.

---

## 4. Expected Limitations

- **Single-Threaded Anvil Bottleneck**: Under high concurrency (`>= 100 req/s`), uncached requests hitting a single Anvil pod may queue behind Anvil's single-process RPC loop.
- **kind Docker Bridge Overhead**: Host-to-`kind` NodePort traffic traverses Docker Desktop's VM bridge on macOS, adding baseline network latency compared to bare-metal Linux clusters.
