"""Gateway-specific exceptions with HTTP status and JSON-RPC error mapping."""

from __future__ import annotations

from typing import Any

from core.exceptions import JSONRPCError, KubeChainError


class GatewayError(KubeChainError):
    """Base exception for all gateway-layer errors."""

    http_status: int = 500
    rpc_code: int = JSONRPCError.INTERNAL_ERROR

    def to_jsonrpc_error(self, rpc_id: int | str | None = None) -> dict[str, Any]:
        """Convert this exception into a standard JSON-RPC 2.0 error response."""
        return JSONRPCError(
            code=self.rpc_code,
            message=self.message,
            data=self.details or None,
            rpc_id=rpc_id,
        ).to_dict()


class UnsupportedMethodError(GatewayError):
    """Raised when an RPC method is blocked or not supported by the gateway."""

    http_status = 400
    rpc_code = JSONRPCError.METHOD_NOT_FOUND


class BlockedMethodError(UnsupportedMethodError):
    """Raised when an administrative or debug RPC method is explicitly blocked."""

    http_status = 403
    rpc_code = JSONRPCError.METHOD_NOT_FOUND


class BatchLimitExceededError(GatewayError):
    """Raised when a JSON-RPC batch request exceeds the configured maximum size."""

    http_status = 400
    rpc_code = JSONRPCError.INVALID_REQUEST


class BackendUnavailableError(GatewayError):
    """Raised when no healthy backend can serve the request or connection fails."""

    http_status = 503
    rpc_code = JSONRPCError.SERVER_ERROR_BACKEND_UNAVAILABLE


class BackendTimeoutError(GatewayError):
    """Raised when an upstream backend times out."""

    http_status = 504
    rpc_code = JSONRPCError.SERVER_ERROR_TIMEOUT


class UpstreamHTTPError(GatewayError):
    """Raised when an upstream backend returns a non-200 HTTP status or invalid JSON."""

    http_status = 502
    rpc_code = JSONRPCError.SERVER_ERROR_BACKEND_UNAVAILABLE


class AuthenticationError(GatewayError):
    """Raised when API key authentication fails (missing, invalid, revoked, or expired)."""

    http_status = 401
    rpc_code = -32003


class RateLimitError(GatewayError):
    """Raised when a client exceeds Compute Unit or method-specific rate limits."""

    http_status = 429
    rpc_code = -32005

    def __init__(
        self,
        message: str = "Rate limit exceeded",
        retry_after: float = 1.0,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.retry_after = retry_after
