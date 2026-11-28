"""Pydantic models mirroring the BlockchainNode (infra.kubechain.io/v1alpha1) CRD schema."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class ChainEcosystem(StrEnum):
    """Supported EVM-compatible blockchain ecosystems."""

    ETHEREUM = "ethereum"
    POLYGON = "polygon"
    ARBITRUM = "arbitrum"
    LOCAL_ANVIL = "local-anvil"


class BlockchainClient(StrEnum):
    """Supported EVM execution client implementations."""

    ANVIL = "anvil"
    GETH = "geth"
    BESU = "besu"
    NETHERMIND = "nethermind"


class ImagePullPolicy(StrEnum):
    """Kubernetes container image pull policies."""

    ALWAYS = "Always"
    IF_NOT_PRESENT = "IfNotPresent"
    NEVER = "Never"


class NodePhase(StrEnum):
    """Lifecycle phase of a BlockchainNode resource."""

    PENDING = "Pending"
    CREATING = "Creating"
    RUNNING = "Running"
    DEGRADED = "Degraded"
    FAILED = "Failed"
    TERMINATING = "Terminating"


class BlockchainNodeImage(BaseModel):
    """Container image specification."""

    repository: str = Field(default="ghcr.io/foundry-rs/foundry", min_length=1)
    tag: str = Field(default="latest", min_length=1)
    pullPolicy: ImagePullPolicy = Field(default=ImagePullPolicy.IF_NOT_PRESENT)


class StorageConfig(BaseModel):
    """Persistent storage configuration for node state."""

    enabled: bool = Field(default=True)
    storageClassName: str | None = Field(default=None)
    size: str = Field(default="10Gi", pattern=r"^[0-9]+(Mi|Gi|Ti)$")


class ResourceRequirements(BaseModel):
    """CPU and memory specification."""

    cpu: str = Field(default="100m", min_length=1)
    memory: str = Field(default="128Mi", min_length=1)


class BlockchainNodeResources(BaseModel):
    """Kubernetes container resource requests and limits."""

    requests: ResourceRequirements = Field(
        default_factory=lambda: ResourceRequirements(cpu="100m", memory="128Mi")
    )
    limits: ResourceRequirements = Field(
        default_factory=lambda: ResourceRequirements(cpu="500m", memory="512Mi")
    )


class HealthCheckConfig(BaseModel):
    """Blockchain-specific health probe thresholds."""

    intervalSeconds: int = Field(default=10, ge=1, le=300)
    timeoutSeconds: int = Field(default=3, ge=1, le=60)
    maxBlockLag: int = Field(default=10, ge=0)


class BlockchainNodeSpec(BaseModel):
    """Validated desired specification for a BlockchainNode Custom Resource."""

    chain: ChainEcosystem
    network: str = Field(min_length=1, max_length=64)
    client: BlockchainClient
    replicas: int = Field(default=1, ge=1, le=32)
    image: BlockchainNodeImage = Field(default_factory=BlockchainNodeImage)
    rpcPort: int = Field(default=8545, ge=1024, le=65535)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    resources: BlockchainNodeResources = Field(default_factory=BlockchainNodeResources)
    healthCheck: HealthCheckConfig = Field(default_factory=HealthCheckConfig)

    @property
    def chain_id(self) -> int:
        """Return default EVM chain ID for the configured chain/network."""
        if self.client == BlockchainClient.ANVIL or self.chain == ChainEcosystem.LOCAL_ANVIL:
            return 31337
        network_lower = self.network.lower()
        if network_lower == "mainnet":
            if self.chain == ChainEcosystem.POLYGON:
                return 137
            if self.chain == ChainEcosystem.ARBITRUM:
                return 42161
            return 1
        if network_lower == "sepolia":
            return 11155111
        return 31337


class BlockchainNodeCondition(BaseModel):
    """Standard Kubernetes status condition."""

    type: str
    status: str = Field(pattern=r"^(True|False|Unknown)$")
    lastTransitionTime: str
    reason: str
    message: str


class BlockchainNodeStatus(BaseModel):
    """Observed status of a BlockchainNode Custom Resource."""

    phase: NodePhase = Field(default=NodePhase.PENDING)
    observedGeneration: int = Field(default=0)
    replicas: int = Field(default=0)
    readyReplicas: int = Field(default=0)
    healthyReplicas: int = Field(default=0)
    currentBlockHeight: int | None = Field(default=None)
    lastReconcileTime: str | None = Field(default=None)
    message: str | None = Field(default=None)
    conditions: list[BlockchainNodeCondition] = Field(default_factory=list)
