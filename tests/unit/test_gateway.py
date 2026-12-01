"""Unit tests for the KubeChain JSON-RPC Gateway using mocked RPC backends."""

from __future__ import annotations

import json
from typing import Any

import httpx

from core.config import (
    AuthSettings,
    CacheSettings,
    ChainSettings,
    HealthSettings,
    UpstreamSettings,
)
from gateway.app import create_app
from gateway.backend_client import BackendClient
from gateway.config import GatewayConfig, GatewayRuntimeConfig
from gateway.health import HealthMonitor, HealthStatus
from gateway.router import RoundRobinSelector, RPCRouter, StaticBackendDiscovery
from gateway.schemas import JSONRPCRequest


def _make_config(urls: list[str], max_retries: int = 2) -> GatewayConfig:
    return GatewayConfig(
        runtime=GatewayRuntimeConfig(
            max_batch_size=3,
            retry_backoff_base_seconds=0.0,
        ),
        chain=ChainSettings(id=31337),
        upstream=UpstreamSettings(
            backend_urls=",".join(urls),
            timeout_seconds=1.0,
            max_retries=max_retries,
        ),
        health=HealthSettings(probe_timeout_seconds=1.0, max_block_lag=5),
        auth=AuthSettings(auth_enabled=False, rate_limit_enabled=False),
        cache=CacheSettings(enabled=False),
    )


