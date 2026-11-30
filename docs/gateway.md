# KubeChain JSON-RPC Gateway (Phase 3)

The KubeChain Gateway (`gateway/`) is an asynchronous JSON-RPC 2.0 proxy built with **FastAPI** and **HTTPX**. It operates strictly as the Data Plane with zero Kubernetes API write privileges.

---

## 1. Architecture & Request Pipeline

```
Client -> FastAPI App -> Schema & Method Validation -> Health-Filtered Round-Robin Selector -> HTTPX Backend Client -> EVM Node
```

### Core Modules
- [gateway/app.py](../gateway/app.py): FastAPI application, lifespan management, `/v1/rpc`, `/`, `/healthz`, `/readyz`, and `/metrics`.
- [gateway/schemas.py](../gateway/schemas.py): JSON-RPC 2.0 validation, supported method allowlist, privileged method blocklist, and retry classification.
- [gateway/router.py](../gateway/router.py): Discovery strategies (`StaticBackendDiscovery`, `DNSBackendDiscovery`), `RoundRobinSelector`, and `RPCRouter` retry engine.
- [gateway/backend_client.py](../gateway/backend_client.py): Pooled `httpx.AsyncClient` with configurable timeouts and HTTP/JSON-RPC error checking.
- [gateway/health.py](../gateway/health.py): Active health probe engine (`eth_chainId`, `eth_blockNumber`, `eth_syncing`, block lag, and latency).
- [gateway/exceptions.py](../gateway/exceptions.py): Domain exceptions mapped to HTTP status codes and JSON-RPC 2.0 error frames.
- [gateway/config.py](../gateway/config.py): Runtime configuration via `pydantic-settings`.

---

## 2. Supported vs. Unsupported RPC Methods

### Supported Methods (Allowlist)
| Method | Idempotent | Automatic Retries | Purpose |
| :--- | :--- | :--- | :--- |
| `eth_chainId` | Yes | Up to `UPSTREAM_MAX_RETRIES` | Returns EVM chain ID |
| `eth_blockNumber` | Yes | Up to `UPSTREAM_MAX_RETRIES` | Returns latest block number |
| `eth_getBalance` | Yes | Up to `UPSTREAM_MAX_RETRIES` | Returns account balance |
| `eth_getBlockByNumber` | Yes | Up to `UPSTREAM_MAX_RETRIES` | Returns block metadata/transactions |
| `eth_getTransactionByHash` | Yes | Up to `UPSTREAM_MAX_RETRIES` | Returns transaction details |
| `eth_getTransactionReceipt` | Yes | Up to `UPSTREAM_MAX_RETRIES` | Returns transaction execution receipt |
| `eth_call` | Yes | Up to `UPSTREAM_MAX_RETRIES` | Executes read-only EVM call |
| `eth_sendRawTransaction` | **No** | **0 (Never retried)** | Submits signed raw transaction |

> **Transaction Safety Invariant**: `eth_sendRawTransaction` is **never** retried automatically on timeout or ambiguous upstream errors to prevent duplicate submissions or nonce collisions.

### Blocked & Unsupported Methods
- **Blocked Privileged Prefixes** (HTTP `403`, JSON-RPC `-32601`): `admin_*`, `personal_*`, `miner_*`, `debug_*`, `anvil_*`, `hardhat_*`, `evm_*`, `engine_*`.
- **Any Unlisted Method** (HTTP `400`, JSON-RPC `-32601`): Rejected without forwarding upstream.

---

## 3. HTTP Status & JSON-RPC Error Mapping

| Condition | HTTP Status | JSON-RPC Code |
| :--- | :--- | :--- |
| Valid response or upstream JSON-RPC error (e.g. revert) | `200 OK` | Upstream payload preserved |
| Malformed JSON body | `400 Bad Request` | `-32700` (Parse error) |
| Invalid JSON-RPC 2.0 schema / Empty or oversized batch | `400 Bad Request` | `-32600` (Invalid Request) |
| Unsupported method | `400 Bad Request` | `-32601` (Method not found) |
| Blocked administrative/debug method | `403 Forbidden` | `-32601` (Method not found) |
| Upstream HTTP 5xx / invalid upstream JSON | `502 Bad Gateway` | `-32002` |
| No healthy backends or connection failure | `503 Service Unavailable` | `-32002` |
| Upstream timeout | `504 Gateway Timeout` | `-32001` |

---

## 4. Endpoints

- `POST /v1/rpc` and `POST /`: Single and batch JSON-RPC 2.0 endpoint.
- `GET /healthz`: Liveness probe (`200 {"status": "alive"}`).
- `GET /readyz`: Readiness probe (`200` if `healthy_backends >= 1`, `503` otherwise).
- `GET /metrics`: Prometheus exposition endpoint (`kubechain_gateway_requests_total`, `kubechain_gateway_request_duration_seconds`, `kubechain_gateway_retries_total`, `kubechain_backend_health_status`, `kubechain_backend_block_height`).
