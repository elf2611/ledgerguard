from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from app.domain.entities import (
    MAX_BIGINT_MINOR,
    MIN_BIGINT_MINOR,
    Account,
    HoldAdjustment,
    JournalLineSpec,
    PaymentChainAction,
    PaymentChainStatus,
    PaymentLeg,
    PaymentLegInput,
    PaymentLegOp,
    ReversalFeasibilityResult,
)
from app.domain.exceptions import (
    CurrencyMismatchError,
    IncompatibleNormalSideError,
    InvalidPaymentChainError,
    InvalidStateTransitionError,
    InvalidTransferAmountError,
    ResourceNotFoundError,
    SameAccountTransferError,
)
from app.domain.transfers import validate_transfer_amount

PAYMENT_CHAIN_CREATE_ROUTE: str = "/v1/payment-chains"
PAYMENT_CHAIN_AUTHORIZE_ROUTE: str = "/v1/payment-chains/{id}/authorize"
PAYMENT_CHAIN_CAPTURE_ROUTE: str = "/v1/payment-chains/{id}/capture"
PAYMENT_CHAIN_REVERSE_ROUTE: str = "/v1/payment-chains/{id}/reverse"

PAYMENT_CHAIN_CAPTURED_EVENT_TYPE: str = "payment_chain.captured"
PAYMENT_CHAIN_REVERSED_EVENT_TYPE: str = "payment_chain.reversed"
PAYMENT_CHAIN_EVENT_SCHEMA_VERSION: int = 1
INSUFFICIENT_FUNDS_FAILURE_REASON: str = "INSUFFICIENT_FUNDS"

ALLOWED_CREATION_LEG_OP: PaymentLegOp = "DEBIT_HOLD"
_VALID_LEG_OPS: frozenset[str] = frozenset({"DEBIT_HOLD", "CAPTURE", "REVERSE"})


def _validate_currency_code(currency: str) -> str:
    if (
        not isinstance(currency, str)
        or len(currency) != 3
        or not currency.isascii()
        or not currency.isalpha()
        or not currency.isupper()
    ):
        raise InvalidPaymentChainError("Currency must be a 3-letter uppercase ISO code")
    return currency


def _validate_and_order_legs[LegT: (PaymentLegInput, PaymentLeg)](
    legs: Sequence[LegT],
) -> tuple[LegT, ...]:
    if len(legs) < 1 or len(legs) > 2:
        raise InvalidPaymentChainError("Payment chain must contain between 1 and 2 legs")

    seq_numbers: list[int] = []
    for leg in legs:
        if isinstance(leg.seq_no, bool) or not isinstance(leg.seq_no, int):
            raise InvalidPaymentChainError("Leg seq_no must be an integer (1 or 2)")
        seq_numbers.append(leg.seq_no)

    expected = list(range(1, len(legs) + 1))
    if sorted(seq_numbers) != expected:
        raise InvalidPaymentChainError(
            f"Leg seq_no values must be contiguous starting at 1 (expected {expected})"
        )

    return tuple(sorted(legs, key=lambda item: item.seq_no))


def _resolve_leg_accounts(
    *,
    source_account_id: UUID,
    dest_account_id: UUID,
    accounts_by_id: Mapping[UUID, Account],
    currency: str,
) -> tuple[Account, Account]:
    if source_account_id == dest_account_id:
        raise SameAccountTransferError("Leg source and destination accounts must be distinct")

    source = accounts_by_id.get(source_account_id)
    dest = accounts_by_id.get(dest_account_id)
    if source is None or dest is None:
        raise ResourceNotFoundError("Referenced leg account not found")

    if source.tenant_id != dest.tenant_id:
        raise InvalidPaymentChainError("Leg accounts must belong to the same tenant")

    if source.currency != currency or dest.currency != currency:
        raise CurrencyMismatchError(
            f"Account currencies ({source.currency}, {dest.currency}) "
            f"must match payment chain currency ({currency})"
        )

    if source.normal_side != dest.normal_side:
        raise IncompatibleNormalSideError(
            f"Payment leg requires matching normal_side "
            f"(got {source.normal_side} -> {dest.normal_side})"
        )

    return source, dest


def _aggregate_line_totals(
    lines: Sequence[JournalLineSpec],
) -> tuple[dict[UUID, int], dict[UUID, int]]:
    debits_by_account: dict[UUID, int] = {}
    credits_by_account: dict[UUID, int] = {}
    for line in lines:
        debits_by_account[line.account_id] = (
            debits_by_account.get(line.account_id, 0) + line.debit_minor
        )
        credits_by_account[line.account_id] = (
            credits_by_account.get(line.account_id, 0) + line.credit_minor
        )
    return debits_by_account, credits_by_account


