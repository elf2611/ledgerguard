from __future__ import annotations

import ast
import pathlib
import sys
import uuid
from datetime import UTC, datetime

import pytest

from app.domain.entities import (
    MAX_BIGINT_MINOR,
    Account,
    HoldAdjustment,
    NormalSide,
    PaymentChainAction,
    PaymentChainStatus,
    PaymentLeg,
    PaymentLegInput,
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
from app.domain.payment_chains import (
    PAYMENT_CHAIN_CAPTURED_EVENT_TYPE,
    PAYMENT_CHAIN_EVENT_SCHEMA_VERSION,
    PAYMENT_CHAIN_REVERSED_EVENT_TYPE,
    build_capture_journal_lines,
    build_hold_adjustments,
    build_leg_key,
    build_payment_chain_captured_event_payload,
    build_payment_chain_reversed_event_payload,
    build_reversal_external_reference,
    resolve_transition_target,
    validate_chain_creation,
    validate_reversal_feasibility,
)

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _make_account(
    *,
    account_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    currency: str = "INR",
    normal_side: NormalSide = "CREDIT",
    balance_minor: int = 100_000,
    held_minor: int = 0,
    allow_overdraft: bool = False,
) -> Account:
    return Account(
        id=account_id or uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        currency=currency,
        normal_side=normal_side,
        name="Test Account",
        balance_minor=balance_minor,
        held_minor=held_minor,
        allow_overdraft=allow_overdraft,
        created_at=datetime.now(UTC),
    )


def _make_leg(
    *,
    chain_id: uuid.UUID,
    tenant_id: uuid.UUID,
    seq_no: int,
    source_account_id: uuid.UUID,
    dest_account_id: uuid.UUID,
    amount_minor: int,
    currency: str = "INR",
    status: PaymentChainStatus = "PENDING",
) -> PaymentLeg:
    return PaymentLeg(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        chain_id=chain_id,
        currency=currency,
        seq_no=seq_no,
        op="DEBIT_HOLD",
        leg_key=f"{chain_id}:{seq_no}:DEBIT_HOLD",
        source_account_id=source_account_id,
        dest_account_id=dest_account_id,
        amount_minor=amount_minor,
        status=status,
    )


# ---------------------------------------------------------------------------
# 1. Deterministic leg keys & chain creation validation
# ---------------------------------------------------------------------------


def test_build_leg_key_format() -> None:
    chain_id = uuid.UUID("11111111-1111-4111-8111-111111111111")
    assert build_leg_key(chain_id=chain_id, seq_no=1, op="DEBIT_HOLD") == (
        "11111111-1111-4111-8111-111111111111:1:DEBIT_HOLD"
    )
    assert build_leg_key(chain_id=chain_id, seq_no=2, op="DEBIT_HOLD") == (
        "11111111-1111-4111-8111-111111111111:2:DEBIT_HOLD"
    )


def test_validate_chain_creation_one_leg_and_two_leg_happy_path() -> None:
    tenant_id = uuid.uuid4()
    customer = _make_account(tenant_id=tenant_id)
    merchant = _make_account(tenant_id=tenant_id)
    fee = _make_account(tenant_id=tenant_id)
    accounts = {customer.id: customer, merchant.id: merchant, fee.id: fee}

    total_1 = validate_chain_creation(
        currency="INR",
        legs=[
            PaymentLegInput(
                seq_no=1,
                op="DEBIT_HOLD",
                source_account_id=customer.id,
                dest_account_id=merchant.id,
                amount_minor=50_000,
            )
        ],
        accounts_by_id=accounts,
    )
    assert total_1 == 50_000

    total_2 = validate_chain_creation(
        currency="INR",
        legs=[
            PaymentLegInput(
                seq_no=1,
                op="DEBIT_HOLD",
                source_account_id=customer.id,
                dest_account_id=merchant.id,
                amount_minor=45_000,
            ),
            PaymentLegInput(
                seq_no=2,
                op="DEBIT_HOLD",
                source_account_id=customer.id,
                dest_account_id=fee.id,
                amount_minor=5_000,
            ),
        ],
        accounts_by_id=accounts,
    )
    assert total_2 == 50_000


def test_validate_chain_creation_rejects_bad_leg_counts_and_seq_no() -> None:
    tenant_id = uuid.uuid4()
    a = _make_account(tenant_id=tenant_id)
    b = _make_account(tenant_id=tenant_id)
    c = _make_account(tenant_id=tenant_id)
    accounts = {a.id: a, b.id: b, c.id: c}

    # 0 legs
    with pytest.raises(InvalidPaymentChainError):
        validate_chain_creation(currency="INR", legs=[], accounts_by_id=accounts)

    # 3 legs
    with pytest.raises(InvalidPaymentChainError):
        validate_chain_creation(
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", a.id, b.id, 100),
                PaymentLegInput(2, "DEBIT_HOLD", a.id, c.id, 100),
                PaymentLegInput(3, "DEBIT_HOLD", b.id, c.id, 100),
            ],
            accounts_by_id=accounts,
        )

    # Non-contiguous seq_no ([2] without 1)
    with pytest.raises(InvalidPaymentChainError):
        validate_chain_creation(
            currency="INR",
            legs=[PaymentLegInput(2, "DEBIT_HOLD", a.id, b.id, 100)],
            accounts_by_id=accounts,
        )

    # Duplicate seq_no ([1, 1])
    with pytest.raises(InvalidPaymentChainError):
        validate_chain_creation(
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", a.id, b.id, 100),
                PaymentLegInput(1, "DEBIT_HOLD", a.id, c.id, 100),
            ],
            accounts_by_id=accounts,
        )


