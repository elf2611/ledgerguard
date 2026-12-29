from __future__ import annotations

import ast
import pathlib
import sys
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.domain.entities import (
    MAX_BIGINT_MINOR,
    MIN_BIGINT_MINOR,
    Account,
    JournalLineSpec,
    NormalSide,
    compute_normal_balance,
)
from app.domain.exceptions import (
    CurrencyMismatchError,
    IncompatibleNormalSideError,
    InsufficientFundsError,
    InvalidCanonicalRequestError,
    InvalidExternalReferenceError,
    InvalidTransferAmountError,
    SameAccountTransferError,
)
from app.domain.transfers import (
    MAX_EXTERNAL_REFERENCE_LENGTH,
    TRANSFER_POSTED_EVENT_TYPE,
    TRANSFER_POSTED_SCHEMA_VERSION,
    build_transfer_journal_lines,
    build_transfer_posted_event_payload,
    canonical_request_hash,
    normalize_external_reference,
    normalize_transfer_request,
    ordered_account_ids,
    validate_transfer_amount,
)

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _make_account(
    *,
    account_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    currency: str = "INR",
    normal_side: NormalSide = "CREDIT",
    balance_minor: int = 10_000,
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


def test_canonical_request_hash_is_deterministic_across_key_orders() -> None:
    acc_a = uuid.UUID("11111111-1111-4111-8111-111111111111")
    acc_b = uuid.UUID("22222222-2222-4222-8222-222222222222")

    payload_1 = {
        "from_account_id": acc_a,
        "to_account_id": acc_b,
        "amount_minor": 50_000,
        "currency": "INR",
        "reference": "inv-123",
    }
    payload_2 = {
        "reference": "inv-123",
        "currency": "INR",
        "amount_minor": 50_000,
        "to_account_id": str(acc_b),
        "from_account_id": str(acc_a),
    }

    hash_1 = canonical_request_hash(
        method="POST",
        route_template="/v1/transfers",
        payload=payload_1,
    )
    hash_2 = canonical_request_hash(
        method=" post ",
        route_template=" /v1/transfers ",
        payload=payload_2,
    )

    assert hash_1 == hash_2
    assert len(hash_1) == 64

    payload_modified = {**payload_2, "amount_minor": 50_001}
    hash_modified = canonical_request_hash(
        method="POST",
        route_template="/v1/transfers",
        payload=payload_modified,
    )
    assert hash_modified != hash_1


def test_canonical_request_hash_includes_method_and_route_template() -> None:
    payload = {"amount_minor": 1000, "currency": "INR"}

    h_post_transfers = canonical_request_hash(
        method="POST",
        route_template="/v1/transfers",
        payload=payload,
    )
    h_put_transfers = canonical_request_hash(
        method="PUT",
        route_template="/v1/transfers",
        payload=payload,
    )
    h_post_chains = canonical_request_hash(
        method="POST",
        route_template="/v1/payment-chains",
        payload=payload,
    )

    assert h_post_transfers != h_put_transfers
    assert h_post_transfers != h_post_chains
    assert h_put_transfers != h_post_chains

    with pytest.raises(InvalidCanonicalRequestError, match="non-empty"):
        canonical_request_hash(method="   ", route_template="/v1/transfers", payload=payload)
    with pytest.raises(InvalidCanonicalRequestError, match="non-empty"):
        canonical_request_hash(method="POST", route_template="", payload=payload)


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"amount_minor": 10.5},
        {"amount_minor": float("nan")},
        {"amount_minor": float("inf")},
        {"tags": {"a", "b"}},
        {"raw": object()},
        {1: "non-string-key"},
    ],
)
def test_canonical_request_hash_rejects_unsupported_payload_values(
    bad_payload: dict[Any, Any],
) -> None:
    with pytest.raises(InvalidCanonicalRequestError):
        canonical_request_hash(
            method="POST",
            route_template="/v1/transfers",
            payload=bad_payload,
        )


