"""Integration tests for the KubeChain RPC Gateway against a live local Anvil node."""

from __future__ import annotations

import httpx
import pytest

from core.config import (
    AuthSettings,
    CacheSettings,
    ChainSettings,
    HealthSettings,
    UpstreamSettings,
)
from gateway.app import create_app
from gateway.config import GatewayConfig, GatewayRuntimeConfig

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
async def test_gateway_against_live_anvil() -> None:
    """Verify Gateway routes live JSON-RPC calls and health checks against local Anvil."""
    if not await _anvil_reachable():
        pytest.skip(f"Local Anvil endpoint {ANVIL_URL} is not reachable.")

    cfg = GatewayConfig(
        runtime=GatewayRuntimeConfig(retry_backoff_base_seconds=0.05),
        chain=ChainSettings(id=31337),
        upstream=UpstreamSettings(backend_urls=ANVIL_URL, timeout_seconds=5.0),
        health=HealthSettings(probe_timeout_seconds=2.0, max_block_lag=5),
        auth=AuthSettings(auth_enabled=False, rate_limit_enabled=False),
        cache=CacheSettings(enabled=False),
    )
    app = create_app(config=cfg, enable_background_probes=False)

    async with app.router.lifespan_context(app):
        await app.state.gateway.health_monitor.probe_all()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            ready = await ac.get("/readyz")
            assert ready.status_code == 200
            assert ready.json()["healthy_backends"] == 1

            chain_resp = await ac.post(
                "/v1/rpc", json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 1}
            )
            assert chain_resp.status_code == 200
            assert int(chain_resp.json()["result"], 16) == 31337

            block_resp = await ac.post(
                "/v1/rpc", json={"jsonrpc": "2.0", "method": "eth_blockNumber", "id": 2}
            )
            assert block_resp.status_code == 200
            assert int(block_resp.json()["result"], 16) >= 0
