from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from app.domain.exceptions import InvalidTransferAmountError

MAX_BIGINT_MINOR: int = (1 << 63) - 1  # 9,223,372,036,854,775,807
MIN_BIGINT_MINOR: int = -(1 << 63)  # -9,223,372,036,854,775,808

NormalSide = Literal["CREDIT", "DEBIT"]
ApiKeyScope = Literal["read_write", "admin"]
IdempotencyStatus = Literal["IN_PROGRESS", "COMPLETED"]
PaymentChainStatus = Literal["PENDING", "AUTHORIZED", "CAPTURED", "REVERSED", "FAILED"]
PaymentLegOp = Literal["DEBIT_HOLD", "CAPTURE", "REVERSE"]
PaymentChainAction = Literal["AUTHORIZE", "CAPTURE", "REVERSE"]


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


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """Pure domain representation of a tenant-scoped idempotency record."""

    id: UUID
    tenant_id: UUID
    key: str
    request_hash: str
    status: IdempotencyStatus
    response_status: int | None
    response_body: dict[str, Any] | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class JournalLineSpec:
    """Single-sided integer minor-unit journal line specification for posting."""

    account_id: UUID
    debit_minor: int
    credit_minor: int

    def __post_init__(self) -> None:
        if (
            isinstance(self.debit_minor, bool)
            or isinstance(self.credit_minor, bool)
            or not isinstance(self.debit_minor, int)
            or not isinstance(self.credit_minor, int)
        ):
            raise InvalidTransferAmountError("Journal line amounts must be integers, not booleans")
        if self.debit_minor > MAX_BIGINT_MINOR or self.credit_minor > MAX_BIGINT_MINOR:
            raise InvalidTransferAmountError(
                f"Journal line amount exceeds PostgreSQL BIGINT maximum ({MAX_BIGINT_MINOR})"
            )
        if not (
            (self.debit_minor > 0 and self.credit_minor == 0)
            or (self.credit_minor > 0 and self.debit_minor == 0)
        ):
            raise InvalidTransferAmountError("Journal line must have strictly one positive side")


@dataclass(frozen=True, slots=True)
class TransferResult:
    """Result of executing or replaying a direct transfer."""

    journal_entry_id: UUID
    status: Literal["POSTED"] = "POSTED"
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class PaymentLegInput:
    """Unpersisted input specification for a single payment-chain leg."""

    seq_no: int
    op: str
    source_account_id: UUID
    dest_account_id: UUID
    amount_minor: int


@dataclass(frozen=True, slots=True)
class PaymentLeg:
    """Pure domain representation of a persisted payment-chain leg."""

    id: UUID
    tenant_id: UUID
    chain_id: UUID
    currency: str
    seq_no: int
    op: PaymentLegOp
    leg_key: str
    source_account_id: UUID
    dest_account_id: UUID
    amount_minor: int
    status: PaymentChainStatus


@dataclass(frozen=True, slots=True)
class PaymentChain:
    """Pure domain representation of a 1-to-2-leg payment chain."""

    id: UUID
    tenant_id: UUID
    currency: str
    amount_minor: int
    status: PaymentChainStatus
    failure_reason: str | None
    created_at: datetime
    legs: tuple[PaymentLeg, ...]


@dataclass(frozen=True, slots=True)
class HoldAdjustment:
    """Aggregated hold delta for a single account (+ to reserve, - to release)."""

    account_id: UUID
    delta_minor: int


HoldAdjustmentOutcome = Literal["APPLIED", "INSUFFICIENT_FUNDS"]


@dataclass(frozen=True, slots=True)
class HoldAdjustmentResult:
    """Structured result returned by SECURITY DEFINER ledgerguard.adjust_account_holds(...)."""

    applied: bool
    outcome_code: HoldAdjustmentOutcome
    failed_account_id: UUID | None


@dataclass(frozen=True, slots=True)
class ReversalFeasibilityResult:
    """Structured pre-validation outcome for CAPTURED -> REVERSED compensating posting."""

    feasible: bool
    insufficient_account_id: UUID | None
    lines: tuple[JournalLineSpec, ...]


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
