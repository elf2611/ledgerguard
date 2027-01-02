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
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alembic import command
from app.application.retry import RetryConfig, extract_pg_sqlstate, run_with_db_retry
from app.application.transfers import CreateTransferUseCase
from app.domain.entities import MAX_BIGINT_MINOR, ApiKey, JournalLineSpec
from app.domain.exceptions import (
    InvalidTransferAmountError,
    ResourceNotFoundError,
)
from app.infrastructure.db.errors import raise_if_transient_concurrency_error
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
        key_prefix="lg_live_hard",
        key_hash="0" * 64,
        scope="read_write",
        revoked_at=None,
        created_at=datetime.now(UTC),
    )


@pytest_asyncio.fixture(scope="module")
async def hardening_env() -> AsyncIterator[dict[str, object]]:
    """Provision disposable PG 16 DB on postgres_test for M2 hardening verification."""
    db_info = await create_disposable_test_db()
    cfg = _alembic_cfg(db_info["migrator_async_url"])

    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.upgrade, cfg, "004_ext_ref_and_lock_fn")
    await asyncio.to_thread(command.upgrade, cfg, "005_harden_post_journal")
    await asyncio.to_thread(command.downgrade, cfg, "004_ext_ref_and_lock_fn")
    await asyncio.to_thread(command.upgrade, cfg, "005_harden_post_journal")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    engine, session_factory = create_engine_and_sessionmaker(db_info["app_async_url"])
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'Hard A'), ($2, 'Hard B')",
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


def _db_info(env: dict[str, object]) -> dict[str, str]:
    val = env["db_info"]
    assert isinstance(val, dict)
    return val


def _sf(env: dict[str, object]) -> async_sessionmaker[AsyncSession]:
    val = env["session_factory"]
    assert isinstance(val, async_sessionmaker)
    return val


def _tid(env: dict[str, object], name: str) -> uuid.UUID:
    val = env[name]
    assert isinstance(val, uuid.UUID)
    return val


async def _seed_account(
    migrator_dsn: str,
    *,
    tenant_id: uuid.UUID,
    balance_minor: int = 0,
    allow_overdraft: bool = False,
) -> uuid.UUID:
    acc_id = uuid.uuid4()
    conn = await asyncpg.connect(migrator_dsn)
    try:
        await conn.execute(
            """
            INSERT INTO ledgerguard.accounts
                (id, tenant_id, currency, normal_side, name, balance_minor, allow_overdraft)
            VALUES ($1, $2, 'INR', 'CREDIT', 'Hardening Acc', $3, $4)
            """,
            acc_id,
            tenant_id,
            balance_minor,
            allow_overdraft,
        )
    finally:
        await conn.close()
    return acc_id


async def test_migration_005_security_definer_privileges_and_single_overloads(
    hardening_env: dict[str, object],
) -> None:
    db_info = _db_info(hardening_env)
    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        version = await mig.fetchval("SELECT version_num FROM ledgerguard_meta.alembic_version")
        assert version == "005_harden_post_journal"

        for fn_name in ("post_journal", "lock_accounts_for_transfer"):
            rows = await mig.fetch(
                """
                SELECT p.prosecdef, pg_get_userbyid(p.proowner) AS owner,
                       p.proconfig, p.proacl::text[] AS acl
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'ledgerguard' AND p.proname = $1
                """,
                fn_name,
            )
            assert len(rows) == 1
            fn = rows[0]
            assert fn["prosecdef"] is True
            assert fn["owner"] == "ledgerguard_definer"
            assert "search_path=pg_catalog, ledgerguard, pg_temp" in fn["proconfig"]
            assert not any(entry.startswith("=") for entry in fn["acl"])
            assert "ledgerguard_app=X/ledgerguard_definer" in fn["acl"]
    finally:
        await mig.close()


