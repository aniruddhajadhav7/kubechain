"""Service builders (Headless and ClusterIP) for BlockchainNode workloads."""

from __future__ import annotations

from typing import Any

from api.v1alpha1.models import BlockchainNodeSpec
from kubechain_operator.resources.common import (
    build_owner_reference,
    headless_service_name,
    pod_selector_labels,
    rpc_service_name,
    standard_labels,
)


def build_headless_service(
    cr_name: str,
    namespace: str,
    cr_uid: str,
    spec: BlockchainNodeSpec,
) -> dict[str, Any]:
    """Build a Headless Service for stable StatefulSet pod DNS and peer discovery."""
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": headless_service_name(cr_name),
            "namespace": namespace,
            "labels": standard_labels(cr_name, spec),
            "ownerReferences": [build_owner_reference(cr_name, cr_uid)],
        },
        "spec": {
            "clusterIP": "None",
            "publishNotReadyAddresses": True,
            "selector": pod_selector_labels(cr_name),
            "ports": [
                {
                    "name": "json-rpc",
                    "port": spec.rpcPort,
                    "targetPort": "json-rpc",
                    "protocol": "TCP",
                }
            ],
        },
    }


def build_rpc_service(
    cr_name: str,
    namespace: str,
    cr_uid: str,
    spec: BlockchainNodeSpec,
) -> dict[str, Any]:
    """Build a ClusterIP Service exposing the node JSON-RPC endpoint internally."""
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": rpc_service_name(cr_name),
            "namespace": namespace,
            "labels": standard_labels(cr_name, spec),
            "ownerReferences": [build_owner_reference(cr_name, cr_uid)],
        },
        "spec": {
            "type": "ClusterIP",
            "selector": pod_selector_labels(cr_name),
            "ports": [
                {
                    "name": "json-rpc",
                    "port": spec.rpcPort,
                    "targetPort": "json-rpc",
                    "protocol": "TCP",
                }
            ],
        },
    }
