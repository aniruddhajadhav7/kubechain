"""Redis-backed Token Bucket rate limiter with Compute Unit (CU) metering."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from prometheus_client import Counter
from redis.exceptions import RedisError

from core.logging import get_logger
from gateway.auth import APIKeyRecord
from gateway.exceptions import BackendUnavailableError, RateLimitError
from gateway.metrics import RATE_LIMITED_REQUESTS_TOTAL
from gateway.telemetry import get_tracer

logger = get_logger("kubechain.gateway.rate_limiter")

DEFAULT_METHOD_COMPUTE_UNITS: dict[str, int] = {
    "eth_chainId": 10,
    "eth_blockNumber": 10,
    "eth_getBalance": 20,
    "eth_getBlockByNumber": 30,
    "eth_getTransactionByHash": 20,
    "eth_getTransactionReceipt": 20,
    "eth_call": 26,
    "eth_sendRawTransaction": 100,
}

COMPUTE_UNITS_TOTAL = Counter(
    "kubechain_gateway_compute_units_total",
    "Total Compute Units consumed by authenticated RPC requests.",
    labelnames=["method", "chain_id"],
)

RATE_LIMITED_TOTAL = Counter(
    "kubechain_gateway_rate_limited_total",
    "Total RPC requests rejected due to rate limit exhaustion.",
    labelnames=["method", "reason"],
)

RATELIMIT_REDIS_ERRORS_TOTAL = Counter(
    "kubechain_gateway_ratelimit_redis_errors_total",
    "Total Redis errors encountered by the rate limiter.",
)

# Atomic Token Bucket Lua script:
# KEYS[1] = bucket hash key
# ARGV[1] = refill_rate (CU/sec)
# ARGV[2] = burst_capacity (max CU)
# ARGV[3] = cost (CU for this request)
# ARGV[4] = current_timestamp (float seconds)
# Returns {allowed (1|0), remaining_tokens, retry_after_seconds}
TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local now = tonumber(ARGV[4])

local data = redis.call("HMGET", key, "tokens", "last_refill")
local tokens = tonumber(data[1])
local last_refill = tonumber(data[2])

if tokens == nil then
    tokens = capacity
    last_refill = now
else
    local elapsed = math.max(0, now - last_refill)
    tokens = math.min(capacity, tokens + (elapsed * rate))
    last_refill = now
end

if tokens >= cost then
    tokens = tokens - cost
    redis.call("HSET", key, "tokens", tokens, "last_refill", last_refill)
    redis.call("EXPIRE", key, math.ceil(capacity / rate) + 60)
    return {1, tostring(tokens), "0"}
else
    local deficit = cost - tokens
    local retry_after = deficit / rate
    redis.call("HSET", key, "tokens", tokens, "last_refill", last_refill)
    redis.call("EXPIRE", key, math.ceil(capacity / rate) + 60)
    return {0, tostring(tokens), tostring(retry_after)}
end
"""


@dataclass(frozen=True)
class RateLimitResult:
    """Outcome of a Compute Unit rate-limit check."""

    allowed: bool
    remaining_cu: float
    limit_cu: int
    retry_after_seconds: float
    bypassed_on_error: bool = False


