from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alembic import command
from app.application.ports import UnitOfWorkPort
from app.application.retry import RetryConfig
from app.application.transfers import CreateTransferUseCase
from app.domain.entities import ApiKey, NormalSide
from app.domain.exceptions import (
    CurrencyMismatchError,
    IdempotencyConflictError,
    IncompatibleNormalSideError,
    InsufficientFundsError,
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


def _alembic_cfg(migrator_async_url: str) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", migrator_async_url)
    return cfg


def _make_actor(tenant_id: uuid.UUID) -> ApiKey:
    return ApiKey(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        key_prefix="lg_live_test",
        key_hash="0" * 64,
        scope="read_write",
        revoked_at=None,
        created_at=datetime.now(UTC),
    )


@pytest_asyncio.fixture(scope="module")
async def m2_4_env() -> AsyncIterator[dict[str, object]]:
    """Provision disposable PostgreSQL 16 DB on postgres_test for M2.4 transfer tests."""
    db_info = await create_disposable_test_db()
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.upgrade, _alembic_cfg(db_info["migrator_async_url"]), "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    engine, session_factory = create_engine_and_sessionmaker(db_info["app_async_url"])
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) "
            "VALUES ($1, 'Transfer A'), ($2, 'Transfer B')",
            tenant_a,
            tenant_b,
        )
    finally:
        await mig.close()

    try:
        yield {
            "db_info": db_info,
            "session_factory": session_factory,
            "tenant_a": tenant_a,
            "tenant_b": tenant_b,
        }
    finally:
        await engine.dispose()
        await drop_disposable_test_db(db_info["db_name"])


def _sf(env: dict[str, object]) -> async_sessionmaker[AsyncSession]:
    sf = env["session_factory"]
    assert isinstance(sf, async_sessionmaker)
    return sf


def _db_info(env: dict[str, object]) -> dict[str, str]:
    info = env["db_info"]
    assert isinstance(info, dict)
    return info


def _tid(env: dict[str, object], name: str) -> uuid.UUID:
    val = env[name]
    assert isinstance(val, uuid.UUID)
    return val


async def _seed_account(
    migrator_dsn: str,
    *,
    tenant_id: uuid.UUID,
    currency: str = "INR",
    normal_side: NormalSide = "CREDIT",
    balance_minor: int = 0,
    held_minor: int = 0,
    allow_overdraft: bool = False,
    name: str = "Account",
) -> uuid.UUID:
    account_id = uuid.uuid4()
    conn = await asyncpg.connect(migrator_dsn)
    try:
        await conn.execute(
            """
            INSERT INTO ledgerguard.accounts
                (id, tenant_id, currency, normal_side, name,
                 balance_minor, held_minor, allow_overdraft)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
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


async def test_migration_004_upgrade_downgrade_security_definer_and_privileges(
    m2_4_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_4_env)
    cfg = _alembic_cfg(db_info["migrator_async_url"])

    # Downgrade to 003 and verify 004 artifacts are removed and 7-arg post_journal is restored.
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.downgrade, cfg, "003_webhook_key_usage_seq")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        col = await mig.fetchval(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'ledgerguard'
              AND table_name = 'journal_entries'
              AND column_name = 'external_reference'
            """
        )
        assert col is None
        lock_fn = await mig.fetchval(
            """
            SELECT 1 FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'ledgerguard' AND p.proname = 'lock_accounts_for_transfer'
            """
        )
        assert lock_fn is None
    finally:
        await mig.close()

    # Re-upgrade to head (004) and inspect SECURITY DEFINER ownership, search_path, and ACLs.
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        for fn_name in ("post_journal", "lock_accounts_for_transfer"):
            rows = await mig.fetch(
                """
                SELECT p.oid, p.prosecdef, pg_get_userbyid(p.proowner) AS owner,
                       p.proconfig, p.proacl::text[] AS acl
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'ledgerguard' AND p.proname = $1
                """,
                fn_name,
            )
            assert len(rows) == 1, f"Expected single overload for {fn_name}, got {len(rows)}"
            fn = rows[0]
            assert fn["prosecdef"] is True
            assert fn["owner"] == "ledgerguard_definer"
            assert "search_path=pg_catalog, ledgerguard, pg_temp" in fn["proconfig"]
            assert fn["acl"] is not None
            assert not any(entry.startswith("=") for entry in fn["acl"])
            assert "ledgerguard_app=X/ledgerguard_definer" in fn["acl"]
    finally:
        await mig.close()

    # Verify ledgerguard_app still cannot directly UPDATE or SELECT FOR UPDATE on accounts.
    acc_id = await _seed_account(db_info["migrator_dsn"], tenant_id=_tid(m2_4_env, "tenant_a"))
    app_conn = await asyncpg.connect(db_info["app_dsn"])
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await app_conn.execute(
                "UPDATE ledgerguard.accounts SET balance_minor = 999 WHERE id = $1",
                acc_id,
            )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await app_conn.execute(
                "SELECT id FROM ledgerguard.accounts WHERE id = $1 FOR UPDATE",
                acc_id,
            )
    finally:
        await app_conn.close()


