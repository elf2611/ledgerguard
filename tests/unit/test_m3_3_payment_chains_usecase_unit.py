from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from app.application.payment_chains import (
    AuthorizePaymentChainUseCase,
    CapturePaymentChainUseCase,
    CreatePaymentChainUseCase,
    ReversePaymentChainUseCase,
)
from app.application.retry import RetryConfig
from app.domain.entities import (
    Account,
    ApiKey,
    HoldAdjustment,
    HoldAdjustmentResult,
    IdempotencyRecord,
    JournalLineSpec,
    PaymentChain,
    PaymentChainStatus,
    PaymentLeg,
    PaymentLegInput,
)
from app.domain.exceptions import (
    AuthorizationError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    InvalidStateTransitionError,
    MissingIdempotencyKeyError,
    TransientConcurrencyError,
)


def _make_actor(*, scope: Any = "read_write", tenant_id: UUID | None = None) -> ApiKey:
    return ApiKey(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        key_prefix="lg_live_unit",
        key_hash="0" * 64,
        scope=scope,
        revoked_at=None,
        created_at=datetime.now(UTC),
    )


class _FakeIdempotencyRepo:
    def __init__(self, store: dict[tuple[UUID, str], IdempotencyRecord]) -> None:
        self._store = store

    async def acquire(
        self,
        *,
        record_id: UUID,
        tenant_id: UUID,
        key: str,
        request_hash: str,
    ) -> bool:
        if (tenant_id, key) in self._store:
            return False
        self._store[(tenant_id, key)] = IdempotencyRecord(
            id=record_id,
            tenant_id=tenant_id,
            key=key,
            request_hash=request_hash,
            status="IN_PROGRESS",
            response_status=None,
            response_body=None,
            created_at=datetime.now(UTC),
        )
        return True

    async def get_by_key(self, *, tenant_id: UUID, key: str) -> IdempotencyRecord | None:
        return self._store.get((tenant_id, key))

    async def complete(
        self,
        *,
        tenant_id: UUID,
        key: str,
        response_status: int,
        response_body: dict[str, Any],
    ) -> None:
        rec = self._store[(tenant_id, key)]
        self._store[(tenant_id, key)] = IdempotencyRecord(
            id=rec.id,
            tenant_id=rec.tenant_id,
            key=rec.key,
            request_hash=rec.request_hash,
            status="COMPLETED",
            response_status=response_status,
            response_body=response_body,
            created_at=rec.created_at,
        )


class _FakeAccountRepo:
    def __init__(
        self,
        accounts: dict[UUID, Account],
        *,
        fail_first_adjust_with: Exception | None = None,
    ) -> None:
        self._accounts = accounts
        self._fail_once = fail_first_adjust_with

    async def get_by_id(self, *, tenant_id: UUID, account_id: UUID) -> Account | None:
        acc = self._accounts.get(account_id)
        if acc is None or acc.tenant_id != tenant_id:
            return None
        return acc

    async def lock_accounts_by_ids(
        self,
        *,
        tenant_id: UUID,
        account_ids: Sequence[UUID],
    ) -> list[Account]:
        return [
            self._accounts[aid]
            for aid in sorted(set(account_ids))
            if aid in self._accounts and self._accounts[aid].tenant_id == tenant_id
        ]

    async def adjust_holds(
        self,
        *,
        tenant_id: UUID,
        currency: str,
        adjustments: Sequence[HoldAdjustment],
    ) -> HoldAdjustmentResult:
        _ = (tenant_id, currency, adjustments)
        if self._fail_once is not None:
            err = self._fail_once
            self._fail_once = None
            raise err
        return HoldAdjustmentResult(applied=True, outcome_code="APPLIED", failed_account_id=None)


class _FakeLedgerRepo:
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
    ) -> UUID:
        _ = (
            tenant_id,
            currency,
            reference_type,
            reference_id,
            lines,
            external_reference,
            outbox_event_type,
            outbox_payload,
        )
        return uuid.uuid4()


class _FakeChainRepo:
    def __init__(self, chains: dict[UUID, PaymentChain]) -> None:
        self._chains = chains

    async def get_by_id_for_update(
        self,
        *,
        tenant_id: UUID,
        chain_id: UUID,
    ) -> PaymentChain | None:
        chain = self._chains.get(chain_id)
        if chain is None or chain.tenant_id != tenant_id:
            return None
        return chain

    async def update_status(
        self,
        *,
        tenant_id: UUID,
        chain_id: UUID,
        status: PaymentChainStatus,
        failure_reason: str | None = None,
    ) -> PaymentChain:
        _ = tenant_id
        chain = self._chains[chain_id]
        updated = PaymentChain(
            id=chain.id,
            tenant_id=chain.tenant_id,
            currency=chain.currency,
            amount_minor=chain.amount_minor,
            status=status,
            failure_reason=failure_reason if status == "FAILED" else None,
            created_at=chain.created_at,
            legs=chain.legs,
        )
        self._chains[chain_id] = updated
        return updated


