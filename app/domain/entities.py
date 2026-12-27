from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

NormalSide = Literal["CREDIT", "DEBIT"]
ApiKeyScope = Literal["read_write", "admin"]


@dataclass(frozen=True, slots=True)
class Tenant:
    """Pure domain representation of a LedgerGuard tenant."""

    id: UUID
    name: str
    webhook_url: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ApiKey:
    """Pure domain representation of a scoped machine API key."""

    id: UUID
    tenant_id: UUID
    key_prefix: str
    key_hash: str
    scope: ApiKeyScope
    revoked_at: datetime | None
    created_at: datetime

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None


@dataclass(frozen=True, slots=True)
class Account:
    """Pure domain representation of a tenant-scoped ledger account."""

    id: UUID
    tenant_id: UUID
    currency: str
    normal_side: NormalSide
    name: str
    balance_minor: int
    held_minor: int
    allow_overdraft: bool
    created_at: datetime

    @property
    def available_minor(self) -> int:
        return self.balance_minor - self.held_minor


@dataclass(frozen=True, slots=True)
class StatementEntry:
    """Pure domain representation of a posted journal line on an account statement."""

    line_id: UUID
    entry_id: UUID
    posted_at: datetime
    reference_type: str
    reference_id: UUID
    currency: str
    debit_minor: int
    credit_minor: int


def compute_normal_balance(
    *,
    normal_side: NormalSide,
    total_credits: int,
    total_debits: int,
) -> int:
    """Compute account balance according to its normal accounting side."""
    if normal_side == "CREDIT":
        return total_credits - total_debits
    return total_debits - total_credits
