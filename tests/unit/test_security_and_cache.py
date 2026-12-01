"""Comprehensive security, authentication, rate-limiting, and caching unit tests."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from core.config import (
    AuthSettings,
    CacheSettings,
    ChainSettings,
    HealthSettings,
    UpstreamSettings,
)
from gateway.app import create_app
from gateway.auth import APIKeyStore, hash_api_key
from gateway.backend_client import BackendClient
from gateway.cache import RPCCache, build_cache_key, canonicalize_params
from gateway.config import GatewayConfig, GatewayRuntimeConfig


class FakeAsyncRedis:
    """In-memory async Redis stub supporting GET, SETEX, SCAN, DELETE, HINCRBY, and Token Bucket EVAL."""

    def __init__(self) -> None:
        self.kv: dict[str, tuple[str, float | None]] = {}
        self.hashes: dict[str, dict[str, float]] = {}
        self.fail_with: Exception | None = None

    def _check_error(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    async def get(self, key: str) -> str | None:
        self._check_error()
        entry = self.kv.get(key)
        if entry is None:
            return None
        val, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            self.kv.pop(key, None)
            return None
        return val

    async def setex(self, key: str, ttl: int, value: str) -> bool:
        self._check_error()
        self.kv[key] = (value, time.monotonic() + ttl)
        return True

    async def scan(
        self, cursor: int = 0, match: str = "*", count: int = 100
    ) -> tuple[int, list[str]]:
        self._check_error()
        prefix = match.rstrip("*")
        matched = [k for k in self.kv if k.startswith(prefix)]
        return 0, matched

    async def delete(self, *keys: str) -> int:
        self._check_error()
        removed = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                removed += 1
        return removed

    async def hincrby(self, key: str, field: str, amount: int) -> int:
        self._check_error()
        bucket = self.hashes.setdefault(key, {})
        bucket[field] = bucket.get(field, 0) + amount
        return int(bucket[field])

    async def eval(self, script: str, numkeys: int, key: str, *args: str) -> list[str | int]:
        self._check_error()
        rate = float(args[0])
        capacity = float(args[1])
        cost = float(args[2])
        now = float(args[3])

        bucket = self.hashes.setdefault(key, {})
        if "tokens" not in bucket:
            tokens = capacity
            last_refill = now
        else:
            elapsed = max(0.0, now - bucket["last_refill"])
            tokens = min(capacity, bucket["tokens"] + elapsed * rate)
            last_refill = now

        if tokens >= cost:
            tokens -= cost
            bucket["tokens"] = tokens
            bucket["last_refill"] = last_refill
            return [1, str(tokens), "0"]
        deficit = cost - tokens
        retry_after = deficit / rate
        bucket["tokens"] = tokens
        bucket["last_refill"] = last_refill
        return [0, str(tokens), str(retry_after)]


def _build_gateway(
    redis_client: FakeAsyncRedis,
    key_store: APIKeyStore | None = None,
    auth_enabled: bool = True,
    rate_limit_enabled: bool = True,
    cache_enabled: bool = True,
    cu_per_sec: int = 100,
    burst: int = 100,
    fail_open: bool = True,
    finality_depth: int = 12,
    upstream_handler: Any = None,
) -> tuple[Any, list[dict[str, Any]]]:
    upstream_calls: list[dict[str, Any]] = []

    def default_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        upstream_calls.append(body)
        if upstream_handler is not None:
            return upstream_handler(body)
        method = body["method"]
        if method == "eth_chainId":
            result: Any = "0x7a69"
        elif method == "eth_blockNumber":
            result = "0x64"  # block 100
        elif method == "eth_getBlockByNumber":
            result = {"number": body["params"][0], "hash": "0xabc"}
        elif method == "eth_getTransactionReceipt":
            result = {"transactionHash": body["params"][0], "blockNumber": "0x32", "status": "0x1"}
        else:
            result = "0x1"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    client = BackendClient(transport=httpx.MockTransport(default_handler))
    cfg = GatewayConfig(
        runtime=GatewayRuntimeConfig(retry_backoff_base_seconds=0.0),
        chain=ChainSettings(id=31337),
        upstream=UpstreamSettings(backend_urls="http://node-0:8545", max_retries=0),
        health=HealthSettings(probe_timeout_seconds=1.0),
        auth=AuthSettings(
            auth_enabled=auth_enabled,
            rate_limit_enabled=rate_limit_enabled,
            rate_limit_compute_units_per_second=cu_per_sec,
            rate_limit_burst_capacity=burst,
            rate_limit_fail_open=fail_open,
        ),
        cache=CacheSettings(
            enabled=cache_enabled,
            default_ttl_seconds=60,
            finalized_ttl_seconds=3600,
            finality_depth=finality_depth,
        ),
    )
    app = create_app(
        config=cfg,
        backend_client=client,
        enable_background_probes=False,
        redis_client=redis_client,
        api_key_store=key_store,
    )
    return app, upstream_calls


async def test_authentication_missing_invalid_valid_and_no_secret_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify missing/invalid API keys return 401, valid keys pass, and secrets are never logged."""
    caplog.set_level(logging.DEBUG)
    redis = FakeAsyncRedis()
    store = APIKeyStore()
    secret_key = "kc_test_super_secret_do_not_log"
    store.add_plaintext_key(secret_key, key_id="tenant-alpha")

    app, _ = _build_gateway(redis, key_store=store, rate_limit_enabled=False, cache_enabled=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        # 1. Missing API key -> 401
        r_missing = await ac.post(
            "/v1/rpc", json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 1}
        )
        assert r_missing.status_code == 401
        assert r_missing.json()["error"]["code"] == -32003

        # 2. Invalid API key -> 401
        r_bad = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": "wrong-key-value"},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 2},
        )
        assert r_bad.status_code == 401

        # 3. Valid X-API-Key -> 200
        r_ok = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": secret_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 3},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["result"] == "0x7a69"

        # 4. Valid Authorization: Bearer -> 200
        r_bearer = await ac.post(
            "/v1/rpc",
            headers={"Authorization": f"Bearer {secret_key}"},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 4},
        )
        assert r_bearer.status_code == 200

    assert secret_key not in caplog.text
    assert "wrong-key-value" not in caplog.text


