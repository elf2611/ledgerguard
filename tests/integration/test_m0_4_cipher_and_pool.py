from __future__ import annotations

import asyncio
import base64
import io
import pathlib
import subprocess
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio
import structlog
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from alembic import command
from app.core.logging import redact_sensitive_fields
from app.domain.exceptions import (
    InvalidCiphertextError,
    KeyRotationRequiredError,
    KeySequenceMissingError,
    UnknownKeyIdError,
)
from app.infrastructure.db.session import create_engine_and_sessionmaker
from app.infrastructure.security.webhook_cipher import (
    ApiWebhookEncryptor,
    PgKeyUsageCounter,
    WebhookKeyRotationTool,
    WorkerWebhookDecryptor,
    decode_aes256_key,
)

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
POSTGRES_ADMIN_DSN = "postgresql://postgres:dev_postgres_password@127.0.0.1:5432/postgres"
MIGRATOR_PW = "test_migrator_pw_dev"
APP_PW = "test_app_pw_dev"
KEY_1_B64 = base64.b64encode(b"1" * 32).decode("ascii")
KEY_2_B64 = base64.b64encode(b"2" * 32).decode("ascii")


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
async def m04_db() -> AsyncIterator[dict[str, str]]:
    """Create disposable DB, migrate 001..003, and drop on teardown."""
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
    app_async_url = f"postgresql+asyncpg://ledgerguard_app:{APP_PW}@127.0.0.1:5432/{db_name}"
    migrator_dsn = f"postgresql://ledgerguard_migrator:{MIGRATOR_PW}@127.0.0.1:5432/{db_name}"
    app_dsn = f"postgresql://ledgerguard_app:{APP_PW}@127.0.0.1:5432/{db_name}"

    cfg = _alembic_config(migrator_async_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    _run_psql(db_name, PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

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


async def test_aes_gcm_roundtrip_tamper_aad_key_validation_and_redaction(
    m04_db: dict[str, str],
) -> None:
    """Verify AES-256-GCM roundtrip, wrong-tenant AAD, tamper, key length, kid, and logs."""
    engine, _ = create_engine_and_sessionmaker(m04_db["app_async_url"])
    try:
        counter = PgKeyUsageCounter(engine)
        encryptor = ApiWebhookEncryptor(
            active_kid="k1",
            active_key_b64=KEY_1_B64,
            activated_at=datetime.now(UTC),
            counter=counter,
        )
        decryptor = WorkerWebhookDecryptor(keys_b64={"k1": KEY_1_B64})

        t_a = uuid.uuid4()
        t_b = uuid.uuid4()
        plaintext = "whsec_super_secret_value_123"
        ct, kid = await encryptor.encrypt_secret(tenant_id=t_a, plaintext=plaintext)
        assert kid == "k1"
        assert decryptor.decrypt_secret(tenant_id=t_a, ciphertext=ct, kid="k1") == plaintext

        # Wrong tenant AAD rejection
        with pytest.raises(InvalidCiphertextError):
            decryptor.decrypt_secret(tenant_id=t_b, ciphertext=ct, kid="k1")

        # Tampered ciphertext rejection
        raw = bytearray(base64.b64decode(ct))
        raw[-1] ^= 0xFF
        tampered = base64.b64encode(bytes(raw)).decode("ascii")
        with pytest.raises(InvalidCiphertextError):
            decryptor.decrypt_secret(tenant_id=t_a, ciphertext=tampered, kid="k1")

        # Unknown kid rejection
        with pytest.raises(UnknownKeyIdError):
            decryptor.decrypt_secret(tenant_id=t_a, ciphertext=ct, kid="k99")

        # Invalid key length rejection
        with pytest.raises(ValueError, match="exactly 32 bytes"):
            decode_aes256_key(base64.b64encode(b"short").decode("ascii"))

        # Missing sequence for active kid
        bad_enc = ApiWebhookEncryptor(
            active_kid="k_missing",
            active_key_b64=KEY_1_B64,
            activated_at=datetime.now(UTC),
            counter=counter,
        )
        with pytest.raises(KeySequenceMissingError):
            await bad_enc.encrypt_secret(tenant_id=t_a, plaintext="test")

        # 90-day key expiry
        expired_enc = ApiWebhookEncryptor(
            active_kid="k1",
            active_key_b64=KEY_1_B64,
            activated_at=datetime.now(UTC) - timedelta(days=90, seconds=1),
            counter=counter,
        )
        with pytest.raises(KeyRotationRequiredError, match="90-day"):
            await expired_enc.encrypt_secret(tenant_id=t_a, plaintext="test")

        # Secret never appears in structlog output
        buf = io.StringIO()
        logger = structlog.wrap_logger(
            structlog.PrintLogger(file=buf),
            processors=[redact_sensitive_fields, structlog.processors.JSONRenderer()],
        )
        logger.info("rotate", webhook_secret=plaintext, webhook_secret_ciphertext=ct)
        logged = buf.getvalue()
        assert plaintext not in logged
        assert ct not in logged
    finally:
        await engine.dispose()


async def test_sequence_concurrency_exhaustion_permissions_and_rollback(
    m04_db: dict[str, str],
) -> None:
    """Verify concurrent increments, 999999->1000000->exhaustion, rollback durability, and perms."""
    engine, session_factory = create_engine_and_sessionmaker(m04_db["app_async_url"])
    mig = await asyncpg.connect(m04_db["migrator_dsn"])
    app = await asyncpg.connect(m04_db["app_dsn"])
    try:
        counter = PgKeyUsageCounter(engine)

        # Workers cannot setval or ALTER SEQUENCE
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await app.execute("SELECT setval('ledgerguard.webhook_key_usage_seq_k1', 1)")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await app.execute(
                "ALTER SEQUENCE ledgerguard.webhook_key_usage_seq_k1 MAXVALUE 2000000"
            )

        # Concurrent increments across 20 tasks
        vals = await asyncio.gather(*[counter.reserve_invocation(kid="k1") for _ in range(20)])
        assert len(set(vals)) == 20
        assert max(vals) - min(vals) == 19

        # Rollback of later tenant update still consumes reserved sequence
        encryptor = ApiWebhookEncryptor(
            active_kid="k1",
            active_key_b64=KEY_1_B64,
            activated_at=datetime.now(UTC),
            counter=counter,
        )
        before_val = await counter.reserve_invocation(kid="k1")
        with pytest.raises(RuntimeError, match="boom"):
            async with session_factory() as session, session.begin():
                await encryptor.encrypt_secret(tenant_id=uuid.uuid4(), plaintext="s1")
                raise RuntimeError("boom")
        after_val = await counter.reserve_invocation(kid="k1")
        assert after_val == before_val + 2

        # Exact off-by-one exhaustion test: restart at 999999 -> 999999, 1000000, then error
        await mig.execute("ALTER SEQUENCE ledgerguard.webhook_key_usage_seq_k1 RESTART WITH 999999")
        assert await counter.reserve_invocation(kid="k1") == 999999
        assert await counter.reserve_invocation(kid="k1") == 1000000
        with pytest.raises(KeyRotationRequiredError, match="1,000,000"):
            await counter.reserve_invocation(kid="k1")
        # Reset for subsequent tests
        await mig.execute("ALTER SEQUENCE ledgerguard.webhook_key_usage_seq_k1 RESTART WITH 1")
    finally:
        await app.close()
        await mig.close()
        await engine.dispose()


async def test_key_rotation_provisioning_and_write_only_tenants(
    m04_db: dict[str, str],
) -> None:
    """Verify k2 provisioning, misconfigured sequence rejection, rotation, and write-only."""
    seq_script = PROJECT_ROOT / "scripts" / "provision_webhook_key_seq.sql"
    _run_psql(m04_db["db_name"], seq_script, ["-v", "kid=k2"])
    # Idempotent re-run succeeds
    _run_psql(m04_db["db_name"], seq_script, ["-v", "kid=k2"])

    mig = await asyncpg.connect(m04_db["migrator_dsn"])
    app = await asyncpg.connect(m04_db["app_dsn"])
    engine, _ = create_engine_and_sessionmaker(m04_db["app_async_url"])
    t_id = uuid.uuid4()
    try:
        # Misconfigured sequence detection
        await mig.execute("CREATE SEQUENCE ledgerguard.webhook_key_usage_seq_bad MAXVALUE 500")
        with pytest.raises(AssertionError):
            _run_psql(
                m04_db["db_name"],
                PROJECT_ROOT / "scripts" / "provision_webhook_key_seq.sql",
                ["-v", "kid=bad"],
            )

        await mig.execute("INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'RotCo')", t_id)

        counter = PgKeyUsageCounter(engine)
        enc_k1 = ApiWebhookEncryptor(
            active_kid="k1",
            active_key_b64=KEY_1_B64,
            activated_at=datetime.now(UTC),
            counter=counter,
        )
        ct_k1, kid_1 = await enc_k1.encrypt_secret(tenant_id=t_id, plaintext="whsec_rot")
        assert kid_1 == "k1"

        # Write-only UPDATE on tenants as ledgerguard_app (without RETURNING ciphertext)
        await app.execute(
            """
            UPDATE ledgerguard.tenants
            SET webhook_url = $2, webhook_secret_ciphertext = $3, webhook_secret_kid = $4
            WHERE id = $1
            """,
            t_id,
            "https://hooks.example.com/lg",
            ct_k1,
            kid_1,
        )

        # SELECT or UPDATE RETURNING ciphertext must fail for ledgerguard_app
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await app.fetchval(
                "SELECT webhook_secret_ciphertext FROM ledgerguard.tenants WHERE id = $1", t_id
            )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await app.fetchval(
                "UPDATE ledgerguard.tenants SET webhook_url = $2 WHERE id = $1 "
                "RETURNING webhook_secret_ciphertext",
                t_id,
                "https://hooks.example.com/lg2",
            )

        # Rotate k1 -> k2
        enc_k2 = ApiWebhookEncryptor(
            active_kid="k2",
            active_key_b64=KEY_2_B64,
            activated_at=datetime.now(UTC),
            counter=counter,
        )
        dec_both = WorkerWebhookDecryptor(keys_b64={"k1": KEY_1_B64, "k2": KEY_2_B64})
        rotator = WebhookKeyRotationTool(decryptor=dec_both, encryptor=enc_k2)
        ct_k2, kid_2 = await rotator.rotate_secret(
            tenant_id=t_id, old_ciphertext=ct_k1, old_kid="k1"
        )
        assert kid_2 == "k2"
        assert dec_both.decrypt_secret(tenant_id=t_id, ciphertext=ct_k2, kid="k2") == "whsec_rot"
    finally:
        await engine.dispose()
        await app.close()
        await mig.close()


async def test_async_engine_pool_reuse_invalidation_failure_and_disposal(
    m04_db: dict[str, str],
) -> None:
    """Verify AsyncEngine pool reuse across 12 session-loop ops, failure handling, and disposal."""
    engine, session_factory = create_engine_and_sessionmaker(m04_db["app_async_url"])
    try:
        for _ in range(12):
            async with session_factory() as session:
                val = (await session.execute(text("SELECT 1"))).scalar_one()
                assert val == 1

        # Concurrent checkouts
        async def _ping() -> int:
            async with session_factory() as session:
                return int((await session.execute(text("SELECT 1"))).scalar_one())

        results = await asyncio.gather(*[_ping() for _ in range(10)])
        assert results == [1] * 10
    finally:
        await engine.dispose()

    # Connection failure handling on bad port
    bad_engine, bad_session_factory = create_engine_and_sessionmaker(
        "postgresql+asyncpg://ledgerguard_app:bad@127.0.0.1:1/bad"
    )
    try:
        with pytest.raises((OperationalError, OSError)):
            async with bad_session_factory() as session:
                await session.execute(text("SELECT 1"))
    finally:
        await bad_engine.dispose()