async def test_lock_accounts_by_ids_ascending_order_and_tenant_isolation(
    m2_4_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_4_env)
    sf = _sf(m2_4_env)
    tenant_a = _tid(m2_4_env, "tenant_a")
    tenant_b = _tid(m2_4_env, "tenant_b")

    a1 = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=5000)
    a2 = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=3000)
    b1 = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_b, balance_minor=9000)

    high, low = (a1, a2) if a1 > a2 else (a2, a1)
    async with SqlAlchemyUnitOfWork(sf) as uow:
        # Pass unsorted + cross-tenant ID; only tenant_a accounts return in ascending UUID order.
        locked = await uow.accounts.lock_accounts_by_ids(
            tenant_id=tenant_a,
            account_ids=[high, b1, low, high],
        )
        assert [acc.id for acc in locked] == [low, high]
        await uow.rollback()


async def test_credit_to_credit_transfer_outbox_external_reference_and_idempotency(
    m2_4_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_4_env)
    sf = _sf(m2_4_env)
    tenant_a = _tid(m2_4_env, "tenant_a")
    actor_a = _make_actor(tenant_a)

    src_id = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, normal_side="CREDIT", balance_minor=50_000
    )
    dst_id = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, normal_side="CREDIT", balance_minor=10_000
    )

    uc = CreateTransferUseCase(lambda: SqlAlchemyUnitOfWork(sf))
    idem_key = f"transfer-c2c-{uuid.uuid4()}"

    result = await uc.execute(
        actor=actor_a,
        idempotency_key=idem_key,
        from_account_id=src_id,
        to_account_id=dst_id,
        amount_minor=15_000,
        currency="INR",
        reference="  inv-2026-001  ",
    )
    assert result.status == "POSTED"
    assert result.replayed is False

    # Replay with exact normalized payload (including surrounding spaces on reference).
    replay = await uc.execute(
        actor=actor_a,
        idempotency_key=idem_key,
        from_account_id=src_id,
        to_account_id=dst_id,
        amount_minor=15_000,
        currency="INR",
        reference="inv-2026-001",
    )
    assert replay.journal_entry_id == result.journal_entry_id
    assert replay.replayed is True

    # Same key with different payload raises IdempotencyConflictError.
    with pytest.raises(IdempotencyConflictError):
        await uc.execute(
            actor=actor_a,
            idempotency_key=idem_key,
            from_account_id=src_id,
            to_account_id=dst_id,
            amount_minor=15_001,
            currency="INR",
            reference="inv-2026-001",
        )

    # Verify DB state: exact balances, 1 posted entry with external_reference, 2 balanced lines,
    # and 1 versioned transfer.posted outbox event.
    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        src_bal = await mig.fetchval(
            "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", src_id
        )
        dst_bal = await mig.fetchval(
            "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", dst_id
        )
        assert src_bal == 35_000
        assert dst_bal == 25_000

        je = await mig.fetchrow(
            "SELECT reference_type, external_reference, posted_at "
            "FROM ledgerguard.journal_entries WHERE id = $1",
            result.journal_entry_id,
        )
        assert je is not None
        assert je["reference_type"] == "TRANSFER"
        assert je["external_reference"] == "inv-2026-001"
        assert je["posted_at"] is not None

        lines = await mig.fetch(
            "SELECT account_id, debit_minor, credit_minor "
            "FROM ledgerguard.journal_lines WHERE entry_id = $1",
            result.journal_entry_id,
        )
        assert len(lines) == 2
        assert sum(r["debit_minor"] for r in lines) == 15_000
        assert sum(r["credit_minor"] for r in lines) == 15_000

        outbox = await mig.fetchrow(
            "SELECT event_type, payload, status FROM ledgerguard.outbox_events "
            "WHERE tenant_id = $1 AND payload ->> 'external_reference' = 'inv-2026-001'",
            tenant_a,
        )
        assert outbox is not None
        assert outbox["event_type"] == "transfer.posted"
        assert outbox["status"] == "PENDING"
        payload = json.loads(outbox["payload"])
        assert payload["schema_version"] == 1
        assert payload["amount_minor"] == 15_000
        assert payload["from_account_id"] == str(src_id)
        assert payload["to_account_id"] == str(dst_id)
    finally:
        await mig.close()


