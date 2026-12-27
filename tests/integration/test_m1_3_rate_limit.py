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
from app.core.security.api_keys import generate_api_key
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
async def m1_3_env() -> AsyncIterator[dict[str, object]]:
    """Provision disposable DB and Redis client for M1.3 rate-limiter tests."""
    db_info = await create_disposable_test_db()
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_info["migrator_async_url"])
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    engine, session_factory = create_engine_and_sessionmaker(db_info["app_async_url"])
    redis_client = aioredis.Redis.from_url("redis://127.0.0.1:6379/0", decode_responses=False)

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    admin_a = generate_api_key()
    admin_b = generate_api_key()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) "
            "VALUES ($1, 'RL Tenant A'), ($2, 'RL Tenant B')",
            tenant_a,
            tenant_b,
        )
        await mig.execute(
            """
            INSERT INTO ledgerguard.api_keys (id, tenant_id, key_prefix, key_hash, scope)
            VALUES ($1, $3, $5, $6, 'admin'), ($2, $4, $7, $8, 'admin')
            """,
            uuid.uuid4(),
            uuid.uuid4(),
            tenant_a,
            tenant_b,
            admin_a.key_prefix,
            admin_a.key_hash,
            admin_b.key_prefix,
            admin_b.key_hash,
        )
    finally:
        await mig.close()

    try:
        yield {
            "session_factory": session_factory,
            "redis_client": redis_client,
            "tenant_a": tenant_a,
            "admin_a_raw": admin_a.raw_key,
            "admin_b_raw": admin_b.raw_key,
        }
    finally:
        await redis_client.aclose()
        await engine.dispose()
        await drop_disposable_test_db(db_info["db_name"])


async def test_rate_limit_burst_429_retry_after_and_refill(m1_3_env: dict[str, object]) -> None:
    redis_client = m1_3_env["redis_client"]
    assert isinstance(redis_client, aioredis.Redis)
    app.state.session_factory = m1_3_env["session_factory"]
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        client=redis_client,
        capacity=3,
        refill_per_sec=10.0,
        key_prefix=f"lg:rl:burst:{uuid.uuid4().hex}",
    )

    headers_a = {"Authorization": f"Bearer {m1_3_env['admin_a_raw']}"}
    headers_b = {"Authorization": f"Bearer {m1_3_env['admin_b_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for _ in range(3):
            resp = await client.post(
                "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
            )
            assert resp.status_code == 201

        limited = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
        )
        assert limited.status_code == 429
        assert int(limited.headers["retry-after"]) >= 1

        # Separate tenant maintains an independent token bucket.
        other_tenant = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_b
        )
        assert other_tenant.status_code == 201

        # Wait for >= 1 token refill at 10 tokens/sec.
        await asyncio.sleep(0.15)
        refilled = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
        )
        assert refilled.status_code == 201


async def test_rate_limit_concurrent_workers_atomic(m1_3_env: dict[str, object]) -> None:
    redis_client = m1_3_env["redis_client"]
    assert isinstance(redis_client, aioredis.Redis)
    app.state.session_factory = m1_3_env["session_factory"]
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        client=redis_client,
        capacity=5,
        refill_per_sec=0.001,
        key_prefix=f"lg:rl:conc:{uuid.uuid4().hex}",
    )

    headers_a = {"Authorization": f"Bearer {m1_3_env['admin_a_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = await asyncio.gather(
            *(
                client.post(
                    "/v1/api-keys",
                    json={"action": "create", "scope": "read_write"},
                    headers=headers_a,
                )
                for _ in range(12)
            )
        )

    statuses = [r.status_code for r in responses]
    assert statuses.count(201) == 5
    assert statuses.count(429) == 7


async def test_rate_limit_script_flush_recovers_via_eval(m1_3_env: dict[str, object]) -> None:
    redis_client = m1_3_env["redis_client"]
    assert isinstance(redis_client, aioredis.Redis)
    app.state.session_factory = m1_3_env["session_factory"]
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        client=redis_client,
        capacity=5,
        refill_per_sec=10.0,
        key_prefix=f"lg:rl:flush:{uuid.uuid4().hex}",
    )

    headers_a = {"Authorization": f"Bearer {m1_3_env['admin_a_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
        )
        assert first.status_code == 201

        await redis_client.script_flush()

        second = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
        )
        assert second.status_code == 201


async def test_rate_limit_fail_closed_on_redis_outage(m1_3_env: dict[str, object]) -> None:
    bad_redis = aioredis.Redis.from_url("redis://127.0.0.1:1/0", decode_responses=False)
    app.state.session_factory = m1_3_env["session_factory"]
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        client=bad_redis,
        capacity=5,
        refill_per_sec=10.0,
        timeout_sec=0.2,
        key_prefix=f"lg:rl:down:{uuid.uuid4().hex}",
    )

    headers_a = {"Authorization": f"Bearer {m1_3_env['admin_a_raw']}"}

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
            )
            assert resp.status_code == 503
    finally:
        await bad_redis.aclose()


async def test_rate_limit_key_has_positive_ttl(m1_3_env: dict[str, object]) -> None:
    redis_client = m1_3_env["redis_client"]
    assert isinstance(redis_client, aioredis.Redis)
    prefix = f"lg:rl:ttl:{uuid.uuid4().hex}"
    app.state.session_factory = m1_3_env["session_factory"]
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        client=redis_client,
        capacity=100,
        refill_per_sec=50.0,
        key_prefix=prefix,
    )

    headers_a = {"Authorization": f"Bearer {m1_3_env['admin_a_raw']}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
        )
        assert resp.status_code == 201

    ttl = await redis_client.ttl(f"{prefix}:{m1_3_env['tenant_a']}")
    assert ttl > 0


async def test_rate_limit_uninitialized_state_returns_503(m1_3_env: dict[str, object]) -> None:
    app.state.session_factory = m1_3_env["session_factory"]
    app.state.rate_limiter = None
    headers_a = {"Authorization": f"Bearer {m1_3_env['admin_a_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
        )
        assert resp.status_code == 503


class _SlowRedisClient:
    async def evalsha(self, *_args: object, **_kwargs: object) -> list[int]:
        await asyncio.sleep(0.3)
        return [1, 99, 0]


async def test_rate_limit_timeout_returns_503(m1_3_env: dict[str, object]) -> None:
    app.state.session_factory = m1_3_env["session_factory"]
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        client=_SlowRedisClient(),  # type: ignore[arg-type]
        capacity=5,
        refill_per_sec=10.0,
        timeout_sec=0.05,
        key_prefix=f"lg:rl:timeout:{uuid.uuid4().hex}",
    )
    headers_a = {"Authorization": f"Bearer {m1_3_env['admin_a_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/api-keys", json={"action": "create", "scope": "read_write"}, headers=headers_a
        )
        assert resp.status_code == 503