@pytest.mark.parametrize("bad_op", ["CAPTURE", "REVERSE", "OTHER", ""])
def test_validate_chain_creation_only_accepts_debit_hold_op(bad_op: str) -> None:
    tenant_id = uuid.uuid4()
    a = _make_account(tenant_id=tenant_id)
    b = _make_account(tenant_id=tenant_id)

    with pytest.raises(InvalidPaymentChainError):
        validate_chain_creation(
            currency="INR",
            legs=[PaymentLegInput(1, bad_op, a.id, b.id, 100)],
            accounts_by_id={a.id: a, b.id: b},
        )


def test_validate_chain_creation_rejects_account_currency_side_and_overflow() -> None:
    tenant_id = uuid.uuid4()
    credit_inr = _make_account(tenant_id=tenant_id, currency="INR", normal_side="CREDIT")
    credit_inr_2 = _make_account(tenant_id=tenant_id, currency="INR", normal_side="CREDIT")
    debit_inr = _make_account(tenant_id=tenant_id, currency="INR", normal_side="DEBIT")
    credit_usd = _make_account(tenant_id=tenant_id, currency="USD", normal_side="CREDIT")
    accounts = {
        credit_inr.id: credit_inr,
        credit_inr_2.id: credit_inr_2,
        debit_inr.id: debit_inr,
        credit_usd.id: credit_usd,
    }

    # Same source and destination
    with pytest.raises(SameAccountTransferError):
        validate_chain_creation(
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", credit_inr.id, credit_inr.id, 100)],
            accounts_by_id=accounts,
        )

    # Missing account
    with pytest.raises(ResourceNotFoundError):
        validate_chain_creation(
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", credit_inr.id, uuid.uuid4(), 100)],
            accounts_by_id=accounts,
        )

    # Currency mismatch
    with pytest.raises(CurrencyMismatchError):
        validate_chain_creation(
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", credit_inr.id, credit_usd.id, 100)],
            accounts_by_id=accounts,
        )

    # Mixed normal_side
    with pytest.raises(IncompatibleNormalSideError):
        validate_chain_creation(
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", credit_inr.id, debit_inr.id, 100)],
            accounts_by_id=accounts,
        )

    # Invalid leg amounts (<= 0, bool, float, > MAX_BIGINT)
    for bad_amount in (0, -10, True, 10.5, MAX_BIGINT_MINOR + 1):
        with pytest.raises(InvalidTransferAmountError):
            validate_chain_creation(
                currency="INR",
                legs=[
                    PaymentLegInput(
                        1,
                        "DEBIT_HOLD",
                        credit_inr.id,
                        credit_inr_2.id,
                        bad_amount,  # type: ignore[arg-type]
                    )
                ],
                accounts_by_id=accounts,
            )

    # Sum of 2 valid BIGINT legs overflowing MAX_BIGINT_MINOR
    half_plus = (MAX_BIGINT_MINOR // 2) + 10
    with pytest.raises(InvalidTransferAmountError):
        validate_chain_creation(
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", credit_inr.id, credit_inr_2.id, half_plus),
                PaymentLegInput(2, "DEBIT_HOLD", credit_inr.id, credit_inr_2.id, half_plus),
            ],
            accounts_by_id=accounts,
        )