async def test_debit_to_debit_mixed_side_held_overdraft_cross_tenant_and_currency(
    m2_4_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_4_env)
    sf = _sf(m2_4_env)
    tenant_a = _tid(m2_4_env, "tenant_a")
    tenant_b = _tid(m2_4_env, "tenant_b")
    actor_a = _make_actor(tenant_a)
    uc = CreateTransferUseCase(lambda: SqlAlchemyUnitOfWork(sf))

    d1 = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, normal_side="DEBIT", balance_minor=20_000
    )
    d2 = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, normal_side="DEBIT", balance_minor=5_000
    )
    c_held = await _seed_account(
        db_info["migrator_dsn"],
        tenant_id=tenant_a,
        normal_side="CREDIT",
        balance_minor=1_000,
        held_minor=600,
    )
    c_overdraft = await _seed_account(
        db_info["migrator_dsn"],
        tenant_id=tenant_a,
        normal_side="CREDIT",
        balance_minor=0,
        allow_overdraft=True,
    )
    usd_acc = await _seed_account(
        db_info["migrator_dsn"],
        tenant_id=tenant_a,
        currency="USD",
        normal_side="CREDIT",
        balance_minor=5_000,
    )
    b_acc = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_b, normal_side="CREDIT", balance_minor=5_000
    )

    # DEBIT -> DEBIT succeeds.
    res = await uc.execute(
        actor=actor_a,
        idempotency_key=f"d2d-{uuid.uuid4()}",
        from_account_id=d1,
        to_account_id=d2,
        amount_minor=7_500,
        currency="INR",
        reference="d2d-1",
    )
    assert res.status == "POSTED"

    # Mixed DEBIT -> CREDIT fails.
    with pytest.raises(IncompatibleNormalSideError):
        await uc.execute(
            actor=actor_a,
            idempotency_key=f"mix-{uuid.uuid4()}",
            from_account_id=d1,
            to_account_id=c_held,
            amount_minor=100,
            currency="INR",
            reference="mix-1",
        )

    # Insufficient available balance with held_minor (401 > 1000 - 600).
    with pytest.raises(InsufficientFundsError):
        await uc.execute(
            actor=actor_a,
            idempotency_key=f"held-{uuid.uuid4()}",
            from_account_id=c_held,
            to_account_id=c_overdraft,
            amount_minor=401,
            currency="INR",
            reference="held-1",
        )

    # Overdraft-enabled source succeeds below zero.
    od_res = await uc.execute(
        actor=actor_a,
        idempotency_key=f"od-{uuid.uuid4()}",
        from_account_id=c_overdraft,
        to_account_id=c_held,
        amount_minor=5_000,
        currency="INR",
        reference="od-1",
    )
    assert od_res.status == "POSTED"

    # Cross-tenant account returns ResourceNotFoundError without touching Tenant B.
    with pytest.raises(ResourceNotFoundError):
        await uc.execute(
            actor=actor_a,
            idempotency_key=f"xtenant-{uuid.uuid4()}",
            from_account_id=c_overdraft,
            to_account_id=b_acc,
            amount_minor=100,
            currency="INR",
            reference="xt-1",
        )

    # Currency mismatch fails.
    with pytest.raises(CurrencyMismatchError):
        await uc.execute(
            actor=actor_a,
            idempotency_key=f"cur-{uuid.uuid4()}",
            from_account_id=c_overdraft,
            to_account_id=usd_acc,
            amount_minor=100,
            currency="INR",
            reference="cur-1",
        )

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        assert (
            await mig.fetchval("SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", d1)
            == 12_500
        )
        assert (
            await mig.fetchval("SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", d2)
            == 12_500
        )
        assert (
            await mig.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", c_overdraft
            )
            == -5_000
        )
        assert (
            await mig.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", c_held
            )
            == 6_000
        )
        assert (
            await mig.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", b_acc
            )
            == 5_000
        )
    finally:
        await mig.close()