async def test_f01_post_journal_filters_tenant_before_locking_and_hides_existence(
    hardening_env: dict[str, object],
) -> None:
    db_info = _db_info(hardening_env)
    sf = _sf(hardening_env)
    tenant_a = _tid(hardening_env, "tenant_a")
    tenant_b = _tid(hardening_env, "tenant_b")

    acc_a = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=10_000)
    acc_b = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_b, balance_minor=10_000)
    nonexistent_id = uuid.uuid4()

    b_locked = asyncio.Event()
    a_done = asyncio.Event()

    async def tenant_b_locks_acc_b() -> None:
        async with SqlAlchemyUnitOfWork(sf) as uow_b:
            locked = await uow_b.accounts.lock_accounts_by_ids(
                tenant_id=tenant_b, account_ids=[acc_b]
            )
            assert len(locked) == 1
            b_locked.set()
            await a_done.wait()
            await uow_b.rollback()

    async def tenant_a_calls_post_journal_with_foreign_and_missing() -> None:
        await b_locked.wait()
        try:
            # Foreign-tenant account: must NOT wait on Tenant B's lock (would hit 55P03)
            # and must return P0002 -> ResourceNotFoundError (no 42501 existence oracle).
            async with SqlAlchemyUnitOfWork(sf) as uow_a:
                await uow_a.set_local_lock_timeout(50)
                with pytest.raises(ResourceNotFoundError):
                    await uow_a.ledger.post_journal(
                        tenant_id=tenant_a,
                        currency="INR",
                        reference_type="TRANSFER",
                        reference_id=uuid.uuid4(),
                        lines=[
                            JournalLineSpec(account_id=acc_a, debit_minor=100, credit_minor=0),
                            JournalLineSpec(account_id=acc_b, debit_minor=0, credit_minor=100),
                        ],
                    )
                await uow_a.rollback()

            # Nonexistent account returns identical ResourceNotFoundError (P0002).
            async with SqlAlchemyUnitOfWork(sf) as uow_a2:
                with pytest.raises(ResourceNotFoundError):
                    await uow_a2.ledger.post_journal(
                        tenant_id=tenant_a,
                        currency="INR",
                        reference_type="TRANSFER",
                        reference_id=uuid.uuid4(),
                        lines=[
                            JournalLineSpec(account_id=acc_a, debit_minor=100, credit_minor=0),
                            JournalLineSpec(
                                account_id=nonexistent_id, debit_minor=0, credit_minor=100
                            ),
                        ],
                    )
                await uow_a2.rollback()
        finally:
            a_done.set()

    await asyncio.gather(
        tenant_b_locks_acc_b(), tenant_a_calls_post_journal_with_foreign_and_missing()
    )


async def test_f02_outbox_payload_contains_authoritative_journal_entry_id(
    hardening_env: dict[str, object],
) -> None:
    db_info = _db_info(hardening_env)
    sf = _sf(hardening_env)
    tenant_a = _tid(hardening_env, "tenant_a")
    actor_a = _make_actor(tenant_a)

    src = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=10_000)
    dst = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)

    # 1. CreateTransferUseCase outbox payload contains exact journal_entry_id.
    uc = CreateTransferUseCase(lambda: SqlAlchemyUnitOfWork(sf))
    ref = f"f02-ref-{uuid.uuid4()}"
    res = await uc.execute(
        actor=actor_a,
        idempotency_key=f"f02-key-{uuid.uuid4()}",
        from_account_id=src,
        to_account_id=dst,
        amount_minor=1_500,
        currency="INR",
        reference=ref,
    )

    # 2. Direct post_journal call attempting to spoof journal_entry_id is overwritten by DB.
    spoof_id = "00000000-0000-4000-8000-000000000000"
    spoof_ref = f"f02-spoof-{uuid.uuid4()}"
    async with SqlAlchemyUnitOfWork(sf) as uow:
        real_entry_id = await uow.ledger.post_journal(
            tenant_id=tenant_a,
            currency="INR",
            reference_type="TRANSFER",
            reference_id=uuid.uuid4(),
            lines=[
                JournalLineSpec(account_id=src, debit_minor=500, credit_minor=0),
                JournalLineSpec(account_id=dst, debit_minor=0, credit_minor=500),
            ],
            external_reference=spoof_ref,
            outbox_event_type="transfer.posted",
            outbox_payload={"journal_entry_id": spoof_id, "external_reference": spoof_ref},
        )
        await uow.commit()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        p1_raw = await mig.fetchval(
            "SELECT payload FROM ledgerguard.outbox_events "
            "WHERE tenant_id = $1 AND payload ->> 'external_reference' = $2",
            tenant_a,
            ref,
        )
        p1 = json.loads(p1_raw)
        assert p1["journal_entry_id"] == str(res.journal_entry_id)

        p2_raw = await mig.fetchval(
            "SELECT payload FROM ledgerguard.outbox_events "
            "WHERE tenant_id = $1 AND payload ->> 'external_reference' = $2",
            tenant_a,
            spoof_ref,
        )
        p2 = json.loads(p2_raw)
        assert p2["journal_entry_id"] == str(real_entry_id)
        assert p2["journal_entry_id"] != spoof_id
    finally:
        await mig.close()


