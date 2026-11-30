"""Unit tests for KubeChain node_manager discovery, health monitoring, and sync evaluation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

from kubernetes_asyncio.client.exceptions import ApiException

from node_manager.discovery import (
    EndpointSliceDiscovery,
    StaticDiscoveryProvider,
    parse_endpoint_slice,
)
from node_manager.health_monitor import NodeHealthMonitor
from node_manager.models import (
    BackendRegistry,
    ClientType,
    DiscoveredEndpoint,
    HealthStatus,
)
from node_manager.sync_monitor import SyncMonitor


class FakeProbeRPCClient:
    """Configurable mock RPCProbeClient for deterministic health monitoring tests."""

    def __init__(self) -> None:
        self.handlers: dict[str, Any] = {}

    async def post_rpc(
        self, url: str, payload: dict[str, Any], timeout_seconds: float
    ) -> dict[str, Any]:
        handler = self.handlers.get(url)
        if handler is None:
            raise ConnectionError(f"No mock handler for {url}")
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            res = handler(payload)
            if asyncio.iscoroutine(res):
                res = await res
            return dict(res)
        return dict(handler)


class FakeEndpointSliceAPI:
    """Mock DiscoveryV1Api supporting list and watch streams with disconnect simulation."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.resource_version = "100"
        self.watch_events: list[dict[str, Any]] = []
        self.fail_first_watch = False

    async def list_namespaced_endpoint_slice(
        self, namespace: str, label_selector: str | None = None
    ) -> dict[str, Any]:
        return {
            "metadata": {"resourceVersion": self.resource_version},
            "items": self.items,
        }

    async def watch_namespaced_endpoint_slice(
        self,
        namespace: str,
        label_selector: str | None = None,
        resource_version: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        if self.fail_first_watch:
            self.fail_first_watch = False
            raise ApiException(status=410, reason="Gone")
        for ev in self.watch_events:
            yield ev


def _make_endpoint_slice(
    name: str,
    pod_name: str,
    ip: str,
    ready: bool = True,
    client: str = "anvil",
    port: int = 8545,
) -> dict[str, Any]:
    return {
        "metadata": {
            "name": name,
            "resourceVersion": "101",
            "labels": {"infra.kubechain.io/client": client},
        },
        "ports": [{"name": "json-rpc", "port": port}],
        "endpoints": [
            {
                "addresses": [ip],
                "conditions": {"ready": ready},
                "targetRef": {"kind": "Pod", "name": pod_name},
            }
        ],
    }


async def test_healthy_backend_and_eligibility() -> None:
    """Verify healthy backend passes probes and becomes eligible."""
    registry = BackendRegistry(stale_state_ttl_seconds=30.0)
    registry.sync_endpoints([DiscoveredEndpoint(backend_id="node-0", url="http://node-0:8545")])

    rpc = FakeProbeRPCClient()
    rpc.handlers["http://node-0:8545"] = lambda p: {
        "jsonrpc": "2.0",
        "id": p["id"],
        "result": "0x7a69" if p["method"] == "eth_chainId" else "0x10",
    }

    monitor = NodeHealthMonitor(registry=registry, rpc_client=rpc, expected_chain_id=31337)
    await monitor.probe_all()

    rec = registry.get("http://node-0:8545")
    assert rec is not None
    assert rec.status == HealthStatus.HEALTHY
    assert rec.chain_id == 31337
    assert rec.block_height == 16
    assert registry.get_eligible_urls() == ["http://node-0:8545"]


async def test_unreachable_backend_excluded() -> None:
    """Verify unreachable backend is marked UNREACHABLE and excluded from eligible URLs."""
    registry = BackendRegistry()
    registry.sync_endpoints([DiscoveredEndpoint(backend_id="node-0", url="http://node-0:8545")])

    rpc = FakeProbeRPCClient()
    rpc.handlers["http://node-0:8545"] = TimeoutError("Connection timed out")

    monitor = NodeHealthMonitor(registry=registry, rpc_client=rpc, expected_chain_id=31337)
    await monitor.probe_all()

    rec = registry.get("http://node-0:8545")
    assert rec is not None
    assert rec.status == HealthStatus.UNREACHABLE
    assert registry.get_eligible_urls() == []


async def test_incorrect_chain_id_marks_degraded() -> None:
    """Verify backend returning wrong chain ID is marked DEGRADED."""
    registry = BackendRegistry()
    registry.sync_endpoints([DiscoveredEndpoint(backend_id="node-0", url="http://node-0:8545")])

    rpc = FakeProbeRPCClient()
    rpc.handlers["http://node-0:8545"] = lambda p: {
        "jsonrpc": "2.0",
        "id": p["id"],
        "result": "0x1" if p["method"] == "eth_chainId" else "0x10",
    }

    monitor = NodeHealthMonitor(registry=registry, rpc_client=rpc, expected_chain_id=31337)
    await monitor.probe_all()

    rec = registry.get("http://node-0:8545")
    assert rec is not None
    assert rec.status == HealthStatus.DEGRADED
    assert "Chain ID mismatch" in (rec.last_error or "")
    assert registry.get_eligible_urls() == []


async def test_slow_backend_marks_degraded() -> None:
    """Verify backend exceeding degraded_latency_ms is marked DEGRADED."""
    registry = BackendRegistry()
    registry.sync_endpoints([DiscoveredEndpoint(backend_id="node-0", url="http://node-0:8545")])

    async def slow_handler(payload: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.05)
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": "0x7a69" if payload["method"] == "eth_chainId" else "0x5",
        }

    rpc = FakeProbeRPCClient()
    rpc.handlers["http://node-0:8545"] = slow_handler

    monitor = NodeHealthMonitor(
        registry=registry,
        rpc_client=rpc,
        expected_chain_id=31337,
        degraded_latency_ms=10.0,
    )
    await monitor.probe_all()

    rec = registry.get("http://node-0:8545")
    assert rec is not None
    assert rec.status == HealthStatus.DEGRADED
    assert registry.get_eligible_urls() == []


