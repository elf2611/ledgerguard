# Implementation Roadmap — LedgerGuard (Days 1–28 Target)

> **Note:** Days 1–28 are planning targets, not rigid deadlines. Correctness and test proof always take precedence over speed. Direct balanced transfers must be proven before adding the payment-chain FSM, and uncached core paths before optional optimizations.

---

## Milestone 0: Foundation & Database Schema (Days 1–4)
- **Objective:** Project scaffolding, config, Docker Compose (PG 16 + Redis 7), SQLAlchemy 2.x async engine, and Alembic migrations for all 11 tables + PostgreSQL triggers.
- **Dependencies:** Approved `ADR-0001`, `ADR-0002`, `DATABASE.md`.
- **Expected Files:** `pyproject.toml`, `docker-compose.yml`, `alembic/env.py`, `alembic/versions/001_initial.py`, `app/core/*`, `app/models/*`.
- **Verification:** Migrations up/down cleanly; DB trigger tests prove immutability, late-line rejection, and deferred unposted-draft abort.

## Milestone 1: Tenancy, API Keys, Accounts & Rate Limiting (Days 5–8)
- **Slices (`M1.1`–`M1.5`):** Persistent local DB activation + `bootstrap_tenant.py` (`M1.1`); `lg_live_...` API keys, scopes & last-admin protection (`M1.2`); Redis 7 Lua fail-closed token bucket (`M1.3`); accounts & keyset-paginated statements (`M1.4`); composition root `app/main.py` + `/health` & `/metrics` (`M1.5`). See [M1_IMPLEMENTATION_PLAN.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/M1_IMPLEMENTATION_PLAN.md).
- **Verification:** Cross-tenant isolation tests, `StrictInt` float-rejection tests, `429`/`503` rate-limit tests, `max_body_size` `413` (normal + chunked) tests.

## Milestone 2: Idempotency, Ordered Locking & Direct Transfers (Days 9–13)
- **Slices (`M2.1`–`M2.5`):** Domain transfer rules & canonical hashing (`M2.1`); bounded `40P01`/`40001` retry policy & UoW extensions (`M2.2`); single-TX `INSERT ... ON CONFLICT` idempotency with scoped `200ms` `lock_timeout` (`M2.3`); ascending `ORDER BY id FOR UPDATE` locking & `post_journal()` ledger repo (`M2.4`); `POST /v1/transfers` API, error mapping, metrics & E2E concurrency suite (`M2.5`). See [M2_IMPLEMENTATION_PLAN.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/M2_IMPLEMENTATION_PLAN.md).
- **Verification:** Concurrency invariant tests (opposite pairs, balance contention, duplicate keys), `409` hash-mismatch and `IN_PROGRESS` `Retry-After`, `40P01`/`40001` retry & `503` exhaustion tests.

## Milestone 3: Two-Leg Payment-Chain FSM (Days 14–18)
- **Objective:** `POST /v1/payment-chains`, `/{id}/authorize` (holds + `FAILED` on insufficient funds), `/{id}/capture`, `/{id}/reverse`.
- **Verification:** Full FSM transition tests (happy + invalid transitions + reversal compensation).

## Milestone 4: Transactional Outbox, Relay Worker & Demo Receiver (Days 19–22)
- **Objective:** `outbox_relay` (`SKIP LOCKED`), `HMAC-SHA256` signing, exponential backoff + jitter, DLQ, `POST /v1/outbox/{id}/replay`, SSRF guard, and demo webhook receiver.
- **Verification:** SSRF test suite + Proof 2 (worker-kill recovery).

## Milestone 5: Async T+1 Settlement CSV Reconciliation (Days 23–25)
- **Objective:** `POST /v1/recon/batches` (`202` + generator/`COPY` staging), set-based SQL CTEs (`ROW_NUMBER()`, date-window join), 5 discrepancy classes, cursor-paginated `GET /v1/recon/batches/{id}/discrepancies`.
- **Verification:** Reconciliation accuracy tests + Proof 3 (100k–250k row `EXPLAIN ANALYZE BUFFERS`).

## Milestone 6: Proofs, Locust Benchmarks & CI Polish (Days 26–28)
- **Objective:** Proof 1 (100 workers / 5,000 transfers), Proof 4 (Locust), GitHub Actions CI, README polish. *(Optional bonus only if ahead of schedule: SERIALIZABLE vs. ordered-lock or 8-shard experiment).*
- **Verification:** All 4 `benchmarks/` proofs committed; full `pytest`, `ruff`, `mypy` green.
