from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import UUID

from app.application.ports import UnitOfWorkPort
from app.application.retry import OnRetryFn, RetryConfig, SleepFn, UniformFn, run_with_db_retry
from app.application.transfers import MAX_IDEMPOTENCY_KEY_LENGTH
from app.domain.entities import (
    Account,
    ApiKey,
    PaymentChainStatus,
    PaymentLeg,
    PaymentLegInput,
)
from app.domain.exceptions import (
    AuthorizationError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    InvalidPaymentChainError,
    MissingIdempotencyKeyError,
    ResourceNotFoundError,
)
from app.domain.payment_chains import (
    ALLOWED_CREATION_LEG_OP,
    INSUFFICIENT_FUNDS_FAILURE_REASON,
    PAYMENT_CHAIN_AUTHORIZE_ROUTE,
    PAYMENT_CHAIN_CAPTURE_ROUTE,
    PAYMENT_CHAIN_CAPTURED_EVENT_TYPE,
    PAYMENT_CHAIN_CREATE_ROUTE,
    PAYMENT_CHAIN_REVERSE_ROUTE,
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
from app.domain.transfers import canonical_request_hash, validate_transfer_amount

REVERSAL_INSUFFICIENT_FUNDS_ERROR_BODY: dict[str, Any] = {
    "error": {
        "code": "INSUFFICIENT_FUNDS",
        "message": "Available balance is insufficient for reversal",
    }
}


@dataclass(frozen=True, slots=True)
class CreatePaymentChainResult:
    """Result of creating or replaying a PENDING payment chain."""

    chain_id: UUID
    currency: str
    amount_minor: int
    status: PaymentChainStatus
    legs: tuple[dict[str, Any], ...]
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class AuthorizePaymentChainResult:
    """Result of authorizing or replaying a payment chain authorization."""

    chain_id: UUID
    status: Literal["AUTHORIZED", "FAILED"]
    failure_reason: str | None
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class CapturePaymentChainResult:
    """Result of capturing or replaying a payment chain capture."""

    chain_id: UUID
    status: Literal["CAPTURED"]
    journal_entry_id: UUID
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class ReversePaymentChainResult:
    """Result of reversing or replaying a payment chain reversal (200 or deterministic 422)."""

    http_status: Literal[200, 422]
    chain_id: UUID
    status: Literal["REVERSED", "CAPTURED"]
    reversal_entry_id: UUID | None
    error_body: dict[str, Any] | None
    replayed: bool = False


def _validate_actor_and_idempotency_key(*, actor: ApiKey, idempotency_key: str) -> str:
    if actor.scope not in ("read_write", "admin"):
        raise AuthorizationError("Insufficient scope for payment-chain operations")

    clean_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not clean_key or len(clean_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise MissingIdempotencyKeyError(
            f"Idempotency-Key must be 1..{MAX_IDEMPOTENCY_KEY_LENGTH} non-whitespace chars"
        )
    return clean_key


async def _resolve_existing_idempotency(
    *,
    uow: UnitOfWorkPort,
    tenant_id: UUID,
    key: str,
    request_hash: str,
) -> tuple[int, dict[str, Any]]:
    existing = await uow.idempotency.get_by_key(tenant_id=tenant_id, key=key)
    await uow.rollback()
    if existing is None or existing.status != "COMPLETED":
        raise IdempotencyInProgressError(retry_after_seconds=1)
    if existing.request_hash != request_hash:
        raise IdempotencyConflictError(
            "Idempotency-Key was already used with a different request payload"
        )
    if existing.response_status is None or existing.response_body is None:
        raise RuntimeError("Stored completed idempotency response is malformed")
    return existing.response_status, existing.response_body


def _serialize_leg(leg: PaymentLeg) -> dict[str, Any]:
    return {
        "id": str(leg.id),
        "seq_no": leg.seq_no,
        "op": leg.op,
        "leg_key": leg.leg_key,
        "source_account_id": str(leg.source_account_id),
        "dest_account_id": str(leg.dest_account_id),
        "amount_minor": leg.amount_minor,
        "status": leg.status,
    }


def _all_leg_account_ids(legs: Sequence[PaymentLeg]) -> list[UUID]:
    ids: list[UUID] = []
    for leg in legs:
        ids.append(leg.source_account_id)
        ids.append(leg.dest_account_id)
    return ids


class CreatePaymentChainUseCase:
    """Create a 1-to-2-leg PENDING payment chain with idempotency and retry safety."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWorkPort],
        *,
        retry_config: RetryConfig | None = None,
        on_retry: OnRetryFn | None = None,
        sleep: SleepFn = asyncio.sleep,
        uniform: UniformFn = random.uniform,
    ) -> None:
        self._uow_factory = uow_factory
        self._retry_config = retry_config or RetryConfig()
        self._on_retry = on_retry
        self._sleep = sleep
        self._uniform = uniform

    async def execute(
        self,
        *,
        actor: ApiKey,
        idempotency_key: str,
        currency: str,
        legs: Sequence[PaymentLegInput],
    ) -> CreatePaymentChainResult:
        clean_key = _validate_actor_and_idempotency_key(
            actor=actor,
            idempotency_key=idempotency_key,
        )

        if len(legs) < 1 or len(legs) > 2:
            raise InvalidPaymentChainError("Payment chain must contain between 1 and 2 legs")
        for leg in legs:
            if isinstance(leg.seq_no, bool) or not isinstance(leg.seq_no, int):
                raise InvalidPaymentChainError("Leg seq_no must be an integer (1 or 2)")
            validate_transfer_amount(leg.amount_minor)

        ordered_inputs = sorted(legs, key=lambda item: item.seq_no)
        request_hash = canonical_request_hash(
            method="POST",
            route_template=PAYMENT_CHAIN_CREATE_ROUTE,
            payload={
                "currency": currency,
                "legs": [
                    {
                        "seq_no": leg.seq_no,
                        "op": leg.op,
                        "source_account_id": leg.source_account_id,
                        "dest_account_id": leg.dest_account_id,
                        "amount_minor": leg.amount_minor,
                    }
                    for leg in ordered_inputs
                ],
            },
        )

        async def _attempt() -> CreatePaymentChainResult:
            async with self._uow_factory() as uow:
                acquired = await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    request_hash=request_hash,
                )
                if not acquired:
                    _status, body = await _resolve_existing_idempotency(
                        uow=uow,
                        tenant_id=actor.tenant_id,
                        key=clean_key,
                        request_hash=request_hash,
                    )
                    return CreatePaymentChainResult(
                        chain_id=UUID(str(body["id"])),
                        currency=str(body["currency"]),
                        amount_minor=int(body["amount_minor"]),
                        status=cast(PaymentChainStatus, body["status"]),
                        legs=tuple(body["legs"]),
                        replayed=True,
                    )

                distinct_ids: set[UUID] = set()
                for leg_input in ordered_inputs:
                    distinct_ids.add(leg_input.source_account_id)
                    distinct_ids.add(leg_input.dest_account_id)

                accounts_by_id: dict[UUID, Account] = {}
                for account_id in sorted(distinct_ids):
                    account = await uow.accounts.get_by_id(
                        tenant_id=actor.tenant_id,
                        account_id=account_id,
                    )
                    if account is not None:
                        accounts_by_id[account_id] = account

                total_amount = validate_chain_creation(
                    currency=currency,
                    legs=ordered_inputs,
                    accounts_by_id=accounts_by_id,
                )

                chain_id = uuid.uuid4()
                domain_legs = [
                    PaymentLeg(
                        id=uuid.uuid4(),
                        tenant_id=actor.tenant_id,
                        chain_id=chain_id,
                        currency=currency,
                        seq_no=leg_input.seq_no,
                        op=ALLOWED_CREATION_LEG_OP,
                        leg_key=build_leg_key(
                            chain_id=chain_id,
                            seq_no=leg_input.seq_no,
                            op=ALLOWED_CREATION_LEG_OP,
                        ),
                        source_account_id=leg_input.source_account_id,
                        dest_account_id=leg_input.dest_account_id,
                        amount_minor=leg_input.amount_minor,
                        status="PENDING",
                    )
                    for leg_input in ordered_inputs
                ]

                created = await uow.payment_chains.create_chain(
                    chain_id=chain_id,
                    tenant_id=actor.tenant_id,
                    currency=currency,
                    amount_minor=total_amount,
                    legs=domain_legs,
                )

                serialized_legs = tuple(_serialize_leg(leg) for leg in created.legs)
                response_body: dict[str, Any] = {
                    "id": str(created.id),
                    "currency": created.currency,
                    "amount_minor": created.amount_minor,
                    "status": created.status,
                    "legs": list(serialized_legs),
                }
                await uow.idempotency.complete(
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    response_status=201,
                    response_body=response_body,
                )
                await uow.commit()

                return CreatePaymentChainResult(
                    chain_id=created.id,
                    currency=created.currency,
                    amount_minor=created.amount_minor,
                    status=created.status,
                    legs=serialized_legs,
                    replayed=False,
                )

        return await run_with_db_retry(
            _attempt,
            config=self._retry_config,
            on_retry=self._on_retry,
            sleep=self._sleep,
            uniform=self._uniform,
        )


class AuthorizePaymentChainUseCase:
    """Place atomic balance holds (PENDING -> AUTHORIZED) or commit FAILED cleanly."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWorkPort],
        *,
        retry_config: RetryConfig | None = None,
        on_retry: OnRetryFn | None = None,
        sleep: SleepFn = asyncio.sleep,
        uniform: UniformFn = random.uniform,
    ) -> None:
        self._uow_factory = uow_factory
        self._retry_config = retry_config or RetryConfig()
        self._on_retry = on_retry
        self._sleep = sleep
        self._uniform = uniform

    async def execute(
        self,
        *,
        actor: ApiKey,
        idempotency_key: str,
        chain_id: UUID,
    ) -> AuthorizePaymentChainResult:
        clean_key = _validate_actor_and_idempotency_key(
            actor=actor,
            idempotency_key=idempotency_key,
        )
        request_hash = canonical_request_hash(
            method="POST",
            route_template=PAYMENT_CHAIN_AUTHORIZE_ROUTE,
            payload={"chain_id": chain_id},
        )

        async def _attempt() -> AuthorizePaymentChainResult:
            async with self._uow_factory() as uow:
                acquired = await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    request_hash=request_hash,
                )
                if not acquired:
                    _status, body = await _resolve_existing_idempotency(
                        uow=uow,
                        tenant_id=actor.tenant_id,
                        key=clean_key,
                        request_hash=request_hash,
                    )
                    return AuthorizePaymentChainResult(
                        chain_id=UUID(str(body["id"])),
                        status=cast(Literal["AUTHORIZED", "FAILED"], body["status"]),
                        failure_reason=body.get("failure_reason"),
                        replayed=True,
                    )

                chain = await uow.payment_chains.get_by_id_for_update(
                    tenant_id=actor.tenant_id,
                    chain_id=chain_id,
                )
                if chain is None:
                    raise ResourceNotFoundError("Payment chain not found")

                # Validate FSM before touching any account locks.
                resolve_transition_target(
                    current_status=chain.status,
                    action="AUTHORIZE",
                    authorize_succeeded=True,
                )

                adjustments = build_hold_adjustments(legs=chain.legs, release=False)
                hold_result = await uow.accounts.adjust_holds(
                    tenant_id=actor.tenant_id,
                    currency=chain.currency,
                    adjustments=adjustments,
                )

                if hold_result.applied:
                    target_status = resolve_transition_target(
                        current_status=chain.status,
                        action="AUTHORIZE",
                        authorize_succeeded=True,
                    )
                    failure_reason: str | None = None
                else:
                    target_status = resolve_transition_target(
                        current_status=chain.status,
                        action="AUTHORIZE",
                        authorize_succeeded=False,
                    )
                    failure_reason = INSUFFICIENT_FUNDS_FAILURE_REASON

                updated = await uow.payment_chains.update_status(
                    tenant_id=actor.tenant_id,
                    chain_id=chain.id,
                    status=target_status,
                    failure_reason=failure_reason,
                )

                response_body: dict[str, Any] = {
                    "id": str(updated.id),
                    "status": updated.status,
                    "failure_reason": updated.failure_reason,
                }
                await uow.idempotency.complete(
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    response_status=200,
                    response_body=response_body,
                )
                await uow.commit()

                return AuthorizePaymentChainResult(
                    chain_id=updated.id,
                    status=cast(Literal["AUTHORIZED", "FAILED"], updated.status),
                    failure_reason=updated.failure_reason,
                    replayed=False,
                )

        return await run_with_db_retry(
            _attempt,
            config=self._retry_config,
            on_retry=self._on_retry,
            sleep=self._sleep,
            uniform=self._uniform,
        )


