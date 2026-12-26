from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config

from alembic import command
from app.core.config import Settings
from app.core.security.api_keys import hash_api_key
from scripts.bootstrap_tenant import bootstrap_local_tenant
from tests.integration.db_harness import (
    PROJECT_ROOT,
    assert_isolated_test_target,
    create_disposable_test_db,
    drop_disposable_test_db,
    run_test_psql,
)


@pytest_asyncio.fixture(scope="module")
async def bootstrap_test_db() -> AsyncIterator[dict[str, str]]:
    """Create disposable DB on postgres_test migrated to head for testing bootstrap."""
    db_info = await create_disposable_test_db()
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_info["migrator_async_url"])
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    try:
        yield db_info
    finally:
        await drop_disposable_test_db(db_info["db_name"])


def test_harness_rejects_non_disposable_db_name() -> None:
    with pytest.raises(RuntimeError, match="non-disposable"):
        assert_isolated_test_target("ledgerguard")


async def test_bootstrap_preflight_rejects_non_local_and_unexpected_db(
    bootstrap_test_db: dict[str, str],
) -> None:
    prod_settings = Settings(
        environment="production",
        migrator_database_url=bootstrap_test_db["migrator_async_url"],
    )
    with pytest.raises(ValueError, match="outside local environment"):
        await bootstrap_local_tenant(prod_settings, expected_db_name=bootstrap_test_db["db_name"])

    remote_settings = Settings(
        environment="local",
        migrator_database_url="postgresql+asyncpg://ledgerguard_migrator:pw@db.example.com:5432/ledgerguard",
    )
    with pytest.raises(ValueError, match="non-local database host"):
        await bootstrap_local_tenant(remote_settings)

    wrong_db_settings = Settings(
        environment="local",
        migrator_database_url=bootstrap_test_db["migrator_async_url"],
    )
    with pytest.raises(ValueError, match="unexpected database"):
        await bootstrap_local_tenant(wrong_db_settings, expected_db_name="ledgerguard")


async def test_bootstrap_tenant_uuid_idempotency_and_no_plaintext_storage(
    bootstrap_test_db: dict[str, str],
) -> None:
    tenant_id = uuid.uuid4()
    other_same_name_tenant = uuid.uuid4()
    mig = await asyncpg.connect(bootstrap_test_db["migrator_dsn"])
    try:
        # Insert another tenant with the same name to prove lookup uses UUID, not name
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'LedgerGuard Local Dev')",
            other_same_name_tenant,
        )

        settings = Settings(
            environment="local",
            migrator_database_url=bootstrap_test_db["migrator_async_url"],
            bootstrap_tenant_id=tenant_id,
            bootstrap_tenant_name="LedgerGuard Local Dev",
        )

        first = await bootstrap_local_tenant(
            settings, expected_db_name=bootstrap_test_db["db_name"]
        )
        assert first.created is True
        assert first.tenant_id == tenant_id
        assert first.raw_api_key is not None
        assert first.raw_api_key.startswith("lg_live_")

        # Stored DB row has SHA-256 hash only, never raw_api_key
        key_row = await mig.fetchrow(
            "SELECT key_prefix, key_hash, scope FROM ledgerguard.api_keys WHERE tenant_id = $1",
            tenant_id,
        )
        assert key_row is not None
        assert key_row["scope"] == "admin"
        assert key_row["key_hash"] == hash_api_key(first.raw_api_key)
        assert key_row["key_prefix"] != first.raw_api_key

        # Second run is idempotent and never redisplays plaintext
        second = await bootstrap_local_tenant(
            settings, expected_db_name=bootstrap_test_db["db_name"]
        )
        assert second.created is False
        assert second.tenant_id == tenant_id
        assert second.raw_api_key is None

        count = await mig.fetchval(
            "SELECT COUNT(*) FROM ledgerguard.api_keys WHERE tenant_id = $1",
            tenant_id,
        )
        assert count == 1

        # Mismatched name for existing BOOTSTRAP_TENANT_ID fails loudly
        bad_name_settings = Settings(
            environment="local",
            migrator_database_url=bootstrap_test_db["migrator_async_url"],
            bootstrap_tenant_id=tenant_id,
            bootstrap_tenant_name="Different Name",
        )
        with pytest.raises(ValueError, match="expected 'Different Name'"):
            await bootstrap_local_tenant(
                bad_name_settings, expected_db_name=bootstrap_test_db["db_name"]
            )
    finally:
        await mig.close()