# ---------------------------------------------------------------------------
# 2. Exhaustive Payment-Chain FSM Transition Matrix (5 states x 3 actions)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current_status", "action", "authorize_succeeded", "expected"),
    [
        ("PENDING", "AUTHORIZE", True, "AUTHORIZED"),
        ("PENDING", "AUTHORIZE", False, "FAILED"),
        ("AUTHORIZED", "CAPTURE", True, "CAPTURED"),
        ("AUTHORIZED", "REVERSE", True, "REVERSED"),
        ("CAPTURED", "REVERSE", True, "REVERSED"),
    ],
)
def test_resolve_transition_target_valid_transitions(
    current_status: PaymentChainStatus,
    action: PaymentChainAction,
    authorize_succeeded: bool,
    expected: PaymentChainStatus,
) -> None:
    assert (
        resolve_transition_target(
            current_status=current_status,
            action=action,
            authorize_succeeded=authorize_succeeded,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("current_status", "action"),
    [
        ("PENDING", "CAPTURE"),
        ("PENDING", "REVERSE"),
        ("AUTHORIZED", "AUTHORIZE"),
        ("CAPTURED", "AUTHORIZE"),
        ("CAPTURED", "CAPTURE"),
        ("REVERSED", "AUTHORIZE"),
        ("REVERSED", "CAPTURE"),
        ("REVERSED", "REVERSE"),
        ("FAILED", "AUTHORIZE"),
        ("FAILED", "CAPTURE"),
        ("FAILED", "REVERSE"),
    ],
)
def test_resolve_transition_target_rejects_illegal_and_terminal_transitions(
    current_status: PaymentChainStatus,
    action: PaymentChainAction,
) -> None:
    with pytest.raises(InvalidStateTransitionError):
        resolve_transition_target(current_status=current_status, action=action)


# ---------------------------------------------------------------------------
# 3. Per-Source Hold Aggregation (Same-Source Split & Multi-Source / Pass-Through)
# ---------------------------------------------------------------------------


def test_build_hold_adjustments_aggregates_same_source_and_sorts_ascending() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    acc_high = uuid.UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")
    acc_low = uuid.UUID("00000000-0000-4000-8000-000000000001")
    acc_dest = uuid.uuid4()

    # Same-source marketplace split (45_000 + 5_000 = 50_000)
    split_legs = [
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=1,
            source_account_id=acc_high,
            dest_account_id=acc_low,
            amount_minor=45_000,
        ),
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=2,
            source_account_id=acc_high,
            dest_account_id=acc_dest,
            amount_minor=5_000,
        ),
    ]
    assert build_hold_adjustments(legs=split_legs, release=False) == (
        HoldAdjustment(account_id=acc_high, delta_minor=50_000),
    )
    assert build_hold_adjustments(legs=split_legs, release=True) == (
        HoldAdjustment(account_id=acc_high, delta_minor=-50_000),
    )

    # Distinct-source / pass-through (acc_high -> acc_low, acc_low -> acc_dest): sorted ascending!
    hop_legs = [
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=1,
            source_account_id=acc_high,
            dest_account_id=acc_low,
            amount_minor=50_000,
        ),
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=2,
            source_account_id=acc_low,
            dest_account_id=acc_dest,
            amount_minor=50_000,
        ),
    ]
    assert build_hold_adjustments(legs=hop_legs, release=False) == (
        HoldAdjustment(account_id=acc_low, delta_minor=50_000),
        HoldAdjustment(account_id=acc_high, delta_minor=50_000),
    )
    assert build_hold_adjustments(legs=hop_legs, release=True) == (
        HoldAdjustment(account_id=acc_low, delta_minor=-50_000),
        HoldAdjustment(account_id=acc_high, delta_minor=-50_000),
    )


