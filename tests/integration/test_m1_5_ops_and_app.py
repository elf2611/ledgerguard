from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from alembic import command
from app.api.middleware import OperationalMiddleware
from app.core.config import Settings
from app.core.metrics import OperationalMetrics
from app.infrastructure.cache.redis_rate_limiter import RedisTokenBucketRateLimiter
from app.infrastructure.db.session import create_engine_and_sessionmaker
from app.main import app, create_app
from tests.integration.db_harness import (
    PROJECT_ROOT,
    create_disposable_test_db,
    drop_disposable_test_db,
    run_test_psql,
)


@pytest_asyncio.fixture(scope="module")
async def m1_5_env() -> AsyncIterator[dict[str, object]]:
    """Provision disposable DB and Redis client for M1.5 ops/composition-root tests."""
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
        key_prefix=f"lg:ratelimit:m1_5:{uuid.uuid4().hex}",
    )
    app.state.metrics = OperationalMetrics()

    try:
        yield {
            "db_info": db_info,
            "session_factory": session_factory,
            "redis_client": redis_client,
        }
    finally:
        await redis_client.aclose()
        await engine.dispose()
        await drop_disposable_test_db(db_info["db_name"])


async def test_retired_starter_routes_return_404(m1_5_env: dict[str, object]) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/accounts?name=a&email=a@b.com")).status_code == 404
        assert (await client.get("/accounts/1")).status_code == 404
        assert (await client.get("/test-transfer?balance=100&amount=10")).status_code == 404


