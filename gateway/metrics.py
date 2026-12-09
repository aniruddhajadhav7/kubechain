"""Prometheus metrics for the KubeChain JSON-RPC Gateway and Backend Health."""

from prometheus_client import Counter, Gauge, Histogram

RPC_REQUESTS_TOTAL = Counter(
    "kubechain_rpc_requests_total",
    "Total JSON-RPC requests processed by the gateway.",
    labelnames=["method", "status", "chain_id"],
)

RPC_REQUEST_DURATION_SECONDS = Histogram(
    "kubechain_rpc_request_duration_seconds",
    "End-to-end JSON-RPC request latency in seconds.",
    labelnames=["method", "chain_id"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

RPC_ERRORS_TOTAL = Counter(
    "kubechain_rpc_errors_total",
    "Total JSON-RPC errors returned by the gateway or upstream backends.",
    labelnames=["method", "error_type", "chain_id"],
)

BACKEND_HEALTH = Gauge(
    "kubechain_backend_health",
    "Health status of RPC backend (1=active in state, 0=inactive).",
    labelnames=["backend_id", "status"],
)

BACKEND_REQUESTS_TOTAL = Counter(
    "kubechain_backend_requests_total",
    "Total upstream requests forwarded per backend and outcome.",
    labelnames=["backend_id", "method", "outcome"],
)

CACHE_HITS_TOTAL = Counter(
    "kubechain_cache_hits_total",
    "Total Redis cache hits by JSON-RPC method.",
    labelnames=["method"],
)

CACHE_MISSES_TOTAL = Counter(
    "kubechain_cache_misses_total",
    "Total Redis cache misses by JSON-RPC method.",
    labelnames=["method"],
)

RATE_LIMITED_REQUESTS_TOTAL = Counter(
    "kubechain_rate_limited_requests_total",
    "Total RPC requests rejected due to rate limit exhaustion.",
    labelnames=["method", "reason"],
)

GATEWAY_RETRIES_TOTAL = Counter(
    "kubechain_gateway_retries_total",
    "Total number of upstream retry attempts executed by the gateway.",
    labelnames=["method"],
)

NODE_BLOCK_HEIGHT = Gauge(
    "kubechain_node_block_height",
    "Latest observed EVM block height for a backend node.",
    labelnames=["backend_id"],
)

NODE_HEALTH = Gauge(
    "kubechain_node_health",
    "Overall node eligibility health (1=HEALTHY, 0=UNHEALTHY).",
    labelnames=["backend_id", "client_type"],
)

NODE_RPC_LATENCY_SECONDS = Histogram(
    "kubechain_node_rpc_latency_seconds",
    "Active health probe round-trip latency per backend node in seconds.",
    labelnames=["backend_id"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5),
)
