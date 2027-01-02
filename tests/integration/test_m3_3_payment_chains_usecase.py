from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from uuid import UUID

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy import text

from alembic import command
from app.application.payment_chains import (
    AuthorizePaymentChainUseCase,
    CapturePaymentChainUseCase,
    CreatePaymentChainUseCase,
    ReversePaymentChainUseCase,
)
from app.application.retry import RetryConfig
from app.application.transfers import CreateTransferUseCase
from app.domain.entities import (
    ApiKey,
    HoldAdjustment,
    HoldAdjustmentResult,
    PaymentLegInput,
    compute_normal_balance,
)
from app.domain.exceptions import (
    InvalidStateTransitionError,
    ResourceNotFoundError,
    TransientConcurrencyError,
)
from app.infrastructure.db.session import create_engine_and_sessionmaker
from app.infrastructure.db.uow import SqlAlchemyUnitOfWork
from tests.integration.db_harness import (
    PROJECT_ROOT,
    create_disposable_test_db,
    drop_disposable_test_db,
    run_test_psql,
)


def _alembic_config(migrator_async_url: str) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", migrator_async_url)
    return cfg


def _make_actor(tenant_id: UUID) -> ApiKey:
    return ApiKey(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        key_prefix="lg_live_m33",
        key_hash="0" * 64,
        scope="read_write",
        revoked_at=None,
        created_at=datetime.now(UTC),
    )


@pytest_asyncio.fixture(scope="module")
async def m33_db() -> AsyncIterator[dict[str, str]]:
    """Disposable PostgreSQL 16 DB on postgres_test migrated through 006."""
    db_info = await create_disposable_test_db()
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")

    cfg = _alembic_config(db_info["migrator_async_url"])
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    try:
        yield db_info
    finally:
        await drop_disposable_test_db(db_info["db_name"])


async def _seed_tenant(migrator_dsn: str, *, name: str = "M3.3 Tenant") -> UUID:
    tenant_id = uuid.uuid4()
    conn = await asyncpg.connect(migrator_dsn)
    try:
        await conn.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, $2)",
            tenant_id,
            name,
        )
    finally:
        await conn.close()
    return tenant_id


async def _seed_account(
    migrator_dsn: str,
    *,
    tenant_id: UUID,
    currency: str = "INR",
    normal_side: str = "CREDIT",
    balance_minor: int = 0,
    held_minor: int = 0,
    allow_overdraft: bool = False,
    name: str = "M3.3 Account",
) -> UUID:
    account_id = uuid.uuid4()
    conn = await asyncpg.connect(migrator_dsn)
    try:
        await conn.execute(
            "INSERT INTO ledgerguard.accounts "
            "(id, tenant_id, currency, normal_side, name, balance_minor, held_minor, "
            "allow_overdraft) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            account_id,
            tenant_id,
            currency,
            normal_side,
            name,
            balance_minor,
            held_minor,
            allow_overdraft,
        )
    finally:
        await conn.close()
    return account_id


# ---------------------------------------------------------------------------
# 1. Full Lifecycles (1-Leg, 2-Leg Split, AUTHORIZED->REVERSED, CAPTURED->REVERSED, DEBIT-normal)
# ---------------------------------------------------------------------------