class _FakeUoW:
    def __init__(
        self,
        *,
        idem_store: dict[tuple[UUID, str], IdempotencyRecord],
        accounts: dict[UUID, Account],
        chains: dict[UUID, PaymentChain],
        fail_adjust_with: Exception | None = None,
        fail_commit_with: Exception | None = None,
    ) -> None:
        self._idem_store = idem_store
        self._snapshot = dict(idem_store)
        self._fail_commit_with = fail_commit_with
        self.idempotency = _FakeIdempotencyRepo(idem_store)
        self.accounts = _FakeAccountRepo(accounts, fail_first_adjust_with=fail_adjust_with)
        self.ledger = _FakeLedgerRepo()
        self.payment_chains = _FakeChainRepo(chains)
        self.committed = False
        self.rolled_back = False

    async def __aenter__(self) -> _FakeUoW:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is not None:
            await self.rollback()

    async def commit(self) -> None:
        if self._fail_commit_with is not None:
            raise self._fail_commit_with
        self.committed = True

    async def rollback(self) -> None:
        self._idem_store.clear()
        self._idem_store.update(self._snapshot)
        self.rolled_back = True


async def test_all_use_cases_enforce_scope_and_idempotency_key() -> None:
    bad_actor = _make_actor(scope="read_only")
    good_actor = _make_actor(scope="read_write")
    chain_id = uuid.uuid4()
    leg_input = PaymentLegInput(1, "DEBIT_HOLD", uuid.uuid4(), uuid.uuid4(), 100)

    def _unused_factory() -> Any:
        raise AssertionError("UoW factory should not be called before pre-TX validation")

    # Bad scope -> AuthorizationError
    with pytest.raises(AuthorizationError):
        await CreatePaymentChainUseCase(_unused_factory).execute(
            actor=bad_actor, idempotency_key="k1", currency="INR", legs=[leg_input]
        )
    with pytest.raises(AuthorizationError):
        await AuthorizePaymentChainUseCase(_unused_factory).execute(
            actor=bad_actor, idempotency_key="k1", chain_id=chain_id
        )
    with pytest.raises(AuthorizationError):
        await CapturePaymentChainUseCase(_unused_factory).execute(
            actor=bad_actor, idempotency_key="k1", chain_id=chain_id
        )
    with pytest.raises(AuthorizationError):
        await ReversePaymentChainUseCase(_unused_factory).execute(
            actor=bad_actor, idempotency_key="k1", chain_id=chain_id
        )

    # Blank or oversized Idempotency-Key -> MissingIdempotencyKeyError
    for bad_key in ("", "   ", "x" * 256):
        with pytest.raises(MissingIdempotencyKeyError):
            await CreatePaymentChainUseCase(_unused_factory).execute(
                actor=good_actor, idempotency_key=bad_key, currency="INR", legs=[leg_input]
            )
        with pytest.raises(MissingIdempotencyKeyError):
            await AuthorizePaymentChainUseCase(_unused_factory).execute(
                actor=good_actor, idempotency_key=bad_key, chain_id=chain_id
            )
        with pytest.raises(MissingIdempotencyKeyError):
            await CapturePaymentChainUseCase(_unused_factory).execute(
                actor=good_actor, idempotency_key=bad_key, chain_id=chain_id
            )
        with pytest.raises(MissingIdempotencyKeyError):
            await ReversePaymentChainUseCase(_unused_factory).execute(
                actor=good_actor, idempotency_key=bad_key, chain_id=chain_id
            )


