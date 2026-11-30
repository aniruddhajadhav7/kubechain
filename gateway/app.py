"""FastAPI application entrypoint for the KubeChain JSON-RPC 2.0 Gateway."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import ValidationError

from core.exceptions import JSONRPCError
from core.logging import get_logger, setup_logging
from gateway.backend_client import BackendClient
from gateway.config import DiscoveryMode, GatewayConfig
from gateway.exceptions import (
    BatchLimitExceededError,
    GatewayError,
)
from gateway.health import HealthMonitor
from gateway.router import (
    BackendDiscovery,
    DNSBackendDiscovery,
    RoundRobinSelector,
    RPCRouter,
    StaticBackendDiscovery,
)
from gateway.schemas import JSONRPCRequest

logger = get_logger("kubechain.gateway.app")

REQUESTS_TOTAL = Counter(
    "kubechain_gateway_requests_total",
    "Total JSON-RPC requests processed by the gateway.",
    labelnames=["method", "status", "chain_id"],
)

REQUEST_DURATION_SECONDS = Histogram(
    "kubechain_gateway_request_duration_seconds",
    "End-to-end JSON-RPC request latency in seconds.",
    labelnames=["method", "chain_id"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)


class GatewayState:
    """Holds initialized gateway runtime dependencies."""

    def __init__(
        self,
        config: GatewayConfig,
        backend_client: BackendClient,
        health_monitor: HealthMonitor,
        router: RPCRouter,
    ) -> None:
        self.config = config
        self.backend_client = backend_client
        self.health_monitor = health_monitor
        self.router = router
        self._bg_task: asyncio.Task[None] | None = None

    async def start_background_tasks(self) -> None:
        await self.router.refresh_backends()
        await self.health_monitor.probe_all()
        self._bg_task = asyncio.create_task(self._probe_loop())

    async def stop_background_tasks(self) -> None:
        if self._bg_task is not None:
            self._bg_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._bg_task
            self._bg_task = None

    async def _probe_loop(self) -> None:
        interval = self.config.health.probe_interval_seconds
        while True:
            await asyncio.sleep(interval)
            try:
                await self.router.refresh_backends()
                await self.health_monitor.probe_all()
            except Exception as exc:
                logger.error("Background health probe iteration failed", extra={"error": str(exc)})


def _build_discovery(config: GatewayConfig) -> BackendDiscovery:
    if config.runtime.discovery_mode == DiscoveryMode.DNS:
        return DNSBackendDiscovery(
            hostname=config.runtime.discovery_dns_host,
            port=config.runtime.discovery_dns_port,
        )
    return StaticBackendDiscovery(config.upstream.url_list)


def create_app(
    config: GatewayConfig | None = None,
    backend_client: BackendClient | None = None,
    discovery: BackendDiscovery | None = None,
    enable_background_probes: bool = True,
) -> FastAPI:
    """Factory creating a configured FastAPI application for the KubeChain Gateway."""
    cfg = config or GatewayConfig()
    setup_logging(level=cfg.runtime.log_level, json_format=True)

    client = backend_client or BackendClient(
        timeout_seconds=cfg.upstream.timeout_seconds,
        max_connections=cfg.upstream.max_connections,
        max_keepalive_connections=cfg.upstream.max_keepalive_connections,
    )
    disc = discovery or _build_discovery(cfg)
    health_monitor = HealthMonitor(
        client=client,
        expected_chain_id=cfg.chain.id,
        probe_timeout_seconds=cfg.health.probe_timeout_seconds,
        max_block_lag=cfg.health.max_block_lag,
        degraded_latency_ms=cfg.node_manager.degraded_latency_ms,
        stale_state_ttl_seconds=cfg.node_manager.stale_state_ttl_seconds,
        recovery_threshold=cfg.node_manager.recovery_threshold,
    )
    router = RPCRouter(
        discovery=disc,
        health_monitor=health_monitor,
        backend_client=client,
        selector=RoundRobinSelector(),
        max_retries=cfg.upstream.max_retries,
        retry_backoff_base_seconds=cfg.runtime.retry_backoff_base_seconds,
        request_timeout_seconds=cfg.upstream.timeout_seconds,
    )
    gw_state = GatewayState(cfg, client, health_monitor, router)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await client.start()
        if enable_background_probes:
            await gw_state.start_background_tasks()
        else:
            await gw_state.router.refresh_backends()
        try:
            yield
        finally:
            await gw_state.stop_background_tasks()
            await client.close()

    fastapi_app = FastAPI(
        title="KubeChain JSON-RPC Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    fastapi_app.state.gateway = gw_state

    @fastapi_app.get("/healthz")
    async def healthz() -> JSONResponse:
        """Liveness probe endpoint."""
        return JSONResponse(status_code=200, content={"status": "alive"})

    @fastapi_app.get("/readyz")
    async def readyz() -> JSONResponse:
        """Readiness probe endpoint reflecting healthy backend availability."""
        healthy = gw_state.health_monitor.get_healthy_urls()
        if not healthy:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "healthy_backends": 0},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "healthy_backends": len(healthy)},
        )

    @fastapi_app.get("/metrics")
    async def metrics() -> Response:
        """Prometheus metrics exposition endpoint."""
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    async def _process_single_item(raw_item: Any) -> tuple[int, dict[str, Any]]:
        """Validate and route a single JSON-RPC request item."""
        raw_id = raw_item.get("id") if isinstance(raw_item, dict) else None
        if isinstance(raw_id, bool):
            raw_id = None

        try:
            rpc_req = JSONRPCRequest.model_validate(raw_item)
        except ValidationError as exc:
            REQUESTS_TOTAL.labels(
                method="invalid", status="invalid_request", chain_id=str(cfg.chain.id)
            ).inc()
            return 400, JSONRPCError.invalid_request(
                data={"errors": exc.errors()}, rpc_id=raw_id
            ).to_dict()

        start = time.monotonic()
        try:
            upstream_resp = await gw_state.router.route_request(rpc_req)
            status_label = "upstream_error" if "error" in upstream_resp else "success"
            REQUESTS_TOTAL.labels(
                method=rpc_req.method, status=status_label, chain_id=str(cfg.chain.id)
            ).inc()
            return 200, upstream_resp
        except GatewayError as exc:
            REQUESTS_TOTAL.labels(
                method=rpc_req.method, status="gateway_error", chain_id=str(cfg.chain.id)
            ).inc()
            return exc.http_status, exc.to_jsonrpc_error(rpc_id=rpc_req.id)
        finally:
            REQUEST_DURATION_SECONDS.labels(
                method=rpc_req.method, chain_id=str(cfg.chain.id)
            ).observe(time.monotonic() - start)

    @fastapi_app.post("/")
    @fastapi_app.post("/v1/rpc")
    async def handle_rpc(request: Request) -> JSONResponse:
        """Handle single or batch JSON-RPC 2.0 HTTP POST requests."""
        try:
            body_bytes = await request.body()
            payload = json.loads(body_bytes)
        except (ValueError, json.JSONDecodeError):
            REQUESTS_TOTAL.labels(
                method="invalid", status="parse_error", chain_id=str(cfg.chain.id)
            ).inc()
            return JSONResponse(
                status_code=400,
                content=JSONRPCError.parse_error(rpc_id=None).to_dict(),
            )

        if isinstance(payload, list):
            if not cfg.runtime.allow_batch_requests:
                err = BatchLimitExceededError("Batch JSON-RPC requests are disabled.")
                return JSONResponse(status_code=400, content=err.to_jsonrpc_error())
            if len(payload) == 0:
                return JSONResponse(
                    status_code=400,
                    content=JSONRPCError.invalid_request(
                        data="Empty JSON-RPC batch is invalid", rpc_id=None
                    ).to_dict(),
                )
            if len(payload) > cfg.runtime.max_batch_size:
                err = BatchLimitExceededError(
                    f"Batch size {len(payload)} exceeds maximum of {cfg.runtime.max_batch_size}."
                )
                return JSONResponse(status_code=400, content=err.to_jsonrpc_error())

            results = await asyncio.gather(*(_process_single_item(item) for item in payload))
            # For batch requests, return 200 with per-item responses (including per-item errors)
            # unless every item failed with a gateway infrastructure error (502/503/504).
            statuses = [st for st, _ in results]
            responses = [body for _, body in results]
            if all(st >= 500 for st in statuses):
                return JSONResponse(status_code=statuses[0], content=responses)
            return JSONResponse(status_code=200, content=responses)

        if not isinstance(payload, dict):
            return JSONResponse(
                status_code=400,
                content=JSONRPCError.invalid_request(rpc_id=None).to_dict(),
            )

        http_status, response_body = await _process_single_item(payload)
        return JSONResponse(status_code=http_status, content=response_body)

    return fastapi_app


app = create_app()
