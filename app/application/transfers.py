from __future__ import annotations

import uuid
from collections.abc import Callable
from uuid import UUID

from app.application.ports import UnitOfWorkPort
from app.application.retry import OnRetryFn, RetryConfig, SleepFn, UniformFn, run_with_db_retry
from app.domain.entities import ApiKey, TransferResult
from app.domain.exceptions import (
    AuthorizationError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    MissingIdempotencyKeyError,
    ResourceNotFoundError,
    SameAccountTransferError,
)
from app.domain.transfers import (
    TRANSFER_POSTED_EVENT_TYPE,
    build_transfer_journal_lines,
    build_transfer_posted_event_payload,
    normalize_transfer_request,
)

MAX_IDEMPOTENCY_KEY_LENGTH = 255


class CreateTransferUseCase:
    """Execute an idempotent, ordered-lock, retry-safe direct transfer via post_journal()."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWorkPort],
        *,
        retry_config: RetryConfig | None = None,
        on_retry: OnRetryFn | None = None,
        sleep: SleepFn | None = None,
        uniform: UniformFn | None = None,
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
        from_account_id: UUID,
        to_account_id: UUID,
        amount_minor: int,
        currency: str,
        reference: str,
    ) -> TransferResult:
        if actor.scope not in ("read_write", "admin"):
            raise AuthorizationError("Insufficient scope to execute transfers")

        clean_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
        if not clean_key or len(clean_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise MissingIdempotencyKeyError(
                f"Idempotency-Key must be 1..{MAX_IDEMPOTENCY_KEY_LENGTH} non-whitespace chars"
            )

        normalized = normalize_transfer_request(
            from_account_id=from_account_id,
            to_account_id=to_account_id,
            amount_minor=amount_minor,
            currency=currency,
            reference=reference,
        )

        if from_account_id == to_account_id:
            raise SameAccountTransferError("Source and destination accounts must be distinct")

        async def _attempt() -> TransferResult:
            # Open a fresh Unit of Work per attempt; never retry inside an aborted transaction.
            async with self._uow_factory() as uow:
                acquired = await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    request_hash=normalized.request_hash,
                )

                if not acquired:
                    existing = await uow.idempotency.get_by_key(
                        tenant_id=actor.tenant_id,
                        key=clean_key,
                    )
                    await uow.rollback()
                    if existing is None or existing.status != "COMPLETED":
                        raise IdempotencyInProgressError(retry_after_seconds=1)
                    if existing.request_hash != normalized.request_hash:
                        raise IdempotencyConflictError(
                            "Idempotency-Key was already used with a different request payload"
                        )
                    if existing.response_body is None or "journal_entry_id" not in (
                        existing.response_body
                    ):
                        raise RuntimeError("Stored completed idempotency response is malformed")
                    return TransferResult(
                        journal_entry_id=UUID(str(existing.response_body["journal_entry_id"])),
                        status="POSTED",
                        replayed=True,
                    )

                locked_accounts = await uow.accounts.lock_accounts_by_ids(
                    tenant_id=actor.tenant_id,
                    account_ids=[from_account_id, to_account_id],
                )
                accounts_by_id = {acc.id: acc for acc in locked_accounts}
                if from_account_id not in accounts_by_id or to_account_id not in accounts_by_id:
                    raise ResourceNotFoundError("Source or destination account not found")

                from_account = accounts_by_id[from_account_id]
                to_account = accounts_by_id[to_account_id]

                lines = build_transfer_journal_lines(
                    from_account=from_account,
                    to_account=to_account,
                    amount_minor=normalized.amount_minor,
                    currency=normalized.currency,
                )

                transfer_id = uuid.uuid4()
                outbox_payload = build_transfer_posted_event_payload(
                    transfer_id=transfer_id,
                    from_account_id=from_account_id,
                    to_account_id=to_account_id,
                    amount_minor=normalized.amount_minor,
                    currency=normalized.currency,
                    external_reference=normalized.external_reference,
                )

                journal_entry_id = await uow.ledger.post_journal(
                    tenant_id=actor.tenant_id,
                    currency=normalized.currency,
                    reference_type="TRANSFER",
                    reference_id=transfer_id,
                    lines=lines,
                    external_reference=normalized.external_reference,
                    outbox_event_type=TRANSFER_POSTED_EVENT_TYPE,
                    outbox_payload=outbox_payload,
                )

                response_body = {
                    "journal_entry_id": str(journal_entry_id),
                    "status": "POSTED",
                }
                await uow.idempotency.complete(
                    tenant_id=actor.tenant_id,
                    key=clean_key,
                    response_status=201,
                    response_body=response_body,
                )
                await uow.commit()

                return TransferResult(
                    journal_entry_id=journal_entry_id,
                    status="POSTED",
                    replayed=False,
                )

        if self._sleep is not None and self._uniform is not None:
            return await run_with_db_retry(
                _attempt,
                config=self._retry_config,
                on_retry=self._on_retry,
                sleep=self._sleep,
                uniform=self._uniform,
            )
        if self._sleep is not None:
            return await run_with_db_retry(
                _attempt,
                config=self._retry_config,
                on_retry=self._on_retry,
                sleep=self._sleep,
            )
        if self._uniform is not None:
            return await run_with_db_retry(
                _attempt,
                config=self._retry_config,
                on_retry=self._on_retry,
                uniform=self._uniform,
            )
        return await run_with_db_retry(
            _attempt,
            config=self._retry_config,
            on_retry=self._on_retry,
        )