async def test_f03_lock_tenant_no_key_update_allows_idempotency_and_serializes_revocations(
    hardening_env: dict[str, object],
) -> None:
    sf = _sf(hardening_env)
    tenant_a = _tid(hardening_env, "tenant_a")

    tenant_locked = asyncio.Event()
    checks_done = asyncio.Event()

    async def holder() -> None:
        async with SqlAlchemyUnitOfWork(sf) as uow1:
            assert await uow1.tenants.lock_tenant(tenant_id=tenant_a) is True
            tenant_locked.set()
            await checks_done.wait()
            await uow1.rollback()

    async def concurrent_checkers() -> None:
        await tenant_locked.wait()
        try:
            # 1. Idempotency INSERT (FK FOR KEY SHARE on tenants) succeeds without blocking!
            async with SqlAlchemyUnitOfWork(sf, idempotency_lock_timeout_ms=200) as uow_idem:
                acquired = await uow_idem.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=tenant_a,
                    key=f"f03-idem-{uuid.uuid4()}",
                    request_hash="f" * 64,
                )
                assert acquired is True
                await uow_idem.rollback()

            # 2. Second lock_tenant() (admin revocation serialization) DOES block and hit 55P03!
            async with SqlAlchemyUnitOfWork(sf) as uow_rev:
                await uow_rev.set_local_lock_timeout(50)
                with pytest.raises(DBAPIError) as exc_info:
                    await uow_rev.tenants.lock_tenant(tenant_id=tenant_a)
                assert extract_pg_sqlstate(exc_info.value) == "55P03"
                await uow_rev.rollback()
        finally:
            checks_done.set()

    await asyncio.gather(holder(), concurrent_checkers())


async def test_f04_real_postgres_40001_translation_and_retry_recovery(
    hardening_env: dict[str, object],
) -> None:
    db_info = _db_info(hardening_env)
    sf = _sf(hardening_env)
    tenant_a = _tid(hardening_env, "tenant_a")
    batch_id = uuid.uuid4()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            """
            INSERT INTO ledgerguard.recon_batches (id, tenant_id, filename, status, total_rows)
            VALUES ($1, $2, 'f04.csv', 'PENDING', 0)
            """,
            batch_id,
            tenant_a,
        )
    finally:
        await mig.close()

    # Trigger a genuine PostgreSQL 40001 (serialization_failure) under REPEATABLE READ:
    # TX1 reads snapshot, TX2 updates & commits row, TX1 attempts UPDATE -> real PG 40001!
    attempts = 0
    observed_sqlstates: list[str] = []

    async def repeatable_read_increment() -> int:
        nonlocal attempts
        attempts += 1
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert isinstance(uow, SqlAlchemyUnitOfWork) and uow._session is not None
            await uow._session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            current_rows: int = (
                await uow._session.execute(
                    text("SELECT total_rows FROM ledgerguard.recon_batches WHERE id = :bid"),
                    {"bid": batch_id},
                )
            ).scalar_one()

            if attempts == 1:
                # Concurrent committed update from another session invalidates TX1's snapshot.
                async with SqlAlchemyUnitOfWork(sf) as uow_other:
                    assert (
                        isinstance(uow_other, SqlAlchemyUnitOfWork)
                        and uow_other._session is not None
                    )
                    await uow_other._session.execute(
                        text(
                            "UPDATE ledgerguard.recon_batches "
                            "SET total_rows = total_rows + 1 WHERE id = :bid"
                        ),
                        {"bid": batch_id},
                    )
                    await uow_other.commit()

            try:
                await uow._session.execute(
                    text(
                        "UPDATE ledgerguard.recon_batches "
                        "SET total_rows = :next_val WHERE id = :bid"
                    ),
                    {"next_val": current_rows + 10, "bid": batch_id},
                )
            except DBAPIError as exc:
                raise_if_transient_concurrency_error(exc)
                raise

            await uow.commit()
            return current_rows + 10

    async def no_sleep(_d: float) -> None:
        return None

    final_val = await run_with_db_retry(
        repeatable_read_increment,
        config=RetryConfig(max_attempts=5, base_delay_ms=10, max_delay_ms=200),
        on_retry=lambda _attempt, sqlstate: observed_sqlstates.append(sqlstate),
        sleep=no_sleep,
    )
    assert attempts == 2
    assert observed_sqlstates == ["40001"]
    assert final_val == 11


