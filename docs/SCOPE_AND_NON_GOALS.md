# Scope and Non-Goals

## 1. Product Positioning
LedgerGuard is a **simulated** multi-tenant double-entry financial ledger, payment-chain orchestration engine, transactional outbox, and T+1 settlement reconciliation API built for backend engineering portfolio demonstration. It is **not** a live banking core, licensed payment aggregator, or regulated financial system.

---

## 2. In-Scope (MVP — LedgerGuard)

1. **Multi-Tenant Isolation & Scoped API-Key Auth**
   - Tenant-scoped data model across all 11 physical tables using composite `(tenant_id, id, currency)` foreign keys where applicable and mandatory `tenant_id` filtering in every repository query.
   - Prefixed random API keys (`lg_live_...`), plaintext shown once at creation, SHA-256 digest stored, verified via `hmac.compare_digest`.
   - `POST /v1/api-keys` (create and revoke scoped keys).
2. **Double-Entry Accounting in Integer Minor Units (`BIGINT` paise)**
   - Strict rejection of `float` values at Pydantic v2 and `mypy` layers.
   - `journal_entries` header + `>= 2` `journal_lines`, each with strictly one positive side (`debit_minor` XOR `credit_minor`).
   - Non-overdraft `balance_minor >= 0` enforcement.
   - `POST /v1/accounts` and `GET /v1/accounts/{id}/statement` (cross-checking stored balance against `SUM(journal_lines)`).
3. **Database-Enforced Immutability & Balance Seals**
   - PostgreSQL triggers blocking `UPDATE`, `DELETE`, `TRUNCATE` on posted journal entries/lines.
   - `BEFORE INSERT` trigger on `journal_lines` rejecting additions after `posted_at` is set.
   - Draft-to-posted sealing transition (`posted_at: NULL -> timestamp`) verifying `>= 2` lines and `SUM(debit_minor) = SUM(credit_minor)`.
   - Deferred commit check rejecting uncommitted drafts.
4. **Direct Balanced Transfers (Pre-State-Machine Milestone)**
   - `POST /v1/transfers` performing atomic Account A -> Account B transfers.
5. **Payload-Fingerprinted Idempotency**
   - Mandatory `Idempotency-Key` header on all mutating financial endpoints.
   - `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING` with SHA-256 `request_hash` conflict detection (`409`), `COMPLETED` replay, and `IN_PROGRESS` `409` + `Retry-After`.
6. **Concurrency Control & Bounded Deadlock Retries**
   - Ascending account lock ordering (`SELECT ... WHERE id = ANY(:ids) ORDER BY id FOR UPDATE`).
   - Bounded whole-transaction retries with jitter for PostgreSQL `40P01` and `40001`.
7. **Two-Leg Payment-Chain Finite State Machine**
   - States: `PENDING -> AUTHORIZED -> CAPTURED | REVERSED | FAILED`.
   - Up to two legs with deterministic leg keys (`chain_id:seq_no:op`).
   - Endpoints: `POST /v1/payment-chains`, `/{id}/authorize`, `/{id}/capture`, `/{id}/reverse`.
   - Explicit committed `FAILED` state on insufficient funds.
8. **Per-Tenant Redis 7 Rate Limiting**
   - Atomic Lua token-bucket script (`EVALSHA` with `EVAL` fallback).
   - Redis strictly ephemeral; never authoritative for balances or idempotency.
9. **Transactional Outbox & At-Least-Once HMAC Webhooks**
   - `outbox_events` written in the same transaction as journal entries.
   - Separate `outbox_relay` worker using `FOR UPDATE SKIP LOCKED`.
   - `HMAC-SHA256` over `f"{timestamp}.{raw_body}"`, exponential backoff + jitter, DLQ, `POST /v1/outbox/{id}/replay`, SSRF defense, and lightweight demo webhook receiver.
10. **Async T+1 Settlement CSV Reconciliation**
    - `POST /v1/recon/batches` returning `202 Accepted`.
    - Streaming generator + PostgreSQL `COPY` into staging, set-based SQL CTEs (`ROW_NUMBER()`, `settled_at BETWEEN posted_at - 1d AND posted_at + 3d`).
    - Exact 5 discrepancy classes (`MISSING_IN_GATEWAY`, `MISSING_IN_LEDGER`, `AMOUNT_MISMATCH`, `DUPLICATE_SETTLEMENT`, `TIMING_DRIFT`).
    - Cursor-paginated `GET /v1/recon/batches/{id}/discrepancies`.
11. **Operations & Proof Suite**
    - `GET /health` (DB + Redis readiness), `GET /metrics` (lightweight counters).
    - 4 benchmark/proof suites committed in `benchmarks/`.

---

## 3. Deferred / Conditional Enhancements
- **SERIALIZABLE vs. Ordered-Lock Benchmark** and **8-Shard Hot Clearing-Account Experiment**: Permitted **only** as an optional bonus if all required MVP scope and proofs finish before Day 26.
- **EvalGate (Project 2)**: Deferred to Days 29–49 in its own separate codebase/repository (see [PORTFOLIO_ROADMAP.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/PORTFOLIO_ROADMAP.md)).

---

## 4. Explicit Non-Goals (Out of Scope)
The following are **explicitly excluded** from LedgerGuard:
- Hash-chain audit logs
- PostgreSQL Row-Level Security (RLS)
- Human JWT / Argon2 authentication
- Separate Prometheus / Grafana monitoring stack
- Multi-currency FX conversion
- Apache Kafka or external message brokers
- Microservices architecture (must remain a modular monolith)
- Custom frontend UI

---

## 5. Scope Change Governance
No excluded feature or architectural change may be added unless:
1. A written proposal is added to `docs/OPEN_QUESTIONS.md` or a new `ADR-XXXX.md`.
2. Impact on schema, invariants, timeline, and tests is documented.
3. Explicit human approval is recorded before implementation begins.