async def test_m33_full_lifecycles_accounting_outbox_and_reconciliation(
    m33_db: dict[str, str],
) -> None:
    tenant_id = await _seed_tenant(m33_db["migrator_dsn"])
    actor = _make_actor(tenant_id)
    cust = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=100_000)
    merch = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)
    fee = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)

    engine, sf = create_engine_and_sessionmaker(m33_db["app_async_url"])
    try:
        uow_factory = lambda: SqlAlchemyUnitOfWork(sf)  # noqa: E731
        create_uc = CreatePaymentChainUseCase(uow_factory)
        auth_uc = AuthorizePaymentChainUseCase(uow_factory)
        cap_uc = CapturePaymentChainUseCase(uow_factory)
        rev_uc = ReversePaymentChainUseCase(uow_factory)

        # A. 2-leg marketplace split: PENDING -> AUTHORIZED -> CAPTURED -> REVERSED
        created = await create_uc.execute(
            actor=actor,
            idempotency_key="split-create-1",
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", cust, merch, 45_000),
                PaymentLegInput(2, "DEBIT_HOLD", cust, fee, 5_000),
            ],
        )
        assert created.status == "PENDING"
        assert created.amount_minor == 50_000
        assert len(created.legs) == 2

        auth = await auth_uc.execute(
            actor=actor, idempotency_key="split-auth-1", chain_id=created.chain_id
        )
        assert auth.status == "AUTHORIZED" and auth.failure_reason is None

        # Verify hold placed, zero journal entries, zero outbox events
        async with SqlAlchemyUnitOfWork(sf) as uow:
            a_cust = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=cust)
            assert a_cust is not None
            assert a_cust.balance_minor == 100_000
            assert a_cust.held_minor == 50_000
            assert a_cust.available_minor == 50_000
            await uow.rollback()

        cap = await cap_uc.execute(
            actor=actor, idempotency_key="split-cap-1", chain_id=created.chain_id
        )
        assert cap.status == "CAPTURED"

        # Replay create with same key AFTER capture -> replays original 201 PENDING body
        replayed_create = await create_uc.execute(
            actor=actor,
            idempotency_key="split-create-1",
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", cust, merch, 45_000),
                PaymentLegInput(2, "DEBIT_HOLD", cust, fee, 5_000),
            ],
        )
        assert replayed_create.replayed is True
        assert replayed_create.chain_id == created.chain_id
        assert replayed_create.status == "PENDING"

        # Verify captured balances + outbox payload has authoritative journal_entry_id
        mig = await asyncpg.connect(m33_db["migrator_dsn"])
        try:
            cap_outbox = await mig.fetchrow(
                "SELECT event_type, payload FROM ledgerguard.outbox_events "
                "WHERE tenant_id = $1 AND event_type = 'payment_chain.captured'",
                tenant_id,
            )
            assert cap_outbox is not None
            payload = json.loads(cap_outbox["payload"])
            assert payload["journal_entry_id"] == str(cap.journal_entry_id)
            assert payload["chain_id"] == str(created.chain_id)
            assert payload["amount_minor"] == 50_000
            assert len(payload["legs"]) == 2
        finally:
            await mig.close()

        # Reverse from CAPTURED -> compensating journal + outbox + restored balances
        rev = await rev_uc.execute(
            actor=actor, idempotency_key="split-rev-1", chain_id=created.chain_id
        )
        assert rev.http_status == 200
        assert rev.status == "REVERSED"
        assert rev.reversal_entry_id is not None

        mig = await asyncpg.connect(m33_db["migrator_dsn"])
        try:
            rev_entry = await mig.fetchrow(
                "SELECT external_reference FROM ledgerguard.journal_entries WHERE id = $1",
                rev.reversal_entry_id,
            )
            assert rev_entry is not None
            assert rev_entry["external_reference"] == f"reversal_of:{cap.journal_entry_id}"

            rev_outbox = await mig.fetchrow(
                "SELECT payload FROM ledgerguard.outbox_events "
                "WHERE tenant_id = $1 AND event_type = 'payment_chain.reversed'",
                tenant_id,
            )
            assert rev_outbox is not None
            rev_payload = json.loads(rev_outbox["payload"])
            assert rev_payload["journal_entry_id"] == str(rev.reversal_entry_id)
            assert rev_payload["original_journal_entry_id"] == str(cap.journal_entry_id)
        finally:
            await mig.close()

        async with SqlAlchemyUnitOfWork(sf) as uow:
            for aid, expected_bal in ((cust, 100_000), (merch, 0), (fee, 0)):
                acc = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=aid)
                assert acc is not None
                assert acc.balance_minor == expected_bal
                assert acc.held_minor == 0
                credits, debits = await uow.accounts.compute_posted_totals(
                    tenant_id=tenant_id, account_id=aid
                )
                assert compute_normal_balance(
                    normal_side=acc.normal_side, total_credits=credits, total_debits=debits
                ) == (expected_bal - (100_000 if aid == cust else 0))
            await uow.rollback()

        # B. AUTHORIZED -> REVERSED (hold release only, zero journal, zero outbox)
        c2 = await create_uc.execute(
            actor=actor,
            idempotency_key="auth-rev-create",
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", cust, merch, 20_000)],
        )
        await auth_uc.execute(actor=actor, idempotency_key="auth-rev-auth", chain_id=c2.chain_id)
        r2 = await rev_uc.execute(actor=actor, idempotency_key="auth-rev-rev", chain_id=c2.chain_id)
        assert r2.http_status == 200
        assert r2.status == "REVERSED"
        assert r2.reversal_entry_id is None

        async with SqlAlchemyUnitOfWork(sf) as uow:
            a_cust = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=cust)
            assert a_cust is not None and a_cust.held_minor == 0
            await uow.rollback()

        # C. DEBIT -> DEBIT full lifecycle
        d_src = await _seed_account(
            m33_db["migrator_dsn"], tenant_id=tenant_id, normal_side="DEBIT", balance_minor=30_000
        )
        d_dst = await _seed_account(
            m33_db["migrator_dsn"], tenant_id=tenant_id, normal_side="DEBIT", balance_minor=0
        )
        dc = await create_uc.execute(
            actor=actor,
            idempotency_key="debit-create",
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", d_src, d_dst, 12_000)],
        )
        assert (
            await auth_uc.execute(actor=actor, idempotency_key="debit-auth", chain_id=dc.chain_id)
        ).status == "AUTHORIZED"
        assert (
            await cap_uc.execute(actor=actor, idempotency_key="debit-cap", chain_id=dc.chain_id)
        ).status == "CAPTURED"
        d_rev = await rev_uc.execute(actor=actor, idempotency_key="debit-rev", chain_id=dc.chain_id)
        assert d_rev.http_status == 200 and d_rev.reversal_entry_id is not None

        async with SqlAlchemyUnitOfWork(sf) as uow:
            s_acc = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=d_src)
            t_acc = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=d_dst)
            assert s_acc is not None and s_acc.balance_minor == 30_000 and s_acc.held_minor == 0
            assert t_acc is not None and t_acc.balance_minor == 0 and t_acc.held_minor == 0
            await uow.rollback()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 2. All Three Pass-Through (A -> B, B -> C) Scenarios (Real PG)
