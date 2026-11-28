"""StatefulSet builder for BlockchainNode workloads."""

from __future__ import annotations

from typing import Any

from api.v1alpha1.models import BlockchainClient, BlockchainNodeSpec
from kubechain_operator.resources.common import (
    build_owner_reference,
    headless_service_name,
    pod_selector_labels,
    standard_labels,
    statefulset_name,
)


def _build_container_command_and_args(
    spec: BlockchainNodeSpec,
) -> tuple[list[str], list[str]]:
    """Return deterministic command and args tailored to the configured client."""
    if spec.client == BlockchainClient.ANVIL:
        args = [
            "--host",
            "0.0.0.0",
            "--port",
            str(spec.rpcPort),
            "--chain-id",
            str(spec.chain_id),
            "--mnemonic",
            "test test test test test test test test test test test junk",
            "--accounts",
            "10",
            "--balance",
            "10000",
            "--block-time",
            "2",
        ]
        if spec.storage.enabled:
            args.extend(["--state", "/data/anvil-state.json", "--state-interval", "10"])
        return ["anvil"], args

    # Future execution clients (geth, besu, nethermind)
    return [spec.client.value], [
        "--http",
        "--http.addr",
        "0.0.0.0",
        "--http.port",
        str(spec.rpcPort),
        "--datadir",
        "/data",
    ]


def _build_probes(spec: BlockchainNodeSpec) -> dict[str, Any]:
    """Build blockchain-aware startup, readiness, and liveness probes."""
    if spec.client == BlockchainClient.ANVIL:
        rpc_url = f"http://127.0.0.1:{spec.rpcPort}"
        return {
            "startupProbe": {
                "exec": {"command": ["cast", "chain-id", "--rpc-url", rpc_url]},
                "initialDelaySeconds": 2,
                "periodSeconds": 3,
                "timeoutSeconds": spec.healthCheck.timeoutSeconds,
                "failureThreshold": 10,
            },
            "readinessProbe": {
                "exec": {"command": ["cast", "block-number", "--rpc-url", rpc_url]},
                "initialDelaySeconds": 3,
                "periodSeconds": spec.healthCheck.intervalSeconds,
                "timeoutSeconds": spec.healthCheck.timeoutSeconds,
                "failureThreshold": 3,
            },
            "livenessProbe": {
                "exec": {"command": ["cast", "chain-id", "--rpc-url", rpc_url]},
                "initialDelaySeconds": 10,
                "periodSeconds": max(spec.healthCheck.intervalSeconds, 15),
                "timeoutSeconds": spec.healthCheck.timeoutSeconds,
                "failureThreshold": 3,
            },
        }

    return {
        "readinessProbe": {
            "tcpSocket": {"port": spec.rpcPort},
            "initialDelaySeconds": 5,
            "periodSeconds": spec.healthCheck.intervalSeconds,
            "timeoutSeconds": spec.healthCheck.timeoutSeconds,
            "failureThreshold": 3,
        },
        "livenessProbe": {
            "tcpSocket": {"port": spec.rpcPort},
            "initialDelaySeconds": 15,
            "periodSeconds": max(spec.healthCheck.intervalSeconds, 15),
            "timeoutSeconds": spec.healthCheck.timeoutSeconds,
            "failureThreshold": 3,
        },
    }


def build_statefulset(
    cr_name: str,
    namespace: str,
    cr_uid: str,
    spec: BlockchainNodeSpec,
) -> dict[str, Any]:
    """Build a Kubernetes apps/v1 StatefulSet for a BlockchainNode resource."""
    labels = standard_labels(cr_name, spec)
    selector_labels = pod_selector_labels(cr_name)
    command, args = _build_container_command_and_args(spec)
    probes = _build_probes(spec)

    volume_mounts: list[dict[str, Any]] = [
        {"name": "tmp-dir", "mountPath": "/tmp"},
        {"name": "data", "mountPath": "/data"},
    ]
    volumes: list[dict[str, Any]] = [{"name": "tmp-dir", "emptyDir": {}}]
    volume_claim_templates: list[dict[str, Any]] = []

    if spec.storage.enabled:
        pvc_spec: dict[str, Any] = {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": spec.storage.size}},
        }
        if spec.storage.storageClassName:
            pvc_spec["storageClassName"] = spec.storage.storageClassName

        volume_claim_templates.append(
            {
                "metadata": {
                    "name": "data",
                    "labels": labels,
                },
                "spec": pvc_spec,
            }
        )
    else:
        volumes.append({"name": "data", "emptyDir": {}})

    container: dict[str, Any] = {
        "name": spec.client.value,
        "image": f"{spec.image.repository}:{spec.image.tag}",
        "imagePullPolicy": spec.image.pullPolicy.value,
        "command": command,
        "args": args,
        "ports": [
            {
                "name": "json-rpc",
                "containerPort": spec.rpcPort,
                "protocol": "TCP",
            }
        ],
        "resources": {
            "requests": {
                "cpu": spec.resources.requests.cpu,
                "memory": spec.resources.requests.memory,
            },
            "limits": {
                "cpu": spec.resources.limits.cpu,
                "memory": spec.resources.limits.memory,
            },
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": volume_mounts,
        **probes,
    }

    sts_spec: dict[str, Any] = {
        "serviceName": headless_service_name(cr_name),
        "replicas": spec.replicas,
        "selector": {"matchLabels": selector_labels},
        "template": {
            "metadata": {"labels": labels},
            "spec": {
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": 1000,
                    "runAsGroup": 1000,
                    "fsGroup": 1000,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "containers": [container],
                "volumes": volumes,
            },
        },
    }

    if volume_claim_templates:
        sts_spec["volumeClaimTemplates"] = volume_claim_templates

    return {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "metadata": {
            "name": statefulset_name(cr_name),
            "namespace": namespace,
            "labels": labels,
            "ownerReferences": [build_owner_reference(cr_name, cr_uid)],
        },
        "spec": sts_spec,
    }
