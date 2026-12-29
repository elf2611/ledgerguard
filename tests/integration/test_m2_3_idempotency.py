from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alembic import command
from app.application.retry import extract_pg_sqlstate
from app.domain.exceptions import IdempotencyInProgressError, TransientConcurrencyError
from app.infrastructure.db.session import create_engine_and_sessionmaker
from app.infrastructure.db.uow import SqlAlchemyUnitOfWork
from tests.integration.db_harness import (
    PROJECT_ROOT,
    create_disposable_test_db,
    drop_disposable_test_db,
    run_test_psql,
)


@pytest_asyncio.fixture(scope="module")
async def m2_3_env() -> AsyncIterator[dict[str, object]]:
    """Provision disposable PostgreSQL 16 DB for M2.3 idempotency integration tests."""
    db_info = await create_disposable_test_db()
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_info["migrator_async_url"])
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    engine, session_factory = create_engine_and_sessionmaker(db_info["app_async_url"])

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    batch_a = uuid.uuid4()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'Idem A'), ($2, 'Idem B')",
            tenant_a,
            tenant_b,
        )
        await mig.execute(
            """
            INSERT INTO ledgerguard.recon_batches (id, tenant_id, filename, status)
            VALUES ($1, $2, 'lock-target.csv', 'PENDING')
            """,
            batch_a,
            tenant_a,
        )
    finally:
        await mig.close()

    try:
        yield {
            "session_factory": session_factory,
            "tenant_a": tenant_a,
            "tenant_b": tenant_b,
            "batch_a": batch_a,
        }
    finally:
        await engine.dispose()
        await drop_disposable_test_db(db_info["db_name"])


def _sf(env: dict[str, object]) -> async_sessionmaker[AsyncSession]:
    sf = env["session_factory"]
    assert isinstance(sf, async_sessionmaker)
    return sf


def _tenant(env: dict[str, object], key: str) -> uuid.UUID:
    val = env[key]
    assert isinstance(val, uuid.UUID)
    return val


async def test_1_successful_new_key_acquisition_and_completion(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    idem_key = f"key-acquire-{uuid.uuid4()}"
    req_hash = "a" * 64
    journal_id = str(uuid.uuid4())
    expected_body = {"journal_entry_id": journal_id, "status": "POSTED"}

    uow = SqlAlchemyUnitOfWork(sf)
    async with uow:
        acquired = await uow.idempotency.acquire(
            record_id=uuid.uuid4(),
            tenant_id=tenant_a,
            key=idem_key,
            request_hash=req_hash,
        )
        assert acquired is True

        # Uncommitted IN_PROGRESS row is invisible to another transaction (MVCC).
        async with SqlAlchemyUnitOfWork(sf) as observer_uow:
            assert (
                await observer_uow.idempotency.get_by_key(tenant_id=tenant_a, key=idem_key) is None
            )

        await uow.idempotency.complete(
            tenant_id=tenant_a,
            key=idem_key,
            response_status=201,
            response_body=expected_body,
        )
        await uow.commit()

    async with SqlAlchemyUnitOfWork(sf) as verify_uow:
        record = await verify_uow.idempotency.get_by_key(tenant_id=tenant_a, key=idem_key)
        assert record is not None
        assert record.tenant_id == tenant_a
        assert record.key == idem_key
        assert record.request_hash == req_hash
        assert record.status == "COMPLETED"
        assert record.response_status == 201
        assert record.response_body == expected_body


async def test_2_and_3_same_key_replay_and_different_hash_conflict(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    idem_key = f"key-replay-{uuid.uuid4()}"
    original_hash = "1" * 64
    different_hash = "2" * 64
    stored_body = {"journal_entry_id": str(uuid.uuid4()), "status": "POSTED"}

    async with SqlAlchemyUnitOfWork(sf) as uow1:
        assert (
            await uow1.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=original_hash,
            )
            is True
        )
        await uow1.idempotency.complete(
            tenant_id=tenant_a,
            key=idem_key,
            response_status=201,
            response_body=stored_body,
        )
        await uow1.commit()

    # Same key + same hash -> 0 rows returned on acquire, exact stored replay on get_by_key.
    async with SqlAlchemyUnitOfWork(sf) as uow2:
        assert (
            await uow2.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=original_hash,
            )
            is False
        )
        record = await uow2.idempotency.get_by_key(tenant_id=tenant_a, key=idem_key)
        assert record is not None
        assert record.request_hash == original_hash
        assert record.status == "COMPLETED"
        assert record.response_status == 201
        assert record.response_body == stored_body

    # Same key + different hash -> 0 rows returned, stored hash mismatches incoming hash.
    async with SqlAlchemyUnitOfWork(sf) as uow3:
        assert (
            await uow3.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=different_hash,
            )
            is False
        )
        record = await uow3.idempotency.get_by_key(tenant_id=tenant_a, key=idem_key)
        assert record is not None
        assert record.request_hash == original_hash
        assert record.request_hash != different_hash


