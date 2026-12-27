from __future__ import annotations

import asyncio
import base64
import json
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
async def m1_4_env() -> AsyncIterator[dict[str, object]]:
    """Provision disposable DB and Redis rate limiter for M1.4 account tests."""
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
        key_prefix=f"lg:ratelimit:m1_4:{uuid.uuid4().hex}",
    )

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    rw_a = generate_api_key()
    rw_b = generate_api_key()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) VALUES ($1, 'Acct A'), ($2, 'Acct B')",
            tenant_a,
            tenant_b,
        )
        await mig.execute(
            """
            INSERT INTO ledgerguard.api_keys (id, tenant_id, key_prefix, key_hash, scope)
            VALUES ($1, $3, $5, $6, 'read_write'), ($2, $4, $7, $8, 'read_write')
            """,
            uuid.uuid4(),
            uuid.uuid4(),
            tenant_a,
            tenant_b,
            rw_a.key_prefix,
            rw_a.key_hash,
            rw_b.key_prefix,
            rw_b.key_hash,
        )
    finally:
        await mig.close()

    try:
        yield {
            "db_info": db_info,
            "tenant_a": tenant_a,
            "tenant_b": tenant_b,
            "rw_a_raw": rw_a.raw_key,
            "rw_b_raw": rw_b.raw_key,
        }
    finally:
        await redis_client.aclose()
        await engine.dispose()
        await drop_disposable_test_db(db_info["db_name"])


async def test_create_account_credit_debit_validation_and_defaults(
    m1_4_env: dict[str, object],
) -> None:
    headers_a = {"Authorization": f"Bearer {m1_4_env['rw_a_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        credit_resp = await client.post(
            "/v1/accounts",
            json={"name": "Customer Wallet", "currency": "INR", "normal_side": "CREDIT"},
            headers=headers_a,
        )
        assert credit_resp.status_code == 201
        credit_data = credit_resp.json()
        assert credit_data["tenant_id"] == str(m1_4_env["tenant_a"])
        assert credit_data["normal_side"] == "CREDIT"
        assert credit_data["allow_overdraft"] is False
        assert credit_data["balance_minor"] == 0
        assert credit_data["held_minor"] == 0
        assert credit_data["available_minor"] == 0

        debit_resp = await client.post(
            "/v1/accounts",
            json={
                "name": "Settlement Clearing",
                "currency": "INR",
                "normal_side": "DEBIT",
                "allow_overdraft": True,
            },
            headers=headers_a,
        )
        assert debit_resp.status_code == 201
        assert debit_resp.json()["normal_side"] == "DEBIT"
        assert debit_resp.json()["allow_overdraft"] is True

        # Missing required normal_side -> 422
        missing_side = await client.post(
            "/v1/accounts",
            json={"name": "Missing Side", "currency": "INR"},
            headers=headers_a,
        )
        assert missing_side.status_code == 422

        # Invalid currency -> 422
        bad_currency = await client.post(
            "/v1/accounts",
            json={"name": "Bad Currency", "currency": "inr", "normal_side": "CREDIT"},
            headers=headers_a,
        )
        assert bad_currency.status_code == 422

        # Client-supplied balance_minor or email rejected via extra="forbid" -> 422
        for extra_payload in (
            {
                "name": "With Balance",
                "currency": "INR",
                "normal_side": "CREDIT",
                "balance_minor": 1000,
            },
            {
                "name": "With Held",
                "currency": "INR",
                "normal_side": "CREDIT",
                "held_minor": 100,
            },
            {
                "name": "Old DTO",
                "email": "old@example.com",
                "currency": "INR",
                "normal_side": "CREDIT",
            },
            {
                "name": "Non-bool Overdraft",
                "currency": "INR",
                "normal_side": "CREDIT",
                "allow_overdraft": 1.0,
            },
        ):
            bad_resp = await client.post("/v1/accounts", json=extra_payload, headers=headers_a)
            assert bad_resp.status_code == 422