async def test_f05_lock_accounts_by_ids_holds_row_lock_until_commit_or_rollback(
    hardening_env: dict[str, object],
) -> None:
    db_info = _db_info(hardening_env)
    sf = _sf(hardening_env)
    tenant_a = _tid(hardening_env, "tenant_a")
    acc_id = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=5_000)

    s1_locked = asyncio.Event()
    s1_release = asyncio.Event()
    s2_acquired = asyncio.Event()
    s2_was_blocked = False

    async def session_1() -> None:
        async with SqlAlchemyUnitOfWork(sf) as uow1:
            locked = await uow1.accounts.lock_accounts_by_ids(
                tenant_id=tenant_a, account_ids=[acc_id]
            )
            assert [a.id for a in locked] == [acc_id]
            s1_locked.set()
            await s1_release.wait()
            await uow1.rollback()

    async def session_2() -> None:
        await s1_locked.wait()
        async with SqlAlchemyUnitOfWork(sf) as uow2:
            locked = await uow2.accounts.lock_accounts_by_ids(
                tenant_id=tenant_a, account_ids=[acc_id]
            )
            assert [a.id for a in locked] == [acc_id]
            s2_acquired.set()
            await uow2.rollback()

    async def observer() -> None:
        nonlocal s2_was_blocked
        await s1_locked.wait()
        # Query pg_stat_activity as ledgerguard_app so its own sessions' queries are visible.
        obs = await asyncpg.connect(db_info["app_dsn"])
        try:
            for _ in range(50):
                waiting = await obs.fetchval(
                    """
                    SELECT COUNT(*) FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND usename = 'ledgerguard_app'
                      AND state = 'active'
                      AND wait_event_type = 'Lock'
                      AND query LIKE '%lock_accounts_for_transfer%'
                    """
                )
                if waiting and waiting >= 1:
                    s2_was_blocked = True
                    assert not s2_acquired.is_set()
                    break
                await asyncio.sleep(0.02)
        finally:
            await obs.close()
            s1_release.set()

    await asyncio.gather(session_1(), session_2(), observer())
    assert s2_was_blocked is True
    assert s2_acquired.is_set()


async def test_f08_post_journal_bigint_overflow_maps_22003_to_invalid_transfer_amount(
    hardening_env: dict[str, object],
) -> None:
    db_info = _db_info(hardening_env)
    sf = _sf(hardening_env)
    tenant_a = _tid(hardening_env, "tenant_a")

    src = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=100)
    dst_full = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=MAX_BIGINT_MINOR
    )

    async with SqlAlchemyUnitOfWork(sf) as uow:
        with pytest.raises(InvalidTransferAmountError):
            await uow.ledger.post_journal(
                tenant_id=tenant_a,
                currency="INR",
                reference_type="TRANSFER",
                reference_id=uuid.uuid4(),
                lines=[
                    JournalLineSpec(account_id=src, debit_minor=1, credit_minor=0),
                    JournalLineSpec(account_id=dst_full, debit_minor=0, credit_minor=1),
                ],
            )
        await uow.rollback()
