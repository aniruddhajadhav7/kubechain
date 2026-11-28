"""Async Kubernetes API client adapter for KubeChain Operator."""

from __future__ import annotations

from typing import Any, Protocol

from kubernetes_asyncio import client as k8s_client
from kubernetes_asyncio.client.exceptions import ApiException


class KubernetesResourceAPI(Protocol):
    """Protocol defining the Kubernetes API operations required by the reconciler."""

    async def get_resource(self, kind: str, name: str, namespace: str) -> dict[str, Any] | None: ...

    async def create_resource(
        self, kind: str, namespace: str, body: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def patch_resource(
        self, kind: str, name: str, namespace: str, body: dict[str, Any]
    ) -> dict[str, Any]: ...


class AsyncKubernetesClientAdapter:
    """Thin adapter around kubernetes_asyncio clients returning plain dicts."""

    def __init__(self, api_client: k8s_client.ApiClient) -> None:
        self.core_v1 = k8s_client.CoreV1Api(api_client)
        self.apps_v1 = k8s_client.AppsV1Api(api_client)
        self.policy_v1 = k8s_client.PolicyV1Api(api_client)
        self.networking_v1 = k8s_client.NetworkingV1Api(api_client)

    @staticmethod
    def _to_dict(obj: Any) -> dict[str, Any]:
        if isinstance(obj, dict):
            return obj
        if hasattr(obj, "to_dict"):
            result: dict[str, Any] = obj.to_dict()
            return result
        return {}

    async def get_resource(self, kind: str, name: str, namespace: str) -> dict[str, Any] | None:
        """Fetch an existing Kubernetes resource, returning None on 404."""
        try:
            if kind == "ConfigMap":
                res = await self.core_v1.read_namespaced_config_map(name=name, namespace=namespace)
            elif kind == "Service":
                res = await self.core_v1.read_namespaced_service(name=name, namespace=namespace)
            elif kind == "StatefulSet":
                res = await self.apps_v1.read_namespaced_stateful_set(
                    name=name, namespace=namespace
                )
            elif kind == "PodDisruptionBudget":
                res = await self.policy_v1.read_namespaced_pod_disruption_budget(
                    name=name, namespace=namespace
                )
            elif kind == "NetworkPolicy":
                res = await self.networking_v1.read_namespaced_network_policy(
                    name=name, namespace=namespace
                )
            else:
                raise ValueError(f"Unsupported Kubernetes resource kind: {kind}")
            return self._to_dict(res)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def create_resource(
        self, kind: str, namespace: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a Kubernetes resource."""
        if kind == "ConfigMap":
            res = await self.core_v1.create_namespaced_config_map(namespace=namespace, body=body)
        elif kind == "Service":
            res = await self.core_v1.create_namespaced_service(namespace=namespace, body=body)
        elif kind == "StatefulSet":
            res = await self.apps_v1.create_namespaced_stateful_set(namespace=namespace, body=body)
        elif kind == "PodDisruptionBudget":
            res = await self.policy_v1.create_namespaced_pod_disruption_budget(
                namespace=namespace, body=body
            )
        elif kind == "NetworkPolicy":
            res = await self.networking_v1.create_namespaced_network_policy(
                namespace=namespace, body=body
            )
        else:
            raise ValueError(f"Unsupported Kubernetes resource kind: {kind}")
        return self._to_dict(res)

    async def patch_resource(
        self, kind: str, name: str, namespace: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Strategic-merge / merge patch an existing Kubernetes resource."""
        if kind == "ConfigMap":
            res = await self.core_v1.patch_namespaced_config_map(
                name=name, namespace=namespace, body=body
            )
        elif kind == "Service":
            res = await self.core_v1.patch_namespaced_service(
                name=name, namespace=namespace, body=body
            )
        elif kind == "StatefulSet":
            res = await self.apps_v1.patch_namespaced_stateful_set(
                name=name, namespace=namespace, body=body
            )
        elif kind == "PodDisruptionBudget":
            res = await self.policy_v1.patch_namespaced_pod_disruption_budget(
                name=name, namespace=namespace, body=body
            )
        elif kind == "NetworkPolicy":
            res = await self.networking_v1.patch_namespaced_network_policy(
                name=name, namespace=namespace, body=body
            )
        else:
            raise ValueError(f"Unsupported Kubernetes resource kind: {kind}")
        return self._to_dict(res)
