"""Reconciliation engine for BlockchainNode resources."""

from __future__ import annotations

import time
from typing import Any

import kopf
from kubernetes_asyncio.client.exceptions import ApiException
from pydantic import ValidationError

from api.v1alpha1.models import BlockchainNodeSpec, NodePhase
from core.exceptions import ReconciliationError
from core.logging import get_logger
from kubechain_operator.k8s_client import KubernetesResourceAPI
from kubechain_operator.metrics import (
    MANAGED_NODES_PHASE,
    MANAGED_RESOURCES,
    RECONCILE_DURATION_SECONDS,
    RECONCILE_TOTAL,
)
from kubechain_operator.resources import (
    build_configmap,
    build_headless_service,
    build_network_policy,
    build_pdb,
    build_rpc_service,
    build_statefulset,
    is_owned_by,
)
from kubechain_operator.status import compute_node_status

logger = get_logger("kubechain.operator.reconciler")

TRANSIENT_HTTP_STATUSES = {409, 429, 500, 502, 503, 504}


def _extract_k8s_field(obj: dict[str, Any], snake: str, camel: str) -> Any:
    """Read either snake_case (kubernetes_asyncio to_dict) or camelCase keys."""
    if camel in obj:
        return obj[camel]
    return obj.get(snake)


def _normalize_resources(res: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize Kubernetes ResourceRequirements dicts by stripping server-injected None/empty keys."""
    if not res:
        return {}
    normalized: dict[str, Any] = {}
    for key in ("requests", "limits"):
        if res.get(key):
            normalized[key] = dict(res[key])
    return normalized


def _has_drift(kind: str, existing: dict[str, Any], desired: dict[str, Any]) -> bool:
    """Detect meaningful configuration drift while ignoring K8s server-assigned defaults."""
    if kind == "ConfigMap":
        return existing.get("data") != desired.get("data")

    existing_spec = existing.get("spec", {})
    desired_spec = desired.get("spec", {})

    if kind == "Service":
        existing_ports = existing_spec.get("ports", [])
        desired_ports = desired_spec.get("ports", [])
        if len(existing_ports) != len(desired_ports):
            return True
        for ep, dp in zip(existing_ports, desired_ports, strict=True):
            if ep.get("port") != dp.get("port") or ep.get("name") != dp.get("name"):
                return True
        return existing_spec.get("selector") != desired_spec.get("selector")

    if kind == "PodDisruptionBudget":
        existing_max = _extract_k8s_field(existing_spec, "max_unavailable", "maxUnavailable")
        return existing_max != desired_spec.get("maxUnavailable")

    if kind == "NetworkPolicy":
        existing_types = _extract_k8s_field(existing_spec, "policy_types", "policyTypes")
        return existing_types != desired_spec.get("policyTypes")

    if kind == "StatefulSet":
        if existing_spec.get("replicas") != desired_spec.get("replicas"):
            return True
        existing_containers = (
            existing_spec.get("template", {}).get("spec", {}).get("containers", [])
        )
        desired_containers = desired_spec.get("template", {}).get("spec", {}).get("containers", [])
        if len(existing_containers) != len(desired_containers):
            return True
        for ec, dc in zip(existing_containers, desired_containers, strict=True):
            if ec.get("image") != dc.get("image"):
                return True
            if ec.get("args") != dc.get("args"):
                return True
            if _normalize_resources(ec.get("resources")) != _normalize_resources(
                dc.get("resources")
            ):
                return True
            ec_ports = [
                p.get("containerPort") or p.get("container_port") for p in ec.get("ports", [])
            ]
            dc_ports = [p.get("containerPort") for p in dc.get("ports", [])]
            if ec_ports != dc_ports:
                return True
        return False

    return False


class BlockchainNodeReconciler:
    """Reconciles desired BlockchainNode specifications against live Kubernetes state."""

    def __init__(self, k8s_api: KubernetesResourceAPI) -> None:
        self.k8s_api = k8s_api

    async def _reconcile_child(
        self,
        desired: dict[str, Any],
        namespace: str,
        cr_uid: str,
    ) -> dict[str, Any]:
        """Idempotently create or patch a single child Kubernetes resource."""
        kind = str(desired["kind"])
        name = str(desired["metadata"]["name"])

        existing = await self.k8s_api.get_resource(kind=kind, name=name, namespace=namespace)
        if existing is None:
            logger.info(
                "Creating missing child resource",
                extra={"kind": kind, "resource_name": name, "namespace": namespace},
            )
            return await self.k8s_api.create_resource(kind=kind, namespace=namespace, body=desired)

        # Protect user-managed resources from accidental overwrite
        existing_meta = existing.get("metadata", {})
        owner_refs = _extract_k8s_field(existing_meta, "owner_references", "ownerReferences") or []
        normalized_existing = {
            **existing,
            "metadata": {**existing_meta, "ownerReferences": owner_refs},
        }
        if not is_owned_by(normalized_existing, cr_uid):
            raise ReconciliationError(
                f"Existing {kind} '{namespace}/{name}' is not owned by this BlockchainNode; "
                "refusing to overwrite user-managed resource."
            )

        if _has_drift(kind, existing, desired):
            logger.info(
                "Configuration drift detected; patching resource",
                extra={"kind": kind, "resource_name": name, "namespace": namespace},
            )
            return await self.k8s_api.patch_resource(
                kind=kind, name=name, namespace=namespace, body=desired
            )

        return existing

    async def reconcile(
        self,
        name: str,
        namespace: str,
        uid: str,
        generation: int,
        spec_dict: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute one full reconciliation cycle and return the computed status payload."""
        start_time = time.monotonic()
        try:
            try:
                spec = BlockchainNodeSpec.model_validate(spec_dict)
            except ValidationError as exc:
                RECONCILE_TOTAL.labels(resource="BlockchainNode", result="invalid_spec").inc()
                raise kopf.PermanentError(f"Invalid BlockchainNode spec: {exc}") from exc

            children = [
                build_configmap(name, namespace, uid, spec),
                build_headless_service(name, namespace, uid, spec),
                build_rpc_service(name, namespace, uid, spec),
                build_pdb(name, namespace, uid, spec),
                build_network_policy(name, namespace, uid, spec),
            ]

            for child in children:
                await self._reconcile_child(child, namespace, uid)

            desired_sts = build_statefulset(name, namespace, uid, spec)
            live_sts = await self._reconcile_child(desired_sts, namespace, uid)

            sts_status_raw = live_sts.get("status") or {}
            sts_status = {
                "replicas": sts_status_raw.get("replicas", 0),
                "readyReplicas": _extract_k8s_field(
                    sts_status_raw, "ready_replicas", "readyReplicas"
                )
                or 0,
            }

            status_payload = compute_node_status(
                spec=spec,
                observed_generation=generation,
                sts_status=sts_status,
            )

            RECONCILE_TOTAL.labels(resource="BlockchainNode", result="success").inc()
            MANAGED_RESOURCES.labels(namespace=namespace, kind="ConfigMap").set(1.0)
            MANAGED_RESOURCES.labels(namespace=namespace, kind="Service").set(2.0)
            MANAGED_RESOURCES.labels(namespace=namespace, kind="PodDisruptionBudget").set(1.0)
            MANAGED_RESOURCES.labels(namespace=namespace, kind="NetworkPolicy").set(1.0)
            MANAGED_RESOURCES.labels(namespace=namespace, kind="StatefulSet").set(1.0)
            for phase in NodePhase:
                MANAGED_NODES_PHASE.labels(namespace=namespace, name=name, phase=phase.value).set(
                    1.0 if status_payload["phase"] == phase.value else 0.0
                )

            return status_payload

        except ApiException as exc:
            RECONCILE_TOTAL.labels(resource="BlockchainNode", result="api_error").inc()
            if exc.status in TRANSIENT_HTTP_STATUSES:
                logger.warning(
                    "Transient Kubernetes API error; scheduling retry",
                    extra={"status": exc.status, "reason": exc.reason, "cr_name": name},
                )
                raise kopf.TemporaryError(
                    f"Transient Kubernetes API error ({exc.status}): {exc.reason}", delay=10
                ) from exc
            logger.error(
                "Unexpected Kubernetes API error during reconciliation",
                extra={"status": exc.status, "reason": exc.reason, "cr_name": name},
            )
            raise
        except ReconciliationError:
            RECONCILE_TOTAL.labels(resource="BlockchainNode", result="ownership_conflict").inc()
            raise
        finally:
            RECONCILE_DURATION_SECONDS.labels(resource="BlockchainNode").observe(
                time.monotonic() - start_time
            )

    def handle_delete(self, name: str, namespace: str) -> None:
        """Clean up operator metrics when a BlockchainNode is deleted."""
        logger.info(
            "BlockchainNode deleted; child resources cleaned up via OwnerReferences",
            extra={"cr_name": name, "namespace": namespace},
        )
        for phase in NodePhase:
            MANAGED_NODES_PHASE.labels(namespace=namespace, name=name, phase=phase.value).set(0.0)
