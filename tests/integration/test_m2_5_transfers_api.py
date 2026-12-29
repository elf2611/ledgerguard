from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from alembic.config import Config
from httpx import ASGITransport, AsyncClient

from alembic import command
from app.application.ports import UnitOfWorkPort
from app.core.metrics import OperationalMetrics
from app.core.security.api_keys import generate_api_key
from app.domain.entities import MAX_BIGINT_MINOR, NormalSide
from app.domain.exceptions import TransientConcurrencyError
from app.infrastructure.cache.redis_rate_limiter import RedisTokenBucketRateLimiter
from app.infrastructure.db.session import create_engine_and_sessionmaker
from app.infrastructure.db.uow import SqlAlchemyUnitOfWork
from app.main import app
from tests.integration.db_harness import (
    PROJECT_ROOT,
    create_disposable_test_db,
    drop_disposable_test_db,
    run_test_psql,
)


def _alembic_cfg(migrator_async_url: str) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", migrator_async_url)
    return cfg


@pytest_asyncio.fixture(scope="module")
async def m2_5_env() -> AsyncIterator[dict[str, object]]:
    """Provision disposable PG 16 + Redis 7 environment wired into app.main:app."""
    db_info = await create_disposable_test_db()
    cfg = _alembic_cfg(db_info["migrator_async_url"])

    # Verify 003 -> 004 -> 003 -> 004 migration cycle cleanly before running HTTP tests.
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
    await asyncio.to_thread(command.upgrade, cfg, "003_webhook_key_usage_seq")
    await asyncio.to_thread(command.upgrade, cfg, "004_ext_ref_and_lock_fn")
    await asyncio.to_thread(command.downgrade, cfg, "003_webhook_key_usage_seq")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_revoke_handoff.sql")

    engine, session_factory = create_engine_and_sessionmaker(db_info["app_async_url"])
    redis_client = aioredis.Redis.from_url("redis://127.0.0.1:6379/0", decode_responses=False)

    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.redis_client = redis_client
    app.state.uow_factory_override = None
    app.state.metrics = OperationalMetrics()
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        client=redis_client,
        capacity=500,
        refill_per_sec=200.0,
        key_prefix=f"lg:ratelimit:m2_5:{uuid.uuid4().hex}",
    )

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    rw_a = generate_api_key()
    admin_a = generate_api_key()
    rw_b = generate_api_key()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'API A'), ($2, 'API B')",
            tenant_a,
            tenant_b,
        )
        await mig.execute(
            """
            INSERT INTO ledgerguard.api_keys (id, tenant_id, key_prefix, key_hash, scope)
            VALUES
                ($1, $4, $6, $7, 'read_write'),
                ($2, $4, $8, $9, 'admin'),
                ($3, $5, $10, $11, 'read_write')
            """,
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
            tenant_a,
            tenant_b,
            rw_a.key_prefix,
            rw_a.key_hash,
            admin_a.key_prefix,
            admin_a.key_hash,
            rw_b.key_prefix,
            rw_b.key_hash,
        )
    finally:
        await mig.close()

    try:
        yield {
            "db_info": db_info,
            "session_factory": session_factory,
            "redis_client": redis_client,
            "tenant_a": tenant_a,
            "tenant_b": tenant_b,
            "rw_a": rw_a.raw_key,
            "admin_a": admin_a.raw_key,
            "rw_b": rw_b.raw_key,
        }
    finally:
        app.state.uow_factory_override = None
        await redis_client.aclose()
        await engine.dispose()
        await drop_disposable_test_db(db_info["db_name"])


async def _seed_account(
    migrator_dsn: str,
    *,
    tenant_id: uuid.UUID,
    currency: str = "INR",
    normal_side: NormalSide = "CREDIT",
    balance_minor: int = 0,
    held_minor: int = 0,
    allow_overdraft: bool = False,
) -> uuid.UUID:
    acc_id = uuid.uuid4()
    conn = await asyncpg.connect(migrator_dsn)
    try:
        await conn.execute(
            """
            INSERT INTO ledgerguard.accounts
                (id, tenant_id, currency, normal_side, name,
                 balance_minor, held_minor, allow_overdraft)
            VALUES ($1, $2, $3, $4, 'Test Acc', $5, $6, $7)
            """,
            acc_id,
            tenant_id,
            currency,
            normal_side,
            balance_minor,
            held_minor,
            allow_overdraft,
        )
    finally:
        await conn.close()
    return acc_id