def _compute_resulting_balance(
    *,
    account: Account,
    total_debits: int,
    total_credits: int,
) -> int:
    if account.normal_side == "CREDIT":
        return account.balance_minor + total_credits - total_debits
    return account.balance_minor + total_debits - total_credits


def build_leg_key(*, chain_id: UUID, seq_no: int, op: PaymentLegOp) -> str:
    """Build deterministic leg key '<chain_id>:<seq_no>:<op>'."""
    if isinstance(seq_no, bool) or not isinstance(seq_no, int) or seq_no not in (1, 2):
        raise InvalidPaymentChainError("Leg seq_no must be 1 or 2")
    if op not in _VALID_LEG_OPS:
        raise InvalidPaymentChainError(f"Unsupported leg op: {op!r}")
    return f"{chain_id}:{seq_no}:{op}"


def validate_chain_creation(
    *,
    currency: str,
    legs: Sequence[PaymentLegInput],
    accounts_by_id: Mapping[UUID, Account],
) -> int:
    """Validate 1..2 legs, DEBIT_HOLD op, accounts, currency, normal_side, and BIGINT sum.

    Returns the aggregated chain amount_minor = SUM(leg.amount_minor).
    """
    valid_currency = _validate_currency_code(currency)
    ordered_legs = _validate_and_order_legs(legs)

    total_amount = 0
    chain_tenant_id: UUID | None = None
    for leg in ordered_legs:
        if leg.op != ALLOWED_CREATION_LEG_OP:
            raise InvalidPaymentChainError(
                f"Only {ALLOWED_CREATION_LEG_OP!r} is allowed on payment chain creation"
            )
        leg_amount = validate_transfer_amount(leg.amount_minor)
        source, _dest = _resolve_leg_accounts(
            source_account_id=leg.source_account_id,
            dest_account_id=leg.dest_account_id,
            accounts_by_id=accounts_by_id,
            currency=valid_currency,
        )
        if chain_tenant_id is None:
            chain_tenant_id = source.tenant_id
        elif source.tenant_id != chain_tenant_id:
            raise InvalidPaymentChainError(
                "All accounts in a payment chain must belong to the same tenant"
            )
        total_amount += leg_amount

    if total_amount > MAX_BIGINT_MINOR:
        raise InvalidTransferAmountError(
            f"Aggregated chain amount exceeds PostgreSQL BIGINT maximum ({MAX_BIGINT_MINOR})"
        )
    return total_amount


def resolve_transition_target(
    *,
    current_status: PaymentChainStatus,
    action: PaymentChainAction,
    authorize_succeeded: bool = True,
) -> PaymentChainStatus:
    """Resolve the next payment-chain state or raise InvalidStateTransitionError."""
    if current_status == "PENDING" and action == "AUTHORIZE":
        return "AUTHORIZED" if authorize_succeeded else "FAILED"
    if current_status == "AUTHORIZED" and action == "CAPTURE":
        return "CAPTURED"
    if current_status == "AUTHORIZED" and action == "REVERSE":
        return "REVERSED"
    if current_status == "CAPTURED" and action == "REVERSE":
        return "REVERSED"

    raise InvalidStateTransitionError(
        f"Cannot execute {action} on payment chain in state {current_status}"
    )


def build_hold_adjustments(
    *,
    legs: Sequence[PaymentLeg],
    release: bool = False,
) -> tuple[HoldAdjustment, ...]:
    """Aggregate per-source hold deltas sorted by ascending account_id UUID.

    When release=False (authorize), deltas are positive (+amount).
    When release=True (capture or AUTHORIZED -> REVERSED), deltas are negative (-amount).
    """
    ordered_legs = _validate_and_order_legs(legs)

    totals_by_source: dict[UUID, int] = {}
    for leg in ordered_legs:
        leg_amount = validate_transfer_amount(leg.amount_minor)
        totals_by_source[leg.source_account_id] = (
            totals_by_source.get(leg.source_account_id, 0) + leg_amount
        )

    adjustments: list[HoldAdjustment] = []
    for account_id in sorted(totals_by_source):
        total = totals_by_source[account_id]
        if total > MAX_BIGINT_MINOR:
            raise InvalidTransferAmountError(
                f"Aggregated hold delta for account {account_id} exceeds BIGINT maximum"
            )
        delta = -total if release else total
        adjustments.append(HoldAdjustment(account_id=account_id, delta_minor=delta))

    return tuple(adjustments)


