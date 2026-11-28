"""Kopf Kubernetes Operator entrypoint for BlockchainNode resources."""

from __future__ import annotations

from typing import Any

import kopf
from kubernetes_asyncio import client as k8s_client
from kubernetes_asyncio import config as k8s_config
from prometheus_client import start_http_server

from core.config import get_settings
from core.logging import get_logger, setup_logging
from kubechain_operator.k8s_client import AsyncKubernetesClientAdapter
from kubechain_operator.reconciler import BlockchainNodeReconciler

logger = get_logger("kubechain.operator.controller")

_api_client: k8s_client.ApiClient | None = None
_reconciler: BlockchainNodeReconciler | None = None


def get_reconciler() -> BlockchainNodeReconciler:
    """Return the initialized BlockchainNodeReconciler instance."""
    if _reconciler is None:
        raise RuntimeError("Operator reconciler is not initialized; startup handler has not run.")
    return _reconciler


@kopf.on.startup()
async def on_startup(settings: kopf.OperatorSettings, **kwargs: Any) -> None:
    """Initialize Kubernetes client, logging, and Prometheus metrics server."""
    global _api_client, _reconciler

    app_settings = get_settings()
    setup_logging(level=app_settings.operator.log_level, json_format=True)

    # Configure Kopf runtime behavior
    settings.posting.enabled = True
    settings.watching.connect_timeout = 10
    settings.watching.server_timeout = 60

    try:
        k8s_config.load_incluster_config()
        logger.info("Loaded in-cluster Kubernetes configuration")
    except k8s_config.ConfigException:
        await k8s_config.load_kube_config()
        logger.info("Loaded local kubeconfig Kubernetes configuration")

    _api_client = k8s_client.ApiClient()
    _reconciler = BlockchainNodeReconciler(AsyncKubernetesClientAdapter(_api_client))

    start_http_server(app_settings.observability.metrics_port)
    logger.info(
        "Started KubeChain Operator Prometheus metrics server",
        extra={"port": app_settings.observability.metrics_port},
    )


@kopf.on.cleanup()
async def on_cleanup(**kwargs: Any) -> None:
    """Gracefully close Kubernetes API client session on shutdown."""
    global _api_client
    if _api_client is not None:
        await _api_client.close()
        _api_client = None
        logger.info("Closed Kubernetes API client session")


@kopf.on.create("infra.kubechain.io", "v1alpha1", "blockchainnodes")
@kopf.on.update("infra.kubechain.io", "v1alpha1", "blockchainnodes")
async def reconcile_blockchain_node(
    name: str,
    namespace: str,
    uid: str,
    meta: kopf.Meta,
    spec: kopf.Spec,
    patch: kopf.Patch,
    **kwargs: Any,
) -> dict[str, Any]:
    """Reconcile BlockchainNode creation and specification updates."""
    generation = int(meta.get("generation", 1))
    reconciler = get_reconciler()
    status_payload = await reconciler.reconcile(
        name=name,
        namespace=namespace,
        uid=uid,
        generation=generation,
        spec_dict=dict(spec),
    )
    patch.status.update(status_payload)
    return {"reconciled_phase": status_payload["phase"]}


@kopf.timer("infra.kubechain.io", "v1alpha1", "blockchainnodes", interval=30.0)
async def periodic_reconcile(
    name: str,
    namespace: str,
    uid: str,
    meta: kopf.Meta,
    spec: kopf.Spec,
    patch: kopf.Patch,
    **kwargs: Any,
) -> None:
    """Periodic reconciliation loop to detect drift and recover deleted child resources."""
    generation = int(meta.get("generation", 1))
    reconciler = get_reconciler()
    status_payload = await reconciler.reconcile(
        name=name,
        namespace=namespace,
        uid=uid,
        generation=generation,
        spec_dict=dict(spec),
    )
    patch.status.update(status_payload)


@kopf.on.delete("infra.kubechain.io", "v1alpha1", "blockchainnodes")
async def delete_blockchain_node(name: str, namespace: str, **kwargs: Any) -> None:
    """Handle BlockchainNode deletion."""
    reconciler = get_reconciler()
    reconciler.handle_delete(name=name, namespace=namespace)
