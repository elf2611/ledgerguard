from __future__ import annotations

import asyncio
import pathlib
import subprocess
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
POSTGRES_ADMIN_DSN = "postgresql://postgres:dev_postgres_password@127.0.0.1:5432/postgres"
MIGRATOR_PW = "test_migrator_pw_dev"
APP_PW = "test_app_pw_dev"

EXPECTED_TABLES = {
    "accounts",
    "api_keys",
    "idempotency_keys",
    "journal_entries",
    "journal_lines",
    "outbox_events",
    "payment_chains",
    "payment_legs",
    "recon_batches",
    "recon_items",
    "tenants",
}


def _run_psql(db_name: str, script_path: pathlib.Path, extra_vars: list[str] | None = None) -> None:
    cmd = [
        "docker",
        "compose",
        "exec",
        "-T",
        "postgres",
        "psql",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        db_name,
    ]
    if extra_vars:
        cmd.extend(extra_vars)
    sql_bytes = script_path.read_bytes()
    proc = subprocess.run(
        cmd,
        input=sql_bytes,
        capture_output=True,
        cwd=PROJECT_ROOT,
        check=False,
    )
    assert proc.returncode == 0, (
        f"psql failed ({script_path.name}):\nSTDOUT:{proc.stdout.decode()}\n"
        f"STDERR:{proc.stderr.decode()}"
    )


def _alembic_config(migrator_async_url: str) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", migrator_async_url)
    return cfg


