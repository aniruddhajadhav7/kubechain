"""Data models and thread/async-safe BackendRegistry for KubeChain node_manager."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum


class HealthStatus(StrEnum):
    """Classified operational state of an EVM RPC backend."""

    HEALTHY = "HEALTHY"
    SYNCING = "SYNCING"
    LAGGING = "LAGGING"
    UNREACHABLE = "UNREACHABLE"
    DEGRADED = "DEGRADED"


class ClientType(StrEnum):
    """Supported EVM client types with distinct health/sync semantics."""

    ANVIL = "anvil"
    GETH = "geth"
    BESU = "besu"
    NETHERMIND = "nethermind"


@dataclass(frozen=True)
class ClientCapabilities:
    """Declares what synchronization and lag signals a client meaningfully exposes."""

    supports_eth_syncing: bool
    supports_block_lag: bool


CLIENT_CAPABILITIES: dict[ClientType, ClientCapabilities] = {
    # Anvil is a standalone local dev node; it does not sync over P2P or share head state.
    ClientType.ANVIL: ClientCapabilities(
        supports_eth_syncing=False,
        supports_block_lag=False,
    ),
    ClientType.GETH: ClientCapabilities(
        supports_eth_syncing=True,
        supports_block_lag=True,
    ),
    ClientType.BESU: ClientCapabilities(
        supports_eth_syncing=True,
        supports_block_lag=True,
    ),
    ClientType.NETHERMIND: ClientCapabilities(
        supports_eth_syncing=True,
        supports_block_lag=True,
    ),
}


@dataclass(frozen=True)
class DiscoveredEndpoint:
    """Represents a backend endpoint surfaced by a discovery strategy."""

    backend_id: str
    url: str
    pod_ready: bool = True
    client_type: ClientType = ClientType.ANVIL


@dataclass
class BackendRecord:
    """Mutable operational health and discovery record for a single RPC backend."""

    backend_id: str
    url: str
    client_type: ClientType = ClientType.ANVIL
    pod_ready: bool = True
    status: HealthStatus = HealthStatus.UNREACHABLE
    block_height: int | None = None
    chain_id: int | None = None
    latency_ms: float | None = None
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    last_checked_at: float | None = None
    last_error: str | None = None

    def is_stale(self, ttl_seconds: float, now: float | None = None) -> bool:
        """Return True if this backend has not been probed within `ttl_seconds`."""
        if self.last_checked_at is None:
            return True
        current = now if now is not None else time.monotonic()
        return (current - self.last_checked_at) > ttl_seconds

    def is_eligible(self, ttl_seconds: float, now: float | None = None) -> bool:
        """Return True only if Pod is ready, blockchain health is HEALTHY, and state is fresh."""
        return (
            self.pod_ready
            and self.status == HealthStatus.HEALTHY
            and not self.is_stale(ttl_seconds, now=now)
        )


class BackendRegistry:
    """In-memory registry of discovered RPC backends and their blockchain health states."""

    def __init__(self, stale_state_ttl_seconds: float = 30.0) -> None:
        self._records: dict[str, BackendRecord] = {}
        self._stale_ttl = stale_state_ttl_seconds

    def sync_endpoints(self, endpoints: list[DiscoveredEndpoint]) -> None:
        """Reconcile registry entries with the latest set of discovered endpoints."""
        incoming_by_url = {ep.url: ep for ep in endpoints}

        # Remove endpoints that disappeared from discovery
        for url in list(self._records.keys()):
            if url not in incoming_by_url:
                self._records.pop(url)

        # Add new endpoints or update Pod readiness metadata on existing ones
        for url, ep in incoming_by_url.items():
            existing = self._records.get(url)
            if existing is None:
                self._records[url] = BackendRecord(
                    backend_id=ep.backend_id,
                    url=ep.url,
                    client_type=ep.client_type,
                    pod_ready=ep.pod_ready,
                    # New endpoints start UNREACHABLE until an active blockchain probe succeeds
                    status=HealthStatus.UNREACHABLE,
                )
            else:
                existing.backend_id = ep.backend_id
                existing.pod_ready = ep.pod_ready
                existing.client_type = ep.client_type

    def get(self, url: str) -> BackendRecord | None:
        return self._records.get(url)

    def all_records(self) -> list[BackendRecord]:
        return list(self._records.values())

    def get_eligible_urls(self, now: float | None = None) -> list[str]:
        """Return URLs of all backends eligible to serve ordinary RPC traffic."""
        return [
            record.url
            for record in self._records.values()
            if record.is_eligible(self._stale_ttl, now=now)
        ]

    def is_empty(self) -> bool:
        return len(self._records) == 0


@dataclass
class ProbeResult:
    """Outcome of a single blockchain-level health probe."""

    status: HealthStatus
    chain_id: int | None = None
    block_height: int | None = None
    latency_ms: float | None = None
    error: str | None = None
    checked_at: float = field(default_factory=time.monotonic)
