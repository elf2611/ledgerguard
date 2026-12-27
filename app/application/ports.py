from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.domain.entities import ApiKey, ApiKeyScope, Tenant


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    remaining_tokens: int
    retry_after_seconds: int


class RateLimiterPort(Protocol):
    """Abstract per-tenant rate limiter port."""

    async def check_and_consume(self, *, tenant_id: UUID) -> RateLimitDecision: ...


class KeyUsageCounterPort(Protocol):
    """Abstract atomic invocation counter port for encryption keys."""

    async def reserve_invocation(self, *, kid: str) -> int: ...


class SecretCipherPort(Protocol):
    """Abstract AEAD cipher port for tenant webhook secrets."""

    async def encrypt_secret(self, *, tenant_id: UUID, plaintext: str) -> tuple[str, str]: ...


class WebhookGatewayPort(Protocol):
    """Abstract SSRF-safe outbound HTTP webhook delivery port."""

    async def deliver(
        self,
        *,
        url: str,
        payload_bytes: bytes,
        headers: dict[str, str],
    ) -> int: ...


class TenantRepositoryPort(Protocol):
    """Tenant-scoped repository port for tenant lookups and row locking."""

    async def get_by_id(self, *, tenant_id: UUID) -> Tenant | None: ...

    async def lock_tenant(self, *, tenant_id: UUID) -> bool: ...


class ApiKeyRepositoryPort(Protocol):
    """Repository port for API-key lookup, creation, and revocation."""

    async def find_active_by_prefix(self, *, key_prefix: str) -> list[ApiKey]: ...

    async def create(
        self,
        *,
        key_id: UUID,
        tenant_id: UUID,
        key_prefix: str,
        key_hash: str,
        scope: ApiKeyScope,
    ) -> ApiKey: ...

    async def get_by_id(self, *, tenant_id: UUID, key_id: UUID) -> ApiKey | None: ...

    async def count_active_admin_keys(self, *, tenant_id: UUID) -> int: ...

    async def revoke(self, *, tenant_id: UUID, key_id: UUID) -> ApiKey | None: ...


class UnitOfWorkPort(Protocol):
    """Abstract transactional boundary implemented by infrastructure adapters."""

    tenants: TenantRepositoryPort
    api_keys: ApiKeyRepositoryPort

    async def __aenter__(self) -> UnitOfWorkPort: ...

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
