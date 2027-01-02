from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest_asyncio
import redis.asyncio as aioredis
from alembic.config import Config
from httpx import ASGITransport, AsyncClient

from alembic import command
from app.core.metrics import OperationalMetrics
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


def _alembic_cfg(migrator_async_url: str) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", migrator_async_url)
    return cfg


def _parse_prometheus_metrics(body: str) -> dict[str, int]:
    counters: dict[str, int] = {}
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        name, raw_val = line.split(" ", 1)
        counters[name] = int(raw_val)
    return counters


@pytest_asyncio.fixture(scope="module")
async def m3_4_env() -> AsyncIterator[dict[str, object]]:
    """Provision disposable PG 16 + Redis 7 environment wired into app.main:app."""
    db_info = await create_disposable_test_db()
    cfg = _alembic_cfg(db_info["migrator_async_url"])

    run_test_psql(db_info["db_name"], PROJECT_ROOT / "scripts" / "m03_grant_handoff.sql")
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
        key_prefix=f"lg:ratelimit:m3_4:{uuid.uuid4().hex}",
    )

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    tenant_rl = uuid.uuid4()
    rw_a = generate_api_key()
    rw_b = generate_api_key()
    rw_rl = generate_api_key()

    mig = await asyncpg.connect(db_info["migrator_dsn"])
    try:
        await mig.execute(
            "INSERT INTO ledgerguard.tenants (id, name) "
            "VALUES ($1, 'M34 A'), ($2, 'M34 B'), ($3, 'M34 RL')",
            tenant_a,
            tenant_b,
            tenant_rl,
        )
        await mig.execute(
            """
            INSERT INTO ledgerguard.api_keys (id, tenant_id, key_prefix, key_hash, scope)
            VALUES
                ($1, $4, $7, $8, 'read_write'),
                ($2, $5, $9, $10, 'read_write'),
                ($3, $6, $11, $12, 'read_write')
            """,
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
            tenant_a,
            tenant_b,
            tenant_rl,
            rw_a.key_prefix,
            rw_a.key_hash,
            rw_b.key_prefix,
            rw_b.key_hash,
            rw_rl.key_prefix,
            rw_rl.key_hash,
        )
    finally:
        await mig.close()

    try:
        yield {
            "db_info": db_info,
            "redis_client": redis_client,
            "tenant_a": tenant_a,
            "tenant_b": tenant_b,
            "tenant_rl": tenant_rl,
            "rw_a_raw": rw_a.raw_key,
            "rw_b_raw": rw_b.raw_key,
            "rw_rl_raw": rw_rl.raw_key,
        }
    finally:
        app.state.uow_factory_override = None
        await redis_client.aclose()
        await engine.dispose()
        await drop_disposable_test_db(db_info["db_name"])


async def _seed_funded_account(
    app_dsn: str,
    *,
    tenant_id: uuid.UUID,
    currency: str = "INR",
    normal_side: str = "CREDIT",
    balance_minor: int = 0,
    allow_overdraft: bool = False,
) -> uuid.UUID:
    """Seed an account with balanced opening journal entry via ledgerguard_app."""
    acc_id = uuid.uuid4()
    conn = await asyncpg.connect(app_dsn)
    try:
        await conn.execute(
            """
            INSERT INTO ledgerguard.accounts
                (id, tenant_id, currency, normal_side, name, allow_overdraft)
            VALUES ($1, $2, $3, $4, 'M34 Acc', $5)
            """,
            acc_id,
            tenant_id,
            currency,
            normal_side,
            allow_overdraft,
        )
        if balance_minor > 0:
            funding_id = uuid.uuid4()
            await conn.execute(
                """
                INSERT INTO ledgerguard.accounts
                    (id, tenant_id, currency, normal_side, name, allow_overdraft)
                VALUES ($1, $2, $3, $4, 'Funding Counterparty', true)
                """,
                funding_id,
                tenant_id,
                currency,
                normal_side,
            )
            lines = (
                [
                    {
                        "account_id": str(funding_id),
                        "debit_minor": balance_minor,
                        "credit_minor": 0,
                    },
                    {"account_id": str(acc_id), "debit_minor": 0, "credit_minor": balance_minor},
                ]
                if normal_side == "CREDIT"
                else [
                    {
                        "account_id": str(funding_id),
                        "debit_minor": 0,
                        "credit_minor": balance_minor,
                    },
                    {"account_id": str(acc_id), "debit_minor": balance_minor, "credit_minor": 0},
                ]
            )
            await conn.execute(
                "SELECT ledgerguard.post_journal($1, $2, 'OPENING_FUND', $3, $4::jsonb)",
                tenant_id,
                currency,
                uuid.uuid4(),
                json.dumps(lines),
            )
    finally:
        await conn.close()
    return acc_id