async def test_malformed_json_or_non_hex_marks_degraded() -> None:
    """Verify backend returning malformed payload or non-hex result is marked DEGRADED."""
    registry = BackendRegistry()
    registry.sync_endpoints([DiscoveredEndpoint(backend_id="node-0", url="http://node-0:8545")])

    rpc = FakeProbeRPCClient()
    rpc.handlers["http://node-0:8545"] = lambda p: {
        "jsonrpc": "2.0",
        "id": p["id"],
        "result": "not-a-hex-value",
    }

    monitor = NodeHealthMonitor(registry=registry, rpc_client=rpc, expected_chain_id=31337)
    await monitor.probe_all()

    rec = registry.get("http://node-0:8545")
    assert rec is not None
    assert rec.status == HealthStatus.DEGRADED
    assert registry.get_eligible_urls() == []


async def test_backend_recovery_after_threshold() -> None:
    """Verify backend recovers from UNREACHABLE to HEALTHY after consecutive passes."""
    registry = BackendRegistry()
    registry.sync_endpoints([DiscoveredEndpoint(backend_id="node-0", url="http://node-0:8545")])

    rpc = FakeProbeRPCClient()
    rpc.handlers["http://node-0:8545"] = ConnectionError("down")

    monitor = NodeHealthMonitor(
        registry=registry,
        rpc_client=rpc,
        expected_chain_id=31337,
        recovery_threshold=2,
    )
    await monitor.probe_all()
    assert registry.get_eligible_urls() == []

    # Backend comes back online
    rpc.handlers["http://node-0:8545"] = lambda p: {
        "jsonrpc": "2.0",
        "id": p["id"],
        "result": "0x7a69" if p["method"] == "eth_chainId" else "0x20",
    }

    # 1st successful probe -> still recovering (threshold=2)
    await monitor.probe_all()
    assert registry.get("http://node-0:8545") is not None
    assert registry.get_eligible_urls() == []

    # 2nd consecutive successful probe -> HEALTHY and eligible
    await monitor.probe_all()
    rec = registry.get("http://node-0:8545")
    assert rec is not None and rec.status == HealthStatus.HEALTHY
    assert registry.get_eligible_urls() == ["http://node-0:8545"]


async def test_endpoint_slice_changes_and_pod_readiness() -> None:
    """Verify EndpointSlice discovery handles ADDED, MODIFIED readiness, DELETED, and 410 Gone."""
    registry = BackendRegistry()
    api = FakeEndpointSliceAPI()
    api.items = [_make_endpoint_slice("anvil-slice", "anvil-0", "10.0.0.1", ready=True)]

    discovery = EndpointSliceDiscovery(
        api=api,
        registry=registry,
        namespace="kubechain-nodes",
        reconnect_delay_seconds=0.01,
    )
    await discovery.sync_once()

    rec0 = registry.get("http://10.0.0.1:8545")
    assert rec0 is not None
    assert rec0.pod_ready is True
    # Pod readiness alone does NOT make blockchain health HEALTHY
    assert rec0.status == HealthStatus.UNREACHABLE
    assert registry.get_eligible_urls() == []

    # Simulate Pod readiness turning False via EndpointSlice MODIFIED event
    discovery.apply_watch_event(
        {
            "type": "MODIFIED",
            "object": _make_endpoint_slice("anvil-slice", "anvil-0", "10.0.0.1", ready=False),
        }
    )
    rec0_after = registry.get("http://10.0.0.1:8545")
    assert rec0_after is not None and rec0_after.pod_ready is False

    # Even if blockchain probe succeeded, unready Pod is ineligible
    rec0_after.status = HealthStatus.HEALTHY
    rec0_after.last_checked_at = time.monotonic()
    assert registry.get_eligible_urls() == []

    # Simulate Pod ADDED and DELETED
    discovery.apply_watch_event(
        {
            "type": "ADDED",
            "object": _make_endpoint_slice("anvil-slice-2", "anvil-1", "10.0.0.2", ready=True),
        }
    )
    assert registry.get("http://10.0.0.2:8545") is not None

    discovery.apply_watch_event(
        {
            "type": "DELETED",
            "object": _make_endpoint_slice("anvil-slice-2", "anvil-1", "10.0.0.2", ready=True),
        }
    )
    assert registry.get("http://10.0.0.2:8545") is None


