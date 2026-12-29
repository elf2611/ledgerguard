from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.domain.entities import (
    MAX_BIGINT_MINOR,
    MIN_BIGINT_MINOR,
    Account,
    JournalLineSpec,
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

MAX_EXTERNAL_REFERENCE_LENGTH: int = 255
TRANSFER_ROUTE_TEMPLATE: str = "/v1/transfers"
TRANSFER_POSTED_EVENT_TYPE: str = "transfer.posted"
TRANSFER_POSTED_SCHEMA_VERSION: int = 1


@dataclass(frozen=True, slots=True)
class NormalizedTransferRequest:
    """Canonical transfer request fields paired with their deterministic request hash."""

    from_account_id: UUID
    to_account_id: UUID
    amount_minor: int
    currency: str
    external_reference: str
    request_hash: str


def normalize_external_reference(reference: str) -> str:
    """Strip surrounding whitespace and validate an external transfer reference."""
    if not isinstance(reference, str):
        raise InvalidExternalReferenceError("External reference must be a string")
    normalized = reference.strip()
    if not normalized:
        raise InvalidExternalReferenceError("External reference must not be empty or whitespace")
    if len(normalized) > MAX_EXTERNAL_REFERENCE_LENGTH:
        raise InvalidExternalReferenceError(
            f"External reference must not exceed {MAX_EXTERNAL_REFERENCE_LENGTH} characters"
        )
    return normalized


def validate_transfer_amount(amount_minor: int) -> int:
    """Validate that a transfer amount is a positive integer within PostgreSQL BIGINT range."""
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
        raise InvalidTransferAmountError("Transfer amount must be an integer minor unit")
    if amount_minor <= 0:
        raise InvalidTransferAmountError("Transfer amount must be strictly positive")
    if amount_minor > MAX_BIGINT_MINOR:
        raise InvalidTransferAmountError(
            f"Transfer amount exceeds PostgreSQL BIGINT maximum ({MAX_BIGINT_MINOR})"
        )
    return amount_minor


def _validate_and_normalize_canonical_value(value: object) -> Any:
    """Recursively validate canonical JSON values and reject floats or unsupported types."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, float):
        raise InvalidCanonicalRequestError(
            "Floating-point values are not permitted in canonical request hashes"
        )
    if isinstance(value, Mapping):
        normalized_map: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise InvalidCanonicalRequestError(
                    f"Canonical payload mapping keys must be strings, got {type(k).__name__}"
                )
            normalized_map[k] = _validate_and_normalize_canonical_value(v)
        return normalized_map
    if isinstance(value, (list, tuple)):
        return [_validate_and_normalize_canonical_value(item) for item in value]
    raise InvalidCanonicalRequestError(
        f"Unsupported value type in canonical request hash: {type(value).__name__}"
    )


def canonical_request_hash(
    *,
    method: str,
    route_template: str,
    payload: Mapping[str, Any],
) -> str:
    """Compute a deterministic SHA-256 fingerprint including HTTP method, route, and JSON body."""
    if not isinstance(method, str) or not isinstance(route_template, str):
        raise InvalidCanonicalRequestError("HTTP method and route_template must be strings")
    normalized_method = method.strip().upper()
    normalized_route = route_template.strip()
    if not normalized_method or not normalized_route:
        raise InvalidCanonicalRequestError("HTTP method and route_template must be non-empty")
    if not isinstance(payload, Mapping):
        raise InvalidCanonicalRequestError("Canonical request payload must be a mapping")

    normalized_payload = _validate_and_normalize_canonical_value(payload)
    envelope = {
        "method": normalized_method,
        "route": normalized_route,
        "payload": normalized_payload,
    }
    canonical_json = json.dumps(
        envelope,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def normalize_transfer_request(
    *,
    from_account_id: UUID,
    to_account_id: UUID,
    amount_minor: int,
    currency: str,
    reference: str,
) -> NormalizedTransferRequest:
    """Normalize transfer inputs once and hash strictly the transfer body (never auth/idempotency).

    Ensures the exact same stripped external_reference is used for request_hash,
    journal_entries.external_reference persistence, and the transfer.posted event payload.
    """
    validated_amount = validate_transfer_amount(amount_minor)
    normalized_ref = normalize_external_reference(reference)
    request_hash = canonical_request_hash(
        method="POST",
        route_template=TRANSFER_ROUTE_TEMPLATE,
        payload={
            "from_account_id": from_account_id,
            "to_account_id": to_account_id,
            "amount_minor": validated_amount,
            "currency": currency,
            "reference": normalized_ref,
        },
    )
    return NormalizedTransferRequest(
        from_account_id=from_account_id,
        to_account_id=to_account_id,
        amount_minor=validated_amount,
        currency=currency,
        external_reference=normalized_ref,
        request_hash=request_hash,
    )


def ordered_account_ids(account_ids: Iterable[UUID]) -> list[UUID]:
    """Deduplicate and sort account UUIDs in ascending order for deadlock-resistant locking."""
    return sorted(set(account_ids))


def build_transfer_journal_lines(
    *,
    from_account: Account,
    to_account: Account,
    amount_minor: int,
    currency: str,
) -> tuple[JournalLineSpec, JournalLineSpec]:
    """Validate transfer invariants and build balanced debit/credit journal lines.

    Valid normal-side pairs for a value-conserving direct transfer (from -= amount, to += amount):
    - CREDIT -> CREDIT: debit source, credit destination.
    - DEBIT  -> DEBIT:  credit source, debit destination.
    Mixed CREDIT <-> DEBIT transfers are rejected because a 2-line balanced entry cannot
    simultaneously decrease one account and increase the other.
    """
    validated_amount = validate_transfer_amount(amount_minor)

    if from_account.id == to_account.id:
        raise SameAccountTransferError("Source and destination accounts must be distinct")

    if from_account.currency != currency or to_account.currency != currency:
        raise CurrencyMismatchError(
            f"Account currencies ({from_account.currency}, {to_account.currency}) "
            f"must match transfer currency ({currency})"
        )

    if from_account.normal_side != to_account.normal_side:
        raise IncompatibleNormalSideError(
            f"Direct transfers require matching normal_side "
            f"(got {from_account.normal_side} -> {to_account.normal_side})"
        )

    new_source_balance = from_account.balance_minor - validated_amount
    new_source_available = from_account.available_minor - validated_amount
    if not from_account.allow_overdraft and (new_source_balance < 0 or new_source_available < 0):
        raise InsufficientFundsError("Available balance is insufficient for transfer")

    if not (MIN_BIGINT_MINOR <= new_source_balance <= MAX_BIGINT_MINOR):
        raise InvalidTransferAmountError("Transfer would push source balance outside BIGINT range")

    new_dest_balance = to_account.balance_minor + validated_amount
    if not (MIN_BIGINT_MINOR <= new_dest_balance <= MAX_BIGINT_MINOR):
        raise InvalidTransferAmountError(
            "Transfer would push destination balance outside BIGINT range"
        )

    if from_account.normal_side == "CREDIT":
        return (
            JournalLineSpec(
                account_id=from_account.id,
                debit_minor=validated_amount,
                credit_minor=0,
            ),
            JournalLineSpec(
                account_id=to_account.id,
                debit_minor=0,
                credit_minor=validated_amount,
            ),
        )

    return (
        JournalLineSpec(
            account_id=from_account.id,
            debit_minor=0,
            credit_minor=validated_amount,
        ),
        JournalLineSpec(
            account_id=to_account.id,
            debit_minor=validated_amount,
            credit_minor=0,
        ),
    )


def build_transfer_posted_event_payload(
    *,
    transfer_id: UUID,
    from_account_id: UUID,
    to_account_id: UUID,
    amount_minor: int,
    currency: str,
    external_reference: str,
) -> dict[str, Any]:
    """Construct the versioned transactional outbox payload for transfer.posted."""
    validated_amount = validate_transfer_amount(amount_minor)
    normalized_ref = normalize_external_reference(external_reference)
    return {
        "schema_version": TRANSFER_POSTED_SCHEMA_VERSION,
        "event_type": TRANSFER_POSTED_EVENT_TYPE,
        "transfer_id": str(transfer_id),
        "from_account_id": str(from_account_id),
        "to_account_id": str(to_account_id),
        "amount_minor": validated_amount,
        "currency": currency,
        "external_reference": normalized_ref,
    }