async def test_statement_pagination_normal_sides_and_full_ledger_reconciliation(
    m1_4_env: dict[str, object],
) -> None:
    db_info = m1_4_env["db_info"]
    assert isinstance(db_info, dict)
    tenant_a = m1_4_env["tenant_a"]
    assert isinstance(tenant_a, uuid.UUID)
    headers_a = {"Authorization": f"Bearer {m1_4_env['rw_a_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        wallet = (
            await client.post(
                "/v1/accounts",
                json={"name": "Wallet A", "currency": "INR", "normal_side": "CREDIT"},
                headers=headers_a,
            )
        ).json()
        clearing = (
            await client.post(
                "/v1/accounts",
                json={
                    "name": "Clearing A",
                    "currency": "INR",
                    "normal_side": "DEBIT",
                    "allow_overdraft": True,
                },
                headers=headers_a,
            )
        ).json()

    app_conn = await asyncpg.connect(db_info["app_dsn"])
    try:
        # 3 posted journal entries: +500, +300, -150 for CREDIT-normal wallet (= +650)
        for debit_wallet, credit_wallet in [(0, 500), (0, 300), (150, 0)]:
            lines = [
                {
                    "account_id": wallet["id"],
                    "debit_minor": debit_wallet,
                    "credit_minor": credit_wallet,
                },
                {
                    "account_id": clearing["id"],
                    "debit_minor": credit_wallet,
                    "credit_minor": debit_wallet,
                },
            ]
            await app_conn.execute(
                "SELECT ledgerguard.post_journal($1, 'INR', 'TRANSFER', $2, $3::jsonb)",
                tenant_a,
                uuid.uuid4(),
                json.dumps(lines),
            )
    finally:
        await app_conn.close()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        page1_resp = await client.get(
            f"/v1/accounts/{wallet['id']}/statement?limit=2", headers=headers_a
        )
        assert page1_resp.status_code == 200
        page1 = page1_resp.json()
        assert len(page1["entries"]) == 2
        assert page1["next_cursor"] is not None
        # Full-ledger reconciliation reflects all 3 entries (500 + 300 - 150 = 650), not just page 1
        assert page1["account"]["balance_minor"] == 650
        assert page1["computed_balance_minor"] == 650
        assert page1["reconciled"] is True

        page2_resp = await client.get(
            f"/v1/accounts/{wallet['id']}/statement?limit=2&cursor={page1['next_cursor']}",
            headers=headers_a,
        )
        assert page2_resp.status_code == 200
        page2 = page2_resp.json()
        assert len(page2["entries"]) == 1
        assert page2["next_cursor"] is None
        assert page2["computed_balance_minor"] == 650
        assert page2["reconciled"] is True

        # Ensure descending order across pages without duplicates
        seen_ids = [e["line_id"] for e in page1["entries"]] + [
            e["line_id"] for e in page2["entries"]
        ]
        assert len(set(seen_ids)) == 3

        # DEBIT-normal clearing account: total_debits(800) - total_credits(150) = 650
        clearing_resp = await client.get(
            f"/v1/accounts/{clearing['id']}/statement", headers=headers_a
        )
        assert clearing_resp.status_code == 200
        clearing_stmt = clearing_resp.json()
        assert clearing_stmt["account"]["balance_minor"] == 650
        assert clearing_stmt["computed_balance_minor"] == 650
        assert clearing_stmt["reconciled"] is True

    # Simulate direct balance corruption via migrator role and verify mismatch detection
    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "UPDATE ledgerguard.accounts SET balance_minor = balance_minor + 999 WHERE id = $1",
            uuid.UUID(clearing["id"]),
        )
    finally:
        await mig.close()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        corrupted_resp = await client.get(
            f"/v1/accounts/{clearing['id']}/statement", headers=headers_a
        )
        assert corrupted_resp.status_code == 200
        corrupted = corrupted_resp.json()
        assert corrupted["account"]["balance_minor"] == 1649
        assert corrupted["computed_balance_minor"] == 650
        assert corrupted["reconciled"] is False


async def test_account_statement_cross_tenant_isolation_and_bad_cursor(
    m1_4_env: dict[str, object],
) -> None:
    headers_a = {"Authorization": f"Bearer {m1_4_env['rw_a_raw']}"}
    headers_b = {"Authorization": f"Bearer {m1_4_env['rw_b_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        acct_a = (
            await client.post(
                "/v1/accounts",
                json={"name": "Tenant A Only", "currency": "USD", "normal_side": "CREDIT"},
                headers=headers_a,
            )
        ).json()

        cross = await client.get(f"/v1/accounts/{acct_a['id']}/statement", headers=headers_b)
        assert cross.status_code == 404

        bad_cursor = await client.get(
            f"/v1/accounts/{acct_a['id']}/statement?cursor=not-valid-cursor",
            headers=headers_a,
        )
        assert bad_cursor.status_code == 400


