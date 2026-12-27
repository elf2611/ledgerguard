from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest_asyncio
import redis.asyncio as aioredis
from alembic.config import Config
from httpx import ASGITransport, AsyncClient

from alembic import command
from app.core.security.api_keys import generate_api_key, hash_api_key
from app.infrastructure.cache.redis_rate_limiter import RedisTokenBucketRateLimiter
from app.infrastructure.db.session import create_engine_and_sessionmaker
from app.main import app
from tests.integration.db_harness import (
    PROJECT_ROOT,
    create_disposable_test_db,
    drop_disposable_test_db,
    run_test_psql,
)


@pytest_asyncio.fixture(scope="module")
async def m1_2_app() -> AsyncIterator[dict[str, object]]:
    """Provision disposable DB on postgres_test and wire app.state.session_factory."""
    db_info = await create_disposable_test_db()
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_info["migrator_async_url"])
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    engine, session_factory = create_engine_and_sessionmaker(db_info["app_async_url"])
    redis_client = aioredis.Redis.from_url("redis://127.0.0.1:6379/0", decode_responses=False)
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.redis_client = redis_client
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        client=redis_client,
        capacity=100,
        refill_per_sec=50.0,
        key_prefix=f"lg:ratelimit:m1_2:{uuid.uuid4().hex}",
    )

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    admin_a_1 = generate_api_key()
    admin_a_2 = generate_api_key()
    admin_b_1 = generate_api_key()
    admin_a_1_id = uuid.uuid4()
    admin_a_2_id = uuid.uuid4()
    admin_b_1_id = uuid.uuid4()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'Tenant A'), ($2, 'Tenant B')",
            tenant_a,
            tenant_b,
        )
        await mig.execute(
            """
            INSERT INTO ledgerguard.api_keys (id, tenant_id, key_prefix, key_hash, scope)
            VALUES
                ($1, $4, $6, $7, 'admin'),
                ($2, $4, $8, $9, 'admin'),
                ($3, $5, $10, $11, 'admin')
            """,
            admin_a_1_id,
            admin_a_2_id,
            admin_b_1_id,
            tenant_a,
            tenant_b,
            admin_a_1.key_prefix,
            admin_a_1.key_hash,
            admin_a_2.key_prefix,
            admin_a_2.key_hash,
            admin_b_1.key_prefix,
            admin_b_1.key_hash,
        )
    finally:
        await mig.close()

    try:
        yield {
            "db_info": db_info,
            "tenant_a": tenant_a,
            "tenant_b": tenant_b,
            "admin_a_1_id": admin_a_1_id,
            "admin_a_1_raw": admin_a_1.raw_key,
            "admin_a_2_id": admin_a_2_id,
            "admin_a_2_raw": admin_a_2.raw_key,
            "admin_b_1_id": admin_b_1_id,
            "admin_b_1_raw": admin_b_1.raw_key,
        }
    finally:
        await redis_client.aclose()
        await engine.dispose()
        await drop_disposable_test_db(db_info["db_name"])


async def test_api_key_creation_auth_scope_and_cross_tenant_isolation(
    m1_2_app: dict[str, object],
) -> None:
    db_info = m1_2_app["db_info"]
    assert isinstance(db_info, dict)
    tenant_a = m1_2_app["tenant_a"]
    admin_a_1_raw = str(m1_2_app["admin_a_1_raw"])
    admin_b_1_id = m1_2_app["admin_b_1_id"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Missing/malformed/invalid keys return 401
        resp_no_auth = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}
        )
        assert resp_no_auth.status_code == 401

        resp_bad = await client.post(
            "/v1/api-keys",
            headers={"Authorization": "Bearer lg_live_invalid_key_123456789012345"},
            json={"action": "create", "scope": "read_write"},
        )
        assert resp_bad.status_code == 401

        # Admin creates read_write key -> 201 with one-time plaintext
        resp_create = await client.post(
            "/v1/api-keys",
            headers={"Authorization": f"Bearer {admin_a_1_raw}"},
            json={"action": "create", "scope": "read_write", "name": "worker-rw"},
        )
        assert resp_create.status_code == 201
        created_data = resp_create.json()
        assert created_data["tenant_id"] == str(tenant_a)
        assert created_data["scope"] == "read_write"
        rw_raw = created_data["api_key"]
        assert rw_raw.startswith("lg_live_")

        # Verify DB stores only SHA-256 hash, never plaintext
        mig = await asyncpg.connect(db_info["migrator_dsn"])
        try:
            row = await mig.fetchrow(
                "SELECT key_prefix, key_hash FROM ledgerguard.api_keys WHERE id = $1",
                uuid.UUID(created_data["id"]),
            )
            assert row is not None
            assert row["key_hash"] == hash_api_key(rw_raw)
            assert row["key_prefix"] != rw_raw
        finally:
            await mig.close()

        # read_write key is denied 403 on POST /v1/api-keys
        resp_rw_forbidden = await client.post(
            "/v1/api-keys",
            headers={"Authorization": f"Bearer {rw_raw}"},
            json={"action": "create", "scope": "read_write"},
        )
        assert resp_rw_forbidden.status_code == 403

        # Cross-tenant revocation: Tenant A admin cannot revoke Tenant B key -> 404
        resp_cross = await client.post(
            "/v1/api-keys",
            headers={"Authorization": f"Bearer {admin_a_1_raw}"},
            json={"action": "revoke", "key_id": str(admin_b_1_id)},
        )
        assert resp_cross.status_code == 404

        # Revoke read_write key -> 200, then using it returns 401
        resp_revoke_rw = await client.post(
            "/v1/api-keys",
            headers={"Authorization": f"Bearer {admin_a_1_raw}"},
            json={"action": "revoke", "key_id": created_data["id"]},
        )
        assert resp_revoke_rw.status_code == 200
        assert resp_revoke_rw.json()["revoked_at"] is not None

        resp_revoked_use = await client.post(
            "/v1/api-keys",
            headers={"Authorization": f"Bearer {rw_raw}"},
            json={"action": "create", "scope": "read_write"},
        )
        assert resp_revoked_use.status_code == 401


async def test_concurrent_admin_key_revocation_protects_last_admin(
    m1_2_app: dict[str, object],
) -> None:
    """Simultaneous revocation of two active admin keys must leave one active (200 + 409)."""
    admin_a_1_raw = str(m1_2_app["admin_a_1_raw"])
    admin_a_1_id = str(m1_2_app["admin_a_1_id"])
    admin_a_2_raw = str(m1_2_app["admin_a_2_raw"])
    admin_a_2_id = str(m1_2_app["admin_a_2_id"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r1, r2 = await asyncio.gather(
            client.post(
                "/v1/api-keys",
                headers={"Authorization": f"Bearer {admin_a_1_raw}"},
                json={"action": "revoke", "key_id": admin_a_2_id},
            ),
            client.post(
                "/v1/api-keys",
                headers={"Authorization": f"Bearer {admin_a_2_raw}"},
                json={"action": "revoke", "key_id": admin_a_1_id},
            ),
        )
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 409], (
            f"Expected [200, 409], got {(r1.status_code, r2.status_code)}"
        )
