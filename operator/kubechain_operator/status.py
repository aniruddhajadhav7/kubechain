"""Status computation and Kubernetes condition builders for BlockchainNode."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from api.v1alpha1.models import (
    BlockchainNodeCondition,
    BlockchainNodeSpec,
    BlockchainNodeStatus,
    NodePhase,
)


def compute_node_status(
    spec: BlockchainNodeSpec,
    observed_generation: int,
    sts_status: dict[str, Any] | None,
    error_message: str | None = None,
) -> dict[str, Any]:
    """Compute BlockchainNode .status payload from live StatefulSet status and errors."""
    now = datetime.now(UTC).isoformat()

    if error_message:
        status = BlockchainNodeStatus(
            phase=NodePhase.DEGRADED,
            observedGeneration=observed_generation,
            replicas=spec.replicas,
            readyReplicas=0,
            healthyReplicas=0,
            lastReconcileTime=now,
            message=error_message,
            conditions=[
                BlockchainNodeCondition(
                    type="Ready",
                    status="False",
                    lastTransitionTime=now,
                    reason="ReconciliationError",
                    message=error_message,
                ),
                BlockchainNodeCondition(
                    type="Degraded",
                    status="True",
                    lastTransitionTime=now,
                    reason="ReconciliationError",
                    message=error_message,
                ),
            ],
        )
        return status.model_dump(mode="json")

    current_replicas = int((sts_status or {}).get("replicas") or 0)
    ready_replicas = int((sts_status or {}).get("readyReplicas") or 0)

    if ready_replicas >= spec.replicas and current_replicas >= spec.replicas:
        phase = NodePhase.RUNNING
        ready_status = "True"
        reason = "AllReplicasReady"
        msg = f"All {ready_replicas}/{spec.replicas} node replicas are ready."
        degraded_status = "False"
    elif current_replicas == 0:
        phase = NodePhase.CREATING
        ready_status = "False"
        reason = "StatefulSetCreating"
        msg = f"Provisioning StatefulSet pods (0/{spec.replicas} ready)."
        degraded_status = "False"
    else:
        phase = NodePhase.CREATING if ready_replicas < spec.replicas else NodePhase.DEGRADED
        ready_status = "False"
        reason = "ReplicasPending"
        msg = f"Waiting for node replicas ({ready_replicas}/{spec.replicas} ready)."
        degraded_status = "False"

    status = BlockchainNodeStatus(
        phase=phase,
        observedGeneration=observed_generation,
        replicas=current_replicas,
        readyReplicas=ready_replicas,
        healthyReplicas=ready_replicas,
        lastReconcileTime=now,
        message=msg,
        conditions=[
            BlockchainNodeCondition(
                type="Ready",
                status=ready_status,
                lastTransitionTime=now,
                reason=reason,
                message=msg,
            ),
            BlockchainNodeCondition(
                type="Degraded",
                status=degraded_status,
                lastTransitionTime=now,
                reason=reason,
                message=msg,
            ),
        ],
    )
    return status.model_dump(mode="json")
