from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.domain.entities import (
    Account,
    ApiKey,
    ApiKeyScope,
    HoldAdjustment,
    HoldAdjustmentResult,
    IdempotencyRecord,
    JournalLineSpec,
    NormalSide,
    PaymentChain,
    PaymentChainStatus,
    PaymentLeg,
    StatementEntry,
    Tenant,
)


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


class AccountRepositoryPort(Protocol):
    """Tenant-scoped repository port for accounts and posted statement queries."""

    async def create(
        self,
        *,
        account_id: UUID,
        tenant_id: UUID,
        name: str,
        currency: str,
        normal_side: NormalSide,
        allow_overdraft: bool,
    ) -> Account: ...

    async def get_by_id(self, *, tenant_id: UUID, account_id: UUID) -> Account | None: ...

    async def lock_accounts_by_ids(
        self,
        *,
        tenant_id: UUID,
        account_ids: Sequence[UUID],
    ) -> list[Account]: ...

    async def adjust_holds(
        self,
        *,
        tenant_id: UUID,
        currency: str,
        adjustments: Sequence[HoldAdjustment],
    ) -> HoldAdjustmentResult: ...

    async def list_posted_statement_lines(
        self,
        *,
        tenant_id: UUID,
        account_id: UUID,
        limit: int,
        cursor_posted_at: datetime | None,
        cursor_line_id: UUID | None,
    ) -> list[StatementEntry]: ...

    async def compute_posted_totals(
        self,
        *,
        tenant_id: UUID,
        account_id: UUID,
    ) -> tuple[int, int]: ...


class IdempotencyRepositoryPort(Protocol):
    """Tenant-scoped repository port for single-transaction idempotency records."""

    async def acquire(
        self,
        *,
        record_id: UUID,
        tenant_id: UUID,
        key: str,
        request_hash: str,
    ) -> bool: ...

    async def get_by_key(
        self,
        *,
        tenant_id: UUID,
        key: str,
    ) -> IdempotencyRecord | None: ...

    async def complete(
        self,
        *,
        tenant_id: UUID,
        key: str,
        response_status: int,
        response_body: dict[str, Any],
    ) -> None: ...


class LedgerRepositoryPort(Protocol):
    """Repository port wrapping SECURITY DEFINER ledgerguard.post_journal(...)."""

    async def post_journal(
        self,
        *,
        tenant_id: UUID,
        currency: str,
        reference_type: str,
        reference_id: UUID,
        lines: Sequence[JournalLineSpec],
        external_reference: str | None = None,
        outbox_event_type: str | None = None,
        outbox_payload: dict[str, Any] | None = None,
    ) -> UUID: ...


class PaymentChainRepositoryPort(Protocol):
    """Tenant-scoped repository port for payment chains and payment legs."""

    async def create_chain(
        self,
        *,
        chain_id: UUID,
        tenant_id: UUID,
        currency: str,
        amount_minor: int,
        legs: Sequence[PaymentLeg],
    ) -> PaymentChain: ...

    async def get_by_id_for_update(
        self,
        *,
        tenant_id: UUID,
        chain_id: UUID,
    ) -> PaymentChain | None: ...

    async def update_status(
        self,
        *,
        tenant_id: UUID,
        chain_id: UUID,
        status: PaymentChainStatus,
        failure_reason: str | None = None,
    ) -> PaymentChain: ...

    async def get_capture_journal_entry_id(
        self,
        *,
        tenant_id: UUID,
        chain_id: UUID,
    ) -> UUID | None: ...


class UnitOfWorkPort(Protocol):
    """Abstract transactional boundary implemented by infrastructure adapters."""

    tenants: TenantRepositoryPort
    api_keys: ApiKeyRepositoryPort
    accounts: AccountRepositoryPort
    idempotency: IdempotencyRepositoryPort
    ledger: LedgerRepositoryPort
    payment_chains: PaymentChainRepositoryPort

    async def __aenter__(self) -> UnitOfWorkPort: ...

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None: ...

    async def begin_repeatable_read_readonly(self) -> None: ...

    async def set_local_lock_timeout(self, timeout_ms: int) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