# ---------------------------------------------------------------------------
# 4. Capture & Compensating Reversal Journal Lines + Feasibility Pre-Validation
# ---------------------------------------------------------------------------


def test_build_capture_journal_lines_credit_and_debit_normal_balanced() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()

    # CREDIT -> CREDIT 2-leg marketplace split
    cust = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=100_000)
    merch = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=0)
    fee = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=0)
    legs_credit = [
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=1,
            source_account_id=cust.id,
            dest_account_id=merch.id,
            amount_minor=45_000,
            status="AUTHORIZED",
        ),
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=2,
            source_account_id=cust.id,
            dest_account_id=fee.id,
            amount_minor=5_000,
            status="AUTHORIZED",
        ),
    ]
    lines = build_capture_journal_lines(
        legs=legs_credit,
        accounts_by_id={cust.id: cust, merch.id: merch, fee.id: fee},
        currency="INR",
    )
    assert len(lines) == 4
    assert sum(line.debit_minor for line in lines) == sum(line.credit_minor for line in lines)
    assert lines[0].account_id == cust.id and lines[0].debit_minor == 45_000
    assert lines[1].account_id == merch.id and lines[1].credit_minor == 45_000
    assert lines[2].account_id == cust.id and lines[2].debit_minor == 5_000
    assert lines[3].account_id == fee.id and lines[3].credit_minor == 5_000

    # DEBIT -> DEBIT 1-leg (credit source, debit dest)
    d_src = _make_account(tenant_id=tenant_id, normal_side="DEBIT", balance_minor=100_000)
    d_dst = _make_account(tenant_id=tenant_id, normal_side="DEBIT", balance_minor=0)
    d_lines = build_capture_journal_lines(
        legs=[
            _make_leg(
                chain_id=chain_id,
                tenant_id=tenant_id,
                seq_no=1,
                source_account_id=d_src.id,
                dest_account_id=d_dst.id,
                amount_minor=25_000,
                status="AUTHORIZED",
            )
        ],
        accounts_by_id={d_src.id: d_src, d_dst.id: d_dst},
        currency="INR",
    )
    assert len(d_lines) == 2
    assert d_lines[0].account_id == d_src.id and d_lines[0].credit_minor == 25_000
    assert d_lines[1].account_id == d_dst.id and d_lines[1].debit_minor == 25_000