async def test_expired_and_rotated_api_keys() -> None:
    """Verify expired keys fail and zero-downtime key rotation revokes old keys."""
    redis = FakeAsyncRedis()
    store = APIKeyStore()
    old_key = "kc_old_key_123"
    new_key = "kc_new_key_456"
    expired_key = "kc_expired_key_789"

    store.add_plaintext_key(old_key, key_id="tenant-1")
    store.add_plaintext_key(expired_key, key_id="tenant-exp", expires_at=time.time() - 10.0)

    app, _ = _build_gateway(redis, key_store=store, rate_limit_enabled=False, cache_enabled=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        # Expired key rejected
        r_exp = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": expired_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 1},
        )
        assert r_exp.status_code == 401

        # Rotate tenant-1 key immediately (grace_period=0)
        store.rotate_key("tenant-1", hash_api_key(new_key), grace_period_seconds=0.0)

        r_old = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": old_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 2},
        )
        assert r_old.status_code == 401

        r_new = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": new_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 3},
        )
        assert r_new.status_code == 200


async def test_rate_limit_exhaustion_and_compute_unit_weights() -> None:
    """Verify Token Bucket exhaustion returns HTTP 429 and tracks CU weights per key."""
    redis = FakeAsyncRedis()
    store = APIKeyStore()
    api_key = "kc_quota_key"
    store.add_plaintext_key(api_key, key_id="tenant-quota")

    # Burst = 25 CU: eth_call (26 CU) fails immediately; eth_chainId (10 CU) succeeds twice then fails
    app, _ = _build_gateway(redis, key_store=store, cu_per_sec=1, burst=25, cache_enabled=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        r1 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 1},
        )
        assert r1.status_code == 200

        r2 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 2},
        )
        assert r2.status_code == 200

        # Remaining is ~5 CU, so another eth_chainId (10 CU) must return 429
        r3 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 3},
        )
        assert r3.status_code == 429
        assert "Retry-After" in r3.headers
        assert r3.json()["error"]["code"] == -32005

    # Verify per-key CU usage recorded under key_id (never raw api_key)
    assert redis.hashes["kubechain:usage:tenant-quota"]["eth_chainId"] == 20
    assert api_key not in str(redis.hashes)


async def test_redis_outage_graceful_handling() -> None:
    """Verify fail-open rate limiter and cache bypass allow traffic during Redis outage."""
    redis = FakeAsyncRedis()
    redis.fail_with = RedisConnectionError("Redis connection refused")
    store = APIKeyStore()
    api_key = "kc_resilient_key"
    store.add_plaintext_key(api_key, key_id="tenant-res")

    app, calls = _build_gateway(redis, key_store=store, fail_open=True)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        resp = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 1},
        )
        assert resp.status_code == 200
        assert resp.json()["result"] == "0x7a69"
        assert len(calls) == 1

    # Verify fail-closed mode returns 503 when Redis is down
    app_closed, _ = _build_gateway(redis, key_store=store, fail_open=False)
    async with (
        app_closed.router.lifespan_context(app_closed),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_closed), base_url="http://test"
        ) as ac_closed,
    ):
        resp_closed = await ac_closed.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 2},
        )
        assert resp_closed.status_code == 503