class ComputeUnitRateLimiter:
    """Enforces per-key Compute Unit and method-specific quotas using Redis Token Bucket."""

    def __init__(
        self,
        redis_client: Any | None,
        default_cu_per_second: int = 100,
        default_burst_capacity: int = 200,
        method_weights: dict[str, int] | None = None,
        method_rps_limits: dict[str, int] | None = None,
        fail_open: bool = True,
        enabled: bool = True,
        chain_id: int = 31337,
    ) -> None:
        self._redis = redis_client
        self._default_rps = default_cu_per_second
        self._default_burst = default_burst_capacity
        self._weights = method_weights or dict(DEFAULT_METHOD_COMPUTE_UNITS)
        self._method_limits = method_rps_limits or {}
        self._fail_open = fail_open
        self._enabled = enabled
        self._chain_id = chain_id

    def get_method_weight(self, method: str) -> int:
        """Return Compute Unit weight for an RPC method."""
        return self._weights.get(method, 10)

    async def check_and_consume(
        self,
        key_record: APIKeyRecord,
        method: str,
        now: float | None = None,
    ) -> RateLimitResult:
        """Check token bucket quota and record Compute Unit metering."""
        weight = self.get_method_weight(method)
        rps = key_record.rate_limit_rps or self._default_rps
        burst = key_record.burst_capacity or self._default_burst
        tracer = get_tracer("kubechain.gateway.rate_limiter")

        with tracer.start_as_current_span("gateway.rate_limit") as span:
            span.set_attribute("rpc.method", method)
            span.set_attribute("ratelimit.cu_weight", weight)

            if not self._enabled:
                COMPUTE_UNITS_TOTAL.labels(method=method, chain_id=str(self._chain_id)).inc(weight)
                span.set_attribute("ratelimit.allowed", True)
                return RateLimitResult(
                    allowed=True, remaining_cu=float(burst), limit_cu=burst, retry_after_seconds=0.0
                )

            if self._redis is None:
                return self._handle_redis_failure(method, burst, "Redis client not configured")

            current_ts = now if now is not None else time.time()
            bucket_key = f"kubechain:ratelimit:cu:{key_record.key_id}"

            try:
                raw_res = await self._redis.eval(
                    TOKEN_BUCKET_LUA,
                    1,
                    bucket_key,
                    str(rps),
                    str(burst),
                    str(weight),
                    str(current_ts),
                )
                allowed = int(raw_res[0]) == 1
                remaining = float(raw_res[1])
                retry_after = float(raw_res[2])

                if not allowed:
                    RATE_LIMITED_TOTAL.labels(method=method, reason="cu_quota_exceeded").inc()
                    RATE_LIMITED_REQUESTS_TOTAL.labels(
                        method=method, reason="cu_quota_exceeded"
                    ).inc()
                    span.set_attribute("ratelimit.allowed", False)
                    raise RateLimitError(
                        message=f"Compute Unit rate limit exceeded for method '{method}'.",
                        retry_after=max(0.1, math.ceil(retry_after * 10) / 10),
                        details={"method": method, "compute_units": weight},
                    )

                # Optional method-specific RPS cap (e.g. stricter cap on eth_sendRawTransaction)
                if method in self._method_limits:
                    method_cap = self._method_limits[method]
                    method_key = f"kubechain:ratelimit:method:{key_record.key_id}:{method}"
                    m_res = await self._redis.eval(
                        TOKEN_BUCKET_LUA,
                        1,
                        method_key,
                        str(method_cap),
                        str(method_cap),
                        "1",
                        str(current_ts),
                    )
                    if int(m_res[0]) != 1:
                        RATE_LIMITED_TOTAL.labels(
                            method=method, reason="method_limit_exceeded"
                        ).inc()
                        RATE_LIMITED_REQUESTS_TOTAL.labels(
                            method=method, reason="method_limit_exceeded"
                        ).inc()
                        span.set_attribute("ratelimit.allowed", False)
                        raise RateLimitError(
                            message=f"Method-specific rate limit exceeded for '{method}'.",
                            retry_after=max(0.1, float(m_res[2])),
                            details={"method": method},
                        )

                # Track per-key CU consumption in Redis using key_id (never the raw key)
                usage_key = f"kubechain:usage:{key_record.key_id}"
                await self._redis.hincrby(usage_key, method, weight)
                COMPUTE_UNITS_TOTAL.labels(method=method, chain_id=str(self._chain_id)).inc(weight)
                span.set_attribute("ratelimit.allowed", True)

                return RateLimitResult(
                    allowed=True,
                    remaining_cu=remaining,
                    limit_cu=burst,
                    retry_after_seconds=0.0,
                )

            except RateLimitError:
                raise
            except (RedisError, TimeoutError, ConnectionError, OSError) as exc:
                return self._handle_redis_failure(method, burst, str(exc))

    def _handle_redis_failure(self, method: str, burst: int, error_msg: str) -> RateLimitResult:
        """Apply documented fail-open or fail-closed fallback policy on Redis outages."""
        RATELIMIT_REDIS_ERRORS_TOTAL.inc()
        logger.warning(
            "Redis rate limiter unavailable; applying fallback policy",
            extra={"fail_open": self._fail_open, "method": method, "error": error_msg},
        )
        if self._fail_open:
            return RateLimitResult(
                allowed=True,
                remaining_cu=float(burst),
                limit_cu=burst,
                retry_after_seconds=0.0,
                bypassed_on_error=True,
            )
        raise BackendUnavailableError(
            "Rate limiting service temporarily unavailable (fail-closed policy)."
        )