def test_validate_reversal_feasibility_happy_and_insufficient_without_exception() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()

    # Happy path: merchant still has 50_000 available
    cust = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=50_000)
    merch = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=50_000)
    leg = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=cust.id,
        dest_account_id=merch.id,
        amount_minor=50_000,
        status="CAPTURED",
    )

    ok_res = validate_reversal_feasibility(
        legs=[leg],
        accounts_by_id={cust.id: cust, merch.id: merch},
        currency="INR",
    )
    assert ok_res.feasible is True
    assert ok_res.insufficient_account_id is None
    assert len(ok_res.lines) == 2
    # Flipped: DR merchant 50_000, CR customer 50_000
    assert ok_res.lines[0].account_id == merch.id and ok_res.lines[0].debit_minor == 50_000
    assert ok_res.lines[1].account_id == cust.id and ok_res.lines[1].credit_minor == 50_000

    # Insufficient funds because merchant has held_minor=10_000 (avail=40_000 < 50_000)
    merch_held = _make_account(
        account_id=merch.id,
        tenant_id=tenant_id,
        normal_side="CREDIT",
        balance_minor=50_000,
        held_minor=10_000,
        allow_overdraft=False,
    )
    fail_res = validate_reversal_feasibility(
        legs=[leg],
        accounts_by_id={cust.id: cust, merch.id: merch_held},
        currency="INR",
    )
    assert fail_res.feasible is False
    assert fail_res.insufficient_account_id == merch.id
    assert fail_res.lines == ()

    # Same merchant with allow_overdraft=True -> feasible!
    merch_od = _make_account(
        account_id=merch.id,
        tenant_id=tenant_id,
        normal_side="CREDIT",
        balance_minor=0,
        held_minor=0,
        allow_overdraft=True,
    )
    od_res = validate_reversal_feasibility(
        legs=[leg],
        accounts_by_id={cust.id: cust, merch.id: merch_od},
        currency="INR",
    )
    assert od_res.feasible is True
    assert od_res.insufficient_account_id is None


def test_validate_reversal_feasibility_aggregates_passthrough_and_debit_normal() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()

    # Pass-through A -> B (50_000) and B -> C (50_000):
    # Reversing gives B: +50_000 (from C) and -50_000 (to A) => net 0 on B!
    # Even if B has balance=0 (allow_overdraft=False), net delta on B is 0, so reversal is feasible
    # as long as C has 50_000!
    acc_a = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=0)
    acc_b = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=0)
    acc_c = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=50_000)
    legs = [
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=1,
            source_account_id=acc_a.id,
            dest_account_id=acc_b.id,
            amount_minor=50_000,
            status="CAPTURED",
        ),
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=2,
            source_account_id=acc_b.id,
            dest_account_id=acc_c.id,
            amount_minor=50_000,
            status="CAPTURED",
        ),
    ]
    res = validate_reversal_feasibility(
        legs=legs,
        accounts_by_id={acc_a.id: acc_a, acc_b.id: acc_b, acc_c.id: acc_c},
        currency="INR",
    )
    assert res.feasible is True
    assert len(res.lines) == 4
    assert sum(line.debit_minor for line in res.lines) == sum(
        line.credit_minor for line in res.lines
    )

    # DEBIT-normal: new_balance = current_balance + debits - credits
    d_src = _make_account(tenant_id=tenant_id, normal_side="DEBIT", balance_minor=0)
    d_dst = _make_account(tenant_id=tenant_id, normal_side="DEBIT", balance_minor=10_000)
    d_leg = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=d_src.id,
        dest_account_id=d_dst.id,
        amount_minor=25_000,
        status="CAPTURED",
    )
    d_fail = validate_reversal_feasibility(
        legs=[d_leg],
        accounts_by_id={d_src.id: d_src, d_dst.id: d_dst},
        currency="INR",
    )
    assert d_fail.feasible is False
    assert d_fail.insufficient_account_id == d_dst.id


# ---------------------------------------------------------------------------
# 5. Reversal External Reference & Versioned Outbox Payloads
# ---------------------------------------------------------------------------


