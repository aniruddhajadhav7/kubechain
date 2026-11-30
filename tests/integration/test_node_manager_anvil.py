"""Integration tests for node_manager health probing against a live Anvil node."""

from __future__ import annotations

import httpx
import pytest

from gateway.backend_client import BackendClient
from node_manager.discovery import StaticDiscoveryProvider
from node_manager.health_monitor import NodeHealthMonitor
from node_manager.models import BackendRegistry, ClientType, HealthStatus

ANVIL_URL = "http://localhost:8545"


async def _anvil_reachable() -> bool:
    try:
        async with httpx.AsyncClient(timeout=1.0) as client:
            resp = await client.post(
                ANVIL_URL,
                json={"jsonrpc": "2.0", "method": "eth_chainId", "params": [], "id": 1},
            )
            return resp.status_code == 200
    except httpx.RequestError:
        return False


@pytest.mark.integration
async def test_node_manager_against_live_anvil() -> None:
    """Verify NodeHealthMonitor classifies live Anvil as HEALTHY and tracks block height."""
    if not await _anvil_reachable():
        pytest.skip(f"Local Anvil endpoint {ANVIL_URL} is not reachable.")

    registry = BackendRegistry(stale_state_ttl_seconds=30.0)
    provider = StaticDiscoveryProvider([ANVIL_URL], client_type=ClientType.ANVIL)
    registry.sync_endpoints(await provider.list_endpoints())

    client = BackendClient(timeout_seconds=2.0)
    await client.start()
    try:
        monitor = NodeHealthMonitor(
            registry=registry,
            rpc_client=client,
            expected_chain_id=31337,
        )
        await monitor.probe_all()

        rec = registry.get(ANVIL_URL)
        assert rec is not None
        assert rec.status == HealthStatus.HEALTHY
        assert rec.chain_id == 31337
        assert rec.block_height is not None and rec.block_height >= 0
        assert registry.get_eligible_urls() == [ANVIL_URL]
    finally:
        await client.close()