async def test_health_readiness_postgres_and_redis_up_and_down(
    m1_5_env: dict[str, object],
) -> None:
    app.state.session_factory = m1_5_env["session_factory"]
    app.state.redis_client = m1_5_env["redis_client"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        healthy = await client.get("/health")
        assert healthy.status_code == 200
        assert healthy.json() == {
            "status": "healthy",
            "application": "LedgerGuard",
            "checks": {"postgres": "ok", "redis": "ok"},
        }

        # Redis down -> 503 without leaking connection strings or secrets
        bad_redis = aioredis.Redis.from_url("redis://127.0.0.1:1/0", decode_responses=False)
        app.state.redis_client = bad_redis
        try:
            redis_down = await client.get("/health")
            assert redis_down.status_code == 503
            body = redis_down.json()
            assert body["status"] == "unhealthy"
            assert body["checks"] == {"postgres": "ok", "redis": "unavailable"}
            assert "127.0.0.1" not in redis_down.text
            assert "postgresql" not in redis_down.text.lower()
        finally:
            await bad_redis.aclose()
            app.state.redis_client = m1_5_env["redis_client"]

        # PostgreSQL unavailable -> 503
        app.state.session_factory = None
        try:
            pg_down = await client.get("/health")
            assert pg_down.status_code == 503
            assert pg_down.json()["checks"] == {"postgres": "unavailable", "redis": "ok"}
        finally:
            app.state.session_factory = m1_5_env["session_factory"]


async def test_metrics_aggregate_and_secret_free(m1_5_env: dict[str, object]) -> None:
    app.state.session_factory = m1_5_env["session_factory"]
    app.state.redis_client = m1_5_env["redis_client"]
    app.state.metrics = OperationalMetrics()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.get("/health")
        await client.post(
            "/v1/accounts",
            json={"name": "X", "currency": "USD", "normal_side": "CREDIT"},
            headers={"Authorization": "Bearer lg_live_invalid_secret_token"},
        )
        metrics_resp = await client.get("/metrics")

    assert metrics_resp.status_code == 200
    assert metrics_resp.headers["content-type"].startswith("text/plain")
    text_body = metrics_resp.text
    assert "ledgerguard_requests_total 2" in text_body
    assert "ledgerguard_auth_failures_total 1" in text_body
    assert "ledgerguard_rate_limited_total 0" in text_body
    assert "ledgerguard_payload_too_large_total 0" in text_body
    assert "ledgerguard_server_errors_total 0" in text_body
    assert "tenant_id" not in text_body
    assert "lg_live_" not in text_body
    assert "{" not in text_body


async def test_max_body_size_1mib_content_length_and_chunked(
    m1_5_env: dict[str, object],
) -> None:
    app.state.session_factory = m1_5_env["session_factory"]
    app.state.redis_client = m1_5_env["redis_client"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Exactly 1,048,576 bytes is allowed past the body-size guard (fails auth with 401, not 413)
        exact_limit = await client.post("/v1/accounts", content=b"x" * 1_048_576)
        assert exact_limit.status_code == 401

        # 1,048,577 bytes with Content-Length -> 413
        over_cl = await client.post("/v1/accounts", content=b"x" * 1_048_577)
        assert over_cl.status_code == 413

        # Chunked/streamed request without Content-Length exceeding 1,048,576 bytes -> 413
        async def chunked_over_limit() -> AsyncIterator[bytes]:
            yield b"a" * 600_000
            yield b"b" * 448_577

        over_chunked = await client.post("/v1/accounts", content=chunked_over_limit())
        assert over_chunked.status_code == 413


async def test_lifespan_creates_and_closes_resources(m1_5_env: dict[str, object]) -> None:
    db_info = m1_5_env["db_info"]
    assert isinstance(db_info, dict)
    app_url = str(db_info["app_async_url"])
    mig_url = str(db_info["migrator_async_url"])
    test_settings = Settings(
        database_url=app_url,
        migrator_database_url=mig_url,
        redis_url="redis://127.0.0.1:6379/0",
    )
    isolated_app = create_app(settings=test_settings)

    async with isolated_app.router.lifespan_context(isolated_app):
        assert isolated_app.state.db_engine is not None
        assert isolated_app.state.session_factory is not None
        assert isolated_app.state.redis_client is not None
        assert isolated_app.state.rate_limiter is not None
        async with AsyncClient(
            transport=ASGITransport(app=isolated_app), base_url="http://test"
        ) as client:
            resp = await client.get("/health")
            assert resp.status_code == 200

    # After lifespan exit, Redis connections are disconnected and DB pool has 0 checked out.
    assert all(
        not conn.is_connected
        for conn in isolated_app.state.redis_client.connection_pool._available_connections
    )
    assert isolated_app.state.db_engine.pool.checkedout() == 0


async def test_lifespan_partial_startup_failure_disposes_engine(
    m1_5_env: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_info = m1_5_env["db_info"]
    assert isinstance(db_info, dict)
    test_settings = Settings(
        database_url=str(db_info["app_async_url"]),
        migrator_database_url=str(db_info["migrator_async_url"]),
        redis_url="redis://127.0.0.1:6379/0",
    )

    real_engine, real_factory = create_engine_and_sessionmaker(test_settings.database_url)
    dispose_called = False
    original_dispose = AsyncEngine.dispose

    async def tracked_dispose(self: AsyncEngine, close: bool = True) -> None:
        nonlocal dispose_called
        if self is real_engine:
            dispose_called = True
        await original_dispose(self, close=close)

    monkeypatch.setattr(AsyncEngine, "dispose", tracked_dispose)
    monkeypatch.setattr(
        "app.main.create_engine_and_sessionmaker",
        lambda _url: (real_engine, real_factory),
    )

    def fail_redis(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("Simulated Redis initialization failure")

    monkeypatch.setattr("app.main.Redis.from_url", fail_redis)

    isolated_app = create_app(settings=test_settings)
    with pytest.raises(RuntimeError, match="Simulated Redis initialization failure"):
        async with isolated_app.router.lifespan_context(isolated_app):
            pass

    assert dispose_called is True


async def test_middleware_handles_client_disconnect_during_stream() -> None:
    messages: list[dict[str, Any]] = [
        {"type": "http.request", "body": b"partial-chunk", "more_body": True},
        {"type": "http.disconnect"},
    ]
    observed_types: list[str] = []

    async def downstream_app(
        _scope: dict[str, Any],
        receive: Any,
        send: Any,
    ) -> None:
        while True:
            msg = await receive()
            observed_types.append(str(msg["type"]))
            if msg["type"] == "http.disconnect":
                break
        await send({"type": "http.response.start", "status": 499, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    sent_events: list[dict[str, Any]] = []

    async def fake_receive() -> dict[str, Any]:
        return messages.pop(0)

    async def fake_send(message: dict[str, Any]) -> None:
        sent_events.append(message)

    middleware = OperationalMiddleware(downstream_app, max_bytes=1_048_576)  # type: ignore[arg-type]
    await middleware(
        {"type": "http", "headers": [], "app": None},
        fake_receive,
        fake_send,  # type: ignore[arg-type]
    )
    assert observed_types == ["http.request", "http.disconnect"]
    assert sent_events[0]["status"] == 499