def _db_info(env: dict[str, object]) -> dict[str, str]:
    val = env["db_info"]
    assert isinstance(val, dict)
    return val


def _tid(env: dict[str, object], key: str) -> uuid.UUID:
    val = env[key]
    assert isinstance(val, uuid.UUID)
    return val


def _sf(env: dict[str, object]) -> object:
    return env["session_factory"]


async def test_transfers_api_happy_paths_statement_reconciliation_and_metrics(
    m2_5_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_5_env)
    tenant_a = _tid(m2_5_env, "tenant_a")
    headers_rw = {"Authorization": f"Bearer {m2_5_env['rw_a']}"}
    headers_admin = {"Authorization": f"Bearer {m2_5_env['admin_a']}"}

    treasury = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0, allow_overdraft=True
    )
    c1 = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)
    c2 = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)
    d1 = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, normal_side="DEBIT", balance_minor=20_000
    )
    d2 = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, normal_side="DEBIT", balance_minor=0
    )

    metrics_before = app.state.metrics.transfers_total

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Fund c1 from overdraft treasury via real double-entry transfer so /statement reconciles.
        r_fund = await client.post(
            "/v1/transfers",
            headers={**headers_rw, "Idempotency-Key": f"http-fund-{uuid.uuid4()}"},
            json={
                "from_account_id": str(treasury),
                "to_account_id": str(c1),
                "amount_minor": 50_000,
                "currency": "INR",
                "reference": "fund-c1",
            },
        )
        assert r_fund.status_code == 201

        # 1. CREDIT -> CREDIT (read_write scope)
        key_c = f"http-c2c-{uuid.uuid4()}"
        r1 = await client.post(
            "/v1/transfers",
            headers={**headers_rw, "Idempotency-Key": key_c},
            json={
                "from_account_id": str(c1),
                "to_account_id": str(c2),
                "amount_minor": 15_000,
                "currency": "INR",
                "reference": "  inv-c2c-1  ",
            },
        )
        assert r1.status_code == 201
        body1 = r1.json()
        assert body1["status"] == "POSTED"
        uuid.UUID(body1["journal_entry_id"])

        # 2. Exact idempotent replay (returns identical 201 + body, does not double-count metric)
        r1_replay = await client.post(
            "/v1/transfers",
            headers={**headers_rw, "Idempotency-Key": key_c},
            json={
                "from_account_id": str(c1),
                "to_account_id": str(c2),
                "amount_minor": 15_000,
                "currency": "INR",
                "reference": "inv-c2c-1",
            },
        )
        assert r1_replay.status_code == 201
        assert r1_replay.json() == body1

        # 3. Same key + different payload -> 409 IDEMPOTENCY_CONFLICT
        r1_conflict = await client.post(
            "/v1/transfers",
            headers={**headers_rw, "Idempotency-Key": key_c},
            json={
                "from_account_id": str(c1),
                "to_account_id": str(c2),
                "amount_minor": 15_001,
                "currency": "INR",
                "reference": "inv-c2c-1",
            },
        )
        assert r1_conflict.status_code == 409
        assert r1_conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

        # 4. DEBIT -> DEBIT (admin scope)
        r2 = await client.post(
            "/v1/transfers",
            headers={**headers_admin, "Idempotency-Key": f"http-d2d-{uuid.uuid4()}"},
            json={
                "from_account_id": str(d1),
                "to_account_id": str(d2),
                "amount_minor": 5_000,
                "currency": "INR",
                "reference": "inv-d2d-1",
            },
        )
        assert r2.status_code == 201
        assert r2.json()["status"] == "POSTED"

        # 5. Statement reconciliation confirms exact balances
        stmt = await client.get(f"/v1/accounts/{c1}/statement", headers=headers_rw)
        assert stmt.status_code == 200
        stmt_data = stmt.json()
        assert stmt_data["account"]["balance_minor"] == 35_000
        assert stmt_data["computed_balance_minor"] == 35_000
        assert stmt_data["reconciled"] is True

        # 6. Metrics expose aggregate counters without high-cardinality labels
        metrics_resp = await client.get("/metrics")
        assert metrics_resp.status_code == 200
        metrics_text = metrics_resp.text
        assert f"ledgerguard_transfers_total {metrics_before + 3}" in metrics_text
        assert "ledgerguard_db_retries_total " in metrics_text
        assert str(tenant_a) not in metrics_text
        assert str(c1) not in metrics_text
        assert key_c not in metrics_text