def build_capture_journal_lines(
    *,
    legs: Sequence[PaymentLeg],
    accounts_by_id: Mapping[UUID, Account],
    currency: str,
) -> tuple[JournalLineSpec, ...]:
    """Build balanced double-entry capture journal lines (2 lines per leg, ordered by seq_no)."""
    valid_currency = _validate_currency_code(currency)
    ordered_legs = _validate_and_order_legs(legs)

    lines: list[JournalLineSpec] = []
    chain_tenant_id: UUID | None = None
    for leg in ordered_legs:
        leg_amount = validate_transfer_amount(leg.amount_minor)
        if leg.currency != valid_currency:
            raise CurrencyMismatchError(
                f"Leg currency ({leg.currency}) mismatches chain currency ({valid_currency})"
            )
        source, dest = _resolve_leg_accounts(
            source_account_id=leg.source_account_id,
            dest_account_id=leg.dest_account_id,
            accounts_by_id=accounts_by_id,
            currency=valid_currency,
        )
        if leg.tenant_id != source.tenant_id:
            raise InvalidPaymentChainError("Leg tenant_id must match account tenant_id")
        if chain_tenant_id is None:
            chain_tenant_id = source.tenant_id
        elif source.tenant_id != chain_tenant_id:
            raise InvalidPaymentChainError(
                "All accounts in a payment chain must belong to the same tenant"
            )
        if source.normal_side == "CREDIT":
            lines.append(
                JournalLineSpec(account_id=source.id, debit_minor=leg_amount, credit_minor=0)
            )
            lines.append(
                JournalLineSpec(account_id=dest.id, debit_minor=0, credit_minor=leg_amount)
            )
        else:
            lines.append(
                JournalLineSpec(account_id=source.id, debit_minor=0, credit_minor=leg_amount)
            )
            lines.append(
                JournalLineSpec(account_id=dest.id, debit_minor=leg_amount, credit_minor=0)
            )

    debits_by_account, credits_by_account = _aggregate_line_totals(lines)
    for account_id in sorted(debits_by_account):
        new_balance = _compute_resulting_balance(
            account=accounts_by_id[account_id],
            total_debits=debits_by_account[account_id],
            total_credits=credits_by_account[account_id],
        )
        if not (MIN_BIGINT_MINOR <= new_balance <= MAX_BIGINT_MINOR):
            raise InvalidTransferAmountError(
                f"Capture would push account {account_id} balance outside BIGINT range"
            )

    return tuple(lines)


def validate_reversal_feasibility(
    *,
    legs: Sequence[PaymentLeg],
    accounts_by_id: Mapping[UUID, Account],
    currency: str,
) -> ReversalFeasibilityResult:
    """Pre-validate CAPTURED -> REVERSED feasibility and build compensating journal lines.

    Aggregates net debits/credits per account, computes:
    - CREDIT-normal: new_balance = current_balance + credits - debits
    - DEBIT-normal:  new_balance = current_balance + debits - credits
    and returns ReversalFeasibilityResult(feasible=False, insufficient_account_id=..., lines=())
    without raising InsufficientFundsError when an account without overdraft lacks available funds.
    """
    valid_currency = _validate_currency_code(currency)
    ordered_legs = _validate_and_order_legs(legs)

    lines: list[JournalLineSpec] = []
    chain_tenant_id: UUID | None = None
    for leg in ordered_legs:
        leg_amount = validate_transfer_amount(leg.amount_minor)
        if leg.currency != valid_currency:
            raise CurrencyMismatchError(
                f"Leg currency ({leg.currency}) mismatches chain currency ({valid_currency})"
            )
        source, dest = _resolve_leg_accounts(
            source_account_id=leg.source_account_id,
            dest_account_id=leg.dest_account_id,
            accounts_by_id=accounts_by_id,
            currency=valid_currency,
        )
        if leg.tenant_id != source.tenant_id:
            raise InvalidPaymentChainError("Leg tenant_id must match account tenant_id")
        if chain_tenant_id is None:
            chain_tenant_id = source.tenant_id
        elif source.tenant_id != chain_tenant_id:
            raise InvalidPaymentChainError(
                "All accounts in a payment chain must belong to the same tenant"
            )
        if source.normal_side == "CREDIT":
            lines.append(
                JournalLineSpec(account_id=dest.id, debit_minor=leg_amount, credit_minor=0)
            )
            lines.append(
                JournalLineSpec(account_id=source.id, debit_minor=0, credit_minor=leg_amount)
            )
        else:
            lines.append(
                JournalLineSpec(account_id=dest.id, debit_minor=0, credit_minor=leg_amount)
            )
            lines.append(
                JournalLineSpec(account_id=source.id, debit_minor=leg_amount, credit_minor=0)
            )

    debits_by_account, credits_by_account = _aggregate_line_totals(lines)
    first_insufficient_account_id: UUID | None = None

    for account_id in sorted(debits_by_account):
        account = accounts_by_id[account_id]
        new_balance = _compute_resulting_balance(
            account=account,
            total_debits=debits_by_account[account_id],
            total_credits=credits_by_account[account_id],
        )
        if not (MIN_BIGINT_MINOR <= new_balance <= MAX_BIGINT_MINOR):
            raise InvalidTransferAmountError(
                f"Reversal would push account {account_id} balance outside BIGINT range"
            )
        if (
            first_insufficient_account_id is None
            and not account.allow_overdraft
            and (new_balance < 0 or (new_balance - account.held_minor) < 0)
        ):
            first_insufficient_account_id = account_id

    if first_insufficient_account_id is not None:
        return ReversalFeasibilityResult(
            feasible=False,
            insufficient_account_id=first_insufficient_account_id,
            lines=(),
        )

    return ReversalFeasibilityResult(
        feasible=True,
        insufficient_account_id=None,
        lines=tuple(lines),
    )


