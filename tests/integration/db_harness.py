from __future__ import annotations

import os
import pathlib
import subprocess
import uuid

import asyncpg

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
LOCAL_HOSTS = {"127.0.0.1", "localhost"}

TEST_PG_HOST = os.environ.get("LEDGERGUARD_TEST_PG_HOST", "127.0.0.1")
TEST_PG_PORT = int(os.environ.get("LEDGERGUARD_TEST_PG_PORT", "5433"))
TEST_PG_ADMIN_USER = os.environ.get("LEDGERGUARD_TEST_PG_ADMIN_USER", "postgres")
TEST_PG_ADMIN_PW = os.environ.get("LEDGERGUARD_TEST_PG_ADMIN_PW", "test_admin_password")
TEST_PG_SERVICE = os.environ.get("LEDGERGUARD_TEST_PG_SERVICE", "postgres_test")

TEST_MIGRATOR_PW = os.environ.get("LEDGERGUARD_TEST_MIGRATOR_PW", "isolated_test_migrator_pw")
TEST_APP_PW = os.environ.get("LEDGERGUARD_TEST_APP_PW", "isolated_test_app_pw")


def assert_isolated_test_target(db_name: str | None = None) -> None:
    """Fail safely if test config targets a non-local host, dev port 5432, or persistent dev DB."""
    if TEST_PG_HOST not in LOCAL_HOSTS:
        raise RuntimeError(f"Refusing non-local test PostgreSQL host: {TEST_PG_HOST!r}")
    if TEST_PG_PORT == 5432:
        raise RuntimeError("Refusing to run integration tests on persistent dev port 5432")
    if TEST_PG_SERVICE == "postgres":
        raise RuntimeError(
            "Refusing to run integration tests against persistent 'postgres' service"
        )
    if db_name is not None and not db_name.startswith("ledgerguard_test_"):
        raise RuntimeError(f"Refusing non-disposable database name: {db_name!r}")


def admin_dsn() -> str:
    assert_isolated_test_target()
    return (
        f"postgresql://{TEST_PG_ADMIN_USER}:{TEST_PG_ADMIN_PW}"
        f"@{TEST_PG_HOST}:{TEST_PG_PORT}/postgres"
    )


def run_test_psql(
    db_name: str,
    script_path: pathlib.Path,
    extra_vars: list[str] | None = None,
) -> None:
    assert_isolated_test_target(None if db_name == "postgres" else db_name)
    cmd = [
        "docker",
        "compose",
        "exec",
        "-T",
        TEST_PG_SERVICE,
        "psql",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        TEST_PG_ADMIN_USER,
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


async def create_disposable_test_db() -> dict[str, str]:
    """Create a disposable DB on the isolated postgres_test container."""
    db_name = f"ledgerguard_test_{uuid.uuid4().hex[:12]}"
    assert_isolated_test_target(db_name)

    admin_conn = await asyncpg.connect(admin_dsn())
    try:
        await admin_conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await admin_conn.close()

    run_test_psql(
        "postgres",
        PROJECT_ROOT / "scripts" / "bootstrap_roles.sql",
        ["-v", f"migrator_pw={TEST_MIGRATOR_PW}", "-v", f"app_pw={TEST_APP_PW}"],
    )
    run_test_psql(db_name, PROJECT_ROOT / "scripts" / "bootstrap_schemas.sql")

    return {
        "db_name": db_name,
        "migrator_async_url": (
            f"postgresql+asyncpg://ledgerguard_migrator:{TEST_MIGRATOR_PW}"
            f"@{TEST_PG_HOST}:{TEST_PG_PORT}/{db_name}"
        ),
        "app_async_url": (
            f"postgresql+asyncpg://ledgerguard_app:{TEST_APP_PW}"
            f"@{TEST_PG_HOST}:{TEST_PG_PORT}/{db_name}"
        ),
        "migrator_dsn": (
            f"postgresql://ledgerguard_migrator:{TEST_MIGRATOR_PW}"
            f"@{TEST_PG_HOST}:{TEST_PG_PORT}/{db_name}"
        ),
        "app_dsn": (
            f"postgresql://ledgerguard_app:{TEST_APP_PW}@{TEST_PG_HOST}:{TEST_PG_PORT}/{db_name}"
        ),
    }


async def drop_disposable_test_db(db_name: str) -> None:
    """Drop a disposable DB on the isolated postgres_test container."""
    assert_isolated_test_target(db_name)
    admin_conn = await asyncpg.connect(admin_dsn())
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