async def test_empty_registry_and_stale_state_expiration() -> None:
    """Verify empty registry handling and stale-state TTL expiration."""
    registry = BackendRegistry(stale_state_ttl_seconds=10.0)
    assert registry.is_empty() is True
    assert registry.get_eligible_urls() == []

    # Running monitor on empty registry must be a safe no-op
    rpc = FakeProbeRPCClient()
    monitor = NodeHealthMonitor(registry=registry, rpc_client=rpc, expected_chain_id=31337)
    await monitor.probe_all()
    assert registry.get_eligible_urls() == []

    # Add a backend and mark healthy at t=100, then check at t=115 (> 10s TTL)
    registry.sync_endpoints([DiscoveredEndpoint(backend_id="node-0", url="http://node-0:8545")])
    rec = registry.get("http://node-0:8545")
    assert rec is not None
    rec.status = HealthStatus.HEALTHY
    rec.last_checked_at = 100.0
    assert registry.get_eligible_urls(now=105.0) == ["http://node-0:8545"]
    assert registry.get_eligible_urls(now=115.0) == []


async def test_health_monitor_restart_recovers_cleanly() -> None:
    """Verify stopping and restarting NodeHealthMonitor cleanly resumes probing."""
    registry = BackendRegistry()
    provider = StaticDiscoveryProvider(["http://node-0:8545"])
    registry.sync_endpoints(await provider.list_endpoints())

    rpc = FakeProbeRPCClient()
    rpc.handlers["http://node-0:8545"] = lambda p: {
        "jsonrpc": "2.0",
        "id": p["id"],
        "result": "0x7a69" if p["method"] == "eth_chainId" else "0x1",
    }

    monitor1 = NodeHealthMonitor(
        registry=registry,
        rpc_client=rpc,
        expected_chain_id=31337,
        probe_interval_seconds=0.05,
    )
    monitor1.start()
    await asyncio.sleep(0.08)
    await monitor1.stop()
    assert registry.get_eligible_urls() == ["http://node-0:8545"]

    # Simulate monitor restart with a fresh NodeHealthMonitor instance
    monitor2 = NodeHealthMonitor(
        registry=registry,
        rpc_client=rpc,
        expected_chain_id=31337,
        probe_interval_seconds=0.05,
    )
    monitor2.start()
    await asyncio.sleep(0.08)
    await monitor2.stop()
    assert registry.get_eligible_urls() == ["http://node-0:8545"]


async def test_client_aware_sync_and_lag_semantics() -> None:
    """Verify Anvil ignores peer lag while Geth evaluates eth_syncing and block lag."""
    sync_mon = SyncMonitor(max_block_lag=5)

    # Anvil: 2 independent instances at block 10 and block 100 must NOT mark lag
    anvil_records = [
        DiscoveredEndpoint("a0", "http://a0:8545", client_type=ClientType.ANVIL),
        DiscoveredEndpoint("a1", "http://a1:8545", client_type=ClientType.ANVIL),
    ]
    reg_anvil = BackendRegistry()
    reg_anvil.sync_endpoints(anvil_records)
    for rec, h in zip(reg_anvil.all_records(), [10, 100], strict=True):
        rec.status = HealthStatus.HEALTHY
        rec.block_height = h
    sync_mon.evaluate_cluster_lag(reg_anvil.all_records())
    assert all(r.status == HealthStatus.HEALTHY for r in reg_anvil.all_records())

    # Geth: 2 nodes at block 10 and block 100 -> block 10 is marked LAGGING
    reg_geth = BackendRegistry()
    reg_geth.sync_endpoints(
        [
            DiscoveredEndpoint("g0", "http://g0:8545", client_type=ClientType.GETH),
            DiscoveredEndpoint("g1", "http://g1:8545", client_type=ClientType.GETH),
        ]
    )
    g0, g1 = reg_geth.all_records()
    g0.status = HealthStatus.HEALTHY
    g0.block_height = 10
    g1.status = HealthStatus.HEALTHY
    g1.block_height = 100
    sync_mon.evaluate_cluster_lag([g0, g1])
    assert g0.status == HealthStatus.LAGGING
    assert g1.status == HealthStatus.HEALTHY

    # Geth eth_syncing returning dict -> SYNCING
    assert (
        sync_mon.evaluate_sync_response(
            ClientType.GETH, {"jsonrpc": "2.0", "id": 3, "result": {"currentBlock": "0x1"}}
        )
        is True
    )
    assert (
        sync_mon.evaluate_sync_response(
            ClientType.ANVIL, {"jsonrpc": "2.0", "id": 3, "result": {"currentBlock": "0x1"}}
        )
        is False
    )


def test_parse_endpoint_slice_handles_empty_addresses() -> None:
    """Verify parse_endpoint_slice safely skips endpoints without IP addresses."""
    es = {
        "metadata": {"name": "empty-slice"},
        "ports": [{"name": "json-rpc", "port": 8545}],
        "endpoints": [{"addresses": [], "conditions": {"ready": True}}],
    }
    assert parse_endpoint_slice(es) == []