def build_reversal_external_reference(original_journal_entry_id: UUID) -> str:
    """Build deterministic reversal linkage string 'reversal_of:<capture_entry_id>'."""
    return f"reversal_of:{original_journal_entry_id}"


def build_payment_chain_captured_event_payload(
    *,
    chain_id: UUID,
    currency: str,
    amount_minor: int,
    legs: Sequence[PaymentLeg],
) -> dict[str, Any]:
    """Build versioned outbox payload for payment_chain.captured (journal_entry_id added by DB)."""
    valid_currency = _validate_currency_code(currency)
    validated_amount = validate_transfer_amount(amount_minor)
    ordered_legs = _validate_and_order_legs(legs)

    leg_entries: list[dict[str, Any]] = []
    legs_total = 0
    payload_tenant_id: UUID | None = None
    for leg in ordered_legs:
        if leg.chain_id != chain_id:
            raise InvalidPaymentChainError(
                f"Leg {leg.id} chain_id ({leg.chain_id}) does not match chain_id ({chain_id})"
            )
        if leg.currency != valid_currency:
            raise CurrencyMismatchError(
                f"Leg currency ({leg.currency}) mismatches chain currency ({valid_currency})"
            )
        if payload_tenant_id is None:
            payload_tenant_id = leg.tenant_id
        elif leg.tenant_id != payload_tenant_id:
            raise InvalidPaymentChainError(
                "All legs in captured event payload must belong to the same tenant"
            )
        leg_amount = validate_transfer_amount(leg.amount_minor)
        legs_total += leg_amount
        leg_entries.append(
            {
                "seq_no": leg.seq_no,
                "leg_key": leg.leg_key,
                "source_account_id": str(leg.source_account_id),
                "dest_account_id": str(leg.dest_account_id),
                "amount_minor": leg_amount,
            }
        )

    if legs_total != validated_amount:
        raise InvalidPaymentChainError(
            "Payment chain amount_minor must equal the sum of leg amounts"
        )

    return {
        "schema_version": PAYMENT_CHAIN_EVENT_SCHEMA_VERSION,
        "event_type": PAYMENT_CHAIN_CAPTURED_EVENT_TYPE,
        "chain_id": str(chain_id),
        "currency": valid_currency,
        "amount_minor": validated_amount,
        "legs": leg_entries,
    }


def build_payment_chain_reversed_event_payload(
    *,
    chain_id: UUID,
    original_journal_entry_id: UUID,
    currency: str,
    amount_minor: int,
) -> dict[str, Any]:
    """Build versioned outbox payload for payment_chain.reversed (journal_entry_id added by DB)."""
    valid_currency = _validate_currency_code(currency)
    validated_amount = validate_transfer_amount(amount_minor)

    return {
        "schema_version": PAYMENT_CHAIN_EVENT_SCHEMA_VERSION,
        "event_type": PAYMENT_CHAIN_REVERSED_EVENT_TYPE,
        "chain_id": str(chain_id),
        "original_journal_entry_id": str(original_journal_entry_id),
        "currency": valid_currency,
        "amount_minor": validated_amount,
        "reversal_mode": "COMPENSATING_JOURNAL",
    }
