"""Common naming, labeling, and ownership utilities for KubeChain resource builders."""

from __future__ import annotations

from typing import Any

from api.v1alpha1.models import BlockchainNodeSpec

CRD_API_VERSION = "infra.kubechain.io/v1alpha1"
CRD_KIND = "BlockchainNode"
MANAGED_BY_VALUE = "kubechain-operator"


def statefulset_name(cr_name: str) -> str:
    return f"{cr_name}-sts"


def headless_service_name(cr_name: str) -> str:
    return f"{cr_name}-internal"


def rpc_service_name(cr_name: str) -> str:
    return f"{cr_name}-rpc"


def pdb_name(cr_name: str) -> str:
    return f"{cr_name}-pdb"


def network_policy_name(cr_name: str) -> str:
    return f"{cr_name}-netpol"


def configmap_name(cr_name: str) -> str:
    return f"{cr_name}-config"


def pod_selector_labels(cr_name: str) -> dict[str, str]:
    """Minimal immutable label set used for Pod selectors."""
    return {
        "app.kubernetes.io/name": "kubechain-node",
        "infra.kubechain.io/cr-name": cr_name,
    }


def standard_labels(cr_name: str, spec: BlockchainNodeSpec) -> dict[str, str]:
    """Full deterministic label set applied to all KubeChain-managed resources."""
    return {
        **pod_selector_labels(cr_name),
        "app.kubernetes.io/instance": cr_name,
        "app.kubernetes.io/component": "blockchain-node",
        "app.kubernetes.io/part-of": "kubechain",
        "app.kubernetes.io/managed-by": MANAGED_BY_VALUE,
        "infra.kubechain.io/chain": spec.chain.value,
        "infra.kubechain.io/client": spec.client.value,
    }


def build_owner_reference(cr_name: str, cr_uid: str) -> dict[str, Any]:
    """Construct a Kubernetes OwnerReference pointing to the parent BlockchainNode."""
    return {
        "apiVersion": CRD_API_VERSION,
        "kind": CRD_KIND,
        "name": cr_name,
        "uid": cr_uid,
        "controller": True,
        "blockOwnerDeletion": True,
    }


def is_owned_by(resource: dict[str, Any], cr_uid: str) -> bool:
    """Verify that an existing Kubernetes resource is owned by the given BlockchainNode UID."""
    metadata = resource.get("metadata", {})
    owner_refs = metadata.get("ownerReferences", [])
    for ref in owner_refs:
        if (
            ref.get("uid") == cr_uid
            and ref.get("kind") == CRD_KIND
            and ref.get("apiVersion") == CRD_API_VERSION
        ):
            return True
    return False
