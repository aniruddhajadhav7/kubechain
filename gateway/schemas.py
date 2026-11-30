"""JSON-RPC 2.0 schemas, method allowlist/blocklist, and retry classification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


@dataclass(frozen=True)
class RPCMethodPolicy:
    """Execution policy for a supported JSON-RPC method."""

    name: str
    idempotent: bool
    retriable: bool
    description: str


# Explicitly supported EVM JSON-RPC methods from the master specification.
SUPPORTED_METHODS: dict[str, RPCMethodPolicy] = {
    "eth_chainId": RPCMethodPolicy(
        name="eth_chainId",
        idempotent=True,
        retriable=True,
        description="Returns the current EVM chain ID.",
    ),
    "eth_blockNumber": RPCMethodPolicy(
        name="eth_blockNumber",
        idempotent=True,
        retriable=True,
        description="Returns the number of the most recent block.",
    ),
    "eth_getBalance": RPCMethodPolicy(
        name="eth_getBalance",
        idempotent=True,
        retriable=True,
        description="Returns the balance of the account at the given address.",
    ),
    "eth_getBlockByNumber": RPCMethodPolicy(
        name="eth_getBlockByNumber",
        idempotent=True,
        retriable=True,
        description="Returns information about a block by block number.",
    ),
    "eth_getTransactionByHash": RPCMethodPolicy(
        name="eth_getTransactionByHash",
        idempotent=True,
        retriable=True,
        description="Returns transaction details by transaction hash.",
    ),
    "eth_getTransactionReceipt": RPCMethodPolicy(
        name="eth_getTransactionReceipt",
        idempotent=True,
        retriable=True,
        description="Returns the receipt of a transaction by transaction hash.",
    ),
    "eth_call": RPCMethodPolicy(
        name="eth_call",
        idempotent=True,
        retriable=True,
        description="Executes a new message call immediately without creating a transaction.",
    ),
    "eth_sendRawTransaction": RPCMethodPolicy(
        name="eth_sendRawTransaction",
        idempotent=False,
        retriable=False,
        description="Submits a pre-signed raw transaction; never retried automatically.",
    ),
}

# Administrative / privileged prefixes that must never be exposed publicly.
BLOCKED_METHOD_PREFIXES: tuple[str, ...] = (
    "admin_",
    "personal_",
    "miner_",
    "debug_",
    "anvil_",
    "hardhat_",
    "evm_",
    "engine_",
)


def is_method_blocked(method: str) -> bool:
    """Return True if the method belongs to a privileged/blocked namespace."""
    return method.startswith(BLOCKED_METHOD_PREFIXES)


def get_method_policy(method: str) -> RPCMethodPolicy | None:
    """Return the execution policy for a supported method, or None if unsupported."""
    return SUPPORTED_METHODS.get(method)


class JSONRPCRequest(BaseModel):
    """Validated JSON-RPC 2.0 request object."""

    model_config = ConfigDict(extra="forbid")

    jsonrpc: Literal["2.0"]
    method: str = Field(min_length=1, max_length=128)
    params: list[Any] | dict[str, Any] = Field(default_factory=list)
    id: int | str | None = None

    @field_validator("id")
    @classmethod
    def reject_bool_id(cls, v: int | str | None) -> int | str | None:
        # In Python, isinstance(True, int) is True; JSON-RPC 2.0 forbids boolean IDs.
        if isinstance(v, bool):
            raise ValueError("JSON-RPC id must be a string, integer, or null, not boolean")
        return v


class JSONRPCErrorObject(BaseModel):
    """Standard JSON-RPC 2.0 error object."""

    code: int
    message: str
    data: Any = None


class JSONRPCResponse(BaseModel):
    """Standard JSON-RPC 2.0 response object."""

    jsonrpc: Literal["2.0"] = "2.0"
    id: int | str | None = None
    result: Any = None
    error: JSONRPCErrorObject | None = None
