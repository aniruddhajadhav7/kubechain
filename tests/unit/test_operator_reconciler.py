"""Unit tests for BlockchainNodeReconciler lifecycle, drift, scaling, and error handling."""

from __future__ import annotations

import copy
from typing import Any

import kopf
import pytest
from kubernetes_asyncio.client.exceptions import ApiException

from core.exceptions import ReconciliationError
from kubechain_operator.reconciler import BlockchainNodeReconciler


class FakeK8sAPI:
    """In-memory fake Kubernetes API implementing KubernetesResourceAPI."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.created_calls: list[tuple[str, str]] = []
        self.patched_calls: list[tuple[str, str]] = []
        self.fail_on_kind: dict[str, Exception] = {}

    async def get_resource(self, kind: str, name: str, namespace: str) -> dict[str, Any] | None:
        if kind in self.fail_on_kind:
            raise self.fail_on_kind[kind]
        obj = self.store.get((kind, namespace, name))
        return copy.deepcopy(obj) if obj is not None else None

    async def create_resource(
        self, kind: str, namespace: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        if kind in self.fail_on_kind:
            raise self.fail_on_kind[kind]
        name = body["metadata"]["name"]
        stored = copy.deepcopy(body)
        if kind == "StatefulSet":
            stored.setdefault("status", {"replicas": body["spec"]["replicas"], "readyReplicas": 0})
        self.store[(kind, namespace, name)] = stored
        self.created_calls.append((kind, name))
        return copy.deepcopy(stored)

    async def patch_resource(
        self, kind: str, name: str, namespace: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        if kind in self.fail_on_kind:
            raise self.fail_on_kind[kind]
        existing = self.store[(kind, namespace, name)]
        updated = copy.deepcopy(body)
        if "status" in existing:
            updated["status"] = existing["status"]
        self.store[(kind, namespace, name)] = updated
        self.patched_calls.append((kind, name))
        return copy.deepcopy(updated)


def _sample_spec(replicas: int = 1, tag: str = "latest") -> dict[str, Any]:
    return {
        "chain": "local-anvil",
        "network": "anvil-dev",
        "client": "anvil",
        "replicas": replicas,
        "image": {"repository": "ghcr.io/foundry-rs/foundry", "tag": tag},
        "rpcPort": 8545,
    }


async def test_initial_resource_creation() -> None:
    """Verify initial reconciliation creates all 6 expected Kubernetes resources."""
    api = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(api)

    status = await reconciler.reconcile(
        name="anvil-dev",
        namespace="kubechain-nodes",
        uid="cr-uid-1",
        generation=1,
        spec_dict=_sample_spec(replicas=1),
    )

    created_kinds = {kind for kind, _ in api.created_calls}
    assert created_kinds == {
        "ConfigMap",
        "Service",
        "PodDisruptionBudget",
        "NetworkPolicy",
        "StatefulSet",
    }
    assert len(api.created_calls) == 6  # ConfigMap + 2 Services + PDB + NetworkPolicy + StatefulSet
    assert status["phase"] == "Creating"
    assert status["observedGeneration"] == 1


async def test_replica_scaling_and_running_status() -> None:
    """Verify scaling replicas patches StatefulSet and transitions to Running when ready."""
    api = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(api)

    await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(1))
    api.created_calls.clear()
    api.patched_calls.clear()

    # Scale up to 3 replicas
    await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 2, _sample_spec(3))
    assert ("StatefulSet", "anvil-dev-sts") in api.patched_calls
    assert api.store[("StatefulSet", "kubechain-nodes", "anvil-dev-sts")]["spec"]["replicas"] == 3

    # Simulate Kubernetes updating StatefulSet status to 3/3 ready
    api.store[("StatefulSet", "kubechain-nodes", "anvil-dev-sts")]["status"] = {
        "replicas": 3,
        "readyReplicas": 3,
    }
    api.patched_calls.clear()

    status = await reconciler.reconcile(
        "anvil-dev", "kubechain-nodes", "cr-uid-1", 2, _sample_spec(3)
    )
    assert api.patched_calls == []  # Idempotent: no redundant patch when no drift
    assert status["phase"] == "Running"
    assert status["readyReplicas"] == 3


async def test_configuration_drift_detection_and_patch() -> None:
    """Verify manual drift on StatefulSet replicas or image triggers reconciliation patch."""
    api = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(api)

    await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(2))
    api.patched_calls.clear()

    # Simulate external manual drift on StatefulSet replicas
    api.store[("StatefulSet", "kubechain-nodes", "anvil-dev-sts")]["spec"]["replicas"] = 1

    await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(2))
    assert ("StatefulSet", "anvil-dev-sts") in api.patched_calls
    assert api.store[("StatefulSet", "kubechain-nodes", "anvil-dev-sts")]["spec"]["replicas"] == 2


async def test_missing_statefulset_recovery() -> None:
    """Verify deleting a managed StatefulSet causes the reconciler to recreate it."""
    api = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(api)

    await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(1))
    del api.store[("StatefulSet", "kubechain-nodes", "anvil-dev-sts")]
    api.created_calls.clear()

    await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(1))
    assert api.created_calls == [("StatefulSet", "anvil-dev-sts")]


async def test_refuses_to_overwrite_unowned_resource() -> None:
    """Verify reconciler refuses to overwrite a resource not owned by the BlockchainNode."""
    api = FakeK8sAPI()
    api.store[("Service", "kubechain-nodes", "anvil-dev-rpc")] = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": "anvil-dev-rpc", "namespace": "kubechain-nodes"},
        "spec": {"ports": [{"name": "json-rpc", "port": 8545}]},
    }
    reconciler = BlockchainNodeReconciler(api)

    with pytest.raises(ReconciliationError, match="not owned by this BlockchainNode"):
        await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(1))


async def test_kubernetes_api_errors_handling() -> None:
    """Verify transient API errors raise kopf.TemporaryError and non-transient errors propagate."""
    api = FakeK8sAPI()
    api.fail_on_kind["StatefulSet"] = ApiException(status=503, reason="Service Unavailable")
    reconciler = BlockchainNodeReconciler(api)

    with pytest.raises(kopf.TemporaryError):
        await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(1))

    api.fail_on_kind["StatefulSet"] = ApiException(status=403, reason="Forbidden")
    with pytest.raises(ApiException) as exc_info:
        await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(1))
    assert exc_info.value.status == 403


async def test_invalid_configuration_raises_permanent_error() -> None:
    """Verify invalid BlockchainNode spec raises kopf.PermanentError without retrying."""
    api = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(api)

    invalid_spec = {
        "chain": "local-anvil",
        "network": "anvil-dev",
        "client": "anvil",
        "replicas": -1,
    }
    with pytest.raises(kopf.PermanentError, match="Invalid BlockchainNode spec"):
        await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, invalid_spec)


def test_resource_deletion_handler() -> None:
    """Verify handle_delete executes cleanly without raising errors."""
    api = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(api)
    reconciler.handle_delete("anvil-dev", "kubechain-nodes")


async def test_no_false_drift_on_server_injected_none_resource_fields() -> None:
    """Verify server-injected None fields (e.g. claims: None) do not trigger false drift patches."""
    api = FakeK8sAPI()
    reconciler = BlockchainNodeReconciler(api)

    await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(1))
    sts = api.store[("StatefulSet", "kubechain-nodes", "anvil-dev-sts")]
    sts["spec"]["template"]["spec"]["containers"][0]["resources"]["claims"] = None
    api.patched_calls.clear()

    await reconciler.reconcile("anvil-dev", "kubechain-nodes", "cr-uid-1", 1, _sample_spec(1))
    assert ("StatefulSet", "anvil-dev-sts") not in api.patched_calls
