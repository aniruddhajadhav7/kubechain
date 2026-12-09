"""Deterministic, finality-aware Redis caching for eligible EVM JSON-RPC methods."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from prometheus_client import Counter
from redis.exceptions import RedisError

from core.logging import get_logger
from gateway.metrics import CACHE_HITS_TOTAL, CACHE_MISSES_TOTAL
from gateway.telemetry import get_tracer

logger = get_logger("kubechain.gateway.cache")

CACHE_OPERATIONS_TOTAL = Counter(
    "kubechain_cache_operations_total",
    "Total Redis cache operations by outcome and method.",
    labelnames=["operation", "method"],
)

MUTABLE_BLOCK_TAGS = frozenset({"latest", "pending", "earliest", "safe", "finalized"})


@dataclass(frozen=True)
class CachePolicy:
    """Explicit caching rules for a JSON-RPC method."""

    cacheable: bool
    requires_finality: bool = False
    ttl_seconds: int = 300


def _normalize_value(val: Any) -> Any:
    """Recursively canonicalize parameters (lowercase normalized hex, sorted dict keys)."""
    if isinstance(val, str):
        lower = val.strip().lower()
        if lower.startswith("0x") and len(lower) > 2:
            # Normalize hex quantities (e.g. "0x01A" -> "0x1a") while preserving 20/32-byte hashes
            hex_body = lower[2:]
            if len(hex_body) < 40:
                try:
                    return hex(int(hex_body, 16))
                except ValueError:
                    return lower
        return lower
    if isinstance(val, list):
        return [_normalize_value(item) for item in val]
    if isinstance(val, dict):
        return {str(k): _normalize_value(v) for k, v in sorted(val.items())}
    return val


def canonicalize_params(params: list[Any] | dict[str, Any]) -> str:
    """Produce a deterministic JSON string representation of JSON-RPC params."""
    normalized = _normalize_value(params)
    return json.dumps(normalized, separators=(",", ":"), sort_keys=True)


def build_cache_key(chain_id: int, method: str, params: list[Any] | dict[str, Any]) -> str:
    """Build a chain-aware, canonicalized Redis cache key."""
    canonical = canonicalize_params(params)
    param_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"kubechain:cache:{chain_id}:{method}:{param_hash}"


def _parse_hex_block_number(value: Any) -> int | None:
    if not isinstance(value, str) or not value.startswith("0x"):
        return None
    try:
        return int(value, 16)
    except ValueError:
        return None


class RPCCache:
    """Fail-open Redis cache enforcing finality and immutability policies."""

    def __init__(
        self,
        redis_client: Any | None,
        chain_id: int,
        default_ttl_seconds: int = 300,
        finalized_ttl_seconds: int = 86400,
        finality_depth: int = 12,
        enabled: bool = True,
    ) -> None:
        self._redis = redis_client
        self._chain_id = chain_id
        self._finality_depth = finality_depth
        self._enabled = enabled
        self._policies: dict[str, CachePolicy] = {
            "eth_chainId": CachePolicy(
                cacheable=True, requires_finality=False, ttl_seconds=finalized_ttl_seconds
            ),
            "eth_getBlockByNumber": CachePolicy(
                cacheable=True, requires_finality=True, ttl_seconds=finalized_ttl_seconds
            ),
            "eth_getTransactionByHash": CachePolicy(
                cacheable=True, requires_finality=True, ttl_seconds=finalized_ttl_seconds
            ),
            "eth_getTransactionReceipt": CachePolicy(
                cacheable=True, requires_finality=True, ttl_seconds=finalized_ttl_seconds
            ),
            # Explicitly non-cacheable / mutable methods:
            "eth_blockNumber": CachePolicy(cacheable=False, ttl_seconds=default_ttl_seconds),
            "eth_getBalance": CachePolicy(cacheable=False, ttl_seconds=default_ttl_seconds),
            "eth_call": CachePolicy(cacheable=False, ttl_seconds=default_ttl_seconds),
            "eth_sendRawTransaction": CachePolicy(cacheable=False, ttl_seconds=0),
        }

    def is_request_cacheable(
        self,
        method: str,
        params: list[Any] | dict[str, Any],
        latest_block: int | None = None,
    ) -> bool:
        """Determine before forwarding whether a request may be served from cache."""
        if not self._enabled or self._redis is None:
            return False

        policy = self._policies.get(method)
        if policy is None or not policy.cacheable:
            return False

        if method == "eth_getBlockByNumber":
            if not isinstance(params, list) or not params:
                return False
            block_tag = str(params[0]).strip().lower()
            if block_tag in MUTABLE_BLOCK_TAGS:
                return False
            block_num = _parse_hex_block_number(block_tag)
            if block_num is None or latest_block is None:
                return False
            return block_num <= (latest_block - self._finality_depth)

        return True

    def is_response_cacheable(
        self,
        method: str,
        params: list[Any] | dict[str, Any],
        response: dict[str, Any],
        latest_block: int | None = None,
    ) -> bool:
        """Verify upstream response satisfies finality rules before storing in Redis."""
        if not self.is_request_cacheable(method, params, latest_block=latest_block):
            return False
        if "error" in response or response.get("result") is None:
            return False

        policy = self._policies[method]
        if not policy.requires_finality:
            return True

        result = response["result"]
        if method in ("eth_getTransactionByHash", "eth_getTransactionReceipt"):
            if not isinstance(result, dict) or latest_block is None:
                return False
            block_num = _parse_hex_block_number(result.get("blockNumber"))
            if block_num is None:
                return False
            return block_num <= (latest_block - self._finality_depth)

        if method == "eth_getBlockByNumber":
            if not isinstance(result, dict) or latest_block is None:
                return False
            block_num = _parse_hex_block_number(result.get("number"))
            if block_num is None:
                return False
            return block_num <= (latest_block - self._finality_depth)

        return False

    async def get(
        self,
        method: str,
        params: list[Any] | dict[str, Any],
        latest_block: int | None = None,
    ) -> Any | None:
        """Fetch cached JSON-RPC result if eligible; returns None on miss, bypass, or Redis error."""
        tracer = get_tracer("kubechain.gateway.cache")
        with tracer.start_as_current_span("gateway.cache.lookup") as span:
            span.set_attribute("rpc.method", method)
            if not self.is_request_cacheable(method, params, latest_block=latest_block):
                CACHE_OPERATIONS_TOTAL.labels(operation="bypass", method=method).inc()
                span.set_attribute("cache.outcome", "bypass")
                return None

            key = build_cache_key(self._chain_id, method, params)
            try:
                raw = await self._redis.get(key)
            except (RedisError, TimeoutError, ConnectionError, OSError) as exc:
                CACHE_OPERATIONS_TOTAL.labels(operation="error", method=method).inc()
                span.set_attribute("cache.outcome", "error")
                logger.warning("Redis cache GET failed; bypassing", extra={"error": str(exc)})
                return None

            if raw is None:
                CACHE_OPERATIONS_TOTAL.labels(operation="miss", method=method).inc()
                CACHE_MISSES_TOTAL.labels(method=method).inc()
                span.set_attribute("cache.outcome", "miss")
                return None

            CACHE_OPERATIONS_TOTAL.labels(operation="hit", method=method).inc()
            CACHE_HITS_TOTAL.labels(method=method).inc()
            span.set_attribute("cache.outcome", "hit")
            raw_str = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            return json.loads(raw_str)

    async def set(
        self,
        method: str,
        params: list[Any] | dict[str, Any],
        response: dict[str, Any],
        latest_block: int | None = None,
    ) -> bool:
        """Store eligible finalized result in Redis with configured TTL."""
        if not self.is_response_cacheable(method, params, response, latest_block=latest_block):
            return False

        tracer = get_tracer("kubechain.gateway.cache")
        with tracer.start_as_current_span("gateway.cache.store") as span:
            span.set_attribute("rpc.method", method)
            key = build_cache_key(self._chain_id, method, params)
            ttl = self._policies[method].ttl_seconds
            try:
                serialized = json.dumps(response["result"], separators=(",", ":"))
                await self._redis.setex(key, ttl, serialized)
                CACHE_OPERATIONS_TOTAL.labels(operation="store", method=method).inc()
                return True
            except (RedisError, TimeoutError, ConnectionError, OSError) as exc:
                CACHE_OPERATIONS_TOTAL.labels(operation="error", method=method).inc()
                logger.warning("Redis cache SETEX failed; continuing", extra={"error": str(exc)})
                return False

    async def invalidate_chain(self) -> int:
        """Invalidate all cached entries for this chain ID using non-blocking SCAN."""
        if self._redis is None:
            return 0
        pattern = f"kubechain:cache:{self._chain_id}:*"
        deleted = 0
        try:
            cursor = 0
            while True:
                cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=100)
                if keys:
                    deleted += int(await self._redis.delete(*keys))
                if cursor == 0:
                    break
        except (RedisError, TimeoutError, ConnectionError, OSError) as exc:
            CACHE_OPERATIONS_TOTAL.labels(operation="error", method="invalidate").inc()
            logger.warning("Redis cache invalidation failed", extra={"error": str(exc)})
        return deleted