def test_reversal_external_reference_and_outbox_payloads() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    orig_entry_id = uuid.UUID("22222222-2222-4222-8222-222222222222")
    src = uuid.uuid4()
    dst = uuid.uuid4()
    leg = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=src,
        dest_account_id=dst,
        amount_minor=50_000,
        status="CAPTURED",
    )

    assert (
        build_reversal_external_reference(orig_entry_id)
        == "reversal_of:22222222-2222-4222-8222-222222222222"
    )

    cap_payload = build_payment_chain_captured_event_payload(
        chain_id=chain_id,
        currency="INR",
        amount_minor=50_000,
        legs=[leg],
    )
    assert cap_payload["schema_version"] == PAYMENT_CHAIN_EVENT_SCHEMA_VERSION
    assert cap_payload["event_type"] == PAYMENT_CHAIN_CAPTURED_EVENT_TYPE
    assert cap_payload["chain_id"] == str(chain_id)
    assert cap_payload["amount_minor"] == 50_000
    assert cap_payload["currency"] == "INR"
    assert len(cap_payload["legs"]) == 1
    assert cap_payload["legs"][0]["leg_key"] == leg.leg_key

    rev_payload = build_payment_chain_reversed_event_payload(
        chain_id=chain_id,
        original_journal_entry_id=orig_entry_id,
        currency="INR",
        amount_minor=50_000,
    )
    assert rev_payload == {
        "schema_version": PAYMENT_CHAIN_EVENT_SCHEMA_VERSION,
        "event_type": PAYMENT_CHAIN_REVERSED_EVENT_TYPE,
        "chain_id": str(chain_id),
        "original_journal_entry_id": str(orig_entry_id),
        "currency": "INR",
        "amount_minor": 50_000,
        "reversal_mode": "COMPENSATING_JOURNAL",
    }


# ---------------------------------------------------------------------------
# 6. Additional Edge Cases (Determinism, Overflow, Holds, DEBIT-normal)
# ---------------------------------------------------------------------------


def test_build_leg_key_rejects_invalid_seq_no_and_bool() -> None:
    chain_id = uuid.uuid4()
    for bad_seq in (0, 3, -1, True, False):
        with pytest.raises(InvalidPaymentChainError):
            build_leg_key(chain_id=chain_id, seq_no=bad_seq, op="DEBIT_HOLD")


def test_out_of_order_input_legs_produce_deterministic_lines_and_payload() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    cust = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=100_000)
    merch = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=0)
    fee = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=0)

    leg_1 = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=cust.id,
        dest_account_id=merch.id,
        amount_minor=45_000,
        status="AUTHORIZED",
    )
    leg_2 = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=2,
        source_account_id=cust.id,
        dest_account_id=fee.id,
        amount_minor=5_000,
        status="AUTHORIZED",
    )

    # Pass [leg_2, leg_1] reversed -> output must still be ordered [seq_no=1, seq_no=2]
    lines = build_capture_journal_lines(
        legs=[leg_2, leg_1],
        accounts_by_id={cust.id: cust, merch.id: merch, fee.id: fee},
        currency="INR",
    )
    assert lines[0].debit_minor == 45_000 and lines[1].account_id == merch.id
    assert lines[2].debit_minor == 5_000 and lines[3].account_id == fee.id

    payload = build_payment_chain_captured_event_payload(
        chain_id=chain_id,
        currency="INR",
        amount_minor=50_000,
        legs=[leg_2, leg_1],
    )
    assert [entry["seq_no"] for entry in payload["legs"]] == [1, 2]


def test_hold_adjustments_rejects_bigint_overflow_and_invalid_leg_count() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    src = uuid.uuid4()
    dst = uuid.uuid4()
    half_plus = (MAX_BIGINT_MINOR // 2) + 5

    with pytest.raises(InvalidPaymentChainError):
        build_hold_adjustments(legs=[])

    with pytest.raises(InvalidTransferAmountError):
        build_hold_adjustments(
            legs=[
                _make_leg(
                    chain_id=chain_id,
                    tenant_id=tenant_id,
                    seq_no=1,
                    source_account_id=src,
                    dest_account_id=dst,
                    amount_minor=half_plus,
                ),
                _make_leg(
                    chain_id=chain_id,
                    tenant_id=tenant_id,
                    seq_no=2,
                    source_account_id=src,
                    dest_account_id=dst,
                    amount_minor=half_plus,
                ),
            ]
        )


def test_capture_and_reversal_reject_bigint_balance_overflow() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    src = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=10_000)
    dst_max = _make_account(
        tenant_id=tenant_id, normal_side="CREDIT", balance_minor=MAX_BIGINT_MINOR
    )
    leg = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=src.id,
        dest_account_id=dst_max.id,
        amount_minor=1,
        status="AUTHORIZED",
    )

    with pytest.raises(InvalidTransferAmountError):
        build_capture_journal_lines(
            legs=[leg],
            accounts_by_id={src.id: src, dst_max.id: dst_max},
            currency="INR",
        )

    # Reversal pushing source above MAX_BIGINT_MINOR must raise InvalidTransferAmountError
    src_max = _make_account(
        account_id=src.id,
        tenant_id=tenant_id,
        normal_side="CREDIT",
        balance_minor=MAX_BIGINT_MINOR,
    )
    dst_low = _make_account(
        account_id=dst_max.id,
        tenant_id=tenant_id,
        normal_side="CREDIT",
        balance_minor=0,
        allow_overdraft=False,
    )
    with pytest.raises(InvalidTransferAmountError):
        validate_reversal_feasibility(
            legs=[leg],
            accounts_by_id={src_max.id: src_max, dst_low.id: dst_low},
            currency="INR",
        )