async def test_cache_hit_miss_expiration_and_finality_policies() -> None:
    """Verify cache hit/miss, TTL expiration, canonical keys, and finality gating."""
    redis = FakeAsyncRedis()
    store = APIKeyStore()
    api_key = "kc_cache_key"
    store.add_plaintext_key(api_key, key_id="tenant-cache")

    app, calls = _build_gateway(redis, key_store=store, rate_limit_enabled=False, finality_depth=12)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        # Simulate HealthMonitor observing block 100 (0x64)
        rec = app.state.gateway.health_monitor.get_all_states()[0]
        rec.block_height = 100

        # 1. eth_chainId: MISS then HIT
        r1 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 1},
        )
        assert r1.status_code == 200
        assert r1.headers["X-Cache"] == "MISS"
        assert len(calls) == 1

        r2 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 2},
        )
        assert r2.status_code == 200
        assert r2.headers["X-Cache"] == "HIT"
        assert len(calls) == 1  # Not forwarded upstream

        # 2. Simulate TTL expiration -> next request is a MISS again
        key = build_cache_key(31337, "eth_chainId", [])
        val, _ = redis.kv[key]
        redis.kv[key] = (val, time.monotonic() - 1.0)

        r3 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "eth_chainId", "id": 3},
        )
        assert r3.headers["X-Cache"] == "MISS"
        assert len(calls) == 2

        # 3. Mutable "latest" block MUST NEVER be cached
        for req_id in (10, 11):
            rl = await ac.post(
                "/v1/rpc",
                headers={"X-API-Key": api_key},
                json={
                    "jsonrpc": "2.0",
                    "method": "eth_getBlockByNumber",
                    "params": ["latest", False],
                    "id": req_id,
                },
            )
            assert rl.headers["X-Cache"] == "MISS"
        assert len(calls) == 4

        # 4. Unfinalized block (block 95 when head=100, finality_depth=12) MUST NOT be cached
        for req_id in (12, 13):
            ru = await ac.post(
                "/v1/rpc",
                headers={"X-API-Key": api_key},
                json={
                    "jsonrpc": "2.0",
                    "method": "eth_getBlockByNumber",
                    "params": ["0x5f", False],
                    "id": req_id,
                },
            )
            assert ru.headers["X-Cache"] == "MISS"
        assert len(calls) == 6

        # 5. Finalized block (block 16 == 0x10 <= 100 - 12) IS cached and canonicalized
        rf1 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={
                "jsonrpc": "2.0",
                "method": "eth_getBlockByNumber",
                "params": ["0x010", False],
                "id": 14,
            },
        )
        assert rf1.headers["X-Cache"] == "MISS"
        rf2 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={
                "jsonrpc": "2.0",
                "method": "eth_getBlockByNumber",
                "params": ["0x10", False],
                "id": 15,
            },
        )
        assert rf2.headers["X-Cache"] == "HIT"
        assert len(calls) == 7

        # 6. Transaction receipt at finalized block (0x32 == 50 <= 88) IS cached
        rt1 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={
                "jsonrpc": "2.0",
                "method": "eth_getTransactionReceipt",
                "params": ["0x" + "ab" * 32],
                "id": 16,
            },
        )
        assert rt1.headers["X-Cache"] == "MISS"
        rt2 = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={
                "jsonrpc": "2.0",
                "method": "eth_getTransactionReceipt",
                "params": ["0x" + "AB" * 32],
                "id": 17,
            },
        )
        assert rt2.headers["X-Cache"] == "HIT"
        assert len(calls) == 8


async def test_invalid_params_and_admin_method_rejection_with_auth() -> None:
    """Verify invalid JSON-RPC params and administrative RPC methods are rejected."""
    redis = FakeAsyncRedis()
    store = APIKeyStore()
    api_key = "kc_admin_test_key"
    store.add_plaintext_key(api_key, key_id="tenant-sec")

    app, calls = _build_gateway(redis, key_store=store)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac,
    ):
        # Invalid params type (string instead of list/dict) -> 400, -32600
        r_bad_params = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={
                "jsonrpc": "2.0",
                "method": "eth_getBalance",
                "params": "not-a-list",
                "id": 1,
            },
        )
        assert r_bad_params.status_code == 400
        assert r_bad_params.json()["error"]["code"] == -32600

        # Administrative method rejection -> 403, -32601
        r_admin = await ac.post(
            "/v1/rpc",
            headers={"X-API-Key": api_key},
            json={"jsonrpc": "2.0", "method": "admin_nodeInfo", "id": 2},
        )
        assert r_admin.status_code == 403
        assert r_admin.json()["error"]["code"] == -32601
        assert len(calls) == 0


def test_canonicalization_and_cache_invalidation() -> None:
    """Verify canonicalize_params produces identical keys for equivalent hex/dict params."""
    assert canonicalize_params(["0x001A", {"b": 2, "a": 1}]) == '["0x1a",{"a":1,"b":2}]'
    k1 = build_cache_key(1, "eth_getBlockByNumber", ["0x010", False])
    k2 = build_cache_key(1, "eth_getBlockByNumber", ["0x10", False])
    k3 = build_cache_key(137, "eth_getBlockByNumber", ["0x10", False])
    assert k1 == k2
    assert k1 != k3  # Chain-aware isolation

    # Verify RPCCache requires latest_block for receipt finality
    cache = RPCCache(redis_client=FakeAsyncRedis(), chain_id=31337, finality_depth=12)
    receipt_resp = {"jsonrpc": "2.0", "id": 1, "result": {"blockNumber": "0x5"}}
    assert (
        cache.is_response_cacheable(
            "eth_getTransactionReceipt", ["0x123"], receipt_resp, latest_block=None
        )
        is False
    )
    assert (
        cache.is_response_cacheable(
            "eth_getTransactionReceipt", ["0x123"], receipt_resp, latest_block=50
        )
        is True
    )
