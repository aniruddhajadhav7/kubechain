"""Blockchain-specific backend health probing and state classification."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import StrEnum

from prometheus_client import Gauge

from core.logging import get_logger
from gateway.backend_client import BackendClient
from gateway.exceptions import BackendTimeoutError, BackendUnavailableError, UpstreamHTTPError

logger = get_logger("kubechain.gateway.health")

BACKEND_HEALTH_GAUGE = Gauge(
    "kubechain_backend_health_status",
    "Health status of RPC backend (1=HEALTHY, 0=UNHEALTHY/DEGRADED).",
    labelnames=["backend_id", "status"],
)

BACKEND_BLOCK_HEIGHT_GAUGE = Gauge(
    "kubechain_backend_block_height",
    "Latest observed EVM block height for a backend.",
    labelnames=["backend_id"],
)


class HealthStatus(StrEnum):
    """Classified operational state of an EVM RPC backend."""

    HEALTHY = "HEALTHY"
    SYNCING = "SYNCING"
    LAGGING = "LAGGING"
    DEGRADED = "DEGRADED"
    UNREACHABLE = "UNREACHABLE"


@dataclass
class BackendState:
    """Mutable health and metadata record for a discovered backend."""

    backend_id: str
    url: str
    status: HealthStatus = HealthStatus.HEALTHY
    block_height: int | None = None
    chain_id: int | None = None
    latency_ms: float | None = None
    consecutive_failures: int = 0
    last_checked_at: float = field(default_factory=time.monotonic)


class HealthMonitor:
    """Actively probes discovered EVM backends and maintains their health states."""

    def __init__(
        self,
        client: BackendClient,
        expected_chain_id: int,
        probe_timeout_seconds: float = 2.0,
        max_block_lag: int = 5,
        degraded_latency_ms: float = 1500.0,
    ) -> None:
        self._client = client
        self._expected_chain_id = expected_chain_id
        self._probe_timeout = probe_timeout_seconds
        self._max_block_lag = max_block_lag
        self._degraded_latency_ms = degraded_latency_ms
        self._states: dict[str, BackendState] = {}

    def sync_backends(self, backend_urls: list[str]) -> None:
        """Synchronize tracked backends with the latest discovered URL list."""
        url_to_id = {url: f"backend-{idx}" for idx, url in enumerate(backend_urls)}

        # Remove backends no longer present in discovery
        for existing_url in list(self._states.keys()):
            if existing_url not in url_to_id:
                removed = self._states.pop(existing_url)
                for status in HealthStatus:
                    BACKEND_HEALTH_GAUGE.labels(
                        backend_id=removed.backend_id, status=status.value
                    ).set(0.0)

        # Register newly discovered backends
        for url, backend_id in url_to_id.items():
            if url not in self._states:
                self._states[url] = BackendState(backend_id=backend_id, url=url)

    def get_healthy_urls(self) -> list[str]:
        """Return URLs of all backends currently classified as HEALTHY."""
        return [
            state.url for state in self._states.values() if state.status == HealthStatus.HEALTHY
        ]

    def get_all_states(self) -> list[BackendState]:
        """Return a snapshot list of all tracked backend states."""
        return list(self._states.values())

    def mark_failure(self, url: str) -> None:
        """Record an inline request failure against a backend."""
        state = self._states.get(url)
        if state is None:
            return
        state.consecutive_failures += 1
        if state.consecutive_failures >= 2:
            state.status = HealthStatus.UNREACHABLE
            self._emit_metrics(state)

    async def probe_backend(self, state: BackendState) -> None:
        """Probe a single backend via JSON-RPC (eth_chainId, eth_blockNumber, eth_syncing)."""
        start = time.monotonic()
        try:
            chain_resp = await self._client.forward_rpc(
                state.url,
                {"jsonrpc": "2.0", "method": "eth_chainId", "params": [], "id": 1},
                timeout_seconds=self._probe_timeout,
            )
            block_resp = await self._client.forward_rpc(
                state.url,
                {"jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 2},
                timeout_seconds=self._probe_timeout,
            )
            sync_resp = await self._client.forward_rpc(
                state.url,
                {"jsonrpc": "2.0", "method": "eth_syncing", "params": [], "id": 3},
                timeout_seconds=self._probe_timeout,
            )
        except (BackendTimeoutError, BackendUnavailableError):
            state.status = HealthStatus.UNREACHABLE
            state.consecutive_failures += 1
            state.last_checked_at = time.monotonic()
            self._emit_metrics(state)
            return
        except UpstreamHTTPError:
            state.status = HealthStatus.DEGRADED
            state.consecutive_failures += 1
            state.last_checked_at = time.monotonic()
            self._emit_metrics(state)
            return

        latency_ms = (time.monotonic() - start) * 1000.0
        state.latency_ms = latency_ms
        state.last_checked_at = time.monotonic()

        chain_hex = chain_resp.get("result")
        block_hex = block_resp.get("result")
        if not isinstance(chain_hex, str) or not isinstance(block_hex, str):
            state.status = HealthStatus.DEGRADED
            state.consecutive_failures += 1
            self._emit_metrics(state)
            return

        try:
            actual_chain_id = int(chain_hex, 16)
            block_height = int(block_hex, 16)
        except ValueError:
            state.status = HealthStatus.DEGRADED
            state.consecutive_failures += 1
            self._emit_metrics(state)
            return

        state.chain_id = actual_chain_id
        state.block_height = block_height

        if actual_chain_id != self._expected_chain_id:
            state.status = HealthStatus.DEGRADED
            state.consecutive_failures += 1
            self._emit_metrics(state)
            return

        # Real EVM nodes report an object while syncing; Anvil returns false.
        sync_result = sync_resp.get("result")
        if isinstance(sync_result, dict):
            state.status = HealthStatus.SYNCING
            state.consecutive_failures = 0
            self._emit_metrics(state)
            return

        if latency_ms > self._degraded_latency_ms:
            state.status = HealthStatus.DEGRADED
            state.consecutive_failures = 0
            self._emit_metrics(state)
            return

        state.status = HealthStatus.HEALTHY
        state.consecutive_failures = 0
        self._emit_metrics(state)

    async def probe_all(self) -> None:
        """Probe all tracked backends concurrently and evaluate cluster block lag."""
        if not self._states:
            return

        await asyncio.gather(*(self.probe_backend(s) for s in self._states.values()))

        # Evaluate block lag relative to highest observed healthy/syncing block height
        heights = [
            s.block_height
            for s in self._states.values()
            if s.block_height is not None
            and s.status in (HealthStatus.HEALTHY, HealthStatus.LAGGING)
        ]
        if heights:
            max_height = max(heights)
            for state in self._states.values():
                if (
                    state.status == HealthStatus.HEALTHY
                    and state.block_height is not None
                    and (max_height - state.block_height) > self._max_block_lag
                ):
                    state.status = HealthStatus.LAGGING
                    self._emit_metrics(state)

    @staticmethod
    def _emit_metrics(state: BackendState) -> None:
        for st in HealthStatus:
            BACKEND_HEALTH_GAUGE.labels(backend_id=state.backend_id, status=st.value).set(
                1.0 if state.status == st else 0.0
            )
        if state.block_height is not None:
            BACKEND_BLOCK_HEIGHT_GAUGE.labels(backend_id=state.backend_id).set(
                float(state.block_height)
            )
