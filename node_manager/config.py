"""Configuration settings for the KubeChain node_manager subsystem."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from node_manager.models import ClientType


class NodeManagerConfig(BaseSettings):
    """Settings governing node discovery, health probing, and recovery."""

    model_config = SettingsConfigDict(env_prefix="NODE_MANAGER_", env_file=".env", extra="ignore")

    probe_interval_seconds: float = Field(default=5.0, gt=0)
    probe_timeout_seconds: float = Field(default=2.0, gt=0)
    degraded_latency_ms: float = Field(default=1500.0, gt=0)
    max_block_lag: int = Field(default=5, ge=0)
    stale_state_ttl_seconds: float = Field(default=30.0, gt=0)
    recovery_threshold: int = Field(default=1, ge=1)
    failure_threshold: int = Field(default=2, ge=1)
    default_client_type: ClientType = Field(default=ClientType.ANVIL)

    # Kubernetes EndpointSlice discovery settings
    k8s_namespace: str = Field(default="kubechain-nodes")
    k8s_label_selector: str = Field(default="app.kubernetes.io/managed-by=kubechain-operator")
    k8s_rpc_port: int = Field(default=8545, ge=1, le=65535)
    k8s_watch_reconnect_seconds: float = Field(default=2.0, gt=0)
