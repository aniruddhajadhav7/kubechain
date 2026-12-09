"""Async HTTPX client for forwarding JSON-RPC requests to backend EVM nodes."""

from __future__ import annotations

import json
from typing import Any

import httpx

from gateway.exceptions import BackendTimeoutError, BackendUnavailableError, UpstreamHTTPError
from gateway.telemetry import get_tracer, inject_trace_headers


class BackendClient:
    """Manages an asynchronous HTTPX connection pool for upstream JSON-RPC calls."""

    def __init__(
        self,
        timeout_seconds: float = 5.0,
        max_connections: int = 100,
        max_keepalive_connections: int = 20,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout = httpx.Timeout(timeout_seconds)
        self._limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
        )
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    async def start(self) -> None:
        """Initialize the underlying AsyncClient if not already open."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                limits=self._limits,
                transport=self._transport,
            )

    async def close(self) -> None:
        """Close the underlying AsyncClient and release pooled connections."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            raise RuntimeError("BackendClient is not started; call start() during app lifespan.")
        return self._client

    async def forward_rpc(
        self,
        backend_url: str,
        payload: dict[str, Any],
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Forward a single JSON-RPC 2.0 payload to an upstream node and validate response."""
        tracer = get_tracer("kubechain.gateway.backend_client")
        headers = inject_trace_headers({"Content-Type": "application/json"})
        with tracer.start_as_current_span("gateway.upstream.forward") as span:
            span.set_attribute("rpc.method", str(payload.get("method", "unknown")))
            span.set_attribute("backend.url", backend_url)
            try:
                response = await self.client.post(
                    backend_url,
                    json=payload,
                    headers=headers,
                    timeout=timeout_seconds if timeout_seconds is not None else self._timeout,
                )
            except httpx.TimeoutException as exc:
                span.record_exception(exc)
                raise BackendTimeoutError(
                    f"Upstream backend timed out: {backend_url}",
                    details={"backend_url": backend_url},
                ) from exc
            except httpx.RequestError as exc:
                span.record_exception(exc)
                raise BackendUnavailableError(
                    f"Failed to connect to upstream backend: {backend_url}",
                    details={"backend_url": backend_url, "error": str(exc)},
                ) from exc

        if response.status_code >= 500:
            raise UpstreamHTTPError(
                f"Upstream backend returned HTTP {response.status_code}",
                details={"backend_url": backend_url, "status_code": response.status_code},
            )
        if response.status_code != 200:
            raise UpstreamHTTPError(
                f"Unexpected HTTP {response.status_code} from upstream backend",
                details={"backend_url": backend_url, "status_code": response.status_code},
            )

        try:
            parsed: Any = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise UpstreamHTTPError(
                "Upstream backend returned invalid JSON",
                details={"backend_url": backend_url},
            ) from exc

        if not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0":
            raise UpstreamHTTPError(
                "Upstream response does not conform to JSON-RPC 2.0",
                details={"backend_url": backend_url},
            )

        return parsed

    async def post_rpc(
        self, url: str, payload: dict[str, Any], timeout_seconds: float
    ) -> dict[str, Any]:
        """Implement node_manager.health_monitor.RPCProbeClient interface."""
        return await self.forward_rpc(
            backend_url=url,
            payload=payload,
            timeout_seconds=timeout_seconds,
        )
