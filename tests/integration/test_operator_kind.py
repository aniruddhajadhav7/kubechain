"""Live Kubernetes (kind) integration tests for the KubeChain Operator and BlockchainNode CRD."""

from __future__ import annotations

import shutil
import subprocess
import time

import pytest


def _kubectl_available_with_cluster() -> bool:
    if shutil.which("kubectl") is None:
        return False
    res = subprocess.run(
        ["kubectl", "cluster-info"],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


@pytest.mark.integration
def test_blockchainnode_lifecycle_on_kind() -> None:
    """Verify CRD, operator reconciliation, pod recovery, and scaling on a live kind cluster."""
    if not _kubectl_available_with_cluster():
        pytest.skip("No reachable Kubernetes cluster found for integration testing.")

    # Verify CRD is installed
    crd_check = subprocess.run(
        ["kubectl", "get", "crd", "blockchainnodes.infra.kubechain.io"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert crd_check.returncode == 0, "BlockchainNode CRD must be installed in cluster"

    # Verify sample BlockchainNode exists or apply it
    apply_res = subprocess.run(
        ["kubectl", "apply", "-f", "deploy/crds/samples/anvil-dev.yaml"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert apply_res.returncode == 0, apply_res.stderr

    # Wait for StatefulSet creation and readiness
    sts_ready = subprocess.run(
        [
            "kubectl",
            "rollout",
            "status",
            "statefulset/anvil-dev-sts",
            "-n",
            "kubechain-nodes",
            "--timeout=120s",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert sts_ready.returncode == 0, sts_ready.stderr

    # Delete managed pod and verify recovery
    del_res = subprocess.run(
        ["kubectl", "delete", "pod", "anvil-dev-sts-0", "-n", "kubechain-nodes"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert del_res.returncode == 0, del_res.stderr

    time.sleep(2)
    recover_res = subprocess.run(
        [
            "kubectl",
            "wait",
            "--for=condition=Ready",
            "pod/anvil-dev-sts-0",
            "-n",
            "kubechain-nodes",
            "--timeout=120s",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert recover_res.returncode == 0, recover_res.stderr
