from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config

from alembic import command
from app.application.retry import extract_pg_sqlstate
from app.domain.entities import (
    MAX_BIGINT_MINOR,
    HoldAdjustment,
    JournalLineSpec,
    PaymentLeg,
)
from app.domain.exceptions import ResourceNotFoundError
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


@pytest_asyncio.fixture(scope="module")
async def m32_db() -> AsyncIterator[dict[str, str]]:
    """Create a disposable PostgreSQL DB on postgres_test, run 001..006, and drop on teardown."""
    db_info = await create_disposable_test_db()
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")

    cfg = _alembic_config(db_info["migrator_async_url"])
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    try:
        yield db_info
    finally:
        await drop_disposable_test_db(db_info["db_name"])


async def _seed_tenant(migrator_dsn: str, *, name: str = "M3.2 Tenant") -> uuid.UUID:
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
    tenant_id: uuid.UUID,
    currency: str = "INR",
    normal_side: str = "CREDIT",
    balance_minor: int = 100_000,
    held_minor: int = 0,
    allow_overdraft: bool = False,
    name: str = "Test Account",
) -> uuid.UUID:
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


def _make_leg(
    *,
    tenant_id: uuid.UUID,
    chain_id: uuid.UUID,
    seq_no: int,
    src: uuid.UUID,
    dst: uuid.UUID,
    amount_minor: int,
    currency: str = "INR",
) -> PaymentLeg:
    return PaymentLeg(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        chain_id=chain_id,
        currency=currency,
        seq_no=seq_no,
        op="DEBIT_HOLD",
        leg_key=f"{chain_id}:{seq_no}:DEBIT_HOLD",
        source_account_id=src,
        dest_account_id=dst,
        amount_minor=amount_minor,
        status="PENDING",
    )


# ---------------------------------------------------------------------------
# 1. Migration 006 Upgrade/Downgrade & Catalog-Level SECURITY DEFINER Hardening
# ---------------------------------------------------------------------------