class CapturePaymentChainUseCase:
    """Release holds and post authoritative capture journal + outbox (AUTHORIZED -> CAPTURED)."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWorkPort],
        *,
        retry_config: RetryConfig | None = None,
        on_retry: OnRetryFn | None = None,
        sleep: SleepFn = asyncio.sleep,
        uniform: UniformFn = random.uniform,
    ) -> None:
        self._uow_factory = uow_factory
        self._retry_config = retry_config or RetryConfig()
        self._on_retry = on_retry
        self._sleep = sleep
        self._uniform = uniform

    async def execute(
        self,
        *,
        actor: ApiKey,
        idempotency_key: str,
        chain_id: UUID,
    ) -> CapturePaymentChainResult:
        clean_key = _validate_actor_and_idempotency_key(
            actor=actor,
            idempotency_key=idempotency_key,
        )
        request_hash = canonical_request_hash(
            method="POST",
            route_template=PAYMENT_CHAIN_CAPTURE_ROUTE,
            payload={"chain_id": chain_id},
        )

        async def _attempt() -> CapturePaymentChainResult:
            async with self._uow_factory() as uow:
                acquired = await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    request_hash=request_hash,
                )
                if not acquired:
                    _status, body = await _resolve_existing_idempotency(
                        uow=uow,
                        tenant_id=actor.tenant_id,
                        key=clean_key,
                        request_hash=request_hash,
                    )
                    return CapturePaymentChainResult(
                        chain_id=UUID(str(body["id"])),
                        status="CAPTURED",
                        journal_entry_id=UUID(str(body["journal_entry_id"])),
                        replayed=True,
                    )

                chain = await uow.payment_chains.get_by_id_for_update(
                    tenant_id=actor.tenant_id,
                    chain_id=chain_id,
                )
                if chain is None:
                    raise ResourceNotFoundError("Payment chain not found")

                target_status = resolve_transition_target(
                    current_status=chain.status,
                    action="CAPTURE",
                )

                # Lock ALL distinct accounts (sources + destinations) in ascending UUID order
                # before releasing holds or posting journal to prevent M2 <-> M3 deadlocks.
                all_ids = _all_leg_account_ids(chain.legs)
                locked_accounts = await uow.accounts.lock_accounts_by_ids(
                    tenant_id=actor.tenant_id,
                    account_ids=all_ids,
                )
                accounts_by_id = {acc.id: acc for acc in locked_accounts}

                lines = build_capture_journal_lines(
                    legs=chain.legs,
                    accounts_by_id=accounts_by_id,
                    currency=chain.currency,
                )
                release_adjustments = build_hold_adjustments(legs=chain.legs, release=True)
                release_result = await uow.accounts.adjust_holds(
                    tenant_id=actor.tenant_id,
                    currency=chain.currency,
                    adjustments=release_adjustments,
                )
                if not release_result.applied:
                    raise RuntimeError("Unexpected hold release failure during capture")

                outbox_payload = build_payment_chain_captured_event_payload(
                    chain_id=chain.id,
                    currency=chain.currency,
                    amount_minor=chain.amount_minor,
                    legs=chain.legs,
                )
                journal_entry_id = await uow.ledger.post_journal(
                    tenant_id=actor.tenant_id,
                    currency=chain.currency,
                    reference_type="PAYMENT_CHAIN_CAPTURE",
                    reference_id=chain.id,
                    lines=lines,
                    outbox_event_type=PAYMENT_CHAIN_CAPTURED_EVENT_TYPE,
                    outbox_payload=outbox_payload,
                )

                await uow.payment_chains.update_status(
                    tenant_id=actor.tenant_id,
                    chain_id=chain.id,
                    status=target_status,
                    failure_reason=None,
                )

                response_body: dict[str, Any] = {
                    "id": str(chain.id),
                    "status": "CAPTURED",
                    "journal_entry_id": str(journal_entry_id),
                }
                await uow.idempotency.complete(
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    response_status=200,
                    response_body=response_body,
                )
                await uow.commit()

                return CapturePaymentChainResult(
                    chain_id=chain.id,
                    status="CAPTURED",
                    journal_entry_id=journal_entry_id,
                    replayed=False,
                )

        return await run_with_db_retry(
            _attempt,
            config=self._retry_config,
            on_retry=self._on_retry,
            sleep=self._sleep,
            uniform=self._uniform,
        )


class ReversePaymentChainUseCase:
    """Release holds (AUTHORIZED -> REVERSED) or post compensating reversal (CAPTURED -> REVERSED).

    When reversing a CAPTURED chain and a destination account without overdraft lacks available
    funds, persists a deterministic 422 INSUFFICIENT_FUNDS idempotency response without aborting
    the transaction and leaves the chain in CAPTURED state so a new Idempotency-Key can retry once
    funded.
    """

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWorkPort],
        *,
        retry_config: RetryConfig | None = None,
        on_retry: OnRetryFn | None = None,
        sleep: SleepFn = asyncio.sleep,
        uniform: UniformFn = random.uniform,
    ) -> None:
        self._uow_factory = uow_factory
        self._retry_config = retry_config or RetryConfig()
        self._on_retry = on_retry
        self._sleep = sleep
        self._uniform = uniform

    async def execute(
        self,
        *,
        actor: ApiKey,
        idempotency_key: str,
        chain_id: UUID,
    ) -> ReversePaymentChainResult:
        clean_key = _validate_actor_and_idempotency_key(
            actor=actor,
            idempotency_key=idempotency_key,
        )
        request_hash = canonical_request_hash(
            method="POST",
            route_template=PAYMENT_CHAIN_REVERSE_ROUTE,
            payload={"chain_id": chain_id},
        )

        async def _attempt() -> ReversePaymentChainResult:
            async with self._uow_factory() as uow:
                acquired = await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    request_hash=request_hash,
                )
                if not acquired:
                    stored_status, body = await _resolve_existing_idempotency(
                        uow=uow,
                        tenant_id=actor.tenant_id,
                        key=clean_key,
                        request_hash=request_hash,
                    )
                    if stored_status == 422:
                        return ReversePaymentChainResult(
                            http_status=422,
                            chain_id=chain_id,
                            status="CAPTURED",
                            reversal_entry_id=None,
                            error_body=body,
                            replayed=True,
                        )
                    raw_rev_id = body.get("reversal_entry_id")
                    return ReversePaymentChainResult(
                        http_status=200,
                        chain_id=UUID(str(body["id"])),
                        status="REVERSED",
                        reversal_entry_id=UUID(str(raw_rev_id)) if raw_rev_id is not None else None,
                        error_body=None,
                        replayed=True,
                    )

                chain = await uow.payment_chains.get_by_id_for_update(
                    tenant_id=actor.tenant_id,
                    chain_id=chain_id,
                )
                if chain is None:
                    raise ResourceNotFoundError("Payment chain not found")

                target_status = resolve_transition_target(
                    current_status=chain.status,
                    action="REVERSE",
                )

                # Path 1: AUTHORIZED -> REVERSED (release holds only, zero journal, zero outbox).
                if chain.status == "AUTHORIZED":
                    release_adjustments = build_hold_adjustments(legs=chain.legs, release=True)
                    release_result = await uow.accounts.adjust_holds(
                        tenant_id=actor.tenant_id,
                        currency=chain.currency,
                        adjustments=release_adjustments,
                    )
                    if not release_result.applied:
                        raise RuntimeError("Unexpected hold release failure during reversal")

                    await uow.payment_chains.update_status(
                        tenant_id=actor.tenant_id,
                        chain_id=chain.id,
                        status=target_status,
                        failure_reason=None,
                    )
                    response_body: dict[str, Any] = {
                        "id": str(chain.id),
                        "status": "REVERSED",
                        "reversal_entry_id": None,
                    }
                    await uow.idempotency.complete(
                        tenant_id=actor.tenant_id,
                        key=clean_key,
                        response_status=200,
                        response_body=response_body,
                    )
                    await uow.commit()

                    return ReversePaymentChainResult(
                        http_status=200,
                        chain_id=chain.id,
                        status="REVERSED",
                        reversal_entry_id=None,
                        error_body=None,
                        replayed=False,
                    )

                # Path 2: CAPTURED -> REVERSED (lock all accounts ascending, pre-validate,
                # then either commit deterministic 422 idempotency or post compensating journal).
                original_entry_id = await uow.payment_chains.get_capture_journal_entry_id(
                    tenant_id=actor.tenant_id,
                    chain_id=chain.id,
                )
                if original_entry_id is None:
                    raise RuntimeError(
                        f"Captured payment chain {chain.id} is missing its capture journal entry"
                    )

                all_ids = _all_leg_account_ids(chain.legs)
                locked_accounts = await uow.accounts.lock_accounts_by_ids(
                    tenant_id=actor.tenant_id,
                    account_ids=all_ids,
                )
                accounts_by_id = {acc.id: acc for acc in locked_accounts}

                feasibility = validate_reversal_feasibility(
                    legs=chain.legs,
                    accounts_by_id=accounts_by_id,
                    currency=chain.currency,
                )

                if not feasibility.feasible:
                    error_body = dict(REVERSAL_INSUFFICIENT_FUNDS_ERROR_BODY)
                    await uow.idempotency.complete(
                        tenant_id=actor.tenant_id,
                        key=clean_key,
                        response_status=422,
                        response_body=error_body,
                    )
                    await uow.commit()
                    return ReversePaymentChainResult(
                        http_status=422,
                        chain_id=chain.id,
                        status="CAPTURED",
                        reversal_entry_id=None,
                        error_body=error_body,
                        replayed=False,
                    )

                external_ref = build_reversal_external_reference(original_entry_id)
                outbox_payload = build_payment_chain_reversed_event_payload(
                    chain_id=chain.id,
                    original_journal_entry_id=original_entry_id,
                    currency=chain.currency,
                    amount_minor=chain.amount_minor,
                )
                reversal_entry_id = await uow.ledger.post_journal(
                    tenant_id=actor.tenant_id,
                    currency=chain.currency,
                    reference_type="PAYMENT_CHAIN_REVERSAL",
                    reference_id=chain.id,
                    lines=feasibility.lines,
                    external_reference=external_ref,
                    outbox_event_type=PAYMENT_CHAIN_REVERSED_EVENT_TYPE,
                    outbox_payload=outbox_payload,
                )
                await uow.payment_chains.update_status(
                    tenant_id=actor.tenant_id,
                    chain_id=chain.id,
                    status=target_status,
                    failure_reason=None,
                )
                success_body: dict[str, Any] = {
                    "id": str(chain.id),
                    "status": "REVERSED",
                    "reversal_entry_id": str(reversal_entry_id),
                }
                await uow.idempotency.complete(
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    response_status=200,
                    response_body=success_body,
                )
                await uow.commit()

                return ReversePaymentChainResult(
                    http_status=200,
                    chain_id=chain.id,
                    status="REVERSED",
                    reversal_entry_id=reversal_entry_id,
                    error_body=None,
                    replayed=False,
                )

        return await run_with_db_retry(
            _attempt,
            config=self._retry_config,
            on_retry=self._on_retry,
            sleep=self._sleep,
            uniform=self._uniform,
        )
