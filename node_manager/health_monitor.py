"""Active blockchain health monitoring engine for the node_manager subsystem."""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any, Protocol

from core.logging import get_logger
from node_manager.models import (
    CLIENT_CAPABILITIES,
    BackendRecord,
    BackendRegistry,
    HealthStatus,
)
from node_manager.sync_monitor import SyncMonitor

logger = get_logger("kubechain.node_manager.health_monitor")


class RPCProbeClient(Protocol):
    """Minimal async JSON-RPC client interface required for health probing."""

    async def post_rpc(
        self, url: str, payload: dict[str, Any], timeout_seconds: float
    ) -> dict[str, Any]: ...


class NodeHealthMonitor:
    """Probes backends in a BackendRegistry and classifies their blockchain health."""

    def __init__(
        self,
        registry: BackendRegistry,
        rpc_client: RPCProbeClient,
        expected_chain_id: int,
        probe_interval_seconds: float = 5.0,
        probe_timeout_seconds: float = 2.0,
        degraded_latency_ms: float = 1500.0,
        max_block_lag: int = 5,
        recovery_threshold: int = 1,
        failure_threshold: int = 1,
    ) -> None:
        self._registry = registry
        self._rpc_client = rpc_client
        self._expected_chain_id = expected_chain_id
        self._probe_interval = probe_interval_seconds
        self._probe_timeout = probe_timeout_seconds
        self._degraded_latency_ms = degraded_latency_ms
        self._sync_monitor = SyncMonitor(max_block_lag=max_block_lag)
        self._recovery_threshold = recovery_threshold
        self._failure_threshold = failure_threshold
        self._task: asyncio.Task[None] | None = None

    def _record_failure(self, record: BackendRecord, status: HealthStatus, error_msg: str) -> None:
        record.consecutive_failures += 1
        record.consecutive_successes = 0
        record.last_checked_at = time.monotonic()
        record.last_error = error_msg
        if record.consecutive_failures >= self._failure_threshold:
            record.status = status

    def _record_success(
        self,
        record: BackendRecord,
        chain_id: int,
        block_height: int,
        latency_ms: float,
    ) -> None:
        record.chain_id = chain_id
        record.block_height = block_height
        record.latency_ms = latency_ms
        record.last_checked_at = time.monotonic()
        record.last_error = None
        record.consecutive_failures = 0
        record.consecutive_successes += 1

        if record.status == HealthStatus.HEALTHY or (
            record.consecutive_successes >= self._recovery_threshold
        ):
            record.status = HealthStatus.HEALTHY

    async def probe_backend(self, record: BackendRecord) -> None:
        """Probe a single backend for JSON-RPC responsiveness, chainId, blockNumber, and sync."""
        start = time.monotonic()
        try:
            chain_resp = await self._rpc_client.post_rpc(
                record.url,
                {"jsonrpc": "2.0", "method": "eth_chainId", "params": [], "id": 1},
                self._probe_timeout,
            )
            block_resp = await self._rpc_client.post_rpc(
                record.url,
                {"jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 2},
                self._probe_timeout,
            )

            sync_resp: dict[str, Any] | None = None
            if CLIENT_CAPABILITIES[record.client_type].supports_eth_syncing:
                sync_resp = await self._rpc_client.post_rpc(
                    record.url,
                    {"jsonrpc": "2.0", "method": "eth_syncing", "params": [], "id": 3},
                    self._probe_timeout,
                )
        except (TimeoutError, ConnectionError, OSError) as exc:
            self._record_failure(record, HealthStatus.UNREACHABLE, f"Connection failed: {exc}")
            return
        except Exception as exc:
            # Distinguish connection/timeout errors from malformed responses or HTTP errors
            exc_name = type(exc).__name__
            if "Timeout" in exc_name or "Unavailable" in exc_name or "Connect" in exc_name:
                self._record_failure(record, HealthStatus.UNREACHABLE, str(exc))
            else:
                self._record_failure(record, HealthStatus.DEGRADED, str(exc))
            return

        latency_ms = (time.monotonic() - start) * 1000.0

        # Validate JSON-RPC result payloads
        if "error" in chain_resp or "error" in block_resp:
            self._record_failure(record, HealthStatus.DEGRADED, "Upstream returned JSON-RPC error")
            return

        chain_hex = chain_resp.get("result")
        block_hex = block_resp.get("result")
        if not isinstance(chain_hex, str) or not isinstance(block_hex, str):
            self._record_failure(
                record, HealthStatus.DEGRADED, "Malformed eth_chainId or eth_blockNumber result"
            )
            return

        try:
            actual_chain_id = int(chain_hex, 16)
            block_height = int(block_hex, 16)
        except ValueError:
            self._record_failure(record, HealthStatus.DEGRADED, "Non-hex chainId or blockNumber")
            return

        if actual_chain_id != self._expected_chain_id:
            self._record_failure(
                record,
                HealthStatus.DEGRADED,
                f"Chain ID mismatch: expected {self._expected_chain_id}, got {actual_chain_id}",
            )
            return

        if self._sync_monitor.evaluate_sync_response(record.client_type, sync_resp):
            record.chain_id = actual_chain_id
            record.block_height = block_height
            record.latency_ms = latency_ms
            record.last_checked_at = time.monotonic()
            record.status = HealthStatus.SYNCING
            record.consecutive_failures = 0
            record.consecutive_successes = 0
            return

        if latency_ms > self._degraded_latency_ms:
            record.chain_id = actual_chain_id
            record.block_height = block_height
            record.latency_ms = latency_ms
            self._record_failure(
                record,
                HealthStatus.DEGRADED,
                f"Probe latency {latency_ms:.1f}ms exceeded {self._degraded_latency_ms:.1f}ms",
            )
            return

        self._record_success(record, actual_chain_id, block_height, latency_ms)

    async def probe_all(self) -> None:
        """Probe all backends in the registry concurrently and evaluate lag."""
        records = self._registry.all_records()
        if not records:
            return
        await asyncio.gather(*(self.probe_backend(r) for r in records))
        self._sync_monitor.evaluate_cluster_lag(records)

    async def _loop(self) -> None:
        while True:
            try:
                await self.probe_all()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Health monitor loop error", extra={"error": str(exc)})
            await asyncio.sleep(self._probe_interval)

    def start(self) -> None:
        """Start the periodic background health probing loop."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Stop the periodic background health probing loop cleanly."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