async def test_reusing_idempotency_key_across_different_chain_ids_raises_conflict() -> None:
    actor = _make_actor()
    acc_1 = Account(
        uuid.uuid4(), actor.tenant_id, "INR", "CREDIT", "A", 10_000, 0, False, datetime.now(UTC)
    )
    acc_2 = Account(
        uuid.uuid4(), actor.tenant_id, "INR", "CREDIT", "B", 0, 0, False, datetime.now(UTC)
    )
    chain_1 = uuid.uuid4()
    chain_2 = uuid.uuid4()

    def _chain(cid: UUID) -> PaymentChain:
        return PaymentChain(
            id=cid,
            tenant_id=actor.tenant_id,
            currency="INR",
            amount_minor=1_000,
            status="PENDING",
            failure_reason=None,
            created_at=datetime.now(UTC),
            legs=(
                PaymentLeg(
                    uuid.uuid4(),
                    actor.tenant_id,
                    cid,
                    "INR",
                    1,
                    "DEBIT_HOLD",
                    f"{cid}:1:DEBIT_HOLD",
                    acc_1.id,
                    acc_2.id,
                    1_000,
                    "PENDING",
                ),
            ),
        )

    idem_store: dict[tuple[UUID, str], IdempotencyRecord] = {}
    chains = {chain_1: _chain(chain_1), chain_2: _chain(chain_2)}
    accounts = {acc_1.id: acc_1, acc_2.id: acc_2}

    def _factory() -> Any:
        return _FakeUoW(idem_store=idem_store, accounts=accounts, chains=chains)

    uc = AuthorizePaymentChainUseCase(_factory)
    res_1 = await uc.execute(actor=actor, idempotency_key="shared-key", chain_id=chain_1)
    assert res_1.status == "AUTHORIZED" and res_1.replayed is False

    # Same key + different chain_id -> IdempotencyConflictError (409)
    with pytest.raises(IdempotencyConflictError):
        await uc.execute(actor=actor, idempotency_key="shared-key", chain_id=chain_2)


async def test_retry_policy_uses_fresh_uow_on_40001_and_never_retries_domain_errors() -> None:
    actor = _make_actor()
    acc_1 = Account(
        uuid.uuid4(), actor.tenant_id, "INR", "CREDIT", "A", 10_000, 0, False, datetime.now(UTC)
    )
    acc_2 = Account(
        uuid.uuid4(), actor.tenant_id, "INR", "CREDIT", "B", 0, 0, False, datetime.now(UTC)
    )
    chain_id = uuid.uuid4()
    chain = PaymentChain(
        id=chain_id,
        tenant_id=actor.tenant_id,
        currency="INR",
        amount_minor=1_000,
        status="PENDING",
        failure_reason=None,
        created_at=datetime.now(UTC),
        legs=(
            PaymentLeg(
                uuid.uuid4(),
                actor.tenant_id,
                chain_id,
                "INR",
                1,
                "DEBIT_HOLD",
                f"{chain_id}:1:DEBIT_HOLD",
                acc_1.id,
                acc_2.id,
                1_000,
                "PENDING",
            ),
        ),
    )

    idem_store: dict[tuple[UUID, str], IdempotencyRecord] = {}
    created_uows: list[_FakeUoW] = []
    retries: list[tuple[int, str]] = []

    def _factory() -> Any:
        fail_err = TransientConcurrencyError("40001") if len(created_uows) == 0 else None
        uow = _FakeUoW(
            idem_store=idem_store,
            accounts={acc_1.id: acc_1, acc_2.id: acc_2},
            chains={chain_id: chain},
            fail_adjust_with=fail_err,
        )
        created_uows.append(uow)
        return uow

    async def _no_sleep(_sec: float) -> None:
        return None

    uc = AuthorizePaymentChainUseCase(
        _factory,
        retry_config=RetryConfig(max_attempts=3, base_delay_ms=1, max_delay_ms=5),
        on_retry=lambda attempt, sqlstate: retries.append((attempt, sqlstate)),
        sleep=_no_sleep,
    )
    res = await uc.execute(actor=actor, idempotency_key="retry-key", chain_id=chain_id)
    assert res.status == "AUTHORIZED"
    assert len(created_uows) == 2
    assert created_uows[0] is not created_uows[1]
    assert created_uows[0].rolled_back is True
    assert created_uows[1].committed is True
    assert retries == [(1, "40001")]

    # InvalidStateTransitionError & IdempotencyInProgressError must NEVER be retried
    non_retry_uows: list[_FakeUoW] = []

    def _non_retry_factory() -> Any:
        uow = _FakeUoW(
            idem_store={},
            accounts={acc_1.id: acc_1, acc_2.id: acc_2},
            chains={chain_id: chain},
            fail_adjust_with=IdempotencyInProgressError(1),
        )
        non_retry_uows.append(uow)
        return uow

    with pytest.raises(InvalidStateTransitionError):
        await CapturePaymentChainUseCase(_non_retry_factory, sleep=_no_sleep).execute(
            actor=actor, idempotency_key="k-inv", chain_id=chain_id
        )
    assert len(non_retry_uows) == 1

    with pytest.raises(IdempotencyInProgressError):
        await AuthorizePaymentChainUseCase(_non_retry_factory, sleep=_no_sleep).execute(
            actor=actor, idempotency_key="k-inp", chain_id=chain_id
        )
    assert len(non_retry_uows) == 2
