"""ConfigMap builder for BlockchainNode runtime metadata."""

from __future__ import annotations

import json
from typing import Any

from api.v1alpha1.models import BlockchainNodeSpec
from kubechain_operator.resources.common import (
    build_owner_reference,
    configmap_name,
    standard_labels,
)


def build_configmap(
    cr_name: str,
    namespace: str,
    cr_uid: str,
    spec: BlockchainNodeSpec,
) -> dict[str, Any]:
    """Build a deterministic ConfigMap capturing BlockchainNode configuration."""
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": configmap_name(cr_name),
            "namespace": namespace,
            "labels": standard_labels(cr_name, spec),
            "ownerReferences": [build_owner_reference(cr_name, cr_uid)],
        },
        "data": {
            "chain": spec.chain.value,
            "network": spec.network,
            "client": spec.client.value,
            "chain_id": str(spec.chain_id),
            "rpc_port": str(spec.rpcPort),
            "health_check.json": json.dumps(
                {
                    "intervalSeconds": spec.healthCheck.intervalSeconds,
                    "timeoutSeconds": spec.healthCheck.timeoutSeconds,
                    "maxBlockLag": spec.healthCheck.maxBlockLag,
                },
                sort_keys=True,
            ),
        },
    }