def test_normalize_transfer_request_strips_reference_before_hashing_and_excludes_headers() -> None:
    from_id = uuid.UUID("11111111-1111-4111-8111-111111111111")
    to_id = uuid.UUID("22222222-2222-4222-8222-222222222222")

    req_raw = normalize_transfer_request(
        from_account_id=from_id,
        to_account_id=to_id,
        amount_minor=50_000,
        currency="INR",
        reference="  inv-123 \t\n",
    )
    req_clean = normalize_transfer_request(
        from_account_id=from_id,
        to_account_id=to_id,
        amount_minor=50_000,
        currency="INR",
        reference="inv-123",
    )

    assert req_raw.external_reference == "inv-123"
    assert req_raw.request_hash == req_clean.request_hash

    expected_hash = canonical_request_hash(
        method="POST",
        route_template="/v1/transfers",
        payload={
            "from_account_id": str(from_id),
            "to_account_id": str(to_id),
            "amount_minor": 50_000,
            "currency": "INR",
            "reference": "inv-123",
        },
    )
    assert req_raw.request_hash == expected_hash

    # Exact normalized reference flows into the outbox event payload.
    event = build_transfer_posted_event_payload(
        transfer_id=uuid.uuid4(),
        from_account_id=req_raw.from_account_id,
        to_account_id=req_raw.to_account_id,
        amount_minor=req_raw.amount_minor,
        currency=req_raw.currency,
        external_reference=req_raw.external_reference,
    )
    assert event["external_reference"] == "inv-123"


def test_ordered_account_ids_deduplicates_and_sorts_ascending() -> None:
    u_low = uuid.UUID("00000000-0000-4000-8000-000000000001")
    u_mid = uuid.UUID("55555555-5555-4555-8555-555555555555")
    u_high = uuid.UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")

    result = ordered_account_ids([u_high, u_low, u_mid, u_high, u_low])
    assert result == [u_low, u_mid, u_high]
    assert ordered_account_ids([]) == []


def test_build_transfer_journal_lines_credit_to_credit() -> None:
    src = _make_account(normal_side="CREDIT", balance_minor=50_000, held_minor=0)
    dst = _make_account(normal_side="CREDIT", balance_minor=10_000, held_minor=0)

    lines = build_transfer_journal_lines(
        from_account=src,
        to_account=dst,
        amount_minor=15_000,
        currency="INR",
    )

    assert len(lines) == 2
    assert lines[0] == JournalLineSpec(account_id=src.id, debit_minor=15_000, credit_minor=0)
    assert lines[1] == JournalLineSpec(account_id=dst.id, debit_minor=0, credit_minor=15_000)
    assert sum(line.debit_minor for line in lines) == sum(line.credit_minor for line in lines)

    src_delta = compute_normal_balance(
        normal_side=src.normal_side,
        total_credits=lines[0].credit_minor,
        total_debits=lines[0].debit_minor,
    )
    dst_delta = compute_normal_balance(
        normal_side=dst.normal_side,
        total_credits=lines[1].credit_minor,
        total_debits=lines[1].debit_minor,
    )
    assert src_delta == -15_000
    assert dst_delta == 15_000


def test_build_transfer_journal_lines_debit_to_debit() -> None:
    src = _make_account(normal_side="DEBIT", balance_minor=50_000, held_minor=0)
    dst = _make_account(normal_side="DEBIT", balance_minor=10_000, held_minor=0)

    lines = build_transfer_journal_lines(
        from_account=src,
        to_account=dst,
        amount_minor=12_500,
        currency="INR",
    )

    assert len(lines) == 2
    assert lines[0] == JournalLineSpec(account_id=src.id, debit_minor=0, credit_minor=12_500)
    assert lines[1] == JournalLineSpec(account_id=dst.id, debit_minor=12_500, credit_minor=0)
    assert sum(line.debit_minor for line in lines) == sum(line.credit_minor for line in lines)

    src_delta = compute_normal_balance(
        normal_side=src.normal_side,
        total_credits=lines[0].credit_minor,
        total_debits=lines[0].debit_minor,
    )
    dst_delta = compute_normal_balance(
        normal_side=dst.normal_side,
        total_credits=lines[1].credit_minor,
        total_debits=lines[1].debit_minor,
    )
    assert src_delta == -12_500
    assert dst_delta == 12_500


@pytest.mark.parametrize(
    ("src_side", "dst_side"),
    [("CREDIT", "DEBIT"), ("DEBIT", "CREDIT")],
)
def test_build_transfer_rejects_mixed_normal_sides(
    src_side: NormalSide,
    dst_side: NormalSide,
) -> None:
    src = _make_account(normal_side=src_side, balance_minor=10_000)
    dst = _make_account(normal_side=dst_side, balance_minor=10_000)

    with pytest.raises(IncompatibleNormalSideError):
        build_transfer_journal_lines(
            from_account=src,
            to_account=dst,
            amount_minor=1_000,
            currency="INR",
        )