def test_reversal_feasibility_selects_lowest_uuid_deterministically_and_handles_debit_happy() -> (
    None
):
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    src = _make_account(tenant_id=tenant_id, normal_side="CREDIT", balance_minor=0)
    dst_high = _make_account(
        account_id=uuid.UUID("ffffffff-ffff-4fff-8fff-ffffffffffff"),
        tenant_id=tenant_id,
        normal_side="CREDIT",
        balance_minor=0,
    )
    dst_low = _make_account(
        account_id=uuid.UUID("00000000-0000-4000-8000-000000000002"),
        tenant_id=tenant_id,
        normal_side="CREDIT",
        balance_minor=0,
    )
    legs = [
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=1,
            source_account_id=src.id,
            dest_account_id=dst_high.id,
            amount_minor=100,
            status="CAPTURED",
        ),
        _make_leg(
            chain_id=chain_id,
            tenant_id=tenant_id,
            seq_no=2,
            source_account_id=src.id,
            dest_account_id=dst_low.id,
            amount_minor=100,
            status="CAPTURED",
        ),
    ]
    res = validate_reversal_feasibility(
        legs=legs,
        accounts_by_id={src.id: src, dst_high.id: dst_high, dst_low.id: dst_low},
        currency="INR",
    )
    assert res.feasible is False
    assert res.insufficient_account_id == dst_low.id

    # DEBIT-normal happy path reversal (CR dest, DR source)
    d_src = _make_account(tenant_id=tenant_id, normal_side="DEBIT", balance_minor=0)
    d_dst = _make_account(
        tenant_id=tenant_id, normal_side="DEBIT", balance_minor=50_000, held_minor=10_000
    )
    d_leg = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=d_src.id,
        dest_account_id=d_dst.id,
        amount_minor=40_000,
        status="CAPTURED",
    )
    d_ok = validate_reversal_feasibility(
        legs=[d_leg],
        accounts_by_id={d_src.id: d_src, d_dst.id: d_dst},
        currency="INR",
    )
    assert d_ok.feasible is True
    assert d_ok.insufficient_account_id is None
    assert d_ok.lines[0].account_id == d_dst.id and d_ok.lines[0].credit_minor == 40_000
    assert d_ok.lines[1].account_id == d_src.id and d_ok.lines[1].debit_minor == 40_000


def test_validate_chain_creation_rejects_cross_tenant_accounts_across_legs() -> None:
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    acc_a1 = _make_account(tenant_id=tenant_a)
    acc_a2 = _make_account(tenant_id=tenant_a)
    acc_b1 = _make_account(tenant_id=tenant_b)
    acc_b2 = _make_account(tenant_id=tenant_b)

    with pytest.raises(InvalidPaymentChainError):
        validate_chain_creation(
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", acc_a1.id, acc_a2.id, 10_000),
                PaymentLegInput(2, "DEBIT_HOLD", acc_b1.id, acc_b2.id, 5_000),
            ],
            accounts_by_id={
                acc_a1.id: acc_a1,
                acc_a2.id: acc_a2,
                acc_b1.id: acc_b1,
                acc_b2.id: acc_b2,
            },
        )