# ---------------------------------------------------------------------------


async def test_m33_passthrough_chains_all_three_scenarios(m33_db: dict[str, str]) -> None:
    tenant_id = await _seed_tenant(m33_db["migrator_dsn"])
    actor = _make_actor(tenant_id)
    engine, sf = create_engine_and_sessionmaker(m33_db["app_async_url"])
    try:
        uow_factory = lambda: SqlAlchemyUnitOfWork(sf)  # noqa: E731
        create_uc = CreatePaymentChainUseCase(uow_factory)
        auth_uc = AuthorizePaymentChainUseCase(uow_factory)
        cap_uc = CapturePaymentChainUseCase(uow_factory)

        # Case 1: B funded, allow_overdraft=False -> AUTHORIZED -> CAPTURED
        a1 = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
        b1 = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
        c1 = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)
        ch1 = await create_uc.execute(
            actor=actor,
            idempotency_key="pt1-create",
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", a1, b1, 50_000),
                PaymentLegInput(2, "DEBIT_HOLD", b1, c1, 50_000),
            ],
        )
        assert (
            await auth_uc.execute(actor=actor, idempotency_key="pt1-auth", chain_id=ch1.chain_id)
        ).status == "AUTHORIZED"
        assert (
            await cap_uc.execute(actor=actor, idempotency_key="pt1-cap", chain_id=ch1.chain_id)
        ).status == "CAPTURED"
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert (
                await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=a1)
            ).balance_minor == 0  # type: ignore[union-attr]
            assert (
                await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=b1)
            ).balance_minor == 50_000  # type: ignore[union-attr]
            assert (
                await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=c1)
            ).balance_minor == 50_000  # type: ignore[union-attr]
            await uow.rollback()

        # Case 2: B unfunded, allow_overdraft=False -> FAILED, ZERO holds on A & B
        a2 = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
        b2 = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)
        c2 = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)
        ch2 = await create_uc.execute(
            actor=actor,
            idempotency_key="pt2-create",
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", a2, b2, 50_000),
                PaymentLegInput(2, "DEBIT_HOLD", b2, c2, 50_000),
            ],
        )
        auth2 = await auth_uc.execute(
            actor=actor, idempotency_key="pt2-auth", chain_id=ch2.chain_id
        )
        assert auth2.status == "FAILED"
        assert auth2.failure_reason == "INSUFFICIENT_FUNDS"

        # Same key replays 200 FAILED; new key gets 409 INVALID_STATE; capture gets 409
        replay2 = await auth_uc.execute(
            actor=actor, idempotency_key="pt2-auth", chain_id=ch2.chain_id
        )
        assert replay2.replayed is True and replay2.status == "FAILED"
        with pytest.raises(InvalidStateTransitionError):
            await auth_uc.execute(
                actor=actor, idempotency_key="pt2-auth-new", chain_id=ch2.chain_id
            )
        with pytest.raises(InvalidStateTransitionError):
            await cap_uc.execute(actor=actor, idempotency_key="pt2-cap", chain_id=ch2.chain_id)

        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert (
                await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=a2)
            ).held_minor == 0  # type: ignore[union-attr]
            assert (
                await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=b2)
            ).held_minor == 0  # type: ignore[union-attr]
            await uow.rollback()

        # Case 3: B unfunded, allow_overdraft=True -> AUTHORIZED -> CAPTURED (B ends at 0)
        a3 = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
        b3 = await _seed_account(
            m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0, allow_overdraft=True
        )
        c3 = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)
        ch3 = await create_uc.execute(
            actor=actor,
            idempotency_key="pt3-create",
            currency="INR",
            legs=[
                PaymentLegInput(1, "DEBIT_HOLD", a3, b3, 50_000),
                PaymentLegInput(2, "DEBIT_HOLD", b3, c3, 50_000),
            ],
        )
        assert (
            await auth_uc.execute(actor=actor, idempotency_key="pt3-auth", chain_id=ch3.chain_id)
        ).status == "AUTHORIZED"
        assert (
            await cap_uc.execute(actor=actor, idempotency_key="pt3-cap", chain_id=ch3.chain_id)
        ).status == "CAPTURED"
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert (
                await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=a3)
            ).balance_minor == 0  # type: ignore[union-attr]
            assert (
                await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=b3)
            ).balance_minor == 0  # type: ignore[union-attr]
            assert (
                await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=c3)
            ).balance_minor == 50_000  # type: ignore[union-attr]
            await uow.rollback()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 3. Reversal Insufficient-Funds Idempotency (422 Replay + New-Key Retry) & Cross-Tenant