async def test_transfers_api_validation_auth_isolation_held_and_overdraft(
    m2_5_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_5_env)
    tenant_a = _tid(m2_5_env, "tenant_a")
    tenant_b = _tid(m2_5_env, "tenant_b")
    headers_a = {"Authorization": f"Bearer {m2_5_env['rw_a']}"}

    c_held = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=1_000, held_minor=600
    )
    c_od = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0, allow_overdraft=True
    )
    d_acc = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, normal_side="DEBIT", balance_minor=5_000
    )
    usd_acc = await _seed_account(
        db_info["migrator_dsn"], tenant_id=tenant_a, currency="USD", balance_minor=5_000
    )
    b_acc = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_b, balance_minor=5_000)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 401 Invalid API key
        r_401 = await client.post(
            "/v1/transfers",
            headers={"Authorization": "Bearer lg_live_invalid", "Idempotency-Key": "k-401"},
            json={
                "from_account_id": str(c_held),
                "to_account_id": str(c_od),
                "amount_minor": 100,
                "currency": "INR",
                "reference": "r",
            },
        )
        assert r_401.status_code == 401

        # 422 Missing or blank Idempotency-Key
        r_no_key = await client.post(
            "/v1/transfers",
            headers=headers_a,
            json={
                "from_account_id": str(c_held),
                "to_account_id": str(c_od),
                "amount_minor": 100,
                "currency": "INR",
                "reference": "r",
            },
        )
        assert r_no_key.status_code == 422

        # 422 Float, <= 0, > BIGINT max, extra field (tenant_id)
        for bad_body in (
            {
                "from_account_id": str(c_held),
                "to_account_id": str(c_od),
                "amount_minor": 10.5,
                "currency": "INR",
                "reference": "r",
            },
            {
                "from_account_id": str(c_held),
                "to_account_id": str(c_od),
                "amount_minor": 0,
                "currency": "INR",
                "reference": "r",
            },
            {
                "from_account_id": str(c_held),
                "to_account_id": str(c_od),
                "amount_minor": MAX_BIGINT_MINOR + 1,
                "currency": "INR",
                "reference": "r",
            },
            {
                "from_account_id": str(c_held),
                "to_account_id": str(c_od),
                "amount_minor": 100,
                "currency": "INR",
                "reference": "r",
                "tenant_id": str(tenant_b),
            },
        ):
            r_bad = await client.post(
                "/v1/transfers",
                headers={**headers_a, "Idempotency-Key": f"bad-{uuid.uuid4()}"},
                json=bad_body,
            )
            assert r_bad.status_code == 422

        # 422 Same account
        r_same = await client.post(
            "/v1/transfers",
            headers={**headers_a, "Idempotency-Key": f"same-{uuid.uuid4()}"},
            json={
                "from_account_id": str(c_held),
                "to_account_id": str(c_held),
                "amount_minor": 100,
                "currency": "INR",
                "reference": "r",
            },
        )
        assert r_same.status_code == 422
        assert r_same.json()["error"]["code"] == "SAME_ACCOUNT_TRANSFER"

        # 404 Cross-tenant account
        r_xt = await client.post(
            "/v1/transfers",
            headers={**headers_a, "Idempotency-Key": f"xt-{uuid.uuid4()}"},
            json={
                "from_account_id": str(c_held),
                "to_account_id": str(b_acc),
                "amount_minor": 100,
                "currency": "INR",
                "reference": "r",
            },
        )
        assert r_xt.status_code == 404

        # 422 Currency mismatch
        r_cur = await client.post(
            "/v1/transfers",
            headers={**headers_a, "Idempotency-Key": f"cur-{uuid.uuid4()}"},
            json={
                "from_account_id": str(c_held),
                "to_account_id": str(usd_acc),
                "amount_minor": 100,
                "currency": "INR",
                "reference": "r",
            },
        )
        assert r_cur.status_code == 422
        assert r_cur.json()["error"]["code"] == "CURRENCY_MISMATCH"

        # 422 Mixed normal_side
        r_mix = await client.post(
            "/v1/transfers",
            headers={**headers_a, "Idempotency-Key": f"mix-{uuid.uuid4()}"},
            json={
                "from_account_id": str(c_held),
                "to_account_id": str(d_acc),
                "amount_minor": 100,
                "currency": "INR",
                "reference": "r",
            },
        )
        assert r_mix.status_code == 422
        assert r_mix.json()["error"]["code"] == "INCOMPATIBLE_NORMAL_SIDE"

        # 422 Insufficient available balance due to held_minor (401 > 1000 - 600)
        r_insuff = await client.post(
            "/v1/transfers",
            headers={**headers_a, "Idempotency-Key": f"insuff-{uuid.uuid4()}"},
            json={
                "from_account_id": str(c_held),
                "to_account_id": str(c_od),
                "amount_minor": 401,
                "currency": "INR",
                "reference": "r",
            },
        )
        assert r_insuff.status_code == 422
        assert r_insuff.json()["error"]["code"] == "INSUFFICIENT_FUNDS"

        # 201 Overdraft-enabled source succeeds
        r_od = await client.post(
            "/v1/transfers",
            headers={**headers_a, "Idempotency-Key": f"od-{uuid.uuid4()}"},
            json={
                "from_account_id": str(c_od),
                "to_account_id": str(c_held),
                "amount_minor": 2_000,
                "currency": "INR",
                "reference": "od-ok",
            },
        )
        assert r_od.status_code == 201


