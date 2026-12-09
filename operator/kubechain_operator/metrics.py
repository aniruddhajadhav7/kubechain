"""Prometheus metrics for the KubeChain Kubernetes Operator."""

from prometheus_client import Counter, Gauge, Histogram

RECONCILE_TOTAL = Counter(
    "kubechain_operator_reconciliations_total",
    "Total number of BlockchainNode reconciliations attempted.",
    labelnames=["resource", "result"],
)

RECONCILE_DURATION_SECONDS = Histogram(
    "kubechain_operator_reconciliation_duration_seconds",
    "Duration of BlockchainNode reconciliation loops in seconds.",
    labelnames=["resource"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

MANAGED_NODES_PHASE = Gauge(
    "kubechain_operator_managed_nodes_phase",
    "Current phase state of managed BlockchainNode resources (1 if active in phase).",
    labelnames=["namespace", "name", "phase"],
)

MANAGED_RESOURCES = Gauge(
    "kubechain_managed_resources",
    "Number of Kubernetes child resources managed by the operator per namespace and kind.",
    labelnames=["namespace", "kind"],
)
