"""FastAPI application entrypoint for the KubeChain JSON-RPC 2.0 Gateway."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import redis.asyncio as aioredis
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry.sdk.trace.export import SpanExporter
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import ValidationError

from core.exceptions import JSONRPCError
from core.logging import get_logger, setup_logging
from gateway.auth import APIKeyAuthenticator, APIKeyRecord, APIKeyStore
from gateway.backend_client import BackendClient
from gateway.cache import RPCCache
from gateway.config import DiscoveryMode, GatewayConfig
from gateway.exceptions import (
    AuthenticationError,
    BatchLimitExceededError,
    GatewayError,
    RateLimitError,
)
from gateway.health import HealthMonitor
from gateway.metrics import (
    RPC_ERRORS_TOTAL,
    RPC_REQUEST_DURATION_SECONDS,
    RPC_REQUESTS_TOTAL,
)
from gateway.rate_limiter import ComputeUnitRateLimiter
from gateway.router import (
    BackendDiscovery,
    DNSBackendDiscovery,
    RoundRobinSelector,
    RPCRouter,
    StaticBackendDiscovery,
)
from gateway.schemas import JSONRPCRequest
from gateway.telemetry import get_tracer, instrument_fastapi_app, setup_tracing
from node_manager.discovery import EndpointSliceDiscovery, K8sEndpointSliceAPIAdapter
from node_manager.models import HealthStatus

logger = get_logger("kubechain.gateway.app")


class GatewayState:
    """Holds initialized gateway runtime dependencies."""

    def __init__(
        self,
        config: GatewayConfig,
        backend_client: BackendClient,
        health_monitor: HealthMonitor,
        router: RPCRouter,
        authenticator: APIKeyAuthenticator,
        rate_limiter: ComputeUnitRateLimiter,
        cache: RPCCache,
    ) -> None:
        self.config = config
        self.backend_client = backend_client
        self.health_monitor = health_monitor
        self.router = router
        self.authenticator = authenticator
        self.rate_limiter = rate_limiter
        self.cache = cache
        self._bg_task: asyncio.Task[None] | None = None
        self._k8s_discovery: EndpointSliceDiscovery | None = None
        self._k8s_api_client: Any | None = None

    async def start_background_tasks(self) -> None:
        if self.config.runtime.discovery_mode == DiscoveryMode.KUBERNETES:
            from kubernetes_asyncio import client as k8s_client
            from kubernetes_asyncio import config as k8s_config

            try:
                k8s_config.load_incluster_config()
            except k8s_config.ConfigException:
                await k8s_config.load_kube_config()

            self._k8s_api_client = k8s_client.ApiClient()
            self._k8s_discovery = EndpointSliceDiscovery(
                api=K8sEndpointSliceAPIAdapter(self._k8s_api_client),
                registry=self.health_monitor.registry,
                namespace=self.config.node_manager.k8s_namespace,
                label_selector=self.config.node_manager.k8s_label_selector,
                rpc_port=self.config.node_manager.k8s_rpc_port,
                default_client_type=self.config.node_manager.default_client_type,
                reconnect_delay_seconds=self.config.node_manager.k8s_watch_reconnect_seconds,
            )
            await self._k8s_discovery.sync_once()
            self._k8s_discovery.start()
        else:
            await self.router.refresh_backends()

        await self.health_monitor.probe_all()
        self._bg_task = asyncio.create_task(self._probe_loop())

    async def stop_background_tasks(self) -> None:
        if self._bg_task is not None:
            self._bg_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._bg_task
            self._bg_task = None
        if self._k8s_discovery is not None:
            await self._k8s_discovery.stop()
            self._k8s_discovery = None
        if self._k8s_api_client is not None:
            await self._k8s_api_client.close()
            self._k8s_api_client = None

    async def _probe_loop(self) -> None:
        interval = self.config.health.probe_interval_seconds
        while True:
            await asyncio.sleep(interval)
            try:
                if self.config.runtime.discovery_mode != DiscoveryMode.KUBERNETES:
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


def _latest_known_block(health_monitor: HealthMonitor) -> int | None:
    heights = [
        rec.block_height
        for rec in health_monitor.get_all_states()
        if rec.block_height is not None and rec.status == HealthStatus.HEALTHY
    ]
    return max(heights) if heights else None


def create_app(
    config: GatewayConfig | None = None,
    backend_client: BackendClient | None = None,
    discovery: BackendDiscovery | None = None,
    enable_background_probes: bool = True,
    redis_client: Any | None = None,
    api_key_store: APIKeyStore | None = None,
    trace_exporter: SpanExporter | None = None,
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

    owns_redis = False
    resolved_redis = redis_client
    if resolved_redis is None and (cfg.auth.rate_limit_enabled or cfg.cache.enabled):
        resolved_redis = aioredis.Redis(
            host=cfg.redis.host,
            port=cfg.redis.port,
            db=cfg.redis.db,
            password=cfg.redis.password or None,
            socket_timeout=cfg.redis.timeout_seconds,
            socket_connect_timeout=cfg.redis.timeout_seconds,
        )
        owns_redis = True

    key_store = api_key_store or APIKeyStore()
    if api_key_store is None:
        key_store.load_from_config(
            raw_keys=cfg.auth.api_keys_list,
            hashed_entries=cfg.auth.api_key_hashes_list,
        )

    authenticator = APIKeyAuthenticator(store=key_store, enabled=cfg.auth.auth_enabled)
    rate_limiter = ComputeUnitRateLimiter(
        redis_client=resolved_redis,
        default_cu_per_second=cfg.auth.rate_limit_compute_units_per_second,
        default_burst_capacity=cfg.auth.rate_limit_burst_capacity,
        fail_open=cfg.auth.rate_limit_fail_open,
        enabled=cfg.auth.rate_limit_enabled,
        chain_id=cfg.chain.id,
    )
    rpc_cache = RPCCache(
        redis_client=resolved_redis,
        chain_id=cfg.chain.id,
        default_ttl_seconds=cfg.cache.default_ttl_seconds,
        finalized_ttl_seconds=cfg.cache.finalized_ttl_seconds,
        finality_depth=cfg.cache.finality_depth,
        enabled=cfg.cache.enabled,
    )

    gw_state = GatewayState(
        config=cfg,
        backend_client=client,
        health_monitor=health_monitor,
        router=router,
        authenticator=authenticator,
        rate_limiter=rate_limiter,
        cache=rpc_cache,
    )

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
            if owns_redis and resolved_redis is not None:
                await resolved_redis.aclose()

    fastapi_app = FastAPI(
        title="KubeChain JSON-RPC Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    fastapi_app.state.gateway = gw_state
    tracer_provider = setup_tracing(
        service_name=cfg.observability.otel_service_name,
        otlp_endpoint=cfg.observability.otel_exporter_otlp_endpoint,
        enabled=cfg.observability.otel_traces_enabled,
        custom_exporter=trace_exporter,
    )
    instrument_fastapi_app(fastapi_app, tracer_provider)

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

    async def _process_single_item(
        raw_item: Any,
        key_record: APIKeyRecord,
    ) -> tuple[int, dict[str, Any], str]:
        """Validate, rate-limit, cache-check, and route a single JSON-RPC request item."""
        raw_id = raw_item.get("id") if isinstance(raw_item, dict) else None
        if isinstance(raw_id, bool):
            raw_id = None

        try:
            rpc_req = JSONRPCRequest.model_validate(raw_item)
        except ValidationError as exc:
            RPC_REQUESTS_TOTAL.labels(
                method="invalid", status="invalid_request", chain_id=str(cfg.chain.id)
            ).inc()
            RPC_ERRORS_TOTAL.labels(
                method="invalid", error_type="invalid_request", chain_id=str(cfg.chain.id)
            ).inc()
            return (
                400,
                JSONRPCError.invalid_request(
                    data={"errors": exc.errors()}, rpc_id=raw_id
                ).to_dict(),
                "BYPASS",
            )

        start = time.monotonic()
        try:
            await gw_state.rate_limiter.check_and_consume(key_record, rpc_req.method)

            latest_block = _latest_known_block(gw_state.health_monitor)
            cached_result = await gw_state.cache.get(
                rpc_req.method, rpc_req.params, latest_block=latest_block
            )
            if cached_result is not None:
                RPC_REQUESTS_TOTAL.labels(
                    method=rpc_req.method, status="cache_hit", chain_id=str(cfg.chain.id)
                ).inc()
                return (
                    200,
                    {"jsonrpc": "2.0", "id": rpc_req.id, "result": cached_result},
                    "HIT",
                )

            upstream_resp = await gw_state.router.route_request(rpc_req)
            if "error" not in upstream_resp:
                await gw_state.cache.set(
                    rpc_req.method,
                    rpc_req.params,
                    upstream_resp,
                    latest_block=latest_block,
                )
            else:
                RPC_ERRORS_TOTAL.labels(
                    method=rpc_req.method,
                    error_type="upstream_rpc_error",
                    chain_id=str(cfg.chain.id),
                ).inc()

            status_label = "upstream_error" if "error" in upstream_resp else "success"
            RPC_REQUESTS_TOTAL.labels(
                method=rpc_req.method, status=status_label, chain_id=str(cfg.chain.id)
            ).inc()
            return 200, upstream_resp, "MISS"
        except GatewayError as exc:
            RPC_REQUESTS_TOTAL.labels(
                method=rpc_req.method, status="gateway_error", chain_id=str(cfg.chain.id)
            ).inc()
            RPC_ERRORS_TOTAL.labels(
                method=rpc_req.method,
                error_type=type(exc).__name__,
                chain_id=str(cfg.chain.id),
            ).inc()
            return exc.http_status, exc.to_jsonrpc_error(rpc_id=rpc_req.id), "BYPASS"
        finally:
            RPC_REQUEST_DURATION_SECONDS.labels(
                method=rpc_req.method, chain_id=str(cfg.chain.id)
            ).observe(time.monotonic() - start)

    @fastapi_app.post("/")
    @fastapi_app.post("/v1/rpc")
    async def handle_rpc(request: Request) -> JSONResponse:
        """Handle authenticated single or batch JSON-RPC 2.0 HTTP POST requests."""
        tracer = get_tracer("kubechain.gateway.app")
        with tracer.start_as_current_span("gateway.auth") as auth_span:
            try:
                key_record = gw_state.authenticator.verify_headers(request.headers)
                auth_span.set_attribute("auth.key_id", key_record.key_id)
                auth_span.set_attribute("auth.result", "success")
            except AuthenticationError as exc:
                auth_span.set_attribute("auth.result", "failed")
                RPC_ERRORS_TOTAL.labels(
                    method="unknown",
                    error_type="AuthenticationError",
                    chain_id=str(cfg.chain.id),
                ).inc()
                return JSONResponse(
                    status_code=exc.http_status,
                    content=exc.to_jsonrpc_error(rpc_id=None),
                    headers={"WWW-Authenticate": "Bearer"},
                )

        try:
            body_bytes = await request.body()
            payload = json.loads(body_bytes)
        except (ValueError, json.JSONDecodeError):
            RPC_REQUESTS_TOTAL.labels(
                method="invalid", status="parse_error", chain_id=str(cfg.chain.id)
            ).inc()
            RPC_ERRORS_TOTAL.labels(
                method="invalid", error_type="parse_error", chain_id=str(cfg.chain.id)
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

            results = await asyncio.gather(
                *(_process_single_item(item, key_record) for item in payload)
            )
            statuses = [st for st, _, _ in results]
            responses = [body for _, body, _ in results]
            if all(st >= 500 for st in statuses):
                return JSONResponse(status_code=statuses[0], content=responses)
            if all(st == 429 for st in statuses):
                return JSONResponse(
                    status_code=429, content=responses, headers={"Retry-After": "1"}
                )
            return JSONResponse(status_code=200, content=responses)

        if not isinstance(payload, dict):
            return JSONResponse(
                status_code=400,
                content=JSONRPCError.invalid_request(rpc_id=None).to_dict(),
            )

        http_status, response_body, cache_header = await _process_single_item(payload, key_record)
        headers: dict[str, str] = {"X-Cache": cache_header}
        if http_status == RateLimitError.http_status:
            headers["Retry-After"] = "1"
        return JSONResponse(status_code=http_status, content=response_body, headers=headers)

    return fastapi_app


app = create_app()
