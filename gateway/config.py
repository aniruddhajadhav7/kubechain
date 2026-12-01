"""Gateway configuration settings."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.config import (
    AuthSettings,
    CacheSettings,
    ChainSettings,
    HealthSettings,
    ObservabilitySettings,
    RedisSettings,
    UpstreamSettings,
)
from node_manager.config import NodeManagerConfig


class DiscoveryMode(StrEnum):
    """Supported backend discovery strategies."""

    STATIC = "static"
    DNS = "dns"
    KUBERNETES = "kubernetes"


class GatewayRuntimeConfig(BaseSettings):
    """Extended runtime settings for the KubeChain RPC Gateway."""

    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8000, ge=1024, le=65535)
    debug: bool = Field(default=False)
    log_level: str = Field(default="INFO")
    discovery_mode: DiscoveryMode = Field(default=DiscoveryMode.STATIC)
    discovery_dns_host: str = Field(default="")
    discovery_dns_port: int = Field(default=8545, ge=1, le=65535)
    discovery_refresh_seconds: float = Field(default=15.0, gt=0)
    max_batch_size: int = Field(default=20, ge=1, le=100)
    allow_batch_requests: bool = Field(default=True)
    retry_backoff_base_seconds: float = Field(default=0.05, ge=0.0)


class GatewayConfig:
    """Aggregated configuration container for the RPC Gateway."""

    def __init__(
        self,
        runtime: GatewayRuntimeConfig | None = None,
        chain: ChainSettings | None = None,
        upstream: UpstreamSettings | None = None,
        health: HealthSettings | None = None,
        observability: ObservabilitySettings | None = None,
        node_manager: NodeManagerConfig | None = None,
        auth: AuthSettings | None = None,
        redis: RedisSettings | None = None,
        cache: CacheSettings | None = None,
    ) -> None:
        self.runtime = runtime or GatewayRuntimeConfig()
        self.chain = chain or ChainSettings()
        self.upstream = upstream or UpstreamSettings()
        self.health = health or HealthSettings()
        self.observability = observability or ObservabilitySettings()
        self.node_manager = node_manager or NodeManagerConfig()
        self.auth = auth or AuthSettings()
        self.redis = redis or RedisSettings()
        self.cache = cache or CacheSettings()