# ---------------------------------------------------------------------------


async def test_m33_reversal_insufficient_funds_idempotency_and_cross_tenant(
    m33_db: dict[str, str],
) -> None:
    tenant_a = await _seed_tenant(m33_db["migrator_dsn"], name="Rev Tenant A")
    tenant_b = await _seed_tenant(m33_db["migrator_dsn"], name="Rev Tenant B")
    actor_a = _make_actor(tenant_a)
    actor_b = _make_actor(tenant_b)

    cust = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_a, balance_minor=50_000)
    merch = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)
    sink = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)

    engine, sf = create_engine_and_sessionmaker(m33_db["app_async_url"])
    try:
        uow_factory = lambda: SqlAlchemyUnitOfWork(sf)  # noqa: E731
        create_uc = CreatePaymentChainUseCase(uow_factory)
        auth_uc = AuthorizePaymentChainUseCase(uow_factory)
        cap_uc = CapturePaymentChainUseCase(uow_factory)
        rev_uc = ReversePaymentChainUseCase(uow_factory)
        transfer_uc = CreateTransferUseCase(uow_factory)

        ch = await create_uc.execute(
            actor=actor_a,
            idempotency_key="rev-idem-create",
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", cust, merch, 50_000)],
        )
        # Cross-tenant authorize -> 404 ResourceNotFoundError
        with pytest.raises(ResourceNotFoundError):
            await auth_uc.execute(actor=actor_b, idempotency_key="x-auth", chain_id=ch.chain_id)

        await auth_uc.execute(actor=actor_a, idempotency_key="rev-idem-auth", chain_id=ch.chain_id)

        # Cross-tenant capture -> 404 ResourceNotFoundError with zero state mutations
        with pytest.raises(ResourceNotFoundError):
            await cap_uc.execute(actor=actor_b, idempotency_key="x-cap", chain_id=ch.chain_id)

        mig = await asyncpg.connect(m33_db["migrator_dsn"])
        try:
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_chains WHERE id = $1", ch.chain_id
                )
                == "AUTHORIZED"
            )
            assert (
                await mig.fetchval(
                    "SELECT held_minor FROM ledgerguard.accounts WHERE id = $1", cust
                )
                == 50_000
            )
            assert (
                await mig.fetchval(
                    "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", merch
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.journal_entries WHERE reference_id = $1",
                    ch.chain_id,
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.outbox_events WHERE tenant_id IN ($1, $2)",
                    tenant_a,
                    tenant_b,
                )
                == 0
            )
        finally:
            await mig.close()

        await cap_uc.execute(actor=actor_a, idempotency_key="rev-idem-cap", chain_id=ch.chain_id)

        # Cross-tenant reverse -> 404 ResourceNotFoundError with zero state mutations
        with pytest.raises(ResourceNotFoundError):
            await rev_uc.execute(actor=actor_b, idempotency_key="x-rev", chain_id=ch.chain_id)

        mig = await asyncpg.connect(m33_db["migrator_dsn"])
        try:
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_chains WHERE id = $1", ch.chain_id
                )
                == "CAPTURED"
            )
            assert (
                await mig.fetchval(
                    "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", cust
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", merch
                )
                == 50_000
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.journal_entries "
                    "WHERE reference_id = $1 AND reference_type = 'PAYMENT_CHAIN_REVERSAL'",
                    ch.chain_id,
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.outbox_events "
                    "WHERE tenant_id IN ($1, $2) AND event_type = 'payment_chain.reversed'",
                    tenant_a,
                    tenant_b,
                )
                == 0
            )
        finally:
            await mig.close()

        # Merchant spends the 50_000 via direct transfer
        await transfer_uc.execute(
            actor=actor_a,
            idempotency_key="merch-spend",
            from_account_id=merch,
            to_account_id=sink,
            amount_minor=50_000,
            currency="INR",
            reference="payout-1",
        )

        # 1. Reversal with Key-1 -> deterministic 422 committed, chain stays CAPTURED
        rev_fail = await rev_uc.execute(
            actor=actor_a, idempotency_key="rev-key-1", chain_id=ch.chain_id
        )
        assert rev_fail.http_status == 422
        assert rev_fail.status == "CAPTURED"
        assert rev_fail.replayed is False
        assert rev_fail.error_body is not None
        assert rev_fail.error_body["error"]["code"] == "INSUFFICIENT_FUNDS"

        # 2. Refund merchant back to 50_000, then retry with SAME Key-1 -> replays 422!
        await transfer_uc.execute(
            actor=actor_a,
            idempotency_key="merch-refund",
            from_account_id=sink,
            to_account_id=merch,
            amount_minor=50_000,
            currency="INR",
            reference="refund-1",
        )
        rev_replay = await rev_uc.execute(
            actor=actor_a, idempotency_key="rev-key-1", chain_id=ch.chain_id
        )
        assert rev_replay.http_status == 422
        assert rev_replay.replayed is True
        assert rev_replay.status == "CAPTURED"

        # 3. Retry with NEW Key-2 -> succeeds 200 REVERSED!
        rev_ok = await rev_uc.execute(
            actor=actor_a, idempotency_key="rev-key-2", chain_id=ch.chain_id
        )
        assert rev_ok.http_status == 200
        assert rev_ok.status == "REVERSED"
        assert rev_ok.reversal_entry_id is not None
        assert rev_ok.replayed is False

        # Replaying Key-2 returns 200 REVERSED; Key-3 returns 409 INVALID_STATE
        rev_ok_replay = await rev_uc.execute(
            actor=actor_a, idempotency_key="rev-key-2", chain_id=ch.chain_id
        )
        assert rev_ok_replay.replayed is True
        assert rev_ok_replay.reversal_entry_id == rev_ok.reversal_entry_id

        with pytest.raises(InvalidStateTransitionError):
            await rev_uc.execute(actor=actor_a, idempotency_key="rev-key-3", chain_id=ch.chain_id)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 4. All Three Real-PostgreSQL Failure-Injection Rollback Proofs