async def test_concurrent_opposite_direction_transfers_and_same_balance_contention(
    m2_4_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_4_env)
    sf = _sf(m2_4_env)
    tenant_a = _tid(m2_4_env, "tenant_a")
    actor_a = _make_actor(tenant_a)
    uc = CreateTransferUseCase(lambda: SqlAlchemyUnitOfWork(sf))

    # 1. 20 concurrent opposite-direction transfers (10 A->B of 100, 10 B->A of 100).
    acc_a = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=50_000)
    acc_b = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=50_000)

    tasks = []
    for i in range(10):
        tasks.append(
            uc.execute(
                actor=actor_a,
                idempotency_key=f"opp-ab-{i}-{uuid.uuid4()}",
                from_account_id=acc_a,
                to_account_id=acc_b,
                amount_minor=100,
                currency="INR",
                reference=f"ab-{i}",
            )
        )
        tasks.append(
            uc.execute(
                actor=actor_a,
                idempotency_key=f"opp-ba-{i}-{uuid.uuid4()}",
                from_account_id=acc_b,
                to_account_id=acc_a,
                amount_minor=100,
                currency="INR",
                reference=f"ba-{i}",
            )
        )
    results = await asyncio.gather(*tasks)
    assert len(results) == 20

    # 2. 10 concurrent transfers of 400 spending the same 1,000 available balance.
    src_hot = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=1_000)
    dst_hot = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)

    spend_outcomes = await asyncio.gather(
        *[
            uc.execute(
                actor=actor_a,
                idempotency_key=f"hot-{i}-{uuid.uuid4()}",
                from_account_id=src_hot,
                to_account_id=dst_hot,
                amount_minor=400,
                currency="INR",
                reference=f"hot-{i}",
            )
            for i in range(10)
        ],
        return_exceptions=True,
    )
    successes = [r for r in spend_outcomes if not isinstance(r, BaseException)]
    insufficient = [r for r in spend_outcomes if isinstance(r, InsufficientFundsError)]
    assert len(successes) == 2
    assert len(insufficient) == 8

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        bal_a = await mig.fetchval(
            "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", acc_a
        )
        bal_b = await mig.fetchval(
            "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", acc_b
        )
        assert bal_a == 50_000
        assert bal_b == 50_000

        bal_src_hot = await mig.fetchval(
            "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", src_hot
        )
        bal_dst_hot = await mig.fetchval(
            "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", dst_hot
        )
        assert bal_src_hot == 200
        assert bal_dst_hot == 800
    finally:
        await mig.close()


@pytest.mark.parametrize("sqlstate", ["40P01", "40001"])
async def test_deadlock_and_serialization_retry_creates_zero_duplicate_journals(
    m2_4_env: dict[str, object],
    sqlstate: str,
) -> None:
    db_info = _db_info(m2_4_env)
    sf = _sf(m2_4_env)
    tenant_a = _tid(m2_4_env, "tenant_a")
    actor_a = _make_actor(tenant_a)

    src_id = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=10_000)
    dst_id = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)

    uow_creations = 0
    retry_callbacks: list[tuple[int, str]] = []

    class _FailOnceOnCommitUoW(SqlAlchemyUnitOfWork):
        async def commit(self) -> None:
            if uow_creations == 1:
                raise TransientConcurrencyError(sqlstate=sqlstate)
            await super().commit()

    def make_uow() -> UnitOfWorkPort:
        nonlocal uow_creations
        uow_creations += 1
        return _FailOnceOnCommitUoW(sf)

    async def no_sleep(_delay: float) -> None:
        return None

    uc = CreateTransferUseCase(
        make_uow,
        retry_config=RetryConfig(max_attempts=5, base_delay_ms=10, max_delay_ms=200),
        on_retry=lambda attempt, code: retry_callbacks.append((attempt, code)),
        sleep=no_sleep,
    )

    ref = f"retry-{sqlstate}-{uuid.uuid4()}"
    res = await uc.execute(
        actor=actor_a,
        idempotency_key=f"key-{ref}",
        from_account_id=src_id,
        to_account_id=dst_id,
        amount_minor=2_500,
        currency="INR",
        reference=ref,
    )
    assert res.status == "POSTED"
    assert res.replayed is False
    assert uow_creations == 2
    assert retry_callbacks == [(1, sqlstate)]

    # Verify attempt 1 rolled back cleanly and exactly ONE journal entry exists.
    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        entry_count = await mig.fetchval(
            "SELECT COUNT(*) FROM ledgerguard.journal_entries "
            "WHERE tenant_id = $1 AND external_reference = $2",
            tenant_a,
            ref,
        )
        assert entry_count == 1
        assert (
            await mig.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", src_id
            )
            == 7_500
        )
        assert (
            await mig.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", dst_id
            )
            == 2_500
        )
    finally:
        await mig.close()