# ---------------------------------------------------------------------------
# 1. HTTP Full Lifecycles, Exact Replay Fidelity & Baseline-Delta Metrics
# ---------------------------------------------------------------------------


async def test_m34_http_lifecycles_replays_and_baseline_delta_metrics(
    m3_4_env: dict[str, object],
) -> None:
    db_info = m3_4_env["db_info"]
    assert isinstance(db_info, dict)
    tenant_a = m3_4_env["tenant_a"]
    assert isinstance(tenant_a, uuid.UUID)
    auth_a = {"Authorization": f"Bearer {m3_4_env['rw_a_raw']}"}

    cust = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=100_000)
    merch = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=0)
    fee = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=0)
    sink = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=0)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        base_metrics = _parse_prometheus_metrics((await client.get("/metrics")).text)

        # A. 2-leg split: create (201) -> authorize (200) -> capture (200) -> reverse (200)
        create_payload = {
            "currency": "INR",
            "legs": [
                {
                    "seq_no": 1,
                    "op": "DEBIT_HOLD",
                    "source_account_id": str(cust),
                    "dest_account_id": str(merch),
                    "amount_minor": 45_000,
                },
                {
                    "seq_no": 2,
                    "op": "DEBIT_HOLD",
                    "source_account_id": str(cust),
                    "dest_account_id": str(fee),
                    "amount_minor": 5_000,
                },
            ],
        }
        r_create = await client.post(
            "/v1/payment-chains",
            json=create_payload,
            headers={**auth_a, "Idempotency-Key": "e2e-split-create"},
        )
        assert r_create.status_code == 201
        created_body = r_create.json()
        chain_id = created_body["id"]
        assert created_body["status"] == "PENDING"
        assert created_body["amount_minor"] == 50_000
        assert len(created_body["legs"]) == 2

        r_auth = await client.post(
            f"/v1/payment-chains/{chain_id}/authorize",
            headers={**auth_a, "Idempotency-Key": "e2e-split-auth"},
        )
        assert r_auth.status_code == 200
        assert r_auth.json() == {"id": chain_id, "status": "AUTHORIZED", "failure_reason": None}

        r_cap = await client.post(
            f"/v1/payment-chains/{chain_id}/capture",
            headers={**auth_a, "Idempotency-Key": "e2e-split-cap"},
        )
        assert r_cap.status_code == 200
        cap_body = r_cap.json()
        assert cap_body["status"] == "CAPTURED"
        assert cap_body["journal_entry_id"]

        # Statement reconciled after capture
        for acc_id in (cust, merch, fee):
            st = (await client.get(f"/v1/accounts/{acc_id}/statement", headers=auth_a)).json()
            assert st["reconciled"] is True

        # Replay create AFTER capture -> exact original 201 PENDING body
        r_create_replay = await client.post(
            "/v1/payment-chains",
            json=create_payload,
            headers={**auth_a, "Idempotency-Key": "e2e-split-create"},
        )
        assert r_create_replay.status_code == 201
        assert r_create_replay.json() == created_body

        # Replay authorize & capture -> exact stored 200 status and bodies
        r_auth_replay = await client.post(
            f"/v1/payment-chains/{chain_id}/authorize",
            headers={**auth_a, "Idempotency-Key": "e2e-split-auth"},
        )
        assert r_auth_replay.status_code == 200
        assert r_auth_replay.json() == r_auth.json()

        r_cap_replay = await client.post(
            f"/v1/payment-chains/{chain_id}/capture",
            headers={**auth_a, "Idempotency-Key": "e2e-split-cap"},
        )
        assert r_cap_replay.status_code == 200
        assert r_cap_replay.json() == cap_body

        # Merchant spends captured 45_000 -> reverse returns deterministic 422 (does NOT inc metric)
        r_spend = await client.post(
            "/v1/transfers",
            json={
                "from_account_id": str(merch),
                "to_account_id": str(sink),
                "amount_minor": 45_000,
                "currency": "INR",
                "reference": "e2e-spend",
            },
            headers={**auth_a, "Idempotency-Key": "e2e-spend-1"},
        )
        assert r_spend.status_code == 201

        r_rev_422 = await client.post(
            f"/v1/payment-chains/{chain_id}/reverse",
            headers={**auth_a, "Idempotency-Key": "e2e-split-rev-422"},
        )
        assert r_rev_422.status_code == 422
        rev_422_body = r_rev_422.json()
        assert rev_422_body["error"]["code"] == "INSUFFICIENT_FUNDS"

        # Refund merchant, then replay SAME key -> exact 422 replay!
        await client.post(
            "/v1/transfers",
            json={
                "from_account_id": str(sink),
                "to_account_id": str(merch),
                "amount_minor": 45_000,
                "currency": "INR",
                "reference": "e2e-refund",
            },
            headers={**auth_a, "Idempotency-Key": "e2e-refund-1"},
        )
        r_rev_422_replay = await client.post(
            f"/v1/payment-chains/{chain_id}/reverse",
            headers={**auth_a, "Idempotency-Key": "e2e-split-rev-422"},
        )
        assert r_rev_422_replay.status_code == 422
        assert r_rev_422_replay.json() == rev_422_body

        # New key succeeds 200 REVERSED
        r_rev_ok = await client.post(
            f"/v1/payment-chains/{chain_id}/reverse",
            headers={**auth_a, "Idempotency-Key": "e2e-split-rev-ok"},
        )
        assert r_rev_ok.status_code == 200
        rev_ok_body = r_rev_ok.json()
        assert rev_ok_body["status"] == "REVERSED"
        assert rev_ok_body["reversal_entry_id"] is not None

        # Replay 200 REVERSED -> exact stored status and body
        r_rev_ok_replay = await client.post(
            f"/v1/payment-chains/{chain_id}/reverse",
            headers={**auth_a, "Idempotency-Key": "e2e-split-rev-ok"},
        )
        assert r_rev_ok_replay.status_code == 200
        assert r_rev_ok_replay.json() == rev_ok_body

        # Statements reconciled after reversal
        for acc_id in (cust, merch, fee):
            st = (await client.get(f"/v1/accounts/{acc_id}/statement", headers=auth_a)).json()
            assert st["reconciled"] is True

        # B. AUTHORIZED -> REVERSED (hold release only)
        r_c2 = await client.post(
            "/v1/payment-chains",
            json={
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(cust),
                        "dest_account_id": str(merch),
                        "amount_minor": 10_000,
                    }
                ],
            },
            headers={**auth_a, "Idempotency-Key": "e2e-holdrev-create"},
        )
        c2_id = r_c2.json()["id"]
        assert (
            await client.post(
                f"/v1/payment-chains/{c2_id}/authorize",
                headers={**auth_a, "Idempotency-Key": "e2e-holdrev-auth"},
            )
        ).status_code == 200
        r_rev2 = await client.post(
            f"/v1/payment-chains/{c2_id}/reverse",
            headers={**auth_a, "Idempotency-Key": "e2e-holdrev-rev"},
        )
        assert r_rev2.status_code == 200
        assert r_rev2.json() == {"id": c2_id, "status": "REVERSED", "reversal_entry_id": None}

        # C. PENDING -> FAILED on insufficient funds (+ replay)
        r_c3 = await client.post(
            "/v1/payment-chains",
            json={
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(merch),
                        "dest_account_id": str(cust),
                        "amount_minor": 999_999,
                    }
                ],
            },
            headers={**auth_a, "Idempotency-Key": "e2e-fail-create"},
        )
        c3_id = r_c3.json()["id"]
        r_fail = await client.post(
            f"/v1/payment-chains/{c3_id}/authorize",
            headers={**auth_a, "Idempotency-Key": "e2e-fail-auth"},
        )
        assert r_fail.status_code == 200
        assert r_fail.json() == {
            "id": c3_id,
            "status": "FAILED",
            "failure_reason": "INSUFFICIENT_FUNDS",
        }
        r_fail_replay = await client.post(
            f"/v1/payment-chains/{c3_id}/authorize",
            headers={**auth_a, "Idempotency-Key": "e2e-fail-auth"},
        )
        assert r_fail_replay.status_code == 200
        assert r_fail_replay.json() == r_fail.json()

        # Verify exact baseline-delta metrics (replays and 422 reversal MUST NOT increment!)
        end_metrics = _parse_prometheus_metrics((await client.get("/metrics")).text)
        assert (
            end_metrics["ledgerguard_payment_chains_created_total"]
            - base_metrics["ledgerguard_payment_chains_created_total"]
            == 3
        )
        assert (
            end_metrics["ledgerguard_payment_chains_authorized_total"]
            - base_metrics["ledgerguard_payment_chains_authorized_total"]
            == 2
        )
        assert (
            end_metrics["ledgerguard_payment_chains_failed_total"]
            - base_metrics["ledgerguard_payment_chains_failed_total"]
            == 1
        )
        assert (
            end_metrics["ledgerguard_payment_chains_captured_total"]
            - base_metrics["ledgerguard_payment_chains_captured_total"]
            == 1
        )
        assert (
            end_metrics["ledgerguard_payment_chains_reversed_total"]
            - base_metrics["ledgerguard_payment_chains_reversed_total"]
            == 2
        )