async def test_4_concurrent_tx1_commits_within_200ms_tx2_replays_immediately(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    idem_key = f"key-fast-commit-{uuid.uuid4()}"
    req_hash = "3" * 64
    stored_body = {"journal_entry_id": str(uuid.uuid4()), "status": "POSTED"}

    tx1_acquired = asyncio.Event()
    tx2_about_to_acquire = asyncio.Event()

    async def tx1() -> None:
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert (
                await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=tenant_a,
                    key=idem_key,
                    request_hash=req_hash,
                )
                is True
            )
            tx1_acquired.set()
            await tx2_about_to_acquire.wait()
            await asyncio.sleep(0.05)  # Keep TX1 open briefly (< 200ms) while TX2 blocks
            await uow.idempotency.complete(
                tenant_id=tenant_a,
                key=idem_key,
                response_status=201,
                response_body=stored_body,
            )
            await uow.commit()

    async def tx2() -> tuple[bool, int | None, dict[str, object] | None]:
        await tx1_acquired.wait()
        async with SqlAlchemyUnitOfWork(sf) as uow:
            tx2_about_to_acquire.set()
            acquired = await uow.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=req_hash,
            )
            record = await uow.idempotency.get_by_key(tenant_id=tenant_a, key=idem_key)
            assert record is not None
            return acquired, record.response_status, record.response_body

    _, (tx2_acquired, tx2_status, tx2_body) = await asyncio.gather(tx1(), tx2())
    assert tx2_acquired is False
    assert tx2_status == 201
    assert tx2_body == stored_body


async def test_5_concurrent_tx1_open_past_200ms_maps_55p03_to_in_progress_error(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    idem_key = f"key-timeout-{uuid.uuid4()}"
    req_hash = "4" * 64
    stored_body = {"journal_entry_id": str(uuid.uuid4()), "status": "POSTED"}

    tx1_acquired = asyncio.Event()
    tx2_timed_out = asyncio.Event()

    async def tx1() -> None:
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert (
                await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=tenant_a,
                    key=idem_key,
                    request_hash=req_hash,
                )
                is True
            )
            tx1_acquired.set()
            # Hold TX1 open deterministically until TX2 receives 55P03 -> IdempotencyInProgressError
            await tx2_timed_out.wait()
            await uow.idempotency.complete(
                tenant_id=tenant_a,
                key=idem_key,
                response_status=201,
                response_body=stored_body,
            )
            await uow.commit()

    async def tx2() -> None:
        await tx1_acquired.wait()
        try:
            async with SqlAlchemyUnitOfWork(sf, idempotency_lock_timeout_ms=200) as uow:
                with pytest.raises(IdempotencyInProgressError) as exc_info:
                    await uow.idempotency.acquire(
                        record_id=uuid.uuid4(),
                        tenant_id=tenant_a,
                        key=idem_key,
                        request_hash=req_hash,
                    )
                assert exc_info.value.retry_after_seconds == 1
                assert not isinstance(exc_info.value, TransientConcurrencyError)
                await uow.rollback()
        finally:
            tx2_timed_out.set()

    await asyncio.gather(tx1(), tx2())

    # After TX1 commits, a subsequent retry cleanly replays TX1's response.
    async with SqlAlchemyUnitOfWork(sf) as uow3:
        assert (
            await uow3.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=req_hash,
            )
            is False
        )
        record = await uow3.idempotency.get_by_key(tenant_id=tenant_a, key=idem_key)
        assert record is not None
        assert record.response_body == stored_body


async def test_6_tx1_rollback_allows_tx2_to_acquire_key(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    idem_key = f"key-rollback-{uuid.uuid4()}"
    req_hash = "5" * 64
    tx2_body = {"journal_entry_id": str(uuid.uuid4()), "status": "POSTED"}

    tx1_acquired = asyncio.Event()
    tx2_about_to_acquire = asyncio.Event()

    async def tx1() -> None:
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert (
                await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=tenant_a,
                    key=idem_key,
                    request_hash=req_hash,
                )
                is True
            )
            tx1_acquired.set()
            await tx2_about_to_acquire.wait()
            await asyncio.sleep(0.05)
            await uow.rollback()

    async def tx2() -> bool:
        await tx1_acquired.wait()
        async with SqlAlchemyUnitOfWork(sf) as uow:
            tx2_about_to_acquire.set()
            acquired = await uow.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=req_hash,
            )
            if acquired:
                await uow.idempotency.complete(
                    tenant_id=tenant_a,
                    key=idem_key,
                    response_status=201,
                    response_body=tx2_body,
                )
                await uow.commit()
            return acquired

    _, tx2_acquired = await asyncio.gather(tx1(), tx2())
    assert tx2_acquired is True

    async with SqlAlchemyUnitOfWork(sf) as verify_uow:
        record = await verify_uow.idempotency.get_by_key(tenant_id=tenant_a, key=idem_key)
        assert record is not None
        assert record.status == "COMPLETED"
        assert record.response_body == tx2_body