def test_build_transfer_rejects_same_account() -> None:
    acc = _make_account(normal_side="CREDIT", balance_minor=10_000)

    with pytest.raises(SameAccountTransferError):
        build_transfer_journal_lines(
            from_account=acc,
            to_account=acc,
            amount_minor=1_000,
            currency="INR",
        )


@pytest.mark.parametrize(
    ("src_cur", "dst_cur", "req_cur"),
    [
        ("USD", "INR", "INR"),
        ("INR", "USD", "INR"),
        ("USD", "USD", "INR"),
    ],
)
def test_build_transfer_rejects_currency_mismatch(
    src_cur: str,
    dst_cur: str,
    req_cur: str,
) -> None:
    src = _make_account(currency=src_cur, balance_minor=10_000)
    dst = _make_account(currency=dst_cur, balance_minor=10_000)

    with pytest.raises(CurrencyMismatchError):
        build_transfer_journal_lines(
            from_account=src,
            to_account=dst,
            amount_minor=1_000,
            currency=req_cur,
        )


def test_build_transfer_enforces_available_balance_with_held_minor() -> None:
    src = _make_account(balance_minor=1_000, held_minor=600, allow_overdraft=False)
    dst = _make_account(balance_minor=0, held_minor=0)

    # Exact available balance (400) succeeds.
    lines = build_transfer_journal_lines(
        from_account=src,
        to_account=dst,
        amount_minor=400,
        currency="INR",
    )
    assert lines[0].debit_minor == 400

    # Exceeding available balance (401 > 400) fails even though balance_minor is 1000.
    with pytest.raises(InsufficientFundsError):
        build_transfer_journal_lines(
            from_account=src,
            to_account=dst,
            amount_minor=401,
            currency="INR",
        )


def test_build_transfer_allows_overdraft_enabled_source_account() -> None:
    src = _make_account(balance_minor=100, held_minor=100, allow_overdraft=True)
    dst = _make_account(balance_minor=0, held_minor=0)

    lines = build_transfer_journal_lines(
        from_account=src,
        to_account=dst,
        amount_minor=50_000,
        currency="INR",
    )
    assert lines[0] == JournalLineSpec(account_id=src.id, debit_minor=50_000, credit_minor=0)
    assert lines[1] == JournalLineSpec(account_id=dst.id, debit_minor=0, credit_minor=50_000)


@pytest.mark.parametrize(
    "bad_amount",
    [0, -1, -10_000, True, False, 10.5, "100", MAX_BIGINT_MINOR + 1],
)
def test_validate_transfer_amount_rejects_invalid_and_overflow_values(bad_amount: Any) -> None:
    with pytest.raises(InvalidTransferAmountError):
        validate_transfer_amount(bad_amount)


def test_validate_transfer_amount_accepts_positive_up_to_bigint_max() -> None:
    assert validate_transfer_amount(1) == 1
    assert validate_transfer_amount(MAX_BIGINT_MINOR) == MAX_BIGINT_MINOR

    src = _make_account(balance_minor=MAX_BIGINT_MINOR, allow_overdraft=False)
    dst = _make_account(balance_minor=0)
    lines = build_transfer_journal_lines(
        from_account=src,
        to_account=dst,
        amount_minor=MAX_BIGINT_MINOR,
        currency="INR",
    )
    assert lines[0].debit_minor == MAX_BIGINT_MINOR

    # Destination BIGINT overflow is also rejected cleanly.
    dst_full = _make_account(balance_minor=1)
    with pytest.raises(InvalidTransferAmountError):
        build_transfer_journal_lines(
            from_account=src,
            to_account=dst_full,
            amount_minor=MAX_BIGINT_MINOR,
            currency="INR",
        )

    # Exact MAX_BIGINT_MINOR destination balance succeeds.
    dst_edge = _make_account(balance_minor=MAX_BIGINT_MINOR - 1)
    edge_lines = build_transfer_journal_lines(
        from_account=src,
        to_account=dst_edge,
        amount_minor=1,
        currency="INR",
    )
    assert edge_lines[1].credit_minor == 1


