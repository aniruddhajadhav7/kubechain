# KubeChain Observability Guide (Phase 6)

KubeChain's observability stack combines **Prometheus** (bounded-cardinality metrics and alerting), **OpenTelemetry + Grafana Tempo** (distributed tracing with W3C TraceContext), and **Grafana** (pre-provisioned operational dashboards).

---

## 1. Starting the Local Observability Stack

Start Redis alongside Prometheus, Grafana, OpenTelemetry Collector, and Grafana Tempo:

```bash
docker compose -f docker-compose.yaml -f docker-compose.observability.yaml up -d
```

To enable OTLP trace export from the Gateway, set in `.env`:
```bash
OTEL_TRACES_ENABLED=true
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
OTEL_SERVICE_NAME=kubechain-gateway
```

### Local UI Endpoints
- **Grafana**: [http://localhost:3000](http://localhost:3000) (Anonymous Admin enabled for local dev; dashboards auto-loaded under the **KubeChain** folder)
- **Prometheus**: [http://localhost:9090](http://localhost:9090) (Targets & Alert Rules)
- **Grafana Tempo**: [http://localhost:3200](http://localhost:3200) (Pre-configured as a Grafana datasource)

---

## 2. Prometheus Metrics Reference

All metrics use strictly bounded labels (never API keys, wallet addresses, or transaction hashes):

### Gateway Metrics (`gateway/metrics.py`)
- `kubechain_rpc_requests_total{method, status, chain_id}` — Total JSON-RPC requests (`success`, `cache_hit`, `upstream_error`, `gateway_error`, `invalid_request`, `parse_error`).
- `kubechain_rpc_request_duration_seconds{method, chain_id}` — End-to-end Gateway request latency histogram.
- `kubechain_rpc_errors_total{method, error_type, chain_id}` — Total RPC errors returned.
- `kubechain_backend_health{backend_id, status}` — 1 if backend is in `status` (`HEALTHY`, `SYNCING`, `LAGGING`, `DEGRADED`, `UNREACHABLE`), else 0.
- `kubechain_backend_requests_total{backend_id, method, outcome}` — Upstream calls per backend (`success`, `rpc_error`, `failure`).
- `kubechain_cache_hits_total{method}` / `kubechain_cache_misses_total{method}` — Redis cache hit/miss counters.
- `kubechain_rate_limited_requests_total{method, reason}` — HTTP 429 rejections (`cu_quota_exceeded`, `method_limit_exceeded`).

### Operator Metrics (`operator/kubechain_operator/metrics.py`)
- `kubechain_operator_reconciliations_total{resource, result}` — Reconciliation outcomes (`success`, `api_error`, `invalid_spec`, `ownership_conflict`).
- `kubechain_operator_reconciliation_duration_seconds{resource}` — Reconciliation loop latency histogram.
- `kubechain_managed_resources{namespace, kind}` — Count of operator-managed child resources.

### Node Metrics (`gateway/metrics.py`)
- `kubechain_node_block_height{backend_id}` — Latest observed EVM block height.
- `kubechain_node_health{backend_id, client_type}` — `1` if node is `HEALTHY`, `0` otherwise.
- `kubechain_node_rpc_latency_seconds{backend_id}` — Active probe round-trip latency histogram.

---

## 3. Interpreting Grafana Dashboards

1. **01 RPC Performance** (`observability/grafana/dashboards/01-rpc-performance.json`):
   - **RPC Request Throughput**: `rate(kubechain_rpc_requests_total[1m])` per method. Sudden drops indicate client issues or upstream outages.
   - **RPC Error Rate (%)**: Percentage of requests hitting `kubechain_rpc_errors_total`. Sustained values above 5% trigger `KubeChainHighRPCErrorRate`.
   - **Latency Percentiles (p50 / p95 / p99)**: Compare `p50` (typical latency, often sub-5ms for cache hits) against `p99` (tail latency driven by heavy `eth_call` or upstream timeouts).
2. **02 Blockchain Node Health** (`02-node-health.json`):
   - **Healthy Backends**: Total eligible backends (`sum(kubechain_node_health)`). If `0`, `/readyz` returns HTTP `503`.
   - **Node Block Height**: Tracks block progression; flat lines on production clients trigger `KubeChainNodeBlockStagnation`.
   - **Backend Health State Breakdown**: Shows transitions between `HEALTHY`, `LAGGING`, `DEGRADED`, and `UNREACHABLE`.
3. **03 Operator Reconciliation** (`03-operator-reconciliation.json`):
   - **Reconciliation Rate by Result**: Non-zero `api_error` or `ownership_conflict` rates indicate RBAC, API server, or resource ownership conflicts.
   - **Managed Kubernetes Resources**: Verifies expected child resources (`StatefulSet`, `Service`, `ConfigMap`, `PodDisruptionBudget`, `NetworkPolicy`) exist per namespace.
4. **04 Gateway Performance & Caching** (`04-gateway-performance.json`):
   - **Redis Cache Hits vs Misses**: Measures cache offloading efficiency for `eth_chainId` and finalized blocks/receipts.
   - **Rate-Limited Requests**: Spikes indicate clients exhausting their Compute Unit token buckets.
5. **05 Infrastructure Resource Utilization** (`05-infrastructure-resources.json`):
   - **Container CPU / Memory & PVC Available Storage**: Requires Kubernetes cAdvisor and `kube-state-metrics` in-cluster; highlights memory pressure or PVC disk exhaustion before node crashes.

---

## 4. OpenTelemetry Distributed Tracing

Every request traced through the Gateway produces a unified trace hierarchy sharing a single `trace_id`, propagating the W3C `traceparent` header to upstream nodes:

```
HTTP POST /v1/rpc (FastAPIInstrumentor)
 ├── gateway.auth (auth.key_id, auth.result)
 ├── gateway.rate_limit (rpc.method, ratelimit.cu_weight, ratelimit.allowed)
 ├── gateway.cache.lookup (rpc.method, cache.outcome)
 ├── gateway.backend.select (backend.attempt, backend.url)
 ├── gateway.upstream.forward (HTTP POST + W3C traceparent header)
 └── gateway.cache.store (rpc.method)
```