async def test_valid_jsonrpc_and_id_preservation() -> None:
    """Verify valid JSON-RPC requests succeed and preserve int, str, and null IDs."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body["method"]
        result = "0x7a69" if method == "eth_chainId" else "0x10"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    client = BackendClient(transport=httpx.MockTransport(handler))
    cfg = _make_config(["http://node-0:8545"])
    app = create_app(config=cfg, backend_client=client, enable_background_probes=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        for rpc_id in [1, "req-abc", None]:
            resp = await ac.post(
                "/v1/rpc",
                json={"jsonrpc": "2.0", "method": "eth_chainId", "params": [], "id": rpc_id},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["jsonrpc"] == "2.0"
            assert data["id"] == rpc_id
            assert data["result"] == "0x7a69"


async def test_invalid_requests_and_blocked_methods() -> None:
    """Verify parse errors, invalid schemas, unsupported methods, and blocked admin methods."""
    client = BackendClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    cfg = _make_config(["http://node-0:8545"])
    app = create_app(config=cfg, backend_client=client, enable_background_probes=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        # 1. Malformed JSON -> 400, -32700
        bad_json = await ac.post(
            "/v1/rpc", content=b"{invalid", headers={"Content-Type": "application/json"}
        )
        assert bad_json.status_code == 400
        assert bad_json.json()["error"]["code"] == -32700

        # 2. Invalid JSON-RPC version -> 400, -32600
        bad_ver = await ac.post(
            "/v1/rpc", json={"jsonrpc": "1.0", "method": "eth_chainId", "id": 7}
        )
        assert bad_ver.status_code == 400
        assert bad_ver.json()["error"]["code"] == -32600
        assert bad_ver.json()["id"] == 7

        # 3. Unsupported method -> 400, -32601
        unsup = await ac.post(
            "/v1/rpc", json={"jsonrpc": "2.0", "method": "eth_nonExistent", "id": 8}
        )
        assert unsup.status_code == 400
        assert unsup.json()["error"]["code"] == -32601

        # 4. Blocked admin/anvil method -> 403, -32601
        blocked = await ac.post(
            "/v1/rpc", json={"jsonrpc": "2.0", "method": "anvil_setBalance", "id": 9}
        )
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == -32601


async def test_backend_timeout_returns_504() -> None:
    """Verify upstream timeout returns HTTP 504 with JSON-RPC -32001."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out waiting for Anvil")

    client = BackendClient(transport=httpx.MockTransport(handler))
    cfg = _make_config(["http://node-0:8545"], max_retries=0)
    app = create_app(config=cfg, backend_client=client, enable_background_probes=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        resp = await ac.post(
            "/v1/rpc", json={"jsonrpc": "2.0", "method": "eth_blockNumber", "id": 11}
        )
        assert resp.status_code == 504
        body = resp.json()
        assert body["id"] == 11
        assert body["error"]["code"] == -32001


async def test_backend_unavailable_and_readiness_503() -> None:
    """Verify unavailable backends yield 503 and /readyz reflects zero healthy backends."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    client = BackendClient(transport=httpx.MockTransport(handler))
    cfg = _make_config(["http://node-0:8545"], max_retries=0)
    app = create_app(config=cfg, backend_client=client, enable_background_probes=False)

    async with app.router.lifespan_context(app):
        # Probe once so HealthMonitor marks node-0 as UNREACHABLE
        await app.state.gateway.health_monitor.probe_all()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            # /healthz is still alive
            hz = await ac.get("/healthz")
            assert hz.status_code == 200

            # /readyz must return 503 when 0 healthy backends
            rz = await ac.get("/readyz")
            assert rz.status_code == 503
            assert rz.json()["healthy_backends"] == 0

            # RPC request returns 503
            rpc = await ac.post(
                "/v1/rpc", json={"jsonrpc": "2.0", "method": "eth_blockNumber", "id": 12}
            )
            assert rpc.status_code == 503
            assert rpc.json()["error"]["code"] == -32002


async def test_multiple_backend_round_robin_and_retry_failover() -> None:
    """Verify round-robin across healthy backends and failover retry on idempotent reads."""
    called_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
        called_urls.append(url)
        body = json.loads(request.content)
        if url == "http://node-0:8545":
            raise httpx.ConnectError("node-0 down")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "0x2a"})

    client = BackendClient(transport=httpx.MockTransport(handler))
    await client.start()
    try:
        monitor = HealthMonitor(client=client, expected_chain_id=31337)
        router = RPCRouter(
            discovery=StaticBackendDiscovery(["http://node-0:8545", "http://node-1:8545"]),
            health_monitor=monitor,
            backend_client=client,
            selector=RoundRobinSelector(),
            max_retries=1,
            retry_backoff_base_seconds=0.0,
        )
        await router.refresh_backends()

        # First call hits node-0 (fails), retries on node-1 (succeeds)
        res = await router.route_request(
            JSONRPCRequest(jsonrpc="2.0", method="eth_blockNumber", id=99)
        )
        assert res["result"] == "0x2a"
        assert res["id"] == 99
        assert called_urls == ["http://node-0:8545", "http://node-1:8545"]

        # Test round-robin alternation when both are healthy
        rr_urls: list[str] = []

        def ok_handler(request: httpx.Request) -> httpx.Response:
            rr_urls.append(f"{request.url.scheme}://{request.url.host}:{request.url.port}")
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": json.loads(request.content)["id"], "result": "0x1"},
            )

        ok_client = BackendClient(transport=httpx.MockTransport(ok_handler))
        await ok_client.start()
        try:
            rr_monitor = HealthMonitor(client=ok_client, expected_chain_id=31337)
            rr_monitor.sync_backends(["http://node-a:8545", "http://node-b:8545"])
            rr_router = RPCRouter(
                discovery=StaticBackendDiscovery(["http://node-a:8545", "http://node-b:8545"]),
                health_monitor=rr_monitor,
                backend_client=ok_client,
                selector=RoundRobinSelector(),
            )
            await rr_router.route_request(JSONRPCRequest(jsonrpc="2.0", method="eth_chainId", id=1))
            await rr_router.route_request(JSONRPCRequest(jsonrpc="2.0", method="eth_chainId", id=2))
            assert rr_urls == ["http://node-a:8545", "http://node-b:8545"]

            # Mark node-b lagging so only node-a is eligible
            rr_monitor._states["http://node-b:8545"].status = HealthStatus.LAGGING
            assert rr_monitor.get_healthy_urls() == ["http://node-a:8545"]
        finally:
            await ok_client.close()
    finally:
        await client.close()


async def test_send_raw_transaction_never_retried() -> None:
    """Verify eth_sendRawTransaction executes strictly 1 attempt (0 retries) on failure."""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("Ambiguous timeout during tx broadcast")

    client = BackendClient(transport=httpx.MockTransport(handler))
    cfg = _make_config(["http://node-0:8545", "http://node-1:8545"], max_retries=2)
    app = create_app(config=cfg, backend_client=client, enable_background_probes=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        resp = await ac.post(
            "/v1/rpc",
            json={
                "jsonrpc": "2.0",
                "method": "eth_sendRawTransaction",
                "params": ["0xdeadbeef"],
                "id": "tx-1",
            },
        )
        assert resp.status_code == 504
        assert resp.json()["id"] == "tx-1"
        assert attempts == 1  # Strictly zero retries


async def test_upstream_jsonrpc_error_preserved_verbatim() -> None:
    """Verify upstream JSON-RPC errors (e.g. execution reverted) are never masked."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "error": {"code": 3, "message": "execution reverted", "data": "0x08c379a0"},
            },
        )

    client = BackendClient(transport=httpx.MockTransport(handler))
    cfg = _make_config(["http://node-0:8545"])
    app = create_app(config=cfg, backend_client=client, enable_background_probes=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        resp = await ac.post(
            "/v1/rpc",
            json={"jsonrpc": "2.0", "method": "eth_call", "params": [{}, "latest"], "id": 55},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == 55
        assert data["error"]["code"] == 3
        assert data["error"]["message"] == "execution reverted"
        assert "result" not in data


async def test_batch_requests_and_metrics_endpoint() -> None:
    """Verify batch JSON-RPC execution, batch size limit, and /metrics exposition."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "0x1"})

    client = BackendClient(transport=httpx.MockTransport(handler))
    cfg = _make_config(["http://node-0:8545"])
    app = create_app(config=cfg, backend_client=client, enable_background_probes=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        # Valid batch with 1 valid + 1 unsupported method
        batch_resp = await ac.post(
            "/v1/rpc",
            json=[
                {"jsonrpc": "2.0", "method": "eth_chainId", "id": 1},
                {"jsonrpc": "2.0", "method": "eth_unknown", "id": 2},
            ],
        )
        assert batch_resp.status_code == 200
        items: list[dict[str, Any]] = batch_resp.json()
        assert len(items) == 2
        assert items[0]["result"] == "0x1"
        assert items[1]["error"]["code"] == -32601

        # Oversized batch (> max_batch_size=3)
        too_big = await ac.post(
            "/v1/rpc",
            json=[{"jsonrpc": "2.0", "method": "eth_chainId", "id": i} for i in range(4)],
        )
        assert too_big.status_code == 400
        assert too_big.json()["error"]["code"] == -32600

        # /metrics endpoint
        metrics_resp = await ac.get("/metrics")
        assert metrics_resp.status_code == 200
        assert "kubechain_gateway_requests_total" in metrics_resp.text