def test_captured_event_payload_rejects_mismatched_chain_id() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    other_chain_id = uuid.uuid4()
    leg = _make_leg(
        chain_id=other_chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=uuid.uuid4(),
        dest_account_id=uuid.uuid4(),
        amount_minor=10_000,
        status="CAPTURED",
    )

    with pytest.raises(InvalidPaymentChainError):
        build_payment_chain_captured_event_payload(
            chain_id=chain_id,
            currency="INR",
            amount_minor=10_000,
            legs=[leg],
        )


def test_captured_event_payload_rejects_mismatched_currency() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    leg = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=uuid.uuid4(),
        dest_account_id=uuid.uuid4(),
        amount_minor=10_000,
        currency="USD",
        status="CAPTURED",
    )

    with pytest.raises(CurrencyMismatchError):
        build_payment_chain_captured_event_payload(
            chain_id=chain_id,
            currency="INR",
            amount_minor=10_000,
            legs=[leg],
        )


def test_captured_event_payload_rejects_cross_tenant_legs() -> None:
    chain_id = uuid.uuid4()
    leg_1 = _make_leg(
        chain_id=chain_id,
        tenant_id=uuid.uuid4(),
        seq_no=1,
        source_account_id=uuid.uuid4(),
        dest_account_id=uuid.uuid4(),
        amount_minor=10_000,
        status="CAPTURED",
    )
    leg_2 = _make_leg(
        chain_id=chain_id,
        tenant_id=uuid.uuid4(),
        seq_no=2,
        source_account_id=uuid.uuid4(),
        dest_account_id=uuid.uuid4(),
        amount_minor=5_000,
        status="CAPTURED",
    )

    with pytest.raises(InvalidPaymentChainError):
        build_payment_chain_captured_event_payload(
            chain_id=chain_id,
            currency="INR",
            amount_minor=15_000,
            legs=[leg_1, leg_2],
        )


def test_validate_chain_creation_rejects_cross_tenant_accounts_within_single_leg() -> None:
    acc_a = _make_account(tenant_id=uuid.uuid4())
    acc_b = _make_account(tenant_id=uuid.uuid4())

    with pytest.raises(InvalidPaymentChainError):
        validate_chain_creation(
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", acc_a.id, acc_b.id, 10_000)],
            accounts_by_id={acc_a.id: acc_a, acc_b.id: acc_b},
        )


def test_captured_event_payload_rejects_amount_minor_mismatch_with_leg_sum() -> None:
    tenant_id = uuid.uuid4()
    chain_id = uuid.uuid4()
    leg_1 = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=1,
        source_account_id=uuid.uuid4(),
        dest_account_id=uuid.uuid4(),
        amount_minor=10_000,
        status="CAPTURED",
    )
    leg_2 = _make_leg(
        chain_id=chain_id,
        tenant_id=tenant_id,
        seq_no=2,
        source_account_id=uuid.uuid4(),
        dest_account_id=uuid.uuid4(),
        amount_minor=5_000,
        status="CAPTURED",
    )

    with pytest.raises(InvalidPaymentChainError):
        build_payment_chain_captured_event_payload(
            chain_id=chain_id,
            currency="INR",
            amount_minor=20_000,
            legs=[leg_1, leg_2],
        )


# ---------------------------------------------------------------------------
# 7. Pure Domain Stdlib-Only Boundary
# ---------------------------------------------------------------------------


def test_payment_chains_domain_module_is_stdlib_only() -> None:
    module_path = PROJECT_ROOT / "app" / "domain" / "payment_chains.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    allowed_roots = set(sys.stdlib_module_names) | {"app"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Non-stdlib import in domain: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Non-stdlib import in domain: {node.module}"
            if root == "app":
                assert node.module.startswith("app.domain"), (
                    f"Domain module must not import outside app.domain: {node.module}"
                )
