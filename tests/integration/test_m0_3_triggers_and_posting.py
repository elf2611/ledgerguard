from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config

from alembic import command

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
POSTGRES_ADMIN_DSN = "postgresql://postgres:dev_postgres_password@127.0.0.1:5432/postgres"
MIGRATOR_PW = "test_migrator_pw_dev"
APP_PW = "test_app_pw_dev"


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
    proc = subprocess.run(
        cmd,
        input=script_path.read_bytes(),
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
async def m03_db() -> AsyncIterator[dict[str, str]]:
    """Create a disposable PostgreSQL DB, run 001+002 with handoff, and drop on teardown."""
    db_name = f"ledgerguard_test_{uuid.uuid4().hex[:12]}"
    assert db_name.startswith("ledgerguard_test_")

    admin_conn = await asyncpg.connect(POSTGRES_ADMIN_DSN)
    try:
        await admin_conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await admin_conn.close()

    _run_psql(
        "postgres",
        PROJECT_ROOT / "scripts" / "bootstrap_roles.sql",
        ["-v", f"migrator_pw={MIGRATOR_PW}", "-v", f"app_pw={APP_PW}"],
    )
    _run_psql(db_name, PROJECT_ROOT / "scripts" / "bootstrap_schemas.sql")
    _run_psql(db_name, PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")

    migrator_async_url = (
        f"postgresql+asyncpg://ledgerguard_migrator:{MIGRATOR_PW}@127.0.0.1:5432/{db_name}"
    )
    migrator_dsn = f"postgresql://ledgerguard_migrator:{MIGRATOR_PW}@127.0.0.1:5432/{db_name}"
    app_dsn = f"postgresql://ledgerguard_app:{APP_PW}@127.0.0.1:5432/{db_name}"

    cfg = _alembic_config(migrator_async_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    _run_psql(db_name, PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    try:
        yield {
            "db_name": db_name,
            "migrator_async_url": migrator_async_url,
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


async def test_m03_migration_downgrade_upgrade_and_handoff_privileges(
    m03_db: dict[str, str],
) -> None:
    """Verify 002 downgrade/upgrade, definer ownership, revoked handoff, and PUBLIC revoke."""
    cfg = _alembic_config(m03_db["migrator_async_url"])
    _run_psql(m03_db["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.downgrade, cfg, "001_initial_schema")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    _run_psql(m03_db["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    conn = await asyncpg.connect(m03_db["migrator_dsn"])
    try:
        who = await conn.fetchrow("SELECT current_user, session_user")
        assert who["current_user"] == "ledgerguard_migrator"
        assert who["session_user"] == "ledgerguard_migrator"
        fn = await conn.fetchrow(
            """
            SELECT p.prosecdef, pg_get_userbyid(p.proowner) AS owner, p.proconfig
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'ledgerguard' AND p.proname = 'post_journal'
            """
        )
        assert fn is not None
        assert fn["prosecdef"] is True
        assert fn["owner"] == "ledgerguard_definer"
        assert "search_path=pg_catalog, ledgerguard, pg_temp" in fn["proconfig"]

        # Temporary membership and schema CREATE privilege must be revoked
        memberships = await conn.fetch(
            """
            SELECT 1 FROM pg_auth_members am
            JOIN pg_roles r ON r.oid = am.roleid
            JOIN pg_roles m ON m.oid = am.member
            WHERE r.rolname = 'ledgerguard_definer' AND m.rolname = 'ledgerguard_migrator'
            """
        )
        assert memberships == []

        definer_create = await conn.fetchval(
            "SELECT has_schema_privilege('ledgerguard_definer', 'ledgerguard', 'CREATE')"
        )
        assert definer_create is False

        acl_items = await conn.fetchval(
            """
            SELECT p.proacl::text[]
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'ledgerguard' AND p.proname = 'post_journal'
            """
        )
        assert acl_items is not None
        assert not any(item.startswith("=") for item in acl_items), (
            f"PUBLIC still has ACL: {acl_items}"
        )
        assert "ledgerguard_app=X/ledgerguard_definer" in acl_items
        app_exec = await conn.fetchval(
            "SELECT has_function_privilege('ledgerguard_app', "
            "'ledgerguard.post_journal(uuid, character, text, uuid, jsonb, text, jsonb)', "
            "'EXECUTE')"
        )
        assert app_exec is True
    finally:
        await conn.close()


async def test_journal_triggers_immutability_and_deferred_guard(
    m03_db: dict[str, str],
) -> None:
    """Verify draft-only insert, immutability, late-line, TRUNCATE, and commit guard."""
    mig = await asyncpg.connect(m03_db["migrator_dsn"])
    t_id = uuid.uuid4()
    acc_1 = uuid.uuid4()
    acc_2 = uuid.uuid4()
    try:
        await mig.execute("INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'T1')", t_id)
        await mig.execute(
            "INSERT INTO ledgerguard.accounts (id, tenant_id, currency, name) "
            "VALUES ($1, $3, 'INR', 'A1'), ($2, $3, 'INR', 'A2')",
            acc_1,
            acc_2,
            t_id,
        )

        # 1. Already-posted insertion rejection
        with pytest.raises(asyncpg.InvalidParameterValueError):
            await mig.execute(
                """
                INSERT INTO ledgerguard.journal_entries
                    (id, tenant_id, currency, reference_type, reference_id, posted_at)
                VALUES ($1, $2, 'INR', 'T', $3, now())
                """,
                uuid.uuid4(),
                t_id,
                uuid.uuid4(),
            )

        # 2. Unposted draft COMMIT rejection (deferred constraint trigger)
        draft_id = uuid.uuid4()
        with pytest.raises(asyncpg.InvalidParameterValueError):
            async with mig.transaction():
                await mig.execute(
                    """
                    INSERT INTO ledgerguard.journal_entries
                        (id, tenant_id, currency, reference_type, reference_id, posted_at)
                    VALUES ($1, $2, 'INR', 'T', $3, NULL)
                    """,
                    draft_id,
                    t_id,
                    uuid.uuid4(),
                )

        # 3. One-line and unbalanced sealing rejection
        e_bad = uuid.uuid4()
        with pytest.raises(asyncpg.InvalidParameterValueError):
            async with mig.transaction():
                await mig.execute(
                    """
                    INSERT INTO ledgerguard.journal_entries
                        (id, tenant_id, currency, reference_type, reference_id)
                    VALUES ($1, $2, 'INR', 'T', $3)
                    """,
                    e_bad,
                    t_id,
                    uuid.uuid4(),
                )
                await mig.execute(
                    """
                    INSERT INTO ledgerguard.journal_lines
                        (id, tenant_id, entry_id, account_id, currency, debit_minor, credit_minor)
                    VALUES ($1, $2, $3, $4, 'INR', 100, 0)
                    """,
                    uuid.uuid4(),
                    t_id,
                    e_bad,
                    acc_1,
                )
                await mig.execute(
                    "UPDATE ledgerguard.journal_entries SET posted_at = now() WHERE id = $1",
                    e_bad,
                )

        with pytest.raises(asyncpg.InvalidParameterValueError):
            async with mig.transaction():
                await mig.execute(
                    """
                    INSERT INTO ledgerguard.journal_entries
                        (id, tenant_id, currency, reference_type, reference_id)
                    VALUES ($1, $2, 'INR', 'T', $3)
                    """,
                    e_bad,
                    t_id,
                    uuid.uuid4(),
                )
                await mig.execute(
                    """
                    INSERT INTO ledgerguard.journal_lines
                        (id, tenant_id, entry_id, account_id, currency, debit_minor, credit_minor)
                    VALUES ($1, $3, $4, $5, 'INR', 100, 0), ($2, $3, $4, $6, 'INR', 0, 90)
                    """,
                    uuid.uuid4(),
                    uuid.uuid4(),
                    t_id,
                    e_bad,
                    acc_1,
                    acc_2,
                )
                await mig.execute(
                    "UPDATE ledgerguard.journal_entries SET posted_at = now() WHERE id = $1",
                    e_bad,
                )

        # 4. Valid draft -> posted seal, then immutability, late-line, and TRUNCATE rejection
        e_ok = uuid.uuid4()
        line_1 = uuid.uuid4()
        line_2 = uuid.uuid4()
        async with mig.transaction():
            await mig.execute(
                """
                INSERT INTO ledgerguard.journal_entries
                    (id, tenant_id, currency, reference_type, reference_id)
                VALUES ($1, $2, 'INR', 'T', $3)
                """,
                e_ok,
                t_id,
                uuid.uuid4(),
            )
            await mig.execute(
                """
                INSERT INTO ledgerguard.journal_lines
                    (id, tenant_id, entry_id, account_id, currency, debit_minor, credit_minor)
                VALUES ($1, $3, $4, $5, 'INR', 500, 0), ($2, $3, $4, $6, 'INR', 0, 500)
                """,
                line_1,
                line_2,
                t_id,
                e_ok,
                acc_1,
                acc_2,
            )
            # Sealing while modifying reference_type must fail (use savepoint)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with mig.transaction():
                    await mig.execute(
                        "UPDATE ledgerguard.journal_entries "
                        "SET posted_at = now(), reference_type = 'HACK' WHERE id = $1",
                        e_ok,
                    )
            await mig.execute(
                "UPDATE ledgerguard.journal_entries SET posted_at = now() WHERE id = $1",
                e_ok,
            )

        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await mig.execute(
                "UPDATE ledgerguard.journal_entries SET reference_type = 'HACK' WHERE id = $1",
                e_ok,
            )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await mig.execute("DELETE FROM ledgerguard.journal_entries WHERE id = $1", e_ok)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await mig.execute(
                "UPDATE ledgerguard.journal_lines SET debit_minor = 999 WHERE id = $1",
                line_1,
            )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await mig.execute("DELETE FROM ledgerguard.journal_lines WHERE id = $1", line_1)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await mig.execute(
                """
                INSERT INTO ledgerguard.journal_lines
                    (id, tenant_id, entry_id, account_id, currency, debit_minor, credit_minor)
                VALUES ($1, $2, $3, $4, 'INR', 1, 0)
                """,
                uuid.uuid4(),
                t_id,
                e_ok,
                acc_1,
            )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await mig.execute("TRUNCATE ledgerguard.journal_lines")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await mig.execute("TRUNCATE ledgerguard.journal_entries CASCADE")

        # 5. Moving a draft line into a posted journal entry (NEW.entry_id check) must fail
        e_draft = uuid.uuid4()
        draft_line = uuid.uuid4()
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with mig.transaction():
                await mig.execute(
                    """
                    INSERT INTO ledgerguard.journal_entries
                        (id, tenant_id, currency, reference_type, reference_id)
                    VALUES ($1, $2, 'INR', 'T', $3)
                    """,
                    e_draft,
                    t_id,
                    uuid.uuid4(),
                )
                await mig.execute(
                    """
                    INSERT INTO ledgerguard.journal_lines
                        (id, tenant_id, entry_id, account_id, currency, debit_minor, credit_minor)
                    VALUES ($1, $2, $3, $4, 'INR', 10, 0)
                    """,
                    draft_line,
                    t_id,
                    e_draft,
                    acc_1,
                )
                await mig.execute(
                    "UPDATE ledgerguard.journal_lines SET entry_id = $1 WHERE id = $2",
                    e_ok,
                    draft_line,
                )
    finally:
        await mig.close()


async def test_post_journal_as_app_role_accounting_and_security(
    m03_db: dict[str, str],
) -> None:
    """Verify post_journal via ledgerguard_app: CREDIT/DEBIT, overdraft, pg_temp, outbox."""
    mig = await asyncpg.connect(m03_db["migrator_dsn"])
    app = await asyncpg.connect(m03_db["app_dsn"])
    t_a = uuid.uuid4()
    t_b = uuid.uuid4()
    acc_wallet = uuid.uuid4()
    acc_clearing = uuid.uuid4()
    acc_overdraft = uuid.uuid4()
    acc_b = uuid.uuid4()
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'TA'), ($2, 'TB')",
            t_a,
            t_b,
        )
        await mig.execute(
            """
            INSERT INTO ledgerguard.accounts
                (id, tenant_id, currency, normal_side, name, allow_overdraft)
            VALUES
                ($1, $5, 'INR', 'CREDIT', 'Wallet', false),
                ($2, $5, 'INR', 'DEBIT', 'Clearing', false),
                ($3, $5, 'INR', 'CREDIT', 'OverdraftFee', true),
                ($4, $6, 'INR', 'CREDIT', 'TenantBWallet', false)
            """,
            acc_wallet,
            acc_clearing,
            acc_overdraft,
            acc_b,
            t_a,
            t_b,
        )

        # Direct DML denial on ledgerguard_app
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await app.execute("UPDATE ledgerguard.accounts SET balance_minor = 1000")

        # Insufficient funds on non-overdraft CREDIT wallet
        with pytest.raises(asyncpg.RaiseError, match="Insufficient available funds"):
            await app.fetchval(
                "SELECT ledgerguard.post_journal($1, 'INR', 'TRANSFER', $2, $3::jsonb)",
                t_a,
                uuid.uuid4(),
                json.dumps(
                    [
                        {"account_id": str(acc_wallet), "debit_minor": 100, "credit_minor": 0},
                        {"account_id": str(acc_clearing), "debit_minor": 0, "credit_minor": 100},
                    ]
                ),
            )

        # Cross-tenant rejection
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await app.fetchval(
                "SELECT ledgerguard.post_journal($1, 'INR', 'TRANSFER', $2, $3::jsonb)",
                t_a,
                uuid.uuid4(),
                json.dumps(
                    [
                        {"account_id": str(acc_overdraft), "debit_minor": 100, "credit_minor": 0},
                        {"account_id": str(acc_b), "debit_minor": 0, "credit_minor": 100},
                    ]
                ),
            )

        # Overdraft-enabled account funds CREDIT wallet + DEBIT clearing + outbox atomically
        # + pg_temp shadowing resistance (both accounts and _lg_post_lines)
        await app.execute(
            "CREATE TEMP TABLE accounts "
            "(id UUID, tenant_id UUID, currency CHAR(3), normal_side TEXT, "
            "balance_minor BIGINT, held_minor BIGINT, allow_overdraft BOOLEAN)"
        )
        await app.execute(
            "CREATE TEMP TABLE _lg_post_lines "
            "(account_id UUID, debit_minor BIGINT, credit_minor BIGINT)"
        )
        await app.execute(
            "INSERT INTO _lg_post_lines VALUES ($1, 999999, 0)",
            acc_wallet,
        )
        entry_1 = await app.fetchval(
            "SELECT ledgerguard.post_journal("
            "$1, 'INR', 'FUNDING', $2, $3::jsonb, 'LEDGER_POSTED', $4::jsonb)",
            t_a,
            uuid.uuid4(),
            json.dumps(
                [
                    {"account_id": str(acc_overdraft), "debit_minor": 5000, "credit_minor": 0},
                    {"account_id": str(acc_wallet), "debit_minor": 0, "credit_minor": 5000},
                ]
            ),
            json.dumps({"amount": 5000}),
        )
        assert entry_1 is not None

        # Same-account duplicate lines + DEBIT-normal account posting
        entry_2 = await app.fetchval(
            "SELECT ledgerguard.post_journal($1, 'INR', 'SETTLEMENT', $2, $3::jsonb)",
            t_a,
            uuid.uuid4(),
            json.dumps(
                [
                    {"account_id": str(acc_wallet), "debit_minor": 600, "credit_minor": 0},
                    {"account_id": str(acc_wallet), "debit_minor": 400, "credit_minor": 0},
                    {"account_id": str(acc_clearing), "debit_minor": 1000, "credit_minor": 0},
                    {"account_id": str(acc_clearing), "debit_minor": 0, "credit_minor": 1000},
                    {"account_id": str(acc_overdraft), "debit_minor": 0, "credit_minor": 1000},
                ]
            ),
        )
        assert entry_2 is not None

        # Reconcile balances vs journal_lines
        rows = await app.fetch(
            """
            SELECT a.id, a.normal_side, a.balance_minor,
                   COALESCE(SUM(jl.credit_minor), 0) AS credits,
                   COALESCE(SUM(jl.debit_minor), 0) AS debits
            FROM ledgerguard.accounts a
            LEFT JOIN ledgerguard.journal_lines jl ON jl.account_id = a.id
            WHERE a.tenant_id = $1
            GROUP BY a.id, a.normal_side, a.balance_minor
            """,
            t_a,
        )
        by_id = {r["id"]: r for r in rows}
        assert by_id[acc_wallet]["balance_minor"] == 4000
        assert by_id[acc_overdraft]["balance_minor"] == -4000
        assert by_id[acc_clearing]["balance_minor"] == 0
        for r in rows:
            expected = (
                r["credits"] - r["debits"]
                if r["normal_side"] == "CREDIT"
                else r["debits"] - r["credits"]
            )
            assert r["balance_minor"] == expected

        outbox_count = await app.fetchval(
            "SELECT COUNT(*) FROM ledgerguard.outbox_events WHERE tenant_id = $1",
            t_a,
        )
        assert outbox_count == 1
    finally:
        await app.close()
        await mig.close()


async def test_concurrent_opposite_transfers_and_deterministic_locking(
    m03_db: dict[str, str],
) -> None:
    """Verify 20 concurrent opposite transfers A<->B via post_journal conserve total balance."""
    mig = await asyncpg.connect(m03_db["migrator_dsn"])
    t_id = uuid.uuid4()
    acc_a = uuid.uuid4()
    acc_b = uuid.uuid4()
    seed = uuid.uuid4()
    try:
        await mig.execute("INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'Conc')", t_id)
        await mig.execute(
            """
            INSERT INTO ledgerguard.accounts
                (id, tenant_id, currency, normal_side, name, allow_overdraft)
            VALUES
                ($1, $4, 'INR', 'CREDIT', 'A', false),
                ($2, $4, 'INR', 'CREDIT', 'B', false),
                ($3, $4, 'INR', 'CREDIT', 'Seed', true)
            """,
            acc_a,
            acc_b,
            seed,
            t_id,
        )
    finally:
        await mig.close()

    pool = await asyncpg.create_pool(m03_db["app_dsn"], min_size=4, max_size=10)
    try:
        async with pool.acquire() as c:
            await c.fetchval(
                "SELECT ledgerguard.post_journal($1, 'INR', 'SEED', $2, $3::jsonb)",
                t_id,
                uuid.uuid4(),
                json.dumps(
                    [
                        {"account_id": str(seed), "debit_minor": 20000, "credit_minor": 0},
                        {"account_id": str(acc_a), "debit_minor": 0, "credit_minor": 10000},
                        {"account_id": str(acc_b), "debit_minor": 0, "credit_minor": 10000},
                    ]
                ),
            )

        async def _xfer(src: uuid.UUID, dst: uuid.UUID, amt: int) -> None:
            async with pool.acquire() as c:
                await c.fetchval(
                    "SELECT ledgerguard.post_journal($1, 'INR', 'XFER', $2, $3::jsonb)",
                    t_id,
                    uuid.uuid4(),
                    json.dumps(
                        [
                            {"account_id": str(src), "debit_minor": amt, "credit_minor": 0},
                            {"account_id": str(dst), "debit_minor": 0, "credit_minor": amt},
                        ]
                    ),
                )

        tasks = [
            _xfer(acc_a if i % 2 == 0 else acc_b, acc_b if i % 2 == 0 else acc_a, 100)
            for i in range(20)
        ]
        await asyncio.gather(*tasks)

        async with pool.acquire() as c:
            bal_a = await c.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", acc_a
            )
            bal_b = await c.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", acc_b
            )
            assert bal_a == 10000
            assert bal_b == 10000
    finally:
        await pool.close()