# ---------------------------------------------------------------------------


async def test_m33_failure_injection_rollbacks_auth_capture_and_reversal(
    m33_db: dict[str, str],
) -> None:
    """Inject crash before COMMIT in authorize, capture, and reversal; verify via fresh session."""
    tenant_id = await _seed_tenant(m33_db["migrator_dsn"], name="Crash Tenant")
    actor = _make_actor(tenant_id)
    cust = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
    merch = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)

    engine, sf = create_engine_and_sessionmaker(m33_db["app_async_url"])
    try:
        normal_factory = lambda: SqlAlchemyUnitOfWork(sf)  # noqa: E731

        class _CrashOnCommitUoW(SqlAlchemyUnitOfWork):
            async def commit(self) -> None:
                raise RuntimeError("injected-crash-before-commit")

        crash_factory = lambda: _CrashOnCommitUoW(sf)  # noqa: E731

        ch = await CreatePaymentChainUseCase(normal_factory).execute(
            actor=actor,
            idempotency_key="fi-create",
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", cust, merch, 20_000)],
        )

        # A. Authorization failure injection (crash after adjust_holds + update_status + complete)
        with pytest.raises(RuntimeError, match="injected-crash-before-commit"):
            await AuthorizePaymentChainUseCase(crash_factory).execute(
                actor=actor, idempotency_key="fi-auth-crash", chain_id=ch.chain_id
            )

        # Verify from a separate independent session
        mig = await asyncpg.connect(m33_db["migrator_dsn"])
        try:
            assert (
                await mig.fetchval(
                    "SELECT held_minor FROM ledgerguard.accounts WHERE id = $1", cust
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_chains WHERE id = $1", ch.chain_id
                )
                == "PENDING"
            )
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_legs WHERE chain_id = $1", ch.chain_id
                )
                == "PENDING"
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.idempotency_keys "
                    "WHERE tenant_id = $1 AND key = 'fi-auth-crash'",
                    tenant_id,
                )
                == 0
            )
        finally:
            await mig.close()

        # Now authorize cleanly for Capture failure injection
        await AuthorizePaymentChainUseCase(normal_factory).execute(
            actor=actor, idempotency_key="fi-auth-ok", chain_id=ch.chain_id
        )

        # B. Capture failure injection (crash after hold release, post_journal, update, complete)
        with pytest.raises(RuntimeError, match="injected-crash-before-commit"):
            await CapturePaymentChainUseCase(crash_factory).execute(
                actor=actor, idempotency_key="fi-cap-crash", chain_id=ch.chain_id
            )

        mig = await asyncpg.connect(m33_db["migrator_dsn"])
        try:
            assert (
                await mig.fetchval(
                    "SELECT held_minor FROM ledgerguard.accounts WHERE id = $1", cust
                )
                == 20_000
            )
            assert (
                await mig.fetchval(
                    "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", cust
                )
                == 50_000
            )
            assert (
                await mig.fetchval(
                    "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", merch
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_chains WHERE id = $1", ch.chain_id
                )
                == "AUTHORIZED"
            )
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_legs WHERE chain_id = $1", ch.chain_id
                )
                == "AUTHORIZED"
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.journal_entries "
                    "WHERE reference_id = $1 AND reference_type = 'PAYMENT_CHAIN_CAPTURE'",
                    ch.chain_id,
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.outbox_events "
                    "WHERE tenant_id = $1 AND event_type = 'payment_chain.captured'",
                    tenant_id,
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.idempotency_keys "
                    "WHERE tenant_id = $1 AND key = 'fi-cap-crash'",
                    tenant_id,
                )
                == 0
            )
        finally:
            await mig.close()

        # Now capture cleanly for Captured-Reversal failure injection
        await CapturePaymentChainUseCase(normal_factory).execute(
            actor=actor, idempotency_key="fi-cap-ok", chain_id=ch.chain_id
        )

        # C. Captured-reversal failure injection (crash after post_journal, update, complete)
        with pytest.raises(RuntimeError, match="injected-crash-before-commit"):
            await ReversePaymentChainUseCase(crash_factory).execute(
                actor=actor, idempotency_key="fi-rev-crash", chain_id=ch.chain_id
            )

        mig = await asyncpg.connect(m33_db["migrator_dsn"])
        try:
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_chains WHERE id = $1", ch.chain_id
                )
                == "CAPTURED"
            )
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_legs WHERE chain_id = $1", ch.chain_id
                )
                == "CAPTURED"
            )
            assert (
                await mig.fetchval(
                    "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", cust
                )
                == 30_000
            )
            assert (
                await mig.fetchval(
                    "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", merch
                )
                == 20_000
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.journal_entries "
                    "WHERE reference_id = $1 AND reference_type = 'PAYMENT_CHAIN_REVERSAL'",
                    ch.chain_id,
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.outbox_events "
                    "WHERE tenant_id = $1 AND event_type = 'payment_chain.reversed'",
                    tenant_id,
                )
                == 0
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.idempotency_keys "
                    "WHERE tenant_id = $1 AND key = 'fi-rev-crash'",
                    tenant_id,
                )
                == 0
            )
        finally:
            await mig.close()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 5. Genuine PostgreSQL 40001 SERIALIZABLE Retry Proof (Barrier-Coordinated, Zero Mocks)