# ---------------------------------------------------------------------------
# 2. Strict Validation, Scientific Notation, Transition Bodies & Idempotency Conflicts
# ---------------------------------------------------------------------------


async def test_m34_strict_validation_transition_bodies_and_idempotency_conflicts(
    m3_4_env: dict[str, object],
) -> None:
    db_info = m3_4_env["db_info"]
    assert isinstance(db_info, dict)
    tenant_a = m3_4_env["tenant_a"]
    assert isinstance(tenant_a, uuid.UUID)
    auth_a = {"Authorization": f"Bearer {m3_4_env['rw_a_raw']}"}

    acc_1 = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=50_000)
    acc_2 = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=0)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Lexical scientific notation (1e3) rejected at API StrictInt boundary -> 422
        raw_sci = (
            f'{{"currency":"INR","legs":[{{"seq_no":1,"op":"DEBIT_HOLD",'
            f'"source_account_id":"{acc_1}","dest_account_id":"{acc_2}","amount_minor":1e3}}]}}'
        ).encode()
        r_sci = await client.post(
            "/v1/payment-chains",
            content=raw_sci,
            headers={**auth_a, "Content-Type": "application/json", "Idempotency-Key": "bad-sci"},
        )
        assert r_sci.status_code == 422

        # 2. Float, bool, numeric string, invalid op, extra fields, bad leg counts -> 422
        bad_bodies: list[dict[str, object]] = [
            {
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(acc_1),
                        "dest_account_id": str(acc_2),
                        "amount_minor": 10.5,
                    }
                ],
            },
            {
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(acc_1),
                        "dest_account_id": str(acc_2),
                        "amount_minor": True,
                    }
                ],
            },
            {
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(acc_1),
                        "dest_account_id": str(acc_2),
                        "amount_minor": "100",
                    }
                ],
            },
            {
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "CAPTURE",
                        "source_account_id": str(acc_1),
                        "dest_account_id": str(acc_2),
                        "amount_minor": 100,
                    }
                ],
            },
            {"currency": "INR", "legs": []},
            {
                "currency": "INR",
                "tenant_id": str(tenant_a),
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(acc_1),
                        "dest_account_id": str(acc_2),
                        "amount_minor": 100,
                    }
                ],
            },
        ]
        for idx, body in enumerate(bad_bodies):
            resp = await client.post(
                "/v1/payment-chains",
                json=body,
                headers={**auth_a, "Idempotency-Key": f"bad-body-{idx}"},
            )
            assert resp.status_code == 422

        # Idempotency-Key boundaries: missing/empty/whitespace/256 -> 422; 255 -> 201
        valid_create_body = {
            "currency": "INR",
            "legs": [
                {
                    "seq_no": 1,
                    "op": "DEBIT_HOLD",
                    "source_account_id": str(acc_1),
                    "dest_account_id": str(acc_2),
                    "amount_minor": 1_000,
                }
            ],
        }
        r_no_key = await client.post(
            "/v1/payment-chains",
            json=valid_create_body,
            headers=auth_a,
        )
        assert r_no_key.status_code == 422
        assert r_no_key.json()["error"]["code"] == "MISSING_IDEMPOTENCY_KEY"

        for invalid_key in ("", "   \t  ", "k" * 256):
            r_bad_key = await client.post(
                "/v1/payment-chains",
                json=valid_create_body,
                headers={**auth_a, "Idempotency-Key": invalid_key},
            )
            assert r_bad_key.status_code == 422
            assert r_bad_key.json()["error"]["code"] == "MISSING_IDEMPOTENCY_KEY"

        r_key_255 = await client.post(
            "/v1/payment-chains",
            json=valid_create_body,
            headers={**auth_a, "Idempotency-Key": "k" * 255},
        )
        assert r_key_255.status_code == 201
        assert r_key_255.json()["status"] == "PENDING"

        # Create 2 valid chains for transition body & idempotency conflict tests
        r_ch1 = await client.post(
            "/v1/payment-chains",
            json={
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(acc_1),
                        "dest_account_id": str(acc_2),
                        "amount_minor": 1_000,
                    }
                ],
            },
            headers={**auth_a, "Idempotency-Key": "val-ch1"},
        )
        r_ch2 = await client.post(
            "/v1/payment-chains",
            json={
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(acc_1),
                        "dest_account_id": str(acc_2),
                        "amount_minor": 1_000,
                    }
                ],
            },
            headers={**auth_a, "Idempotency-Key": "val-ch2"},
        )
        ch1_id = r_ch1.json()["id"]
        ch2_id = r_ch2.json()["id"]

        # 3. Unexpected non-empty request bodies (JSON and whitespace-only bytes) -> 422
        for action in ("authorize", "capture", "reverse"):
            r_extra = await client.post(
                f"/v1/payment-chains/{ch1_id}/{action}",
                json={"amount_minor": 500},
                headers={**auth_a, "Idempotency-Key": f"extra-body-{action}"},
            )
            assert r_extra.status_code == 422
            assert r_extra.json()["error"]["code"] == "INVALID_PAYMENT_CHAIN"

            r_ws = await client.post(
                f"/v1/payment-chains/{ch1_id}/{action}",
                content=b"   \n",
                headers={**auth_a, "Idempotency-Key": f"ws-body-{action}"},
            )
            assert r_ws.status_code == 422
            assert r_ws.json()["error"]["code"] == "INVALID_PAYMENT_CHAIN"

        # 4. Same Idempotency-Key reused across two different chains -> 409 IDEMPOTENCY_CONFLICT
        assert (
            await client.post(
                f"/v1/payment-chains/{ch1_id}/authorize",
                headers={**auth_a, "Idempotency-Key": "cross-chain-key"},
            )
        ).status_code == 200
        r_conflict = await client.post(
            f"/v1/payment-chains/{ch2_id}/authorize",
            headers={**auth_a, "Idempotency-Key": "cross-chain-key"},
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

        # 5. Concurrent IN_PROGRESS idempotency key (55P03) -> 409 + Retry-After: 1
        mig = await asyncpg.connect(db_info["migrator_dsn"])
        try:
            async with mig.transaction():
                await mig.execute(
                    """
                    INSERT INTO ledgerguard.idempotency_keys
                        (id, tenant_id, key, request_hash, status)
                    VALUES ($1, $2, 'inflight-m34', $3, 'IN_PROGRESS')
                    """,
                    uuid.uuid4(),
                    tenant_a,
                    "b" * 64,
                )
                r_inflight = await client.post(
                    f"/v1/payment-chains/{ch2_id}/authorize",
                    headers={**auth_a, "Idempotency-Key": "inflight-m34"},
                )
                assert r_inflight.status_code == 409
                assert r_inflight.json()["error"]["code"] == "IDEMPOTENCY_IN_PROGRESS"
                assert r_inflight.headers.get("retry-after") == "1"
        finally:
            await mig.close()


# ---------------------------------------------------------------------------
# 3. Auth, Cross-Tenant Isolation & Isolated Rate-Limit Tenant
# ---------------------------------------------------------------------------


async def test_m34_auth_tenant_isolation_and_isolated_rate_limiting(
    m3_4_env: dict[str, object],
) -> None:
    db_info = m3_4_env["db_info"]
    assert isinstance(db_info, dict)
    tenant_a = m3_4_env["tenant_a"]
    tenant_b = m3_4_env["tenant_b"]
    redis_client = m3_4_env["redis_client"]
    assert isinstance(tenant_a, uuid.UUID)
    assert isinstance(tenant_b, uuid.UUID)
    assert isinstance(redis_client, aioredis.Redis)

    auth_a = {"Authorization": f"Bearer {m3_4_env['rw_a_raw']}"}
    auth_b = {"Authorization": f"Bearer {m3_4_env['rw_b_raw']}"}
    auth_rl = {"Authorization": f"Bearer {m3_4_env['rw_rl_raw']}"}

    acc_a1 = await _seed_funded_account(
        db_info["app_dsn"], tenant_id=tenant_a, balance_minor=10_000
    )
    acc_a2 = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=0)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Missing Bearer token -> 401
        r_unauth = await client.post(
            "/v1/payment-chains",
            json={
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(acc_a1),
                        "dest_account_id": str(acc_a2),
                        "amount_minor": 100,
                    }
                ],
            },
            headers={"Idempotency-Key": "unauth-1"},
        )
        assert r_unauth.status_code == 401

        async def _db_snapshot() -> dict[str, list[str]]:
            conn = await asyncpg.connect(db_info["migrator_dsn"])
            try:
                tables = (
                    "payment_chains",
                    "payment_legs",
                    "accounts",
                    "journal_entries",
                    "journal_lines",
                    "outbox_events",
                    "idempotency_keys",
                )
                snapshot: dict[str, list[str]] = {}
                for table in tables:
                    rows = await conn.fetch(
                        f"SELECT to_jsonb(t)::text AS row_json "
                        f"FROM ledgerguard.{table} AS t "
                        f"WHERE t.tenant_id = ANY($1::uuid[]) "
                        f"ORDER BY t.id",
                        [tenant_a, tenant_b],
                    )
                    snapshot[table] = [str(r["row_json"]) for r in rows]
                return snapshot
            finally:
                await conn.close()

        # Cross-tenant create using Tenant A accounts -> 404 NOT_FOUND + zero DB mutations
        before_create_snapshot = await _db_snapshot()
        r_xcreate = await client.post(
            "/v1/payment-chains",
            json={
                "currency": "INR",
                "legs": [
                    {
                        "seq_no": 1,
                        "op": "DEBIT_HOLD",
                        "source_account_id": str(acc_a1),
                        "dest_account_id": str(acc_a2),
                        "amount_minor": 100,
                    }
                ],
            },
            headers={**auth_b, "Idempotency-Key": "x-create-1"},
        )
        assert r_xcreate.status_code == 404
        assert r_xcreate.json()["error"]["code"] == "NOT_FOUND"
        assert await _db_snapshot() == before_create_snapshot

        # Create on Tenant A, snapshot full DB rows, attempt foreign transitions -> 404 NOT_FOUND
        ch_id = (
            await client.post(
                "/v1/payment-chains",
                json={
                    "currency": "INR",
                    "legs": [
                        {
                            "seq_no": 1,
                            "op": "DEBIT_HOLD",
                            "source_account_id": str(acc_a1),
                            "dest_account_id": str(acc_a2),
                            "amount_minor": 100,
                        }
                    ],
                },
                headers={**auth_a, "Idempotency-Key": "iso-a-create"},
            )
        ).json()["id"]

        before_tx_snapshot = await _db_snapshot()

        for action in ("authorize", "capture", "reverse"):
            r_x = await client.post(
                f"/v1/payment-chains/{ch_id}/{action}",
                headers={**auth_b, "Idempotency-Key": f"iso-b-{action}"},
            )
            assert r_x.status_code == 404
            assert r_x.json()["error"]["code"] == "NOT_FOUND"

        after_tx_snapshot = await _db_snapshot()
        assert after_tx_snapshot == before_tx_snapshot

        # Isolated rate-limit test on dedicated tenant_rl with restored limiter afterwards
        original_limiter = app.state.rate_limiter
        app.state.rate_limiter = RedisTokenBucketRateLimiter(
            client=redis_client,
            capacity=2,
            refill_per_sec=0.01,
            key_prefix=f"lg:ratelimit:m3_4_rl:{uuid.uuid4().hex}",
        )
        try:
            statuses = [
                (
                    await client.post(
                        f"/v1/payment-chains/{uuid.uuid4()}/authorize",
                        headers={**auth_rl, "Idempotency-Key": f"rl-{i}"},
                    )
                ).status_code
                for i in range(3)
            ]
            assert statuses[:2] == [404, 404]
            assert statuses[2] == 429
        finally:
            app.state.rate_limiter = original_limiter