def test_overdraft_source_cannot_underflow_bigint_minimum() -> None:
    dst = _make_account(balance_minor=0)

    # Reaching exact MIN_BIGINT_MINOR succeeds when allow_overdraft=True.
    src_edge = _make_account(balance_minor=MIN_BIGINT_MINOR + 1, allow_overdraft=True)
    lines = build_transfer_journal_lines(
        from_account=src_edge,
        to_account=dst,
        amount_minor=1,
        currency="INR",
    )
    assert lines[0].debit_minor == 1

    # Going below MIN_BIGINT_MINOR fails even with allow_overdraft=True.
    src_min = _make_account(balance_minor=MIN_BIGINT_MINOR, allow_overdraft=True)
    with pytest.raises(InvalidTransferAmountError):
        build_transfer_journal_lines(
            from_account=src_min,
            to_account=dst,
            amount_minor=1,
            currency="INR",
        )


def test_domain_functions_do_not_mutate_accounts() -> None:
    src = _make_account(balance_minor=20_000, held_minor=5_000)
    dst = _make_account(balance_minor=1_000, held_minor=0)
    src_before = (src.balance_minor, src.held_minor, src.available_minor)
    dst_before = (dst.balance_minor, dst.held_minor, dst.available_minor)

    build_transfer_journal_lines(
        from_account=src,
        to_account=dst,
        amount_minor=5_000,
        currency="INR",
    )

    assert (src.balance_minor, src.held_minor, src.available_minor) == src_before
    assert (dst.balance_minor, dst.held_minor, dst.available_minor) == dst_before


@pytest.mark.parametrize(
    ("debit", "credit"),
    [
        (0, 0),
        (100, 100),
        (-100, 0),
        (0, -100),
        (True, 0),
        (0, False),
        (10.5, 0),
        (0, 10.5),
        (MAX_BIGINT_MINOR + 1, 0),
        (0, MAX_BIGINT_MINOR + 1),
    ],
)
def test_journal_line_spec_enforces_invariants_on_direct_instantiation(
    debit: Any,
    credit: Any,
) -> None:
    with pytest.raises(InvalidTransferAmountError):
        JournalLineSpec(account_id=uuid.uuid4(), debit_minor=debit, credit_minor=credit)


def test_normalize_external_reference_strips_and_validates() -> None:
    assert normalize_external_reference("  inv-123  ") == "inv-123"
    assert normalize_external_reference("x" * MAX_EXTERNAL_REFERENCE_LENGTH) == (
        "x" * MAX_EXTERNAL_REFERENCE_LENGTH
    )

    for bad_ref in ("", "   ", "\t\n", "x" * (MAX_EXTERNAL_REFERENCE_LENGTH + 1)):
        with pytest.raises(InvalidExternalReferenceError):
            normalize_external_reference(bad_ref)


def test_build_transfer_posted_event_payload_is_versioned_and_normalized() -> None:
    transfer_id = uuid.uuid4()
    from_id = uuid.uuid4()
    to_id = uuid.uuid4()

    payload = build_transfer_posted_event_payload(
        transfer_id=transfer_id,
        from_account_id=from_id,
        to_account_id=to_id,
        amount_minor=25_000,
        currency="INR",
        external_reference="  inv-999 \n",
    )

    assert payload == {
        "schema_version": TRANSFER_POSTED_SCHEMA_VERSION,
        "event_type": TRANSFER_POSTED_EVENT_TYPE,
        "transfer_id": str(transfer_id),
        "from_account_id": str(from_id),
        "to_account_id": str(to_id),
        "amount_minor": 25_000,
        "currency": "INR",
        "external_reference": "inv-999",
    }


def test_domain_layer_imports_only_stdlib_and_internal_domain() -> None:
    domain_dir = PROJECT_ROOT / "app" / "domain"
    allowed_roots = set(sys.stdlib_module_names) | {"__future__"}

    for py_file in sorted(domain_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root in allowed_roots or alias.name.startswith("app.domain"), (
                        f"Forbidden import {alias.name!r} in {py_file.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                root = node.module.split(".")[0]
                assert root in allowed_roots or node.module.startswith("app.domain"), (
                    f"Forbidden import from {node.module!r} in {py_file.name}"
                )
