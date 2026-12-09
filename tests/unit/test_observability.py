"""Observability validation tests for Prometheus metrics, OpenTelemetry traces, Grafana, and alerts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import yaml
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from core.config import (
    AuthSettings,
    CacheSettings,
    ChainSettings,
    HealthSettings,
    ObservabilitySettings,
    UpstreamSettings,
)
from gateway.app import create_app
from gateway.auth import APIKeyStore
from gateway.backend_client import BackendClient
from gateway.config import GatewayConfig, GatewayRuntimeConfig
from kubechain_operator.reconciler import BlockchainNodeReconciler
from tests.unit.test_operator_reconciler import FakeK8sAPI
from tests.unit.test_security_and_cache import FakeAsyncRedis

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


async def test_real_rpc_traffic_populates_metrics_and_otel_traces() -> None:
    """Generate real RPC & operator traffic and verify Prometheus metrics and OTel trace path."""
    captured_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        body = json.loads(request.content)
        result: Any = "0x7a69" if body["method"] == "eth_chainId" else "0x10"
        if body["method"] == "eth_call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": {"code": 3, "message": "revert"},
                },
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    span_exporter = InMemorySpanExporter()
    redis = FakeAsyncRedis()
    store = APIKeyStore()
    api_key = "kc_obs_test_key"
    store.add_plaintext_key(api_key, key_id="obs-tenant")

    client = BackendClient(transport=httpx.MockTransport(handler))
    cfg = GatewayConfig(
        runtime=GatewayRuntimeConfig(retry_backoff_base_seconds=0.0),
        chain=ChainSettings(id=31337),
        upstream=UpstreamSettings(backend_urls="http://node-0:8545", max_retries=0),
        health=HealthSettings(probe_timeout_seconds=1.0),
        auth=AuthSettings(
            auth_enabled=True,
            rate_limit_enabled=True,
            rate_limit_compute_units_per_second=1,
            rate_limit_burst_capacity=36,
        ),
        cache=CacheSettings(enabled=True),
        observability=ObservabilitySettings(otel_traces_enabled=True),
    )
    app = create_app(
        config=cfg,
        backend_client=client,
        enable_background_probes=False,
        redis_client=redis,
        api_key_store=store,
        trace_exporter=span_exporter,
    )

    # Also trigger one operator reconciliation so operator metrics are collected
    reconciler = BlockchainNodeReconciler(FakeK8sAPI())
    await reconciler.reconcile(
        "anvil-obs",
        "kubechain-nodes",
        "uid-obs",
        1,
        {"chain": "local-anvil", "network": "anvil-dev", "client": "anvil", "replicas": 1},
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        # Probe backend to populate node metrics
        await app.state.gateway.health_monitor.probe_all()

        # 1. Cache MISS (10 CU)
        r1 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 1},
        )
        assert r1.status_code == 200
        assert r1.headers["X-Cache"] == "MISS"

        # 2. Cache HIT (10 CU -> remaining 16 CU)
        r2 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 2},
        )
        assert r2.status_code == 200
        assert r2.headers["X-Cache"] == "HIT"

        # 3. Upstream RPC error (eth_call = 26 CU > 16 remaining -> rate limited 429)
        r3 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_call", "params": [{}, "latest"], "id": 3},
        )
        assert r3.status_code == 429

        # Scrape /metrics
        metrics_resp = await ac.get("/metrics")
        assert metrics_resp.status_code == 200
        metrics_text = metrics_resp.text

    expected_metrics = [
        "kubechain_rpc_requests_total",
        "kubechain_rpc_request_duration_seconds",
        "kubechain_rpc_errors_total",
        "kubechain_backend_health",
        "kubechain_backend_requests_total",
        "kubechain_cache_hits_total",
        "kubechain_cache_misses_total",
        "kubechain_rate_limited_requests_total",
        "kubechain_operator_reconciliations_total",
        "kubechain_operator_reconciliation_duration_seconds",
        "kubechain_managed_resources",
        "kubechain_node_block_height",
        "kubechain_node_health",
        "kubechain_node_rpc_latency_seconds",
    ]
    for metric_name in expected_metrics:
        assert metric_name in metrics_text, f"Missing expected Prometheus metric: {metric_name}"

    # Verify OpenTelemetry span path from Gateway to Upstream Backend
    spans = span_exporter.get_finished_spans()
    span_names = {s.name for s in spans}
    for required_span in [
        "gateway.auth",
        "gateway.rate_limit",
        "gateway.cache.lookup",
        "gateway.backend.select",
        "gateway.upstream.forward",
        "gateway.cache.store",
    ]:
        assert required_span in span_names, f"Missing OpenTelemetry span: {required_span}"

    # Verify W3C traceparent header was propagated to the upstream backend
    assert any("traceparent" in hdrs for hdrs in captured_headers)


def test_grafana_dashboards_and_alert_rules_valid() -> None:
    """Verify all 5 Grafana dashboards and 7 Prometheus alert rules exist and parse cleanly."""
    dashboards_dir = REPO_ROOT / "observability" / "grafana" / "dashboards"
    expected_dashboards = [
        "01-rpc-performance.json",
        "02-node-health.json",
        "03-operator-reconciliation.json",
        "04-gateway-performance.json",
        "05-infrastructure-resources.json",
    ]
    for filename in expected_dashboards:
        path = dashboards_dir / filename
        assert path.is_file(), f"Missing dashboard: {path}"
        parsed = json.loads(path.read_text(encoding="utf-8"))
        assert "panels" in parsed and len(parsed["panels"]) >= 3

    alert_path = REPO_ROOT / "observability" / "prometheus" / "alert-rules.yaml"
    assert alert_path.is_file()
    alerts = yaml.safe_load(alert_path.read_text(encoding="utf-8"))
    rules = alerts["groups"][0]["rules"]
    alert_names = {r["alert"] for r in rules}
    assert alert_names == {
        "KubeChainBackendUnreachable",
        "KubeChainHighRPCErrorRate",
        "KubeChainExcessiveRPCLatency",
        "KubeChainNodeBlockStagnation",
        "KubeChainOperatorReconcileFailures",
        "KubeChainHighDiskUtilization",
        "KubeChainRepeatedPodRestarts",
    }
