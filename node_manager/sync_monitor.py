"""Client-aware synchronization and block-lag evaluation for EVM backends."""

from __future__ import annotations

from typing import Any

from node_manager.models import (
    CLIENT_CAPABILITIES,
    BackendRecord,
    ClientType,
    HealthStatus,
)


class SyncMonitor:
    """Evaluates blockchain synchronization state and lag according to client capabilities."""

    def __init__(self, max_block_lag: int = 5) -> None:
        self._max_block_lag = max_block_lag

    def evaluate_sync_response(
        self, client_type: ClientType, sync_resp: dict[str, Any] | None
    ) -> bool:
        """Return True if the node is actively synchronizing (only for clients that support it)."""
        caps = CLIENT_CAPABILITIES[client_type]
        if not caps.supports_eth_syncing or sync_resp is None:
            return False

        # In Ethereum JSON-RPC, eth_syncing returns an object while syncing, or `false` when synced.
        result = sync_resp.get("result")
        return isinstance(result, dict)

    def evaluate_cluster_lag(self, records: list[BackendRecord]) -> None:
        """Mark lagging nodes only when a meaningful reference block height exists.

        For Anvil or single-node clusters, block lag against other nodes is not meaningful
        because independent Anvil nodes do not share consensus state.
        """
        # Collect heights only from nodes whose client supports meaningful block-lag comparison
        comparable_records = [
            r
            for r in records
            if CLIENT_CAPABILITIES[r.client_type].supports_block_lag
            and r.block_height is not None
            and r.status in (HealthStatus.HEALTHY, HealthStatus.LAGGING)
        ]

        # Need at least 2 comparable nodes to establish a cluster reference head
        if len(comparable_records) < 2:
            return

        reference_head = max(
            r.block_height for r in comparable_records if r.block_height is not None
        )

        for record in comparable_records:
            if (
                record.status == HealthStatus.HEALTHY
                and record.block_height is not None
                and (reference_head - record.block_height) > self._max_block_lag
            ):
                record.status = HealthStatus.LAGGING
                record.last_error = (
                    f"Block height {record.block_height} lags reference head {reference_head} "
                    f"by more than {self._max_block_lag} blocks"
                )
