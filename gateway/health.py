"""Gateway health integration backed by the node_manager subsystem."""

from __future__ import annotations

import time

from core.logging import get_logger
from gateway.backend_client import BackendClient
from gateway.metrics import (
    BACKEND_HEALTH,
    NODE_BLOCK_HEIGHT,
    NODE_HEALTH,
    NODE_RPC_LATENCY_SECONDS,
)
from node_manager.health_monitor import NodeHealthMonitor
from node_manager.models import (
    BackendRecord,
    BackendRegistry,
    ClientType,
    DiscoveredEndpoint,
    HealthStatus,
)

logger = get_logger("kubechain.gateway.health")

# Re-export BackendRecord as BackendState for backwards compatibility
BackendState = BackendRecord


class HealthMonitor:
    """Integrates node_manager.BackendRegistry and NodeHealthMonitor into the Gateway."""

    def __init__(
        self,
        client: BackendClient,
        expected_chain_id: int,
        probe_timeout_seconds: float = 2.0,
        max_block_lag: int = 5,
        degraded_latency_ms: float = 1500.0,
        stale_state_ttl_seconds: float = 30.0,
        recovery_threshold: int = 1,
        registry: BackendRegistry | None = None,
    ) -> None:
        self._registry = registry or BackendRegistry(
            stale_state_ttl_seconds=stale_state_ttl_seconds
        )
        self._monitor = NodeHealthMonitor(
            registry=self._registry,
            rpc_client=client,
            expected_chain_id=expected_chain_id,
            probe_timeout_seconds=probe_timeout_seconds,
            degraded_latency_ms=degraded_latency_ms,
            max_block_lag=max_block_lag,
            recovery_threshold=recovery_threshold,
            failure_threshold=1,
        )

    @property
    def registry(self) -> BackendRegistry:
        return self._registry

    @property
    def _states(self) -> dict[str, BackendRecord]:
        return self._registry._records

    def sync_backends(
        self,
        backend_urls: list[str],
        client_type: ClientType = ClientType.ANVIL,
    ) -> None:
        """Synchronize tracked backends with a list of discovered URLs."""
        existing_urls = set(self._registry._records.keys())
        endpoints = [
            DiscoveredEndpoint(
                backend_id=f"backend-{idx}",
                url=url,
                pod_ready=True,
                client_type=client_type,
            )
            for idx, url in enumerate(backend_urls)
        ]
        self._registry.sync_endpoints(endpoints)

        # Newly registered static backends are marked HEALTHY until the first active probe
        # evaluates them, enabling synchronous unit tests without background probing.
        now = time.monotonic()
        for url in backend_urls:
            if url not in existing_urls:
                rec = self._registry.get(url)
                if rec is not None:
                    rec.status = HealthStatus.HEALTHY
                    rec.last_checked_at = now

    def get_healthy_urls(self) -> list[str]:
        """Return URLs of all backends currently eligible to receive RPC requests."""
        return self._registry.get_eligible_urls()

    def get_all_states(self) -> list[BackendRecord]:
        """Return a snapshot list of all tracked backend records."""
        return self._registry.all_records()

    def mark_failure(self, url: str) -> None:
        """Record an inline request failure against a backend."""
        record = self._registry.get(url)
        if record is None:
            return
        record.consecutive_failures += 1
        record.consecutive_successes = 0
        if record.consecutive_failures >= 2:
            record.status = HealthStatus.UNREACHABLE
            self._emit_metrics(record)

    async def probe_all(self) -> None:
        """Probe all backends in the registry and emit Prometheus gauges."""
        await self._monitor.probe_all()
        for record in self._registry.all_records():
            self._emit_metrics(record)

    @staticmethod
    def _emit_metrics(record: BackendRecord) -> None:
        for st in HealthStatus:
            BACKEND_HEALTH.labels(backend_id=record.backend_id, status=st.value).set(
                1.0 if record.status == st else 0.0
            )
        NODE_HEALTH.labels(backend_id=record.backend_id, client_type=record.client_type.value).set(
            1.0 if record.status == HealthStatus.HEALTHY else 0.0
        )
        if record.block_height is not None:
            NODE_BLOCK_HEIGHT.labels(backend_id=record.backend_id).set(float(record.block_height))
        if record.latency_ms is not None:
            NODE_RPC_LATENCY_SECONDS.labels(backend_id=record.backend_id).observe(
                record.latency_ms / 1000.0
            )