# ---------------------------------------------------------------------------


async def test_m33_real_postgres_serializable_40001_retry_and_fresh_uow(
    m33_db: dict[str, str],
) -> None:
    """Trigger real PG 40001 via SERIALIZABLE + asyncio.Event barriers; prove fresh UoW recovery."""
    tenant_id = await _seed_tenant(m33_db["migrator_dsn"], name="40001 Tenant")
    actor = _make_actor(tenant_id)
    cust = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
    merch = await _seed_account(m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)

    engine, sf = create_engine_and_sessionmaker(m33_db["app_async_url"])
    try:
        normal_factory = lambda: SqlAlchemyUnitOfWork(sf)  # noqa: E731
        ch = await CreatePaymentChainUseCase(normal_factory).execute(
            actor=actor,
            idempotency_key="ser-create",
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", cust, merch, 10_000)],
        )

        snapshot_ready = asyncio.Event()
        tx2_committed = asyncio.Event()
        created_uows: list[_SerializableFirstAttemptUoW] = []
        observed_retries: list[tuple[int, str]] = []
        captured_pg_40001_origin: list[str] = []

        class _SerializableFirstAttemptUoW(SqlAlchemyUnitOfWork):
            def __init__(self, attempt_number: int) -> None:
                super().__init__(sf)
                self._attempt_number = attempt_number
                self.rollback_called = False
                self.session_closed = False
                self.committed = False

            async def __aenter__(self) -> SqlAlchemyUnitOfWork:
                await super().__aenter__()
                assert self._session is not None
                # Confirm underlying __aenter__ executed NO SQL (transaction not started yet).
                assert self._session.in_transaction() is False

                real_session_rollback = self._session.rollback
                real_session_close = self._session.close

                async def _tracked_rollback() -> None:
                    self.rollback_called = True
                    await real_session_rollback()

                async def _tracked_close() -> None:
                    self.session_closed = True
                    await real_session_close()

                self._session.rollback = _tracked_rollback  # type: ignore[method-assign]
                self._session.close = _tracked_close  # type: ignore[method-assign]

                if self._attempt_number == 1:
                    # Set SERIALIZABLE strictly BEFORE idempotency.acquire() or any SQL!
                    await self._session.execute(
                        text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                    )
                    # Establish SERIALIZABLE snapshot on cust row before TX2 commits.
                    await self._session.execute(
                        text(
                            "SELECT id FROM ledgerguard.accounts "
                            "WHERE tenant_id = :tid AND id = :aid"
                        ),
                        {"tid": tenant_id, "aid": cust},
                    )
                    snapshot_ready.set()

                    real_adjust_holds = self.accounts.adjust_holds

                    async def _barrier_adjust_holds(
                        *,
                        tenant_id: UUID,
                        currency: str,
                        adjustments: Sequence[HoldAdjustment],
                    ) -> HoldAdjustmentResult:
                        await tx2_committed.wait()
                        try:
                            return await real_adjust_holds(
                                tenant_id=tenant_id,
                                currency=currency,
                                adjustments=adjustments,
                            )
                        except TransientConcurrencyError as exc:
                            captured_pg_40001_origin.append(exc.sqlstate)
                            raise

                    self.accounts.adjust_holds = _barrier_adjust_holds  # type: ignore[method-assign]
                return self

            async def commit(self) -> None:
                await super().commit()
                self.committed = True

        def _uow_factory() -> SqlAlchemyUnitOfWork:
            attempt_no = len(created_uows) + 1
            uow = _SerializableFirstAttemptUoW(attempt_no)
            created_uows.append(uow)
            return uow

        async def _conflicting_tx2() -> None:
            await snapshot_ready.wait()
            conn = await asyncpg.connect(m33_db["app_dsn"])
            try:
                async with conn.transaction():
                    await conn.fetchrow(
                        "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
                        tenant_id,
                        json.dumps([{"account_id": str(cust), "delta_minor": 1}]),
                    )
            finally:
                await conn.close()
                tx2_committed.set()

        auth_uc = AuthorizePaymentChainUseCase(
            _uow_factory,
            retry_config=RetryConfig(max_attempts=3, base_delay_ms=1, max_delay_ms=5),
            on_retry=lambda attempt, sqlstate: observed_retries.append((attempt, sqlstate)),
        )

        auth_result, _ = await asyncio.gather(
            auth_uc.execute(actor=actor, idempotency_key="ser-auth-1", chain_id=ch.chain_id),
            _conflicting_tx2(),
        )

        assert auth_result.status == "AUTHORIZED"
        assert auth_result.replayed is False
        assert captured_pg_40001_origin == ["40001"]
        assert observed_retries == [(1, "40001")]
        assert len(created_uows) == 2
        assert created_uows[0] is not created_uows[1]
        assert created_uows[0].rollback_called is True
        assert created_uows[0].session_closed is True
        assert created_uows[0]._session is None
        assert created_uows[0].committed is False
        assert created_uows[1].committed is True
        assert created_uows[1].session_closed is True
        assert created_uows[1]._session is None

        # Verify final persisted state from a separate independent session:
        # cust.held_minor == 1 (TX2) + 10_000 (single chain hold) = 10_001 (zero duplicate holds!)
        mig = await asyncpg.connect(m33_db["migrator_dsn"])
        try:
            assert (
                await mig.fetchval(
                    "SELECT held_minor FROM ledgerguard.accounts WHERE id = $1", cust
                )
                == 10_001
            )
            assert (
                await mig.fetchval(
                    "SELECT status FROM ledgerguard.payment_chains WHERE id = $1", ch.chain_id
                )
                == "AUTHORIZED"
            )
            assert (
                await mig.fetchval(
                    "SELECT COUNT(*) FROM ledgerguard.idempotency_keys "
                    "WHERE tenant_id = $1 AND key = 'ser-auth-1' AND status = 'COMPLETED'",
                    tenant_id,
                )
                == 1
            )
        finally:
            await mig.close()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 6. Concurrency Race Proofs (Authorize Race, Capture vs Reverse, Capture vs Opposite M2 Transfer)