async def test_transfers_api_concurrent_duplicate_in_progress_409_retry_after(
    m2_5_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_5_env)
    tenant_a = _tid(m2_5_env, "tenant_a")
    headers_a = {"Authorization": f"Bearer {m2_5_env['rw_a']}"}
    sf = _sf(m2_5_env)

    src = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=10_000)
    dst = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)

    idem_key = f"conc-inprog-{uuid.uuid4()}"
    tx1_acquired = asyncio.Event()
    tx2_finished = asyncio.Event()
    call_count = 0

    class _SlowFirstTransferUoW(SqlAlchemyUnitOfWork):
        async def commit(self) -> None:
            tx1_acquired.set()
            await tx2_finished.wait()
            await super().commit()

    def uow_override() -> UnitOfWorkPort:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _SlowFirstTransferUoW(sf)  # type: ignore[arg-type]
        return SqlAlchemyUnitOfWork(sf)  # type: ignore[arg-type]

    app.state.uow_factory_override = uow_override
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            payload = {
                "from_account_id": str(src),
                "to_account_id": str(dst),
                "amount_minor": 1_000,
                "currency": "INR",
                "reference": "dup-ref",
            }

            async def req1() -> tuple[int, dict[str, object]]:
                resp = await client.post(
                    "/v1/transfers",
                    headers={**headers_a, "Idempotency-Key": idem_key},
                    json=payload,
                )
                return resp.status_code, resp.json()

            async def req2() -> tuple[int, dict[str, object], str | None]:
                await tx1_acquired.wait()
                try:
                    resp = await client.post(
                        "/v1/transfers",
                        headers={**headers_a, "Idempotency-Key": idem_key},
                        json=payload,
                    )
                    return resp.status_code, resp.json(), resp.headers.get("Retry-After")
                finally:
                    tx2_finished.set()

            (s1, b1), (s2, b2, retry_after) = await asyncio.gather(req1(), req2())
            assert s1 == 201
            assert s2 == 409
            assert b2["error"]["code"] == "IDEMPOTENCY_IN_PROGRESS"  # type: ignore[index]
            assert retry_after == "1"

            # After TX1 commits, retrying replays exact 201 response.
            app.state.uow_factory_override = None
            r3 = await client.post(
                "/v1/transfers",
                headers={**headers_a, "Idempotency-Key": idem_key},
                json=payload,
            )
            assert r3.status_code == 201
            assert r3.json() == b1
    finally:
        app.state.uow_factory_override = None


