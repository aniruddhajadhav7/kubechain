"""Backend discovery, health-aware round-robin selection, and RPC request routing."""

from __future__ import annotations

import asyncio
import socket
from typing import Any, Protocol

from prometheus_client import Counter

from core.logging import get_logger
from gateway.backend_client import BackendClient
from gateway.exceptions import (
    BackendTimeoutError,
    BackendUnavailableError,
    BlockedMethodError,
    UnsupportedMethodError,
    UpstreamHTTPError,
)
from gateway.health import HealthMonitor
from gateway.schemas import (
    JSONRPCRequest,
    get_method_policy,
    is_method_blocked,
)

logger = get_logger("kubechain.gateway.router")

GATEWAY_RETRIES_TOTAL = Counter(
    "kubechain_gateway_retries_total",
    "Total number of upstream retry attempts executed by the gateway.",
    labelnames=["method"],
)


class BackendDiscovery(Protocol):
    """Strategy interface for discovering RPC backend URLs."""

    async def discover(self) -> list[str]: ...


class StaticBackendDiscovery:
    """Discovers backends from static configuration (e.g., UPSTREAM_BACKEND_URLS)."""

    def __init__(self, urls: list[str]) -> None:
        self._urls = list(urls)

    async def discover(self) -> list[str]:
        return list(self._urls)


class DNSBackendDiscovery:
    """Discovers pod endpoints dynamically via Kubernetes Headless Service DNS."""

    def __init__(self, hostname: str, port: int = 8545, scheme: str = "http") -> None:
        self._hostname = hostname
        self._port = port
        self._scheme = scheme

    async def discover(self) -> list[str]:
        if not self._hostname:
            return []
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(
                self._hostname, self._port, family=socket.AF_INET, type=socket.SOCK_STREAM
            )
        except OSError as exc:
            logger.warning(
                "DNS backend discovery failed",
                extra={"hostname": self._hostname, "error": str(exc)},
            )
            return []

        ips = sorted({info[4][0] for info in infos})
        return [f"{self._scheme}://{ip}:{self._port}" for ip in ips]


class RoundRobinSelector:
    """Thread/async-safe round-robin selector over eligible healthy backends."""

    def __init__(self) -> None:
        self._index = 0
        self._lock = asyncio.Lock()

    async def select(self, eligible_urls: list[str], exclude: set[str] | None = None) -> str | None:
        """Select the next eligible backend URL not in `exclude`."""
        candidates = [u for u in eligible_urls if not exclude or u not in exclude]
        if not candidates:
            return None
        async with self._lock:
            idx = self._index % len(candidates)
            self._index += 1
            return candidates[idx]


class RPCRouter:
    """Orchestrates method validation, backend selection, forwarding, and safe retries."""

    def __init__(
        self,
        discovery: BackendDiscovery,
        health_monitor: HealthMonitor,
        backend_client: BackendClient,
        selector: RoundRobinSelector | None = None,
        max_retries: int = 2,
        retry_backoff_base_seconds: float = 0.05,
        request_timeout_seconds: float = 5.0,
    ) -> None:
        self._discovery = discovery
        self._health_monitor = health_monitor
        self._backend_client = backend_client
        self._selector = selector or RoundRobinSelector()
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff_base_seconds
        self._request_timeout = request_timeout_seconds

    async def refresh_backends(self) -> None:
        """Refresh backend list from discovery and update health monitor."""
        urls = await self._discovery.discover()
        self._health_monitor.sync_backends(urls)

    async def route_request(self, rpc_req: JSONRPCRequest) -> dict[str, Any]:
        """Validate method policy, select a healthy backend, and forward the request."""
        if is_method_blocked(rpc_req.method):
            raise BlockedMethodError(
                f"RPC method '{rpc_req.method}' is administratively blocked.",
                details={"method": rpc_req.method},
            )

        policy = get_method_policy(rpc_req.method)
        if policy is None:
            raise UnsupportedMethodError(
                f"RPC method '{rpc_req.method}' is not supported.",
                details={"method": rpc_req.method},
            )

        # Non-retriable methods (e.g. eth_sendRawTransaction) get strictly 1 attempt (0 retries).
        max_attempts = (1 + self._max_retries) if policy.retriable else 1
        attempted: set[str] = set()
        last_error: Exception | None = None
        payload = rpc_req.model_dump(mode="json")

        for attempt in range(max_attempts):
            eligible = self._health_monitor.get_healthy_urls()
            backend_url = await self._selector.select(eligible, exclude=attempted)

            if backend_url is None:
                if last_error is not None:
                    raise last_error
                raise BackendUnavailableError(
                    "No healthy blockchain RPC backends are currently available."
                )

            attempted.add(backend_url)

            try:
                response = await self._backend_client.forward_rpc(
                    backend_url=backend_url,
                    payload=payload,
                    timeout_seconds=self._request_timeout,
                )
                # Preserve the client's original request ID in the response.
                response["id"] = rpc_req.id
                return response
            except (BackendTimeoutError, BackendUnavailableError, UpstreamHTTPError) as exc:
                last_error = exc
                self._health_monitor.mark_failure(backend_url)
                logger.warning(
                    "Upstream backend request failed",
                    extra={
                        "method": rpc_req.method,
                        "backend_url": backend_url,
                        "attempt": attempt + 1,
                        "max_attempts": max_attempts,
                        "retriable": policy.retriable,
                    },
                )
                if not policy.retriable or attempt + 1 >= max_attempts:
                    raise
                GATEWAY_RETRIES_TOTAL.labels(method=rpc_req.method).inc()
                if self._retry_backoff > 0:
                    await asyncio.sleep(self._retry_backoff * (2**attempt))

        if last_error is not None:
            raise last_error
        raise BackendUnavailableError("Failed to route JSON-RPC request.")
