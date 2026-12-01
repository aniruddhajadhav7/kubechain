"""Hashed API key authentication and key-rotation management for KubeChain Gateway."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Mapping
from dataclasses import dataclass

from prometheus_client import Counter

from core.logging import get_logger
from gateway.exceptions import AuthenticationError

logger = get_logger("kubechain.gateway.auth")

AUTH_ATTEMPTS_TOTAL = Counter(
    "kubechain_gateway_auth_attempts_total",
    "Total API key authentication attempts by outcome.",
    labelnames=["result"],
)


def hash_api_key(raw_key: str) -> str:
    """Compute SHA-256 hex digest of an API key. Never store or log raw keys."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


@dataclass
class APIKeyRecord:
    """Metadata and quota overrides associated with a hashed API key."""

    key_id: str
    key_hash: str
    expires_at: float | None = None
    revoked: bool = False
    rate_limit_rps: int | None = None
    burst_capacity: int | None = None

    def is_active(self, now: float | None = None) -> bool:
        if self.revoked:
            return False
        if self.expires_at is not None:
            current = now if now is not None else time.time()
            if current >= self.expires_at:
                return False
        return True


class APIKeyStore:
    """In-memory hashed API key registry supporting zero-downtime key rotation."""

    def __init__(self) -> None:
        self._records_by_hash: dict[str, APIKeyRecord] = {}

    def add_record(self, record: APIKeyRecord) -> None:
        """Register an APIKeyRecord (hash must be 64-char hex SHA-256)."""
        self._records_by_hash[record.key_hash.lower()] = record

    def add_plaintext_key(
        self,
        raw_key: str,
        key_id: str | None = None,
        expires_at: float | None = None,
        rate_limit_rps: int | None = None,
        burst_capacity: int | None = None,
    ) -> APIKeyRecord:
        """Hash a plaintext key immediately and discard the plaintext secret."""
        digest = hash_api_key(raw_key)
        resolved_id = key_id or f"key_{digest[:8]}"
        record = APIKeyRecord(
            key_id=resolved_id,
            key_hash=digest,
            expires_at=expires_at,
            rate_limit_rps=rate_limit_rps,
            burst_capacity=burst_capacity,
        )
        self.add_record(record)
        return record

    def load_from_config(
        self,
        raw_keys: list[str] | None = None,
        hashed_entries: list[str] | None = None,
    ) -> None:
        """Load keys from environment configuration without storing plaintext secrets."""
        for idx, raw in enumerate(raw_keys or []):
            if raw:
                self.add_plaintext_key(raw, key_id=f"env_key_{idx}")

        for idx, entry in enumerate(hashed_entries or []):
            if not entry:
                continue
            if ":" in entry:
                key_id, key_hash = entry.split(":", 1)
            else:
                key_hash = entry
                key_id = f"hash_key_{idx}"
            clean_hash = key_hash.strip().lower()
            if len(clean_hash) == 64:
                self.add_record(APIKeyRecord(key_id=key_id.strip(), key_hash=clean_hash))

    def rotate_key(
        self,
        old_key_id: str,
        new_key_hash: str,
        grace_period_seconds: float = 0.0,
        new_key_id: str | None = None,
    ) -> APIKeyRecord:
        """Register a new key hash and revoke/expire the old key after optional grace period."""
        now = time.time()
        old_record = next(
            (r for r in self._records_by_hash.values() if r.key_id == old_key_id), None
        )
        if old_record is not None:
            if grace_period_seconds > 0:
                old_record.expires_at = now + grace_period_seconds
            else:
                old_record.revoked = True

        clean_hash = new_key_hash.strip().lower()
        new_record = APIKeyRecord(
            key_id=new_key_id or f"{old_key_id}_rotated",
            key_hash=clean_hash,
            rate_limit_rps=old_record.rate_limit_rps if old_record else None,
            burst_capacity=old_record.burst_capacity if old_record else None,
        )
        self.add_record(new_record)
        return new_record

    def revoke_key(self, key_id: str) -> bool:
        """Immediately revoke all records matching `key_id`."""
        revoked_any = False
        for record in self._records_by_hash.values():
            if record.key_id == key_id:
                record.revoked = True
                revoked_any = True
        return revoked_any

    def authenticate(self, raw_key: str, now: float | None = None) -> APIKeyRecord | None:
        """Verify raw API key using constant-time digest comparison."""
        candidate_hash = hash_api_key(raw_key)
        for stored_hash, record in self._records_by_hash.items():
            if hmac.compare_digest(candidate_hash, stored_hash):
                if record.is_active(now=now):
                    return record
                return None
        return None


def extract_api_key(headers: Mapping[str, str]) -> str | None:
    """Extract API key from X-API-Key or Authorization: Bearer headers (case-insensitive)."""
    lowered = {k.lower(): v for k, v in headers.items()}
    api_key = lowered.get("x-api-key")
    if api_key and api_key.strip():
        return api_key.strip()

    auth_header = lowered.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    return None


class APIKeyAuthenticator:
    """Validates incoming HTTP request credentials against an APIKeyStore."""

    def __init__(self, store: APIKeyStore, enabled: bool = True) -> None:
        self._store = store
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    def verify_headers(self, headers: Mapping[str, str]) -> APIKeyRecord:
        """Authenticate request headers or raise AuthenticationError without leaking secrets."""
        if not self._enabled:
            return APIKeyRecord(key_id="anonymous", key_hash="")

        raw_key = extract_api_key(headers)
        if not raw_key:
            AUTH_ATTEMPTS_TOTAL.labels(result="missing").inc()
            raise AuthenticationError("Missing API key credential.")

        record = self._store.authenticate(raw_key)
        if record is None:
            AUTH_ATTEMPTS_TOTAL.labels(result="invalid").inc()
            logger.warning("Rejected invalid, revoked, or expired API key")
            raise AuthenticationError("Invalid or expired API key.")

        AUTH_ATTEMPTS_TOTAL.labels(result="success").inc()
        return record