@pytest_asyncio.fixture(scope="module")
async def disposable_db() -> AsyncIterator[dict[str, str]]:
    """Create a disposable PostgreSQL database, bootstrap roles/schemas, and drop on teardown."""
    db_name = f"ledgerguard_test_{uuid.uuid4().hex[:12]}"
    assert db_name.startswith("ledgerguard_test_")

    admin_conn = await asyncpg.connect(POSTGRES_ADMIN_DSN)
    try:
        await admin_conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await admin_conn.close()

    # Run bootstrap scripts twice to verify idempotency
    for _ in range(2):
        _run_psql(
            "postgres",
            PROJECT_ROOT / "scripts" / "bootstrap_roles.sql",
            ["-v", f"migrator_pw={MIGRATOR_PW}", "-v", f"app_pw={APP_PW}"],
        )
        _run_psql(db_name, PROJECT_ROOT / "scripts" / "bootstrap_schemas.sql")

    migrator_async_url = (
        f"postgresql+asyncpg://ledgerguard_migrator:{MIGRATOR_PW}@127.0.0.1:5432/{db_name}"
    )
    app_async_url = f"postgresql+asyncpg://ledgerguard_app:{APP_PW}@127.0.0.1:5432/{db_name}"
    migrator_dsn = f"postgresql://ledgerguard_migrator:{MIGRATOR_PW}@127.0.0.1:5432/{db_name}"
    app_dsn = f"postgresql://ledgerguard_app:{APP_PW}@127.0.0.1:5432/{db_name}"

    try:
        yield {
            "db_name": db_name,
            "migrator_async_url": migrator_async_url,
            "app_async_url": app_async_url,
            "migrator_dsn": migrator_dsn,
            "app_dsn": app_dsn,
        }
    finally:
        admin_conn = await asyncpg.connect(POSTGRES_ADMIN_DSN)
        try:
            await admin_conn.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = $1 AND pid <> pg_backend_pid()
                """,
                db_name,
            )
            await admin_conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        finally:
            await admin_conn.close()


async def test_alembic_upgrade_downgrade_upgrade_and_11_tables(
    disposable_db: dict[str, str],
) -> None:
    """Verify fresh -> upgrade head -> downgrade base -> upgrade head on disposable DB."""
    cfg = _alembic_config(disposable_db["migrator_async_url"])

    _run_psql(disposable_db["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    _run_psql(disposable_db["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")
    conn = await asyncpg.connect(disposable_db["migrator_dsn"])
    try:
        tables = {
            r["tablename"]
            for r in await conn.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'ledgerguard'"
            )
        }
        assert tables == EXPECTED_TABLES
        meta_tables = {
            r["tablename"]
            for r in await conn.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'ledgerguard_meta'"
            )
        }
        assert meta_tables == {"alembic_version"}
    finally:
        await conn.close()

    _run_psql(disposable_db["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.downgrade, cfg, "base")
    _run_psql(disposable_db["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")
    conn = await asyncpg.connect(disposable_db["migrator_dsn"])
    try:
        tables_after_down = await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'ledgerguard'"
        )
        assert tables_after_down == []
    finally:
        await conn.close()

    _run_psql(disposable_db["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    _run_psql(disposable_db["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")
    await asyncio.to_thread(command.check, cfg)
    # Downgrade to 001_initial_schema so M0.2 constraint tests run without M0.3 draft-seal triggers
    _run_psql(disposable_db["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.downgrade, cfg, "001_initial_schema")
    _run_psql(disposable_db["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")
    conn = await asyncpg.connect(disposable_db["migrator_dsn"])
    try:
        tables_reup = {
            r["tablename"]
            for r in await conn.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'ledgerguard'"
            )
        }
        assert tables_reup == EXPECTED_TABLES
    finally:
        await conn.close()


async def test_roles_ownership_and_effective_privileges(
    disposable_db: dict[str, str],
) -> None:
    """Verify role attributes, schema/table ownership, and least-privilege grants."""
    conn = await asyncpg.connect(disposable_db["migrator_dsn"])
    try:
        roles = {
            r["rolname"]: r
            for r in await conn.fetch(
                """
                SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolcanlogin, rolbypassrls
                FROM pg_roles
                WHERE rolname IN ('ledgerguard_migrator', 'ledgerguard_definer', 'ledgerguard_app')
                """
            )
        }
        assert set(roles) == {"ledgerguard_migrator", "ledgerguard_definer", "ledgerguard_app"}
        for r in roles.values():
            assert r["rolsuper"] is False
            assert r["rolcreaterole"] is False
            assert r["rolcreatedb"] is False
            assert r["rolbypassrls"] is False
        assert roles["ledgerguard_definer"]["rolcanlogin"] is False
        assert roles["ledgerguard_migrator"]["rolcanlogin"] is True
        assert roles["ledgerguard_app"]["rolcanlogin"] is True

        # No unintended role memberships
        memberships = await conn.fetch(
            """
            SELECT r.rolname AS role_name, m.rolname AS member_name
            FROM pg_auth_members am
            JOIN pg_roles r ON r.oid = am.roleid
            JOIN pg_roles m ON m.oid = am.member
            WHERE r.rolname LIKE 'ledgerguard_%' OR m.rolname LIKE 'ledgerguard_%'
            """
        )
        assert memberships == []

        # Schema & table ownership
        schemas = {
            r["nspname"]: r["owner"]
            for r in await conn.fetch(
                """
                SELECT n.nspname, pg_get_userbyid(n.nspowner) AS owner
                FROM pg_namespace n
                WHERE n.nspname IN ('ledgerguard', 'ledgerguard_meta')
                """
            )
        }
        assert schemas == {
            "ledgerguard": "ledgerguard_migrator",
            "ledgerguard_meta": "ledgerguard_migrator",
        }
        owners = {
            r["tableowner"]
            for r in await conn.fetch(
                "SELECT tableowner FROM pg_tables WHERE schemaname = 'ledgerguard'"
            )
        }
        assert owners == {"ledgerguard_migrator"}

        # PUBLIC has no table privileges in ledgerguard
        pub_privs = await conn.fetch(
            """
            SELECT table_name, privilege_type
            FROM information_schema.table_privileges
            WHERE table_schema = 'ledgerguard' AND grantee = 'PUBLIC'
            """
        )
        assert pub_privs == []
    finally:
        await conn.close()

    # Test actual ledgerguard_app connection restrictions
    app_conn = await asyncpg.connect(disposable_db["app_dsn"])
    try:
        for stmt in [
            "TRUNCATE ledgerguard.journal_entries",
            (
                "INSERT INTO ledgerguard.journal_entries "
                "(id, tenant_id, currency, reference_type, reference_id) "
                "VALUES (gen_random_uuid(), gen_random_uuid(), 'INR', 'T', gen_random_uuid())"
            ),
            "DELETE FROM ledgerguard.journal_lines",
            "UPDATE ledgerguard.accounts SET balance_minor = 99999",
            (
                "INSERT INTO ledgerguard.accounts "
                "(id, tenant_id, currency, name, balance_minor) "
                "VALUES (gen_random_uuid(), gen_random_uuid(), 'INR', 'hack', 99999)"
            ),
            "SELECT webhook_secret_ciphertext FROM ledgerguard.tenants",
            "UPDATE ledgerguard.outbox_events SET status = 'DELIVERED'",
            "UPDATE ledgerguard.api_keys SET key_hash = 'tampered'",
            "UPDATE ledgerguard.payment_chains SET status = 'CAPTURED'",
            "UPDATE ledgerguard.payment_legs SET status = 'CAPTURED'",
            (
                "INSERT INTO ledgerguard.payment_chains "
                "(id, tenant_id, currency, amount_minor, status) "
                "VALUES (gen_random_uuid(), gen_random_uuid(), 'INR', 100, 'CAPTURED')"
            ),
            (
                "INSERT INTO ledgerguard.payment_legs "
                "(id, tenant_id, chain_id, currency, seq_no, op, leg_key, "
                "source_account_id, dest_account_id, amount_minor, status) "
                "VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'INR', 1, "
                "'CAPTURE', 'x', gen_random_uuid(), gen_random_uuid(), 100, 'CAPTURED')"
            ),
        ]:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await app_conn.execute(stmt)
    finally:
        await app_conn.close()


async def test_constraints_cross_tenant_fks_and_read_isolation(
    disposable_db: dict[str, str],
) -> None:
    """Verify composite FKs, currency isolation, check constraints, and app-layer tenant reads."""
    mig_conn = await asyncpg.connect(disposable_db["migrator_dsn"])
    t_a = uuid.uuid4()
    t_b = uuid.uuid4()
    acc_a1 = uuid.uuid4()
    acc_a2 = uuid.uuid4()
    acc_b1 = uuid.uuid4()
    chain_a = uuid.uuid4()
    batch_a = uuid.uuid4()
    entry_a = uuid.uuid4()

    try:
        await mig_conn.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'Tenant A'), ($2, 'Tenant B')",
            t_a,
            t_b,
        )
        await mig_conn.execute(
            """
            INSERT INTO ledgerguard.accounts (id, tenant_id, currency, name)
            VALUES ($1, $4, 'INR', 'A1'), ($2, $4, 'INR', 'A2'), ($3, $5, 'INR', 'B1')
            """,
            acc_a1,
            acc_a2,
            acc_b1,
            t_a,
            t_b,
        )
        await mig_conn.execute(
            """
            INSERT INTO ledgerguard.payment_chains (id, tenant_id, currency, amount_minor, status)
            VALUES ($1, $2, 'INR', 5000, 'PENDING')
            """,
            chain_a,
            t_a,
        )
        await mig_conn.execute(
            """
            INSERT INTO ledgerguard.journal_entries
                (id, tenant_id, currency, reference_type, reference_id)
            VALUES ($1, $2, 'INR', 'TRANSFER', $3)
            """,
            entry_a,
            t_a,
            uuid.uuid4(),
        )
        await mig_conn.execute(
            """
            INSERT INTO ledgerguard.recon_batches (id, tenant_id, filename, status)
            VALUES ($1, $2, 'settle.csv', 'PENDING')
            """,
            batch_a,
            t_a,
        )

        # Cross-tenant payment_legs dest_account_id must fail
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.payment_legs
                    (id, tenant_id, chain_id, currency, seq_no, op, leg_key,
                     source_account_id, dest_account_id, amount_minor, status)
                VALUES ($1, $2, $3, 'INR', 1, 'DEBIT_HOLD', 'k1', $4, $5, 5000, 'PENDING')
                """,
                uuid.uuid4(),
                t_a,
                chain_a,
                acc_a1,
                acc_b1,
            )

        # Cross-tenant recon_items journal_entry_id must fail
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.recon_items
                (id, tenant_id, batch_id, discrepancy_type, journal_entry_id)
                VALUES ($1, $2, $3, 'AMOUNT_MISMATCH', $4)
                """,
                uuid.uuid4(),
                t_b,
                batch_a,
                entry_a,
            )

        # Journal currency mismatch must fail
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.journal_lines
                (id, tenant_id, entry_id, account_id, currency, debit_minor, credit_minor)
                VALUES ($1, $2, $3, $4, 'USD', 100, 0)
                """,
                uuid.uuid4(),
                t_a,
                entry_a,
                acc_a1,
            )

        # Duplicate payment_legs seq_no must fail
        await mig_conn.execute(
            """
            INSERT INTO ledgerguard.payment_legs
                (id, tenant_id, chain_id, currency, seq_no, op, leg_key,
                 source_account_id, dest_account_id, amount_minor, status)
            VALUES ($1, $2, $3, 'INR', 1, 'DEBIT_HOLD', 'leg-1', $4, $5, 5000, 'PENDING')
            """,
            uuid.uuid4(),
            t_a,
            chain_a,
            acc_a1,
            acc_a2,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.payment_legs
                    (id, tenant_id, chain_id, currency, seq_no, op, leg_key,
                     source_account_id, dest_account_id, amount_minor, status)
                VALUES ($1, $2, $3, 'INR', 1, 'CAPTURE', 'leg-2', $4, $5, 5000, 'PENDING')
                """,
                uuid.uuid4(),
                t_a,
                chain_a,
                acc_a1,
                acc_a2,
            )

        # Idempotency & Outbox check constraints
        with pytest.raises(asyncpg.CheckViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.idempotency_keys
                    (id, tenant_id, key, request_hash, status, response_status)
                VALUES ($1, $2, 'k-bad', 'h', 'IN_PROGRESS', 201)
                """,
                uuid.uuid4(),
                t_a,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.outbox_events (id, tenant_id, event_type, payload, status)
                VALUES ($1, $2, 'TRANSFER', '{}'::jsonb, 'PROCESSING')
                """,
                uuid.uuid4(),
                t_a,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.outbox_events
                    (id, tenant_id, event_type, payload, status, lease_until, claim_token)
                VALUES ($1, $2, 'TRANSFER', '{}'::jsonb, 'PENDING', now(), gen_random_uuid())
                """,
                uuid.uuid4(),
                t_a,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.outbox_events (id, tenant_id, event_type, payload, status)
                VALUES ($1, $2, 'TRANSFER', '{}'::jsonb, 'DELIVERED')
                """,
                uuid.uuid4(),
                t_a,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await mig_conn.execute(
                """
                INSERT INTO ledgerguard.outbox_events
                    (id, tenant_id, event_type, payload, status, delivered_at)
                VALUES ($1, $2, 'TRANSFER', '{}'::jsonb, 'PENDING', now())
                """,
                uuid.uuid4(),
                t_a,
            )
    finally:
        await mig_conn.close()

    # Multi-tenant read isolation & default PENDING payment creation via ledgerguard_app
    app_engine = create_async_engine(disposable_db["app_async_url"])
    try:
        async with app_engine.connect() as app_conn:
            rows = (
                await app_conn.execute(
                    text(
                        "SELECT id, tenant_id, name "
                        "FROM ledgerguard.accounts WHERE tenant_id = :tid"
                    ),
                    {"tid": t_a},
                )
            ).fetchall()
            assert len(rows) == 2
            assert all(r.tenant_id == t_a for r in rows)
            assert all(r.id != acc_b1 for r in rows)

            # Column-restricted INSERT into payment_chains/payment_legs defaults status to PENDING
            new_chain = uuid.uuid4()
            new_leg = uuid.uuid4()
            chain_row = (
                await app_conn.execute(
                    text(
                        "INSERT INTO ledgerguard.payment_chains "
                        "(id, tenant_id, currency, amount_minor) "
                        "VALUES (:id, :tid, 'INR', 2500) RETURNING status"
                    ),
                    {"id": new_chain, "tid": t_a},
                )
            ).one()
            assert chain_row.status == "PENDING"

            leg_row = (
                await app_conn.execute(
                    text(
                        "INSERT INTO ledgerguard.payment_legs "
                        "(id, tenant_id, chain_id, currency, seq_no, op, leg_key, "
                        "source_account_id, dest_account_id, amount_minor) "
                        "VALUES (:id, :tid, :cid, 'INR', 1, 'DEBIT_HOLD', 'app-leg-1', "
                        ":src, :dst, 2500) RETURNING status"
                    ),
                    {"id": new_leg, "tid": t_a, "cid": new_chain, "src": acc_a1, "dst": acc_a2},
                )
            ).one()
            assert leg_row.status == "PENDING"
            await app_conn.commit()
    finally:
        await app_engine.dispose()


async def test_migrator_database_url_precedence(
    disposable_db: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify MIGRATOR_DATABASE_URL overrides any static sqlalchemy.url in alembic.ini."""
    ini_text = (PROJECT_ROOT / "alembic.ini").read_text(encoding="utf-8")
    assert "postgresql" not in ini_text

    monkeypatch.setenv("MIGRATOR_DATABASE_URL", disposable_db["migrator_async_url"])
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", "postgresql+asyncpg://invalid:invalid@127.0.0.1:1/bad")
    await asyncio.to_thread(command.current, cfg)
