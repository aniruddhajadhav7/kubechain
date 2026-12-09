"""End-to-end reliability and failure recovery scenarios for KubeChain."""

from __future__ import annotations

import json

import httpx
from redis.exceptions import ConnectionError as RedisConnectionError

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
from tests.unit.test_node_manager import FakeEndpointSliceAPI
from tests.unit.test_operator_reconciler import FakeK8sAPI
from tests.unit.test_security_and_cache import FakeAsyncRedis


def _base_spec(replicas: int = 1) -> dict[str, object]:
    return {
        "chain": "local-anvil",
        "network": "anvil-dev",
        "client": "anvil",
        "replicas": replicas,
        "rpcPort": 8545,
    }


async def test_e2e_scenario_1_and_7_create_and_scale_blockchainnode() -> None:
    """Scenarios 1 & 7: Create BlockchainNode, verify managed resources, and scale replicas."""
    k8s = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(k8s)

    await reconciler.reconcile("anvil-e2e", "kubechain-nodes", "uid-e2e", 1, _base_spec(1))
    assert ("ConfigMap", "kubechain-nodes", "anvil-e2e-config") in k8s.store
    assert ("Service", "kubechain-nodes", "anvil-e2e-internal") in k8s.store
    assert ("Service", "kubechain-nodes", "anvil-e2e-rpc") in k8s.store
    assert ("PodDisruptionBudget", "kubechain-nodes", "anvil-e2e-pdb") in k8s.store
    assert ("NetworkPolicy", "kubechain-nodes", "anvil-e2e-netpol") in k8s.store
    assert k8s.store[("StatefulSet", "kubechain-nodes", "anvil-e2e-sts")]["spec"]["replicas"] == 1

    # Scenario 7: Scale BlockchainNode from 1 -> 3 replicas
    await reconciler.reconcile("anvil-e2e", "kubechain-nodes", "uid-e2e", 2, _base_spec(3))
    assert k8s.store[("StatefulSet", "kubechain-nodes", "anvil-e2e-sts")]["spec"]["replicas"] == 3


async def test_e2e_scenario_2_3_4_6_rpc_pod_recovery_and_redis_outage() -> None:
    """Scenarios 2, 3, 4, 6: RPC execution, Pod deletion recovery, backend exclusion, and Redis outage."""
    down_hosts: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        host = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
        if host in down_hosts:
            raise httpx.ConnectError(f"{host} unavailable")
        body = json.loads(request.content)
        res = "0x7a69" if body["method"] == "eth_chainId" else "0x5"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": res})

    redis = FakeAsyncRedis()
    store = APIKeyStore()
    api_key = "kc_e2e_key"
    store.add_plaintext_key(api_key, key_id="e2e-tenant")

    cfg = GatewayConfig(
        runtime=GatewayRuntimeConfig(retry_backoff_base_seconds=0.0),
        chain=ChainSettings(id=31337),
        upstream=UpstreamSettings(backend_urls="", max_retries=1),
        health=HealthSettings(probe_timeout_seconds=1.0),
        auth=AuthSettings(auth_enabled=True, rate_limit_enabled=True, rate_limit_fail_open=True),
        cache=CacheSettings(enabled=True),
    )
    app = create_app(
        config=cfg,
        backend_client=BackendClient(transport=httpx.MockTransport(handler)),
        enable_background_probes=False,
        redis_client=redis,
        api_key_store=store,
    )

    es_api = FakeEndpointSliceAPI()
    es_api.items = [
        {
            "metadata": {"name": "slice-0", "resourceVersion": "1"},
            "ports": [{"name": "json-rpc", "port": 8545}],
            "endpoints": [
                {
                    "addresses": ["10.0.0.1"],
                    "conditions": {"ready": True},
                    "targetRef": {"kind": "Pod", "name": "sts-0"},
                },
                {
                    "addresses": ["10.0.0.2"],
                    "conditions": {"ready": True},
                    "targetRef": {"kind": "Pod", "name": "sts-1"},
                },
            ],
        }
    ]
    discovery = EndpointSliceDiscovery(
        api=es_api, registry=app.state.gateway.health_monitor.registry, namespace="kubechain-nodes"
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        await discovery.sync_once()
        await app.state.gateway.health_monitor.probe_all()

        # Scenario 2: Valid RPC request through gateway
        r_ok = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_blockNumber", "id": 1},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["result"] == "0x5"

        # Scenario 3: Delete Pod sts-0 (EndpointSlice marks ready=False, then Pod recreated with new IP)
        discovery.apply_watch_event(
            {
                "type": "MODIFIED",
                "object": {
                    "metadata": {"name": "slice-0", "resourceVersion": "2"},
                    "ports": [{"name": "json-rpc", "port": 8545}],
                    "endpoints": [
                        {
                            "addresses": ["10.0.0.2"],
                            "conditions": {"ready": True},
                            "targetRef": {"kind": "Pod", "name": "sts-1"},
                        }
                    ],
                },
            }
        )
        assert app.state.gateway.health_monitor.get_healthy_urls() == ["http://10.0.0.2:8545"]

        # Pod sts-0 recovers on 10.0.0.3
        discovery.apply_watch_event(
            {
                "type": "MODIFIED",
                "object": {
                    "metadata": {"name": "slice-0", "resourceVersion": "3"},
                    "ports": [{"name": "json-rpc", "port": 8545}],
                    "endpoints": [
                        {
                            "addresses": ["10.0.0.3"],
                            "conditions": {"ready": True},
                            "targetRef": {"kind": "Pod", "name": "sts-0"},
                        },
                        {
                            "addresses": ["10.0.0.2"],
                            "conditions": {"ready": True},
                            "targetRef": {"kind": "Pod", "name": "sts-1"},
                        },
                    ],
                },
            }
        )
        await app.state.gateway.health_monitor.probe_all()
        assert len(app.state.gateway.health_monitor.get_healthy_urls()) == 2

        # Scenario 4: Backend 10.0.0.3 becomes unavailable -> excluded from routing
        down_hosts.add("http://10.0.0.3:8545")
        await app.state.gateway.health_monitor.probe_all()
        assert app.state.gateway.health_monitor.get_healthy_urls() == ["http://10.0.0.2:8545"]

        # Scenario 6: Stop Redis -> Gateway fails open cleanly without dropping RPC traffic
        redis.fail_with = RedisConnectionError("Redis stopped")
        r_fail_open = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 2},
        )
        assert r_fail_open.status_code == 200
        assert r_fail_open.json()["result"] == "0x7a69"


async def test_e2e_scenario_5_operator_restart_resumes_cleanly() -> None:
    """Scenario 5: Restart operator over existing resources and verify idempotent reconciliation."""
    k8s = FakeK8sAPI()
    operator_1 = BlockchainNodeReconciler(k8s)
    await operator_1.reconcile("anvil-e2e", "kubechain-nodes", "uid-e2e", 1, _base_spec(2))
    k8s.created_calls.clear()
    k8s.patched_calls.clear()

    # Simulate operator restart: new reconciler instance against same live cluster state
    operator_2 = BlockchainNodeReconciler(k8s)
    status = await operator_2.reconcile("anvil-e2e", "kubechain-nodes", "uid-e2e", 1, _base_spec(2))
    assert k8s.created_calls == []
    assert k8s.patched_calls == []
    assert status["observedGeneration"] == 1