async def test_transfers_api_concurrent_opposite_and_balance_contention(
    m2_5_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_5_env)
    tenant_a = _tid(m2_5_env, "tenant_a")
    headers_a = {"Authorization": f"Bearer {m2_5_env['rw_a']}"}

    acc_a = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=10_000)
    acc_b = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=10_000)
    hot_src = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=1_000)
    hot_dst = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 12 opposite-direction concurrent HTTP transfers
        opp_tasks = []
        for i in range(6):
            opp_tasks.append(
                client.post(
                    "/v1/transfers",
                    headers={**headers_a, "Idempotency-Key": f"http-ab-{i}-{uuid.uuid4()}"},
                    json={
                        "from_account_id": str(acc_a),
                        "to_account_id": str(acc_b),
                        "amount_minor": 100,
                        "currency": "INR",
                        "reference": f"ab-{i}",
                    },
                )
            )
            opp_tasks.append(
                client.post(
                    "/v1/transfers",
                    headers={**headers_a, "Idempotency-Key": f"http-ba-{i}-{uuid.uuid4()}"},
                    json={
                        "from_account_id": str(acc_b),
                        "to_account_id": str(acc_a),
                        "amount_minor": 100,
                        "currency": "INR",
                        "reference": f"ba-{i}",
                    },
                )
            )
        opp_resps = await asyncio.gather(*opp_tasks)
        assert all(r.status_code == 201 for r in opp_resps)

        # 8 concurrent HTTP transfers of 400 from 1,000 balance -> 2 x 201, 6 x 422
        hot_resps = await asyncio.gather(
            *[
                client.post(
                    "/v1/transfers",
                    headers={**headers_a, "Idempotency-Key": f"http-hot-{i}-{uuid.uuid4()}"},
                    json={
                        "from_account_id": str(hot_src),
                        "to_account_id": str(hot_dst),
                        "amount_minor": 400,
                        "currency": "INR",
                        "reference": f"hot-{i}",
                    },
                )
                for i in range(8)
            ]
        )
        codes = [r.status_code for r in hot_resps]
        assert codes.count(201) == 2
        assert codes.count(422) == 6


