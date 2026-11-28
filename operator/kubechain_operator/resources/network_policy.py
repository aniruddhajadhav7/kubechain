"""NetworkPolicy builder for isolating BlockchainNode pods."""

from __future__ import annotations

from typing import Any

from api.v1alpha1.models import BlockchainNodeSpec
from kubechain_operator.resources.common import (
    build_owner_reference,
    network_policy_name,
    pod_selector_labels,
    standard_labels,
)


def build_network_policy(
    cr_name: str,
    namespace: str,
    cr_uid: str,
    spec: BlockchainNodeSpec,
) -> dict[str, Any]:
    """Build a NetworkPolicy restricting RPC ingress to KubeChain Gateway and peer pods."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": network_policy_name(cr_name),
            "namespace": namespace,
            "labels": standard_labels(cr_name, spec),
            "ownerReferences": [build_owner_reference(cr_name, cr_uid)],
        },
        "spec": {
            "podSelector": {
                "matchLabels": pod_selector_labels(cr_name),
            },
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [
                        {
                            "namespaceSelector": {},
                            "podSelector": {
                                "matchLabels": {"app.kubernetes.io/name": "kubechain-gateway"}
                            },
                        },
                        {
                            "podSelector": {
                                "matchLabels": pod_selector_labels(cr_name),
                            }
                        },
                    ],
                    "ports": [
                        {
                            "protocol": "TCP",
                            "port": spec.rpcPort,
                        }
                    ],
                }
            ],
        },
    }