async def test_7_lock_timeout_resets_to_zero_after_acquire_and_conflict(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    idem_key = f"key-reset-{uuid.uuid4()}"
    req_hash = "6" * 64

    # Path A: newly acquired row -> SHOW lock_timeout must be '0'.
    async with SqlAlchemyUnitOfWork(sf, idempotency_lock_timeout_ms=200) as uow1:
        assert (
            await uow1.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=req_hash,
            )
            is True
        )
        assert isinstance(uow1, SqlAlchemyUnitOfWork) and uow1._session is not None
        timeout_after_acquire = (
            await uow1._session.execute(text("SHOW lock_timeout"))
        ).scalar_one()
        assert timeout_after_acquire == "0"

        await uow1.idempotency.complete(
            tenant_id=tenant_a,
            key=idem_key,
            response_status=201,
            response_body={"journal_entry_id": str(uuid.uuid4()), "status": "POSTED"},
        )
        await uow1.commit()

    # Path B: 0-row conflict on already-committed key -> SHOW lock_timeout must also be '0'.
    async with SqlAlchemyUnitOfWork(sf, idempotency_lock_timeout_ms=200) as uow2:
        assert (
            await uow2.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=req_hash,
            )
            is False
        )
        assert isinstance(uow2, SqlAlchemyUnitOfWork) and uow2._session is not None
        timeout_after_conflict = (
            await uow2._session.execute(text("SHOW lock_timeout"))
        ).scalar_one()
        assert timeout_after_conflict == "0"


async def test_8_unrelated_lock_timeout_is_not_misclassified_as_idempotency_conflict(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    batch_a = _tenant(m2_3_env, "batch_a")

    row_locked = asyncio.Event()
    tx2_done = asyncio.Event()

    async def lock_holder() -> None:
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert isinstance(uow, SqlAlchemyUnitOfWork) and uow._session is not None
            await uow._session.execute(
                text(
                    "SELECT id FROM ledgerguard.recon_batches "
                    "WHERE tenant_id = :tid AND id = :bid FOR UPDATE"
                ),
                {"tid": tenant_a, "bid": batch_a},
            )
            row_locked.set()
            await tx2_done.wait()
            await uow.rollback()

    async def tx2_unrelated_lock() -> None:
        await row_locked.wait()
        try:
            async with SqlAlchemyUnitOfWork(sf, idempotency_lock_timeout_ms=200) as uow:
                assert isinstance(uow, SqlAlchemyUnitOfWork) and uow._session is not None
                # Acquire a distinct idempotency key first (sets 200ms, then resets to 0).
                assert (
                    await uow.idempotency.acquire(
                        record_id=uuid.uuid4(),
                        tenant_id=tenant_a,
                        key=f"key-unrelated-{uuid.uuid4()}",
                        request_hash="7" * 64,
                    )
                    is True
                )
                # Trigger an unrelated 55P03 on recon_batches FOR UPDATE via explicit lock_timeout.
                await uow.set_local_lock_timeout(50)
                with pytest.raises(DBAPIError) as exc_info:
                    await uow._session.execute(
                        text(
                            "SELECT id FROM ledgerguard.recon_batches "
                            "WHERE tenant_id = :tid AND id = :bid FOR UPDATE"
                        ),
                        {"tid": tenant_a, "bid": batch_a},
                    )
                assert extract_pg_sqlstate(exc_info.value) == "55P03"
                assert not isinstance(exc_info.value, IdempotencyInProgressError)
                assert not isinstance(exc_info.value, TransientConcurrencyError)
                await uow.rollback()
        finally:
            tx2_done.set()

    await asyncio.gather(lock_holder(), tx2_unrelated_lock())

    # Also verify that after idempotency acquisition resets lock_timeout to '0',
    # waiting > 250ms on a locked recon_batches row succeeds instead of tripping 200ms.
    row_locked_2 = asyncio.Event()
    tx2_acquired_key = asyncio.Event()

    async def slow_holder() -> None:
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert isinstance(uow, SqlAlchemyUnitOfWork) and uow._session is not None
            await uow._session.execute(
                text(
                    "SELECT id FROM ledgerguard.recon_batches "
                    "WHERE tenant_id = :tid AND id = :bid FOR UPDATE"
                ),
                {"tid": tenant_a, "bid": batch_a},
            )
            row_locked_2.set()
            await tx2_acquired_key.wait()
            await asyncio.sleep(0.26)
            await uow.rollback()

    async def tx2_waits_past_200ms() -> uuid.UUID:
        await row_locked_2.wait()
        async with SqlAlchemyUnitOfWork(sf, idempotency_lock_timeout_ms=200) as uow:
            assert isinstance(uow, SqlAlchemyUnitOfWork) and uow._session is not None
            assert (
                await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=tenant_a,
                    key=f"key-wait-ok-{uuid.uuid4()}",
                    request_hash="8" * 64,
                )
                is True
            )
            tx2_acquired_key.set()
            locked_id: uuid.UUID = (
                await uow._session.execute(
                    text(
                        "SELECT id FROM ledgerguard.recon_batches "
                        "WHERE tenant_id = :tid AND id = :bid FOR UPDATE"
                    ),
                    {"tid": tenant_a, "bid": batch_a},
                )
            ).scalar_one()
            return locked_id

    _, locked_after_wait = await asyncio.gather(slow_holder(), tx2_waits_past_200ms())
    assert locked_after_wait == batch_a