@pytest.mark.parametrize("sqlstate", ["40P01", "40001"])
async def test_transfers_api_retries_and_exhaustion_503_and_crash_rollback(
    m2_5_env: dict[str, object],
    sqlstate: str,
) -> None:
    db_info = _db_info(m2_5_env)
    tenant_a = _tid(m2_5_env, "tenant_a")
    headers_a = {"Authorization": f"Bearer {m2_5_env['rw_a']}"}
    sf = _sf(m2_5_env)

    src = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=10_000)
    dst = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)

    # 1. Fail once on commit with 40P01/40001 -> succeeds on attempt 2, increments db_retries_total
    attempts = 0
    retries_before = app.state.metrics.db_retries_total

    class _FailOnceUoW(SqlAlchemyUnitOfWork):
        async def commit(self) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TransientConcurrencyError(sqlstate=sqlstate)
            await super().commit()

    app.state.uow_factory_override = lambda: _FailOnceUoW(sf)  # type: ignore[arg-type]
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_ok = await client.post(
                "/v1/transfers",
                headers={**headers_a, "Idempotency-Key": f"retry-ok-{sqlstate}-{uuid.uuid4()}"},
                json={
                    "from_account_id": str(src),
                    "to_account_id": str(dst),
                    "amount_minor": 1_000,
                    "currency": "INR",
                    "reference": f"retry-{sqlstate}",
                },
            )
            assert r_ok.status_code == 201
            assert app.state.metrics.db_retries_total == retries_before + 1

            # 2. Persistent 40P01/40001 -> 503 RETRY_EXHAUSTED with safe message
            class _AlwaysFailUoW(SqlAlchemyUnitOfWork):
                async def commit(self) -> None:
                    raise TransientConcurrencyError(sqlstate=sqlstate)

            app.state.uow_factory_override = lambda: _AlwaysFailUoW(sf)  # type: ignore[arg-type]
            exhaust_key = f"exhaust-{sqlstate}-{uuid.uuid4()}"
            r_503 = await client.post(
                "/v1/transfers",
                headers={**headers_a, "Idempotency-Key": exhaust_key},
                json={
                    "from_account_id": str(src),
                    "to_account_id": str(dst),
                    "amount_minor": 500,
                    "currency": "INR",
                    "reference": "exhaust-ref",
                },
            )
            assert r_503.status_code == 503
            err = r_503.json()["error"]
            assert err["code"] == "RETRY_EXHAUSTED"
            assert "SQL" not in err["message"]
            assert sqlstate not in err["message"]

            # Exhausted key left zero orphaned idempotency rows -> retrying now succeeds!
            app.state.uow_factory_override = None
            r_recover = await client.post(
                "/v1/transfers",
                headers={**headers_a, "Idempotency-Key": exhaust_key},
                json={
                    "from_account_id": str(src),
                    "to_account_id": str(dst),
                    "amount_minor": 500,
                    "currency": "INR",
                    "reference": "exhaust-ref",
                },
            )
            assert r_recover.status_code == 201
    finally:
        app.state.uow_factory_override = None


async def test_transfers_api_rate_limit_429_and_redis_outage_503(
    m2_5_env: dict[str, object],
) -> None:
    db_info = _db_info(m2_5_env)
    tenant_a = _tid(m2_5_env, "tenant_a")
    headers_a = {"Authorization": f"Bearer {m2_5_env['rw_a']}"}
    redis_client = m2_5_env["redis_client"]
    assert isinstance(redis_client, aioredis.Redis)

    src = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=10_000)
    dst = await _seed_account(db_info["migrator_dsn"], tenant_id=tenant_a, balance_minor=0)

    original_limiter = app.state.rate_limiter
    try:
        # Tight 1-token bucket -> 2nd request gets 429
        app.state.rate_limiter = RedisTokenBucketRateLimiter(
            client=redis_client,
            capacity=1,
            refill_per_sec=0.01,
            key_prefix=f"lg:ratelimit:m2_5_429:{uuid.uuid4().hex}",
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r1 = await client.post(
                "/v1/transfers",
                headers={**headers_a, "Idempotency-Key": f"rl-1-{uuid.uuid4()}"},
                json={
                    "from_account_id": str(src),
                    "to_account_id": str(dst),
                    "amount_minor": 100,
                    "currency": "INR",
                    "reference": "rl-1",
                },
            )
            assert r1.status_code == 201

            r2 = await client.post(
                "/v1/transfers",
                headers={**headers_a, "Idempotency-Key": f"rl-2-{uuid.uuid4()}"},
                json={
                    "from_account_id": str(src),
                    "to_account_id": str(dst),
                    "amount_minor": 100,
                    "currency": "INR",
                    "reference": "rl-2",
                },
            )
            assert r2.status_code == 429

            # Redis outage -> fail-closed 503
            app.state.rate_limiter = None
            r3 = await client.post(
                "/v1/transfers",
                headers={**headers_a, "Idempotency-Key": f"rl-3-{uuid.uuid4()}"},
                json={
                    "from_account_id": str(src),
                    "to_account_id": str(dst),
                    "amount_minor": 100,
                    "currency": "INR",
                    "reference": "rl-3",
                },
            )
            assert r3.status_code == 503
    finally:
        app.state.rate_limiter = original_limiter