async def test_statement_same_posted_at_tie_breaker_and_limit_bounds(
    m1_4_env: dict[str, object],
) -> None:
    db_info = m1_4_env["db_info"]
    assert isinstance(db_info, dict)
    tenant_a = m1_4_env["tenant_a"]
    assert isinstance(tenant_a, uuid.UUID)
    headers_a = {"Authorization": f"Bearer {m1_4_env['rw_a_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        wallet = (
            await client.post(
                "/v1/accounts",
                json={"name": "Tie Wallet", "currency": "INR", "normal_side": "CREDIT"},
                headers=headers_a,
            )
        ).json()
        clearing = (
            await client.post(
                "/v1/accounts",
                json={
                    "name": "Tie Clearing",
                    "currency": "INR",
                    "normal_side": "DEBIT",
                    "allow_overdraft": True,
                },
                headers=headers_a,
            )
        ).json()

    # Single journal entry with 3 lines on the same account -> identical posted_at timestamp
    app_conn = await asyncpg.connect(db_info["app_dsn"])
    try:
        lines = [
            {"account_id": wallet["id"], "debit_minor": 0, "credit_minor": 100},
            {"account_id": wallet["id"], "debit_minor": 0, "credit_minor": 200},
            {"account_id": wallet["id"], "debit_minor": 0, "credit_minor": 300},
            {"account_id": clearing["id"], "debit_minor": 600, "credit_minor": 0},
        ]
        await app_conn.execute(
            "SELECT ledgerguard.post_journal($1, 'INR', 'TRANSFER', $2, $3::jsonb)",
            tenant_a,
            uuid.uuid4(),
            json.dumps(lines),
        )
    finally:
        await app_conn.close()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        seen_line_ids: list[str] = []
        cursor: str | None = None
        for page_idx in range(3):
            url = f"/v1/accounts/{wallet['id']}/statement?limit=1"
            if cursor is not None:
                url = f"{url}&cursor={cursor}"
            resp = await client.get(url, headers=headers_a)
            assert resp.status_code == 200
            data = resp.json()
            assert len(data["entries"]) == 1
            seen_line_ids.append(data["entries"][0]["line_id"])
            cursor = data["next_cursor"]
            if page_idx < 2:
                assert cursor is not None
            else:
                assert cursor is None

        # Strictly descending UUID tie-breaker with zero duplicates or skips
        assert len(set(seen_line_ids)) == 3
        assert seen_line_ids == sorted(seen_line_ids, reverse=True)

        # Limit bounds validation
        assert (
            await client.get(f"/v1/accounts/{wallet['id']}/statement?limit=0", headers=headers_a)
        ).status_code == 422
        assert (
            await client.get(f"/v1/accounts/{wallet['id']}/statement?limit=201", headers=headers_a)
        ).status_code == 422

        # Naive timestamp cursor rejected with 400
        naive_cursor = base64.urlsafe_b64encode(
            json.dumps({"p": "2026-01-01T00:00:00", "id": str(uuid.uuid4())}).encode("utf-8")
        ).decode("ascii")
        assert (
            await client.get(
                f"/v1/accounts/{wallet['id']}/statement?cursor={naive_cursor}",
                headers=headers_a,
            )
        ).status_code == 400


async def test_statement_concurrent_posting_snapshot_consistency_and_overdraft_held(
    m1_4_env: dict[str, object],
) -> None:
    db_info = m1_4_env["db_info"]
    assert isinstance(db_info, dict)
    tenant_a = m1_4_env["tenant_a"]
    assert isinstance(tenant_a, uuid.UUID)
    headers_a = {"Authorization": f"Bearer {m1_4_env['rw_a_raw']}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        wallet = (
            await client.post(
                "/v1/accounts",
                json={
                    "name": "Concurrent Wallet",
                    "currency": "INR",
                    "normal_side": "CREDIT",
                    "allow_overdraft": True,
                },
                headers=headers_a,
            )
        ).json()
        clearing = (
            await client.post(
                "/v1/accounts",
                json={
                    "name": "Concurrent Clearing",
                    "currency": "INR",
                    "normal_side": "DEBIT",
                    "allow_overdraft": True,
                },
                headers=headers_a,
            )
        ).json()

    async def writer_task() -> None:
        conn = await asyncpg.connect(db_info["app_dsn"])
        try:
            for _ in range(10):
                lines = [
                    {"account_id": wallet["id"], "debit_minor": 0, "credit_minor": 50},
                    {"account_id": clearing["id"], "debit_minor": 50, "credit_minor": 0},
                ]
                await conn.execute(
                    "SELECT ledgerguard.post_journal($1, 'INR', 'TRANSFER', $2, $3::jsonb)",
                    tenant_a,
                    uuid.uuid4(),
                    json.dumps(lines),
                )
        finally:
            await conn.close()

    async def reader_task() -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for _ in range(10):
                resp = await client.get(
                    f"/v1/accounts/{wallet['id']}/statement?limit=5", headers=headers_a
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["reconciled"] is True
                assert body["computed_balance_minor"] == body["account"]["balance_minor"]

    await asyncio.gather(writer_task(), reader_task(), reader_task())

    # Overdraft negative balance + held_minor -> available_minor = balance_minor - held_minor
    app_conn = await asyncpg.connect(db_info["app_dsn"])
    try:
        # Drain 500 + 200 = 700 on a 500 balance -> -200 overdraft balance
        await app_conn.execute(
            "SELECT ledgerguard.post_journal($1, 'INR', 'TRANSFER', $2, $3::jsonb)",
            tenant_a,
            uuid.uuid4(),
            json.dumps(
                [
                    {"account_id": wallet["id"], "debit_minor": 700, "credit_minor": 0},
                    {"account_id": clearing["id"], "debit_minor": 0, "credit_minor": 700},
                ]
            ),
        )
    finally:
        await app_conn.close()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "UPDATE ledgerguard.accounts SET held_minor = 75 WHERE id = $1",
            uuid.UUID(wallet["id"]),
        )
    finally:
        await mig.close()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        stmt_resp = await client.get(f"/v1/accounts/{wallet['id']}/statement", headers=headers_a)
        assert stmt_resp.status_code == 200
        stmt = stmt_resp.json()
        assert stmt["account"]["balance_minor"] == -200
        assert stmt["account"]["held_minor"] == 75
        assert stmt["account"]["available_minor"] == -275
        assert stmt["computed_balance_minor"] == -200
        assert stmt["reconciled"] is True