async def test_9_simulated_failure_after_acquisition_leaves_no_orphaned_in_progress(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    idem_key = f"key-crash-{uuid.uuid4()}"
    req_hash = "9" * 64

    with pytest.raises(RuntimeError, match="simulated crash"):
        async with SqlAlchemyUnitOfWork(sf) as uow:
            assert (
                await uow.idempotency.acquire(
                    record_id=uuid.uuid4(),
                    tenant_id=tenant_a,
                    key=idem_key,
                    request_hash=req_hash,
                )
                is True
            )
            raise RuntimeError("simulated crash before commit")

    # Zero orphaned IN_PROGRESS row exists; retry can cleanly acquire the same key.
    async with SqlAlchemyUnitOfWork(sf) as verify_uow:
        assert await verify_uow.idempotency.get_by_key(tenant_id=tenant_a, key=idem_key) is None
        assert (
            await verify_uow.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=idem_key,
                request_hash=req_hash,
            )
            is True
        )
        await verify_uow.rollback()


async def test_10_tenant_isolation_for_idempotency_keys(
    m2_3_env: dict[str, object],
) -> None:
    sf = _sf(m2_3_env)
    tenant_a = _tenant(m2_3_env, "tenant_a")
    tenant_b = _tenant(m2_3_env, "tenant_b")
    shared_key = f"shared-key-{uuid.uuid4()}"
    body_a = {"journal_entry_id": str(uuid.uuid4()), "status": "POSTED"}
    body_b = {"journal_entry_id": str(uuid.uuid4()), "status": "POSTED"}

    async with SqlAlchemyUnitOfWork(sf) as uow_a:
        assert (
            await uow_a.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_a,
                key=shared_key,
                request_hash="a" * 64,
            )
            is True
        )
        # Tenant B cannot complete Tenant A's IN_PROGRESS key.
        async with SqlAlchemyUnitOfWork(sf) as uow_b_probe:
            with pytest.raises(RuntimeError, match="Cannot complete"):
                await uow_b_probe.idempotency.complete(
                    tenant_id=tenant_b,
                    key=shared_key,
                    response_status=201,
                    response_body=body_b,
                )

        await uow_a.idempotency.complete(
            tenant_id=tenant_a,
            key=shared_key,
            response_status=201,
            response_body=body_a,
        )
        await uow_a.commit()

    # Tenant B can independently acquire and complete the exact same key string.
    async with SqlAlchemyUnitOfWork(sf) as uow_b:
        assert (
            await uow_b.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_b,
                key=shared_key,
                request_hash="b" * 64,
            )
            is True
        )
        await uow_b.idempotency.complete(
            tenant_id=tenant_b,
            key=shared_key,
            response_status=201,
            response_body=body_b,
        )
        await uow_b.commit()

    async with SqlAlchemyUnitOfWork(sf) as verify_uow:
        rec_a = await verify_uow.idempotency.get_by_key(tenant_id=tenant_a, key=shared_key)
        rec_b = await verify_uow.idempotency.get_by_key(tenant_id=tenant_b, key=shared_key)
        assert rec_a is not None and rec_a.response_body == body_a
        assert rec_b is not None and rec_b.response_body == body_b
