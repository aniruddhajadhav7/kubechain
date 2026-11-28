"""PodDisruptionBudget builder for BlockchainNode StatefulSets."""

from __future__ import annotations

from typing import Any

from api.v1alpha1.models import BlockchainNodeSpec
from kubechain_operator.resources.common import (
    build_owner_reference,
    pdb_name,
    pod_selector_labels,
    standard_labels,
)


def build_pdb(
    cr_name: str,
    namespace: str,
    cr_uid: str,
    spec: BlockchainNodeSpec,
) -> dict[str, Any]:
    """Build a PodDisruptionBudget allowing at most 1 unavailable pod during voluntary evictions."""
    return {
        "apiVersion": "policy/v1",
        "kind": "PodDisruptionBudget",
        "metadata": {
            "name": pdb_name(cr_name),
            "namespace": namespace,
            "labels": standard_labels(cr_name, spec),
            "ownerReferences": [build_owner_reference(cr_name, cr_uid)],
        },
        "spec": {
            "maxUnavailable": 1,
            "selector": {
                "matchLabels": pod_selector_labels(cr_name),
            },
        },
    }
