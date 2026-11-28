"""Unit tests for BlockchainNode CRD schema, Pydantic models, and Kubernetes resource builders."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from api.v1alpha1.models import BlockchainClient, BlockchainNodeSpec, ChainEcosystem
from kubechain_operator.resources import (
    MANAGED_BY_VALUE,
    build_configmap,
    build_headless_service,
    build_network_policy,
    build_pdb,
    build_rpc_service,
    build_statefulset,
    is_owned_by,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_crd_yaml_schema_validity() -> None:
    """Verify the BlockchainNode CRD YAML manifest structure and OpenAPI validation."""
    crd_path = REPO_ROOT / "deploy" / "crds" / "blockchainnode-crd.yaml"
    assert crd_path.is_file()

    crd = yaml.safe_load(crd_path.read_text(encoding="utf-8"))
    assert crd["apiVersion"] == "apiextensions.k8s.io/v1"
    assert crd["kind"] == "CustomResourceDefinition"
    assert crd["metadata"]["name"] == "blockchainnodes.infra.kubechain.io"
    assert crd["spec"]["group"] == "infra.kubechain.io"
    assert crd["spec"]["names"]["kind"] == "BlockchainNode"
    assert crd["spec"]["scope"] == "Namespaced"

    version = crd["spec"]["versions"][0]
    assert version["name"] == "v1alpha1"
    assert "status" in version["subresources"]
    assert "scale" in version["subresources"]

    spec_props = version["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]
    for field in [
        "chain",
        "network",
        "client",
        "replicas",
        "image",
        "rpcPort",
        "storage",
        "resources",
        "healthCheck",
    ]:
        assert field in spec_props, f"Missing CRD spec field: {field}"


def test_pydantic_spec_validation_and_defaults() -> None:
    """Verify BlockchainNodeSpec defaults and strict validation constraints."""
    spec = BlockchainNodeSpec(
        chain=ChainEcosystem.LOCAL_ANVIL,
        network="anvil-dev",
        client=BlockchainClient.ANVIL,
    )
    assert spec.replicas == 1
    assert spec.rpcPort == 8545
    assert spec.chain_id == 31337
    assert spec.storage.enabled is True
    assert spec.storage.size == "10Gi"

    with pytest.raises(ValidationError):
        BlockchainNodeSpec.model_validate(
            {
                "chain": "local-anvil",
                "network": "anvil-dev",
                "client": "anvil",
                "replicas": 0,
            }
        )

    with pytest.raises(ValidationError):
        BlockchainNodeSpec.model_validate(
            {
                "chain": "unknown-chain",
                "network": "anvil-dev",
                "client": "anvil",
            }
        )

    with pytest.raises(ValidationError):
        BlockchainNodeSpec.model_validate(
            {
                "chain": "local-anvil",
                "network": "anvil-dev",
                "client": "anvil",
                "storage": {"size": "invalid-size"},
            }
        )


def test_resource_builders_deterministic_output() -> None:
    """Verify all resource builders produce deterministic names, labels, and OwnerReferences."""
    spec = BlockchainNodeSpec(
        chain=ChainEcosystem.LOCAL_ANVIL,
        network="anvil-dev",
        client=BlockchainClient.ANVIL,
        replicas=2,
        rpcPort=8545,
    )
    cr_name = "anvil-cluster"
    namespace = "kubechain-nodes"
    cr_uid = "uid-1234-5678"

    cm = build_configmap(cr_name, namespace, cr_uid, spec)
    headless = build_headless_service(cr_name, namespace, cr_uid, spec)
    rpc_svc = build_rpc_service(cr_name, namespace, cr_uid, spec)
    pdb = build_pdb(cr_name, namespace, cr_uid, spec)
    netpol = build_network_policy(cr_name, namespace, cr_uid, spec)
    sts = build_statefulset(cr_name, namespace, cr_uid, spec)

    assert cm["metadata"]["name"] == "anvil-cluster-config"
    assert headless["metadata"]["name"] == "anvil-cluster-internal"
    assert headless["spec"]["clusterIP"] == "None"
    assert rpc_svc["metadata"]["name"] == "anvil-cluster-rpc"
    assert rpc_svc["spec"]["type"] == "ClusterIP"
    assert pdb["metadata"]["name"] == "anvil-cluster-pdb"
    assert pdb["spec"]["maxUnavailable"] == 1
    assert netpol["metadata"]["name"] == "anvil-cluster-netpol"
    assert sts["metadata"]["name"] == "anvil-cluster-sts"
    assert sts["spec"]["replicas"] == 2
    assert sts["spec"]["serviceName"] == "anvil-cluster-internal"

    for resource in [cm, headless, rpc_svc, pdb, netpol, sts]:
        labels = resource["metadata"]["labels"]
        assert labels["app.kubernetes.io/managed-by"] == MANAGED_BY_VALUE
        assert labels["infra.kubechain.io/cr-name"] == cr_name
        assert is_owned_by(resource, cr_uid) is True
        assert is_owned_by(resource, "wrong-uid") is False


def test_statefulset_storage_toggle_and_probes() -> None:
    """Verify StatefulSet volumeClaimTemplates vs emptyDir and Anvil cast probes."""
    spec_with_pvc = BlockchainNodeSpec(
        chain=ChainEcosystem.LOCAL_ANVIL,
        network="anvil-dev",
        client=BlockchainClient.ANVIL,
    )
    sts_pvc = build_statefulset("node-a", "default", "uid-a", spec_with_pvc)
    assert "volumeClaimTemplates" in sts_pvc["spec"]
    container = sts_pvc["spec"]["template"]["spec"]["containers"][0]
    assert "--state" in container["args"]
    assert container["readinessProbe"]["exec"]["command"][0] == "cast"
    assert container["securityContext"]["readOnlyRootFilesystem"] is True

    spec_ephemeral = BlockchainNodeSpec.model_validate(
        {
            "chain": "local-anvil",
            "network": "anvil-dev",
            "client": "anvil",
            "storage": {"enabled": False},
        }
    )
    sts_eph = build_statefulset("node-b", "default", "uid-b", spec_ephemeral)
    assert "volumeClaimTemplates" not in sts_eph["spec"]
    volume_names = [v["name"] for v in sts_eph["spec"]["template"]["spec"]["volumes"]]
    assert "data" in volume_names