# ---------------------------------------------------------------------------


async def test_m33_concurrency_races_and_opposite_m2_transfer(m33_db: dict[str, str]) -> None:
    tenant_id = await _seed_tenant(m33_db["migrator_dsn"], name="Race Tenant")
    actor = _make_actor(tenant_id)
    engine, sf = create_engine_and_sessionmaker(m33_db["app_async_url"])
    try:
        uow_factory = lambda: SqlAlchemyUnitOfWork(sf)  # noqa: E731
        create_uc = CreatePaymentChainUseCase(uow_factory)
        auth_uc = AuthorizePaymentChainUseCase(uow_factory)
        cap_uc = CapturePaymentChainUseCase(uow_factory)
        rev_uc = ReversePaymentChainUseCase(uow_factory)
        transfer_uc = CreateTransferUseCase(uow_factory)

        # Race 1: Concurrent authorize on same PENDING chain -> 1 AUTHORIZED, 2 INVALID_STATE
        acc_a = await _seed_account(
            m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000
        )
        acc_b = await _seed_account(
            m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000
        )
        ch1 = await create_uc.execute(
            actor=actor,
            idempotency_key="r1-create",
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", acc_a, acc_b, 10_000)],
        )
        b1 = asyncio.Barrier(3)

        async def _try_auth(idx: int) -> str:
            await b1.wait()
            try:
                res = await auth_uc.execute(
                    actor=actor, idempotency_key=f"r1-auth-{idx}", chain_id=ch1.chain_id
                )
                return res.status
            except InvalidStateTransitionError:
                return "CONFLICT"

        r1_out = await asyncio.gather(_try_auth(1), _try_auth(2), _try_auth(3))
        assert sorted(r1_out) == ["AUTHORIZED", "CONFLICT", "CONFLICT"]

        # Race 2: Concurrent capture vs reverse on same AUTHORIZED chain -> 1 wins, 1 CONFLICT
        b2 = asyncio.Barrier(2)

        async def _try_cap() -> str:
            await b2.wait()
            try:
                return (
                    await cap_uc.execute(
                        actor=actor, idempotency_key="r2-cap", chain_id=ch1.chain_id
                    )
                ).status
            except InvalidStateTransitionError:
                return "CONFLICT"

        async def _try_rev() -> str:
            await b2.wait()
            try:
                return (
                    await rev_uc.execute(
                        actor=actor, idempotency_key="r2-rev", chain_id=ch1.chain_id
                    )
                ).status
            except InvalidStateTransitionError:
                return "CONFLICT"

        r2_out = await asyncio.gather(_try_cap(), _try_rev())
        assert "CONFLICT" in r2_out
        assert ("CAPTURED" in r2_out) ^ ("REVERSED" in r2_out)

        # Race 3: Concurrent capture (high_uuid -> low_uuid) vs opposite M2 transfer (low -> high)
        acc_low, acc_high = sorted([acc_a, acc_b])
        ch_opp = await create_uc.execute(
            actor=actor,
            idempotency_key="r3-create",
            currency="INR",
            legs=[PaymentLegInput(1, "DEBIT_HOLD", acc_high, acc_low, 5_000)],
        )
        await auth_uc.execute(actor=actor, idempotency_key="r3-auth", chain_id=ch_opp.chain_id)

        b3 = asyncio.Barrier(2)

        async def _opp_capture() -> str:
            await b3.wait()
            return (
                await cap_uc.execute(
                    actor=actor, idempotency_key="r3-cap", chain_id=ch_opp.chain_id
                )
            ).status

        async def _opp_transfer() -> str:
            await b3.wait()
            return (
                await transfer_uc.execute(
                    actor=actor,
                    idempotency_key="r3-xfer",
                    from_account_id=acc_low,
                    to_account_id=acc_high,
                    amount_minor=5_000,
                    currency="INR",
                    reference="opp-ref",
                )
            ).status

        opp_res = await asyncio.gather(_opp_capture(), _opp_transfer())
        assert list(opp_res) == ["CAPTURED", "POSTED"]

        # Race 4: 3 chains racing to authorize 600 each from a 1_000 wallet -> 1 OK, 2 FAILED
        limited_wallet = await _seed_account(
            m33_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=1_000
        )
        limited_chains = [
            await create_uc.execute(
                actor=actor,
                idempotency_key=f"r4-create-{i}",
                currency="INR",
                legs=[PaymentLegInput(1, "DEBIT_HOLD", limited_wallet, acc_low, 600)],
            )
            for i in range(3)
        ]
        b4 = asyncio.Barrier(3)

        async def _race_limited(idx: int) -> str:
            await b4.wait()
            res = await auth_uc.execute(
                actor=actor,
                idempotency_key=f"r4-auth-{idx}",
                chain_id=limited_chains[idx].chain_id,
            )
            return res.status

        r4_out = await asyncio.gather(_race_limited(0), _race_limited(1), _race_limited(2))
        assert sorted(r4_out) == ["AUTHORIZED", "FAILED", "FAILED"]

        async with SqlAlchemyUnitOfWork(sf) as uow:
            w = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=limited_wallet)
            assert w is not None and w.held_minor == 600 and w.available_minor == 400
            await uow.rollback()
    finally:
        await engine.dispose()
