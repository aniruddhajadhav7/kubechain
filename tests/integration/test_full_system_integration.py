"""Integrated system tests wiring Operator, Discovery, HealthMonitor, Gateway, Auth, Cache, and Metrics."""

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
from gateway.auth import APIKeyStore
from gateway.backend_client import BackendClient
from gateway.config import GatewayConfig, GatewayRuntimeConfig
from kubechain_operator.reconciler import BlockchainNodeReconciler
from node_manager.discovery import EndpointSliceDiscovery
from node_manager.models import ClientType
from tests.unit.test_node_manager import FakeEndpointSliceAPI
from tests.unit.test_operator_reconciler import FakeK8sAPI
from tests.unit.test_security_and_cache import FakeAsyncRedis


async def test_full_integrated_kubechain_pipeline() -> None:
    """Verify full flow from BlockchainNode CR reconciliation through authenticated cached RPC & metrics."""
    # 1. Operator reconciles BlockchainNode -> creates StatefulSet, Services, ConfigMap, PDB, NetworkPolicy
    k8s_api = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(k8s_api)
    status = await reconciler.reconcile(
        name="anvil-prod",
        namespace="kubechain-nodes",
        uid="uid-int-1",
        generation=1,
        spec_dict={
            "chain": "local-anvil",
            "network": "anvil-dev",
            "client": "anvil",
            "replicas": 2,
            "rpcPort": 8545,
        },
    )
    assert status["phase"] == "Creating"
    assert ("StatefulSet", "kubechain-nodes", "anvil-prod-sts") in k8s_api.store
    assert ("Service", "kubechain-nodes", "anvil-prod-rpc") in k8s_api.store

    # 2. EndpointSlice discovery surfaces two ready Pods (node-0 and node-1)
    es_api = FakeEndpointSliceAPI()
    es_api.items = [
        {
            "metadata": {
                "name": "anvil-prod-internal-abc",
                "resourceVersion": "10",
                "labels": {"infra.kubechain.io/client": "anvil"},
            },
            "ports": [{"name": "json-rpc", "port": 8545}],
            "endpoints": [
                {
                    "addresses": ["10.244.0.10"],
                    "conditions": {"ready": True},
                    "targetRef": {"kind": "Pod", "name": "anvil-prod-sts-0"},
                },
                {
                    "addresses": ["10.244.0.11"],
                    "conditions": {"ready": True},
                    "targetRef": {"kind": "Pod", "name": "anvil-prod-sts-1"},
                },
            ],
        }
    ]

    # 3. Mock upstream backends: node-0 is initially healthy, then fails; node-1 stays healthy
    node0_down = False
    routed_hosts: list[str] = []

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        host = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
        routed_hosts.append(host)
        if host == "http://10.244.0.10:8545" and node0_down:
            raise httpx.ConnectError("node-0 unreachable")
        body = json.loads(request.content)
        result = "0x7a69" if body["method"] == "eth_chainId" else "0x2a"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    backend_client = BackendClient(transport=httpx.MockTransport(rpc_handler))
    redis = FakeAsyncRedis()
    store = APIKeyStore()
    api_key = "kc_integration_secret"
    store.add_plaintext_key(api_key, key_id="int-tenant")

    cfg = GatewayConfig(
        runtime=GatewayRuntimeConfig(retry_backoff_base_seconds=0.0),
        chain=ChainSettings(id=31337),
        upstream=UpstreamSettings(backend_urls="", max_retries=1),
        health=HealthSettings(probe_timeout_seconds=1.0),
        auth=AuthSettings(
            auth_enabled=True,
            rate_limit_enabled=True,
            rate_limit_compute_units_per_second=1,
            rate_limit_burst_capacity=35,
        ),
        cache=CacheSettings(enabled=True),
    )
    app = create_app(
        config=cfg,
        backend_client=backend_client,
        enable_background_probes=False,
        redis_client=redis,
        api_key_store=store,
    )

    discovery = EndpointSliceDiscovery(
        api=es_api,
        registry=app.state.gateway.health_monitor.registry,
        namespace="kubechain-nodes",
        default_client_type=ClientType.ANVIL,
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        # Sync EndpointSlices and run active blockchain health probe
        await discovery.sync_once()
        await app.state.gateway.health_monitor.probe_all()
        assert len(app.state.gateway.health_monitor.get_healthy_urls()) == 2

        # 4. Authenticated RPC request (eth_chainId -> MISS, 10 CU)
        r1 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 1},
        )
        assert r1.status_code == 200
        assert r1.headers["X-Cache"] == "MISS"
        assert r1.json()["result"] == "0x7a69"

        # 5. Redis cache hit (eth_chainId -> HIT, 10 CU)
        r2 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 2},
        )
        assert r2.status_code == 200
        assert r2.headers["X-Cache"] == "HIT"

        # 6. Health-aware selection: take node-0 offline, re-probe, verify traffic routes to node-1
        node0_down = True
        await app.state.gateway.health_monitor.probe_all()
        assert app.state.gateway.health_monitor.get_healthy_urls() == ["http://10.244.0.11:8545"]

        routed_hosts.clear()
        r3 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_blockNumber", "id": 3},
        )
        assert r3.status_code == 200
        assert routed_hosts == ["http://10.244.0.11:8545"]

        # 7. Rate-limit exhaustion (30 CU used of 35 burst -> next 10 CU request returns 429)
        r4 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_blockNumber", "id": 4},
        )
        assert r4.status_code == 429

        # 8. Prometheus metrics verification
        metrics: Any = (await ac.get("/metrics")).text
        for expected in [
            "kubechain_rpc_requests_total",
            "kubechain_operator_reconciliations_total",
            "kubechain_node_health",
            "kubechain_cache_hits_total",
            "kubechain_rate_limited_requests_total",
        ]:
            assert expected in metrics