# ---------------------------------------------------------------------------
# 4. HTTP Concurrency Races (Including Both Legal Capture vs Reverse Outcomes)
# ---------------------------------------------------------------------------


async def test_m34_http_concurrency_races_both_legal_capture_reverse_outcomes(
    m3_4_env: dict[str, object],
) -> None:
    db_info = m3_4_env["db_info"]
    assert isinstance(db_info, dict)
    tenant_a = m3_4_env["tenant_a"]
    assert isinstance(tenant_a, uuid.UUID)
    auth_a = {"Authorization": f"Bearer {m3_4_env['rw_a_raw']}"}

    acc_1 = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=50_000)
    acc_2 = await _seed_funded_account(db_info["app_dsn"], tenant_id=tenant_a, balance_minor=50_000)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Race 1: 3 concurrent authorize requests -> 1x 200 AUTHORIZED, 2x 409 INVALID_STATE
        ch1_id = (
            await client.post(
                "/v1/payment-chains",
                json={
                    "currency": "INR",
                    "legs": [
                        {
                            "seq_no": 1,
                            "op": "DEBIT_HOLD",
                            "source_account_id": str(acc_1),
                            "dest_account_id": str(acc_2),
                            "amount_minor": 10_000,
                        }
                    ],
                },
                headers={**auth_a, "Idempotency-Key": "http-r1-create"},
            )
        ).json()["id"]

        b1 = asyncio.Barrier(3)

        async def _http_auth(i: int) -> int:
            await b1.wait()
            return (
                await client.post(
                    f"/v1/payment-chains/{ch1_id}/authorize",
                    headers={**auth_a, "Idempotency-Key": f"http-r1-auth-{i}"},
                )
            ).status_code

        r1_codes = sorted(await asyncio.gather(_http_auth(1), _http_auth(2), _http_auth(3)))
        assert r1_codes == [200, 409, 409]

        # Race 2: Concurrent capture vs reverse on AUTHORIZED chain -> accept BOTH legal outcomes!
        b2 = asyncio.Barrier(2)

        async def _http_cap() -> tuple[int, dict[str, object]]:
            await b2.wait()
            resp = await client.post(
                f"/v1/payment-chains/{ch1_id}/capture",
                headers={**auth_a, "Idempotency-Key": "http-r2-cap"},
            )
            return resp.status_code, resp.json()

        async def _http_rev() -> tuple[int, dict[str, object]]:
            await b2.wait()
            resp = await client.post(
                f"/v1/payment-chains/{ch1_id}/reverse",
                headers={**auth_a, "Idempotency-Key": "http-r2-rev"},
            )
            return resp.status_code, resp.json()

        (cap_status, cap_body), (rev_status, rev_body) = await asyncio.gather(
            _http_cap(), _http_rev()
        )

        mig = await asyncpg.connect(db_info["migrator_dsn"])
        try:
            final_status = await mig.fetchval(
                "SELECT status FROM ledgerguard.payment_chains WHERE id = $1",
                uuid.UUID(ch1_id),
            )
            journal_count = await mig.fetchval(
                "SELECT COUNT(*) FROM ledgerguard.journal_entries WHERE reference_id = $1",
                uuid.UUID(ch1_id),
            )
            outbox_count = await mig.fetchval(
                "SELECT COUNT(*) FROM ledgerguard.outbox_events WHERE payload ->> 'chain_id' = $1",
                ch1_id,
            )
            held_1 = await mig.fetchval(
                "SELECT held_minor FROM ledgerguard.accounts WHERE id = $1", acc_1
            )
            bal_1 = await mig.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", acc_1
            )
            bal_2 = await mig.fetchval(
                "SELECT balance_minor FROM ledgerguard.accounts WHERE id = $1", acc_2
            )
        finally:
            await mig.close()

        assert final_status == "REVERSED"
        assert held_1 == 0
        assert bal_1 == 50_000
        assert bal_2 == 50_000

        if cap_status == 200:
            # Scenario A: capture locked first -> CAPTURED, then reverse -> REVERSED (compensating)
            assert cap_body["status"] == "CAPTURED"
            assert rev_status == 200
            assert rev_body["status"] == "REVERSED"
            assert rev_body["reversal_entry_id"] is not None
            assert journal_count == 2
            assert outbox_count == 2
        else:
            # Scenario B: reverse locked first -> REVERSED (hold release), then capture -> 409
            assert cap_status == 409
            assert rev_status == 200
            assert rev_body["status"] == "REVERSED"
            assert rev_body["reversal_entry_id"] is None
            assert journal_count == 0
            assert outbox_count == 0

        # Both accounts must reconcile via /statement
        for acc_id in (acc_1, acc_2):
            st = (await client.get(f"/v1/accounts/{acc_id}/statement", headers=auth_a)).json()
            assert st["reconciled"] is True

        # Race 3: Concurrent capture (high -> low) vs opposite M2 transfer (low -> high)
        acc_low, acc_high = sorted([acc_1, acc_2])
        ch_opp_id = (
            await client.post(
                "/v1/payment-chains",
                json={
                    "currency": "INR",
                    "legs": [
                        {
                            "seq_no": 1,
                            "op": "DEBIT_HOLD",
                            "source_account_id": str(acc_high),
                            "dest_account_id": str(acc_low),
                            "amount_minor": 5_000,
                        }
                    ],
                },
                headers={**auth_a, "Idempotency-Key": "http-r3-create"},
            )
        ).json()["id"]
        assert (
            await client.post(
                f"/v1/payment-chains/{ch_opp_id}/authorize",
                headers={**auth_a, "Idempotency-Key": "http-r3-auth"},
            )
        ).status_code == 200

        b3 = asyncio.Barrier(2)

        async def _opp_cap() -> int:
            await b3.wait()
            return (
                await client.post(
                    f"/v1/payment-chains/{ch_opp_id}/capture",
                    headers={**auth_a, "Idempotency-Key": "http-r3-cap"},
                )
            ).status_code

        async def _opp_xfer() -> int:
            await b3.wait()
            return (
                await client.post(
                    "/v1/transfers",
                    json={
                        "from_account_id": str(acc_low),
                        "to_account_id": str(acc_high),
                        "amount_minor": 5_000,
                        "currency": "INR",
                        "reference": "http-opp-ref",
                    },
                    headers={**auth_a, "Idempotency-Key": "http-r3-xfer"},
                )
            ).status_code

        opp_codes = await asyncio.gather(_opp_cap(), _opp_xfer())
        assert list(opp_codes) == [200, 201]

        for acc_id in (acc_low, acc_high):
            st = (await client.get(f"/v1/accounts/{acc_id}/statement", headers=auth_a)).json()
            assert st["reconciled"] is True

        # Race 4: 3 chains racing 600 each against a 1_000 wallet -> 1 AUTHORIZED, 2 FAILED
        limited = await _seed_funded_account(
            db_info["app_dsn"], tenant_id=tenant_a, balance_minor=1_000
        )
        chain_ids = [
            (
                await client.post(
                    "/v1/payment-chains",
                    json={
                        "currency": "INR",
                        "legs": [
                            {
                                "seq_no": 1,
                                "op": "DEBIT_HOLD",
                                "source_account_id": str(limited),
                                "dest_account_id": str(acc_low),
                                "amount_minor": 600,
                            }
                        ],
                    },
                    headers={**auth_a, "Idempotency-Key": f"http-r4-create-{i}"},
                )
            ).json()["id"]
            for i in range(3)
        ]

        b4 = asyncio.Barrier(3)

        async def _race_limited(i: int) -> str:
            await b4.wait()
            resp = await client.post(
                f"/v1/payment-chains/{chain_ids[i]}/authorize",
                headers={**auth_a, "Idempotency-Key": f"http-r4-auth-{i}"},
            )
            assert resp.status_code == 200
            return str(resp.json()["status"])

        r4_statuses = sorted(
            await asyncio.gather(_race_limited(0), _race_limited(1), _race_limited(2))
        )
        assert r4_statuses == ["AUTHORIZED", "FAILED", "FAILED"]