async def test_m32_migration_006_downgrade_upgrade_and_catalog_hardening(
    m32_db: dict[str, str],
) -> None:
    """Verify 006 downgrade/upgrade, exact signature, definer ownership, search_path, and ACLs."""
    cfg = _alembic_config(m32_db["migrator_async_url"])
    run_test_psql(m32_db["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.downgrade, cfg, "005_harden_post_journal")

    conn = await asyncpg.connect(m32_db["migrator_dsn"])
    try:
        # After downgrade to 005, function, index, and 006 grants must be removed.
        fn_gone = await conn.fetchrow(
            """
            SELECT 1 FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'ledgerguard' AND p.proname = 'adjust_account_holds'
            """
        )
        assert fn_gone is None

        idx_gone = await conn.fetchrow(
            """
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'ledgerguard'
              AND indexname = 'uq_journal_entries_payment_chain_ref'
            """
        )
        assert idx_gone is None

        definer_held = await conn.fetchval(
            "SELECT has_column_privilege("
            "'ledgerguard_definer', 'ledgerguard.accounts', 'held_minor', 'UPDATE')"
        )
        assert definer_held is False
    finally:
        await conn.close()

    # Upgrade back to 006 head and revoke temporary handoff
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(m32_db["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    conn = await asyncpg.connect(m32_db["migrator_dsn"])
    try:
        fn = await conn.fetchrow(
            """
            SELECT
                pg_get_function_identity_arguments(p.oid) AS args,
                p.prosecdef,
                pg_get_userbyid(p.proowner) AS owner,
                p.proconfig,
                p.proacl::text[] AS acl
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'ledgerguard' AND p.proname = 'adjust_account_holds'
            """
        )
        assert fn is not None
        assert fn["args"] == "p_tenant_id uuid, p_currency character, p_adjustments jsonb"
        assert fn["prosecdef"] is True
        assert fn["owner"] == "ledgerguard_definer"
        assert "search_path=pg_catalog, ledgerguard, pg_temp" in fn["proconfig"]

        # PUBLIC execute must be revoked; only ledgerguard_app may execute (besides owner).
        public_exec = await conn.fetchval(
            "SELECT has_function_privilege("
            "'public', 'ledgerguard.adjust_account_holds(uuid, char, jsonb)', 'EXECUTE')"
        )
        app_exec = await conn.fetchval(
            "SELECT has_function_privilege("
            "'ledgerguard_app', 'ledgerguard.adjust_account_holds(uuid, char, jsonb)', 'EXECUTE')"
        )
        assert public_exec is False
        assert app_exec is True
        assert fn["acl"] is not None
        assert all(not entry.startswith("=X/") for entry in fn["acl"])
        assert "ledgerguard_app=X/ledgerguard_definer" in fn["acl"]
        # Only ledgerguard_definer (owner) and ledgerguard_app should appear in ACL
        non_owner_grantees = [
            entry.split("=")[0]
            for entry in fn["acl"]
            if entry.split("=")[0] != "ledgerguard_definer"
        ]
        assert non_owner_grantees == ["ledgerguard_app"]
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 2. Comprehensive Least-Privilege Proof (Catalog + Runtime as ledgerguard_app)
# ---------------------------------------------------------------------------


async def test_m32_comprehensive_least_privilege_catalog_and_runtime(
    m32_db: dict[str, str],
) -> None:
    """Verify ledgerguard_app has zero UPDATE on accounts and zero UPDATE on immutable columns."""
    tenant_id = await _seed_tenant(m32_db["migrator_dsn"])
    acc_1 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id)
    acc_2 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id)
    chain_id = uuid.uuid4()
    leg = _make_leg(
        tenant_id=tenant_id,
        chain_id=chain_id,
        seq_no=1,
        src=acc_1,
        dst=acc_2,
        amount_minor=1_000,
    )

    engine, session_factory = create_engine_and_sessionmaker(m32_db["app_async_url"])
    try:
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            await uow.payment_chains.create_chain(
                chain_id=chain_id,
                tenant_id=tenant_id,
                currency="INR",
                amount_minor=1_000,
                legs=[leg],
            )
            await uow.commit()
    finally:
        await engine.dispose()

    # Catalog-level privilege checks
    mig_conn = await asyncpg.connect(m32_db["migrator_dsn"])
    try:
        for table in ("accounts", "payment_chains", "payment_legs"):
            tbl_upd = await mig_conn.fetchval(
                f"SELECT has_table_privilege('ledgerguard_app', 'ledgerguard.{table}', 'UPDATE')"
            )
            assert tbl_upd is False, f"ledgerguard_app must not have table-level UPDATE on {table}"

        # Every accounts column must deny UPDATE to ledgerguard_app
        account_cols = await mig_conn.fetch(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'ledgerguard' AND table_name = 'accounts'
            """
        )
        assert len(account_cols) > 0
        for row in account_cols:
            col = row["column_name"]
            can_upd = await mig_conn.fetchval(
                "SELECT has_column_privilege("
                "'ledgerguard_app', 'ledgerguard.accounts', $1, 'UPDATE')",
                col,
            )
            assert can_upd is False, f"ledgerguard_app must not have UPDATE on accounts.{col}"

        # Only status & failure_reason updatable on payment_chains
        chain_cols = await mig_conn.fetch(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'ledgerguard' AND table_name = 'payment_chains'
            """
        )
        updatable_chain_cols = {
            row["column_name"]
            for row in chain_cols
            if await mig_conn.fetchval(
                "SELECT has_column_privilege("
                "'ledgerguard_app', 'ledgerguard.payment_chains', $1, 'UPDATE')",
                row["column_name"],
            )
        }
        assert updatable_chain_cols == {"status", "failure_reason"}

        # Only status updatable on payment_legs
        leg_cols = await mig_conn.fetch(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'ledgerguard' AND table_name = 'payment_legs'
            """
        )
        updatable_leg_cols = {
            row["column_name"]
            for row in leg_cols
            if await mig_conn.fetchval(
                "SELECT has_column_privilege("
                "'ledgerguard_app', 'ledgerguard.payment_legs', $1, 'UPDATE')",
                row["column_name"],
            )
        }
        assert updatable_leg_cols == {"status"}
    finally:
        await mig_conn.close()

    # Runtime 42501 checks as ledgerguard_app for every immutable column + DELETE
    app_conn = await asyncpg.connect(m32_db["app_dsn"])
    try:
        forbidden_statements = [
            f"UPDATE ledgerguard.accounts SET id = '{uuid.uuid4()}' WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.accounts SET tenant_id = '{tenant_id}' WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.accounts SET currency = 'USD' WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.accounts SET normal_side = 'DEBIT' WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.accounts SET name = 'Tampered' WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.accounts SET balance_minor = 1 WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.accounts SET held_minor = 1 WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.accounts SET allow_overdraft = true WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.accounts SET created_at = NOW() WHERE id = '{acc_1}'",
            f"UPDATE ledgerguard.payment_chains SET id = '{uuid.uuid4()}' WHERE id = '{chain_id}'",
            f"UPDATE ledgerguard.payment_chains SET tenant_id = '{tenant_id}' "
            f"WHERE id = '{chain_id}'",
            f"UPDATE ledgerguard.payment_chains SET currency = 'USD' WHERE id = '{chain_id}'",
            f"UPDATE ledgerguard.payment_chains SET amount_minor = 999 WHERE id = '{chain_id}'",
            f"UPDATE ledgerguard.payment_chains SET created_at = NOW() WHERE id = '{chain_id}'",
            f"UPDATE ledgerguard.payment_legs SET id = '{uuid.uuid4()}' WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET tenant_id = '{tenant_id}' WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET chain_id = '{chain_id}' WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET currency = 'USD' WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET seq_no = 2 WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET op = 'CAPTURE' WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET leg_key = 'hacked' WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET source_account_id = '{acc_2}' "
            f"WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET dest_account_id = '{acc_1}' "
            f"WHERE id = '{leg.id}'",
            f"UPDATE ledgerguard.payment_legs SET amount_minor = 999 WHERE id = '{leg.id}'",
            f"DELETE FROM ledgerguard.payment_legs WHERE id = '{leg.id}'",
            f"DELETE FROM ledgerguard.payment_chains WHERE id = '{chain_id}'",
        ]
        for stmt in forbidden_statements:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await app_conn.execute(stmt)
        # Ensure failed statements did not leave connection/transaction contaminated.
        assert await app_conn.fetchval("SELECT 1") == 1
    finally:
        await app_conn.close()


# ---------------------------------------------------------------------------
# 3. Critical Transaction-Health Proof (Insufficient Funds -> FAILED Without 25P02)
# ---------------------------------------------------------------------------


async def test_m32_insufficient_funds_commits_failed_in_same_tx_without_25p02(
    m32_db: dict[str, str],
) -> None:
    """Prove 2-account insufficient funds modifies zero rows and commits FAILED cleanly."""
    tenant_id = await _seed_tenant(m32_db["migrator_dsn"])
    # Account 1 has sufficient funds; Account 2 does NOT.
    acc_1 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
    acc_2 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=10_000)
    acc_dest = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)

    chain_id = uuid.uuid4()
    leg_1 = _make_leg(
        tenant_id=tenant_id,
        chain_id=chain_id,
        seq_no=1,
        src=acc_1,
        dst=acc_dest,
        amount_minor=30_000,
    )
    leg_2 = _make_leg(
        tenant_id=tenant_id,
        chain_id=chain_id,
        seq_no=2,
        src=acc_2,
        dst=acc_dest,
        amount_minor=20_000,
    )

    engine, session_factory = create_engine_and_sessionmaker(m32_db["app_async_url"])
    try:
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            await uow.payment_chains.create_chain(
                chain_id=chain_id,
                tenant_id=tenant_id,
                currency="INR",
                amount_minor=50_000,
                legs=[leg_1, leg_2],
            )
            await uow.commit()

        idem_key = f"auth-fail-{uuid.uuid4()}"
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            acquired = await uow.idempotency.acquire(
                record_id=uuid.uuid4(),
                tenant_id=tenant_id,
                key=idem_key,
                request_hash="a" * 64,
            )
            assert acquired is True

            locked_chain = await uow.payment_chains.get_by_id_for_update(
                tenant_id=tenant_id,
                chain_id=chain_id,
            )
            assert locked_chain is not None
            assert locked_chain.status == "PENDING"

            hold_res = await uow.accounts.adjust_holds(
                tenant_id=tenant_id,
                currency="INR",
                adjustments=[
                    HoldAdjustment(account_id=acc_1, delta_minor=30_000),
                    HoldAdjustment(account_id=acc_2, delta_minor=20_000),
                ],
            )
            assert hold_res.applied is False
            assert hold_res.outcome_code == "INSUFFICIENT_FUNDS"
            assert hold_res.failed_account_id == acc_2

            # Transaction MUST remain healthy (no 25P02) for subsequent writes + COMMIT!
            failed_chain = await uow.payment_chains.update_status(
                tenant_id=tenant_id,
                chain_id=chain_id,
                status="FAILED",
                failure_reason="INSUFFICIENT_FUNDS",
            )
            assert failed_chain.status == "FAILED"
            assert failed_chain.failure_reason == "INSUFFICIENT_FUNDS"
            assert all(leg.status == "FAILED" for leg in failed_chain.legs)

            await uow.idempotency.complete(
                tenant_id=tenant_id,
                key=idem_key,
                response_status=200,
                response_body={
                    "id": str(chain_id),
                    "status": "FAILED",
                    "failure_reason": "INSUFFICIENT_FUNDS",
                },
            )
            await uow.commit()

        # Verify committed state in a fresh transaction: ZERO holds placed on acc_1 or acc_2!
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            a1 = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=acc_1)
            a2 = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=acc_2)
            assert a1 is not None and a1.held_minor == 0
            assert a2 is not None and a2.held_minor == 0

            reloaded = await uow.payment_chains.get_by_id_for_update(
                tenant_id=tenant_id,
                chain_id=chain_id,
            )
            assert reloaded is not None
            assert reloaded.status == "FAILED"
            assert reloaded.failure_reason == "INSUFFICIENT_FUNDS"
            assert [leg.status for leg in reloaded.legs] == ["FAILED", "FAILED"]

            idem = await uow.idempotency.get_by_key(tenant_id=tenant_id, key=idem_key)
            assert idem is not None
            assert idem.status == "COMPLETED"
            assert idem.response_status == 200
            await uow.rollback()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 4. Strict JSONB, NUMERIC/BIGINT Overflow & Edge-Case Validation (Real PG)
# ---------------------------------------------------------------------------


async def test_m32_adjust_account_holds_strict_jsonb_overflow_and_edge_cases(
    m32_db: dict[str, str],
) -> None:
    """Verify strict JSONB typing, NUMERIC BIGINT checks, mixed/zero deltas, and error codes."""
    tenant_id = await _seed_tenant(m32_db["migrator_dsn"])
    acc_1 = await _seed_account(
        m32_db["migrator_dsn"], tenant_id=tenant_id, currency="INR", balance_minor=10_000
    )
    acc_usd = await _seed_account(
        m32_db["migrator_dsn"], tenant_id=tenant_id, currency="USD", balance_minor=10_000
    )
    acc_overdraft_high_held = await _seed_account(
        m32_db["migrator_dsn"],
        tenant_id=tenant_id,
        currency="INR",
        balance_minor=0,
        held_minor=MAX_BIGINT_MINOR - 10,
        allow_overdraft=True,
    )

    app_conn = await asyncpg.connect(m32_db["app_dsn"])
    try:
        # 1. NULL parameters -> 22023
        for tid, cur, adj in (
            (None, "INR", json.dumps([{"account_id": str(acc_1), "delta_minor": 100}])),
            (tenant_id, None, json.dumps([{"account_id": str(acc_1), "delta_minor": 100}])),
            (tenant_id, "INR", None),
        ):
            with pytest.raises(asyncpg.InvalidParameterValueError):
                await app_conn.fetchrow(
                    "SELECT * FROM ledgerguard.adjust_account_holds($1, $2, $3::jsonb)",
                    tid,
                    cur,
                    adj,
                )

        # 2. Invalid currency string & currency mismatch -> 22023, zero writes
        for bad_cur in ("us", "inr", "123"):
            with pytest.raises(asyncpg.InvalidParameterValueError):
                await app_conn.fetchrow(
                    "SELECT * FROM ledgerguard.adjust_account_holds($1, $2, $3::jsonb)",
                    tenant_id,
                    bad_cur,
                    json.dumps([{"account_id": str(acc_1), "delta_minor": 100}]),
                )

        with pytest.raises(asyncpg.InvalidParameterValueError):
            await app_conn.fetchrow(
                "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
                tenant_id,
                json.dumps(
                    [
                        {"account_id": str(acc_1), "delta_minor": 100},
                        {"account_id": str(acc_usd), "delta_minor": 100},
                    ]
                ),
            )

        # 3. Malformed JSONB payloads -> 22023
        bad_payloads = [
            "{}",
            "[]",
            "[123]",
            json.dumps([{"account_id": str(acc_1), "delta_minor": "100"}]),  # numeric string
            json.dumps([{"account_id": str(acc_1), "delta_minor": True}]),  # boolean
            json.dumps([{"account_id": str(acc_1), "delta_minor": False}]),  # boolean
            json.dumps([{"account_id": str(acc_1), "delta_minor": 10.5}]),  # fractional
            json.dumps([{"account_id": str(acc_1), "delta_minor": None}]),  # null
            json.dumps([{"account_id": str(acc_1), "delta_minor": 0}]),  # zero
            json.dumps([{"account_id": str(acc_1), "delta_minor": 100, "extra": 1}]),  # extra key
            json.dumps([{"account_id": str(acc_1)}]),  # missing key
            json.dumps([{"account_id": 12345, "delta_minor": 100}]),  # non-string account_id
            json.dumps([{"account_id": "not-a-uuid", "delta_minor": 100}]),  # bad UUID
            # Duplicate account aggregating to zero (+500 and -500)
            json.dumps(
                [
                    {"account_id": str(acc_1), "delta_minor": 500},
                    {"account_id": str(acc_1), "delta_minor": -500},
                ]
            ),
        ]
        for payload in bad_payloads:
            with pytest.raises(asyncpg.InvalidParameterValueError):
                await app_conn.fetchrow(
                    "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
                    tenant_id,
                    payload,
                )

        # 4. Invalid/missing 2nd account after valid 1st account -> P0002, zero writes on acc_1
        with pytest.raises(asyncpg.NoDataFoundError):
            await app_conn.fetchrow(
                "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
                tenant_id,
                json.dumps(
                    [
                        {"account_id": str(acc_1), "delta_minor": 500},
                        {"account_id": str(uuid.uuid4()), "delta_minor": 500},
                    ]
                ),
            )
        held_after_p0002 = await app_conn.fetchval(
            "SELECT held_minor FROM ledgerguard.accounts WHERE id = $1", acc_1
        )
        assert held_after_p0002 == 0

        # 5. BIGINT overflow on duplicate-account SUM (6e18 + 6e18) -> 22003
        with pytest.raises(asyncpg.NumericValueOutOfRangeError):
            await app_conn.fetchrow(
                "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
                tenant_id,
                json.dumps(
                    [
                        {"account_id": str(acc_1), "delta_minor": 6_000_000_000_000_000_000},
                        {"account_id": str(acc_1), "delta_minor": 6_000_000_000_000_000_000},
                    ]
                ),
            )

        # 6. BIGINT overflow on held_minor + total_delta -> 22003
        with pytest.raises(asyncpg.NumericValueOutOfRangeError):
            await app_conn.fetchrow(
                "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
                tenant_id,
                json.dumps([{"account_id": str(acc_overdraft_high_held), "delta_minor": 100}]),
            )

        # 7. Mixed positive + negative deltas for the same account (+500 and -200 => +300 applied)
        mixed_row = await app_conn.fetchrow(
            "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
            tenant_id,
            json.dumps(
                [
                    {"account_id": str(acc_1), "delta_minor": 500},
                    {"account_id": str(acc_1), "delta_minor": -200},
                ]
            ),
        )
        assert mixed_row is not None
        assert mixed_row["applied"] is True
        assert mixed_row["outcome_code"] == "APPLIED"
        assert mixed_row["failed_account_id"] is None
        assert (
            await app_conn.fetchval(
                "SELECT held_minor FROM ledgerguard.accounts WHERE id = $1", acc_1
            )
            == 300
        )

        # 8. Releasing more than held_minor (-301 when held_minor=300) -> 22023 (aborts TX)
        with pytest.raises(asyncpg.InvalidParameterValueError):
            await app_conn.fetchrow(
                "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
                tenant_id,
                json.dumps([{"account_id": str(acc_1), "delta_minor": -301}]),
            )
    finally:
        await app_conn.close()


# ---------------------------------------------------------------------------
# 5. Tenant Isolation & Non-Locking Proof
# ---------------------------------------------------------------------------


async def test_m32_tenant_isolation_and_non_locking_proof(m32_db: dict[str, str]) -> None:
    """Foreign account raises P0002 without locking foreign row; foreign chain returns None."""
    tenant_a = await _seed_tenant(m32_db["migrator_dsn"], name="Tenant A")
    tenant_b = await _seed_tenant(m32_db["migrator_dsn"], name="Tenant B")
    acc_b = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_b, balance_minor=10_000)
    acc_b2 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_b, balance_minor=0)

    # Tenant B holds an exclusive lock on acc_b in a separate session.
    # If Tenant A's adjust_account_holds tried to lock before filtering tenant_id, it would block!
    lock_conn = await asyncpg.connect(m32_db["migrator_dsn"])
    app_conn = await asyncpg.connect(m32_db["app_dsn"])
    try:
        async with lock_conn.transaction():
            await lock_conn.fetchrow(
                "SELECT id FROM ledgerguard.accounts WHERE id = $1 FOR UPDATE", acc_b
            )
            # Tenant A call with short lock_timeout must fail immediately with P0002 (NOT 55P03!)
            async with app_conn.transaction():
                await app_conn.execute("SET LOCAL lock_timeout = '100ms'")
                with pytest.raises(asyncpg.NoDataFoundError):
                    await app_conn.fetchrow(
                        "SELECT * FROM ledgerguard.adjust_account_holds($1, 'INR', $2::jsonb)",
                        tenant_a,
                        json.dumps([{"account_id": str(acc_b), "delta_minor": 100}]),
                    )
    finally:
        await app_conn.close()
        await lock_conn.close()

    # Cross-tenant payment chain lookup must return None
    chain_id = uuid.uuid4()
    leg = _make_leg(
        tenant_id=tenant_b, chain_id=chain_id, seq_no=1, src=acc_b, dst=acc_b2, amount_minor=500
    )
    engine, session_factory = create_engine_and_sessionmaker(m32_db["app_async_url"])
    try:
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            await uow.payment_chains.create_chain(
                chain_id=chain_id,
                tenant_id=tenant_b,
                currency="INR",
                amount_minor=500,
                legs=[leg],
            )
            await uow.commit()

        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            assert (
                await uow.payment_chains.get_by_id_for_update(tenant_id=tenant_a, chain_id=chain_id)
                is None
            )
            with pytest.raises(ResourceNotFoundError):
                await uow.payment_chains.update_status(
                    tenant_id=tenant_a, chain_id=chain_id, status="AUTHORIZED"
                )
            await uow.rollback()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 6. Repository update_status Semantics & Partial Unique Index Proof
# ---------------------------------------------------------------------------


async def test_m32_repository_update_status_and_partial_unique_index(
    m32_db: dict[str, str],
) -> None:
    """Verify update_status clears failure_reason, raises on missing, and unique index fires."""
    tenant_id = await _seed_tenant(m32_db["migrator_dsn"])
    acc_1 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
    acc_2 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=50_000)
    chain_id = uuid.uuid4()
    leg = _make_leg(
        tenant_id=tenant_id, chain_id=chain_id, seq_no=1, src=acc_1, dst=acc_2, amount_minor=10_000
    )

    engine, session_factory = create_engine_and_sessionmaker(m32_db["app_async_url"])
    try:
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            # Missing chain raises ResourceNotFoundError
            with pytest.raises(ResourceNotFoundError):
                await uow.payment_chains.update_status(
                    tenant_id=tenant_id, chain_id=uuid.uuid4(), status="AUTHORIZED"
                )

            await uow.payment_chains.create_chain(
                chain_id=chain_id,
                tenant_id=tenant_id,
                currency="INR",
                amount_minor=10_000,
                legs=[leg],
            )
            # Mark FAILED then explicitly verify non-FAILED update clears failure_reason to NULL
            failed = await uow.payment_chains.update_status(
                tenant_id=tenant_id,
                chain_id=chain_id,
                status="FAILED",
                failure_reason="INSUFFICIENT_FUNDS",
            )
            assert failed.failure_reason == "INSUFFICIENT_FUNDS"

            cleared = await uow.payment_chains.update_status(
                tenant_id=tenant_id,
                chain_id=chain_id,
                status="AUTHORIZED",
                failure_reason="SHOULD_BE_CLEARED",
            )
            assert cleared.status == "AUTHORIZED"
            assert cleared.failure_reason is None
            assert [item.status for item in cleared.legs] == ["AUTHORIZED"]

            # Post first PAYMENT_CHAIN_CAPTURE entry & verify get_capture_journal_entry_id()
            capture_entry_id = await uow.ledger.post_journal(
                tenant_id=tenant_id,
                currency="INR",
                reference_type="PAYMENT_CHAIN_CAPTURE",
                reference_id=chain_id,
                lines=[
                    JournalLineSpec(account_id=acc_1, debit_minor=10_000, credit_minor=0),
                    JournalLineSpec(account_id=acc_2, debit_minor=0, credit_minor=10_000),
                ],
            )
            found_id = await uow.payment_chains.get_capture_journal_entry_id(
                tenant_id=tenant_id, chain_id=chain_id
            )
            assert found_id == capture_entry_id
            await uow.commit()

        # Second PAYMENT_CHAIN_CAPTURE for same (tenant_id, chain_id) must fail with 23505
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            with pytest.raises(Exception) as exc_info:
                await uow.ledger.post_journal(
                    tenant_id=tenant_id,
                    currency="INR",
                    reference_type="PAYMENT_CHAIN_CAPTURE",
                    reference_id=chain_id,
                    lines=[
                        JournalLineSpec(account_id=acc_1, debit_minor=10_000, credit_minor=0),
                        JournalLineSpec(account_id=acc_2, debit_minor=0, credit_minor=10_000),
                    ],
                )
            assert extract_pg_sqlstate(exc_info.value) == "23505"
            assert "uq_journal_entries_payment_chain_ref" in str(exc_info.value)
            await uow.rollback()

        # First PAYMENT_CHAIN_REVERSAL succeeds; second for same chain must fail with 23505
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            await uow.ledger.post_journal(
                tenant_id=tenant_id,
                currency="INR",
                reference_type="PAYMENT_CHAIN_REVERSAL",
                reference_id=chain_id,
                external_reference=f"reversal_of:{capture_entry_id}",
                lines=[
                    JournalLineSpec(account_id=acc_2, debit_minor=10_000, credit_minor=0),
                    JournalLineSpec(account_id=acc_1, debit_minor=0, credit_minor=10_000),
                ],
            )
            await uow.commit()

        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            with pytest.raises(Exception) as rev_exc_info:
                await uow.ledger.post_journal(
                    tenant_id=tenant_id,
                    currency="INR",
                    reference_type="PAYMENT_CHAIN_REVERSAL",
                    reference_id=chain_id,
                    external_reference=f"reversal_of:{capture_entry_id}",
                    lines=[
                        JournalLineSpec(account_id=acc_2, debit_minor=10_000, credit_minor=0),
                        JournalLineSpec(account_id=acc_1, debit_minor=0, credit_minor=10_000),
                    ],
                )
            assert extract_pg_sqlstate(rev_exc_info.value) == "23505"
            assert "uq_journal_entries_payment_chain_ref" in str(rev_exc_info.value)
            await uow.rollback()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 7. Real PostgreSQL Concurrency & Rollback Proofs
# ---------------------------------------------------------------------------


async def test_m32_concurrency_chain_lock_hold_race_and_rollback(
    m32_db: dict[str, str],
) -> None:
    """Verify chain FOR UPDATE serialization, concurrent hold race, and full rollback."""
    tenant_id = await _seed_tenant(m32_db["migrator_dsn"])
    acc_1 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=1_000)
    acc_2 = await _seed_account(m32_db["migrator_dsn"], tenant_id=tenant_id, balance_minor=0)
    chain_id = uuid.uuid4()
    leg = _make_leg(
        tenant_id=tenant_id, chain_id=chain_id, seq_no=1, src=acc_1, dst=acc_2, amount_minor=700
    )

    engine, session_factory = create_engine_and_sessionmaker(m32_db["app_async_url"])
    try:
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            await uow.payment_chains.create_chain(
                chain_id=chain_id,
                tenant_id=tenant_id,
                currency="INR",
                amount_minor=700,
                legs=[leg],
            )
            await uow.commit()

        # 1. Explicit rollback reverts both held_minor and payment_chains.status
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            res = await uow.accounts.adjust_holds(
                tenant_id=tenant_id,
                currency="INR",
                adjustments=[HoldAdjustment(account_id=acc_1, delta_minor=700)],
            )
            assert res.applied is True
            await uow.payment_chains.update_status(
                tenant_id=tenant_id, chain_id=chain_id, status="AUTHORIZED"
            )
            await uow.rollback()

        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            reloaded_acc = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=acc_1)
            reloaded_chain = await uow.payment_chains.get_by_id_for_update(
                tenant_id=tenant_id, chain_id=chain_id
            )
            assert reloaded_acc is not None and reloaded_acc.held_minor == 0
            assert reloaded_chain is not None and reloaded_chain.status == "PENDING"
            await uow.rollback()

        # 2. Concurrent hold race: two workers race +700 on balance=1000 -> 1 APPLIED, 1 FAILED
        barrier = asyncio.Barrier(2)

        async def _race_hold() -> str:
            async with SqlAlchemyUnitOfWork(session_factory) as uow:
                await barrier.wait()
                hold_res = await uow.accounts.adjust_holds(
                    tenant_id=tenant_id,
                    currency="INR",
                    adjustments=[HoldAdjustment(account_id=acc_1, delta_minor=700)],
                )
                await uow.commit()
                return hold_res.outcome_code

        outcomes = await asyncio.gather(_race_hold(), _race_hold())
        assert sorted(outcomes) == ["APPLIED", "INSUFFICIENT_FUNDS"]

        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            final_acc = await uow.accounts.get_by_id(tenant_id=tenant_id, account_id=acc_1)
            assert final_acc is not None
            assert final_acc.held_minor == 700
            assert final_acc.available_minor == 300
            await uow.rollback()

        # 3. Concurrent get_by_id_for_update serialization on payment_chains
        lock_acquired = asyncio.Event()
        waiter_saw_status: list[str] = []

        async def _holder() -> None:
            async with SqlAlchemyUnitOfWork(session_factory) as uow:
                chain = await uow.payment_chains.get_by_id_for_update(
                    tenant_id=tenant_id, chain_id=chain_id
                )
                assert chain is not None and chain.status == "PENDING"
                lock_acquired.set()
                await asyncio.sleep(0.15)
                await uow.payment_chains.update_status(
                    tenant_id=tenant_id, chain_id=chain_id, status="AUTHORIZED"
                )
                await uow.commit()

        async def _waiter() -> None:
            await lock_acquired.wait()
            async with SqlAlchemyUnitOfWork(session_factory) as uow:
                chain = await uow.payment_chains.get_by_id_for_update(
                    tenant_id=tenant_id, chain_id=chain_id
                )
                assert chain is not None
                waiter_saw_status.append(chain.status)
                await uow.rollback()

        await asyncio.gather(_holder(), _waiter())
        assert waiter_saw_status == ["AUTHORIZED"]
    finally:
        await engine.dispose()
