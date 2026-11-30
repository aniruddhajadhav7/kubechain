"""Kubernetes EndpointSlice-based and static backend discovery."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any, Protocol

from kubernetes_asyncio import client as k8s_client
from kubernetes_asyncio import watch as k8s_watch
from kubernetes_asyncio.client.exceptions import ApiException

from core.logging import get_logger
from node_manager.models import BackendRegistry, ClientType, DiscoveredEndpoint

logger = get_logger("kubechain.node_manager.discovery")


class DiscoveryProvider(Protocol):
    """Interface for discovering candidate RPC backend endpoints."""

    async def list_endpoints(self) -> list[DiscoveredEndpoint]: ...


class StaticDiscoveryProvider:
    """Explicitly configured backend list for local development and unit tests."""

    def __init__(
        self,
        urls: list[str],
        client_type: ClientType = ClientType.ANVIL,
    ) -> None:
        self._endpoints = [
            DiscoveredEndpoint(
                backend_id=f"static-{idx}",
                url=url,
                pod_ready=True,
                client_type=client_type,
            )
            for idx, url in enumerate(urls)
        ]

    async def list_endpoints(self) -> list[DiscoveredEndpoint]:
        return list(self._endpoints)


def parse_endpoint_slice(
    es: dict[str, Any] | Any,
    default_port: int = 8545,
    default_client_type: ClientType = ClientType.ANVIL,
) -> list[DiscoveredEndpoint]:
    """Extract DiscoveredEndpoint objects from a Kubernetes EndpointSlice dict or model."""
    if hasattr(es, "to_dict"):
        es = es.to_dict()

    metadata = es.get("metadata") or {}
    labels = metadata.get("labels") or {}
    slice_name = metadata.get("name", "unknown")

    # Determine client type from KubeChain labels if present
    raw_client = labels.get("infra.kubechain.io/client")
    try:
        client_type = ClientType(raw_client) if raw_client else default_client_type
    except ValueError:
        client_type = default_client_type

    # Determine RPC port from EndpointSlice ports list
    port = default_port
    for p in es.get("ports") or []:
        if p.get("name") == "json-rpc" and p.get("port"):
            port = int(p["port"])
            break
        if p.get("port"):
            port = int(p["port"])

    results: list[DiscoveredEndpoint] = []
    for idx, endpoint in enumerate(es.get("endpoints") or []):
        addresses = endpoint.get("addresses") or []
        if not addresses:
            continue

        conditions = endpoint.get("conditions") or {}
        pod_ready = bool(conditions.get("ready", False))
        target_ref = endpoint.get("target_ref") or endpoint.get("targetRef") or {}
        pod_name = target_ref.get("name") or f"{slice_name}-{idx}"

        ip = addresses[0]
        results.append(
            DiscoveredEndpoint(
                backend_id=pod_name,
                url=f"http://{ip}:{port}",
                pod_ready=pod_ready,
                client_type=client_type,
            )
        )
    return results


class EndpointSliceAPI(Protocol):
    """Minimal protocol over kubernetes_asyncio DiscoveryV1Api for testability."""

    async def list_namespaced_endpoint_slice(
        self, namespace: str, label_selector: str | None = None
    ) -> Any: ...

    def watch_namespaced_endpoint_slice(
        self, namespace: str, label_selector: str | None = None, resource_version: str | None = None
    ) -> AsyncIterator[dict[str, Any]]: ...


class K8sEndpointSliceAPIAdapter:
    """Production adapter wrapping kubernetes_asyncio DiscoveryV1Api and Watch."""

    def __init__(self, api_client: k8s_client.ApiClient) -> None:
        self._discovery_v1 = k8s_client.DiscoveryV1Api(api_client)

    async def list_namespaced_endpoint_slice(
        self, namespace: str, label_selector: str | None = None
    ) -> Any:
        return await self._discovery_v1.list_namespaced_endpoint_slice(
            namespace=namespace, label_selector=label_selector
        )

    async def watch_namespaced_endpoint_slice(
        self, namespace: str, label_selector: str | None = None, resource_version: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        watcher = k8s_watch.Watch()
        try:
            async for event in watcher.stream(
                self._discovery_v1.list_namespaced_endpoint_slice,
                namespace=namespace,
                label_selector=label_selector,
                resource_version=resource_version,
                timeout_seconds=60,
            ):
                yield event
        finally:
            await watcher.close()


class EndpointSliceDiscovery:
    """Watches Kubernetes EndpointSlices to keep BackendRegistry synchronized without polling."""

    def __init__(
        self,
        api: EndpointSliceAPI,
        registry: BackendRegistry,
        namespace: str = "kubechain-nodes",
        label_selector: str = "app.kubernetes.io/managed-by=kubechain-operator",
        rpc_port: int = 8545,
        default_client_type: ClientType = ClientType.ANVIL,
        reconnect_delay_seconds: float = 2.0,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._api = api
        self._registry = registry
        self._namespace = namespace
        self._label_selector = label_selector
        self._rpc_port = rpc_port
        self._default_client_type = default_client_type
        self._reconnect_delay = reconnect_delay_seconds
        self._on_change = on_change
        self._slices: dict[str, list[DiscoveredEndpoint]] = {}
        self._resource_version: str | None = None
        self._watch_task: asyncio.Task[None] | None = None

    def _sync_registry_from_slices(self) -> None:
        all_endpoints: list[DiscoveredEndpoint] = []
        for slice_endpoints in self._slices.values():
            all_endpoints.extend(slice_endpoints)
        self._registry.sync_endpoints(all_endpoints)
        if self._on_change is not None:
            self._on_change()

    async def sync_once(self) -> list[DiscoveredEndpoint]:
        """Perform a single list sync of EndpointSlices and update the BackendRegistry."""
        resp = await self._api.list_namespaced_endpoint_slice(
            namespace=self._namespace,
            label_selector=self._label_selector,
        )
        raw = resp.to_dict() if hasattr(resp, "to_dict") else resp
        metadata = raw.get("metadata") or {}
        self._resource_version = metadata.get("resource_version") or metadata.get("resourceVersion")

        new_slices: dict[str, list[DiscoveredEndpoint]] = {}
        for item in raw.get("items") or []:
            item_dict = item.to_dict() if hasattr(item, "to_dict") else item
            name = (item_dict.get("metadata") or {}).get("name", "unknown")
            new_slices[name] = parse_endpoint_slice(
                item_dict,
                default_port=self._rpc_port,
                default_client_type=self._default_client_type,
            )

        self._slices = new_slices
        self._sync_registry_from_slices()
        return self._all_current_endpoints()

    def _all_current_endpoints(self) -> list[DiscoveredEndpoint]:
        out: list[DiscoveredEndpoint] = []
        for eps in self._slices.values():
            out.extend(eps)
        return out

    def apply_watch_event(self, event: dict[str, Any]) -> None:
        """Process a single ADDED / MODIFIED / DELETED EndpointSlice watch event."""
        event_type = event.get("type", "")
        obj = event.get("object")
        if obj is None:
            return
        obj_dict = obj.to_dict() if hasattr(obj, "to_dict") else obj
        metadata = obj_dict.get("metadata") or {}
        name = metadata.get("name", "unknown")
        rv = metadata.get("resource_version") or metadata.get("resourceVersion")
        if rv:
            self._resource_version = rv

        if event_type in ("ADDED", "MODIFIED"):
            self._slices[name] = parse_endpoint_slice(
                obj_dict,
                default_port=self._rpc_port,
                default_client_type=self._default_client_type,
            )
            self._sync_registry_from_slices()
        elif event_type == "DELETED":
            self._slices.pop(name, None)
            self._sync_registry_from_slices()

    async def watch_loop(self) -> None:
        """Continuously watch EndpointSlices, handling API disconnections and 410 Gone."""
        while True:
            try:
                if self._resource_version is None:
                    await self.sync_once()

                async for event in self._api.watch_namespaced_endpoint_slice(
                    namespace=self._namespace,
                    label_selector=self._label_selector,
                    resource_version=self._resource_version,
                ):
                    self.apply_watch_event(event)
            except asyncio.CancelledError:
                raise
            except ApiException as exc:
                logger.warning(
                    "EndpointSlice watch ApiException; resetting resourceVersion",
                    extra={"status": exc.status, "reason": exc.reason},
                )
                self._resource_version = None
                await asyncio.sleep(self._reconnect_delay)
            except Exception as exc:
                logger.warning(
                    "EndpointSlice watch disconnected; reconnecting",
                    extra={"error": str(exc)},
                )
                self._resource_version = None
                await asyncio.sleep(self._reconnect_delay)

    def start(self) -> None:
        """Start the background EndpointSlice watch task."""
        if self._watch_task is None or self._watch_task.done():
            self._watch_task = asyncio.create_task(self.watch_loop())

    async def stop(self) -> None:
        """Cancel and await the background EndpointSlice watch task."""
        if self._watch_task is not None:
            self._watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch_task
            self._watch_task = None
