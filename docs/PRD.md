# Product Requirements Document (PRD) — LedgerGuard

## 1. Product Overview
LedgerGuard is a self-hostable, multi-tenant, **simulated** double-entry financial ledger, payment-chain orchestration engine, transactional outbox, and T+1 settlement reconciliation API. Built as a Python 3.12+ modular monolith with PostgreSQL 16 as the single source of financial truth, it demonstrates production-grade correctness under concurrency, crashes, retries, and settlement drift.

## 2. Problem Statement
Naive account-balance implementations in fintech, digital wallets, B2B credit, and marketplace backends fail in four predictable ways:
1. **Double charges:** Network timeouts cause clients to retry `POST` requests, debiting accounts twice.
2. **Deadlocks & race conditions:** Opposite concurrent transfers (`A -> B` and `B -> A`) or hot-account bursts corrupt balances or deadlock database transactions.
3. **Lost notifications (dual-write bug):** A database commit succeeds, then the process crashes before sending the webhook, leaving downstream consumers out of sync.
4. **Silent settlement drift:** Internal ledger entries diverge from external gateway settlement CSVs due to missing records, duplicates, amount mismatches, or date shifts.

## 3. Target Users & Personas
- **Backend / Platform Engineer (Primary Integrator):** Integrates machine-to-machine payment, ledger, and reconciliation APIs using scoped API keys (`lg_live_...`) and `Idempotency-Key` headers.
- **Finance / Operations Analyst (API Consumer):** Uploads T+1 gateway settlement CSVs and inspects cursor-paginated discrepancy reports and outbox DLQ replays.
- **Technical Interviewer / Reviewer (Evaluator):** Inspects architecture, database constraints, concurrency proof, worker-kill recovery, SQL query plans, and Locust load-test evidence.

## 4. Product Goals
- **G1:** Guarantee zero double-entry imbalance (`SUM(debits) == SUM(credits)`) and zero unauthorized negative balances under high concurrency.
- **G2:** Guarantee idempotent mutating financial APIs with payload-fingerprint protection.
- **G3:** Guarantee zero lost webhook events across worker crashes via transactional outbox + at-least-once delivery.
- **G4:** Provide memory-flat, set-based SQL T+1 reconciliation across all five discrepancy classes.

---

## 5. Functional Requirements

| ID | Category | Requirement | Acceptance Criteria |
| :--- | :--- | :--- | :--- |
| `FR-LG-001` | Auth & Tenancy | Support multi-tenant isolation across all 11 tables via `tenant_id`, composite `(tenant_id, id, currency)` FKs, and scoped API keys (`lg_live_...`). | Cross-tenant reads/writes return `404` or `403`; plaintext key returned once on creation; SHA-256 digest stored; verified with `hmac.compare_digest`. `POST /v1/api-keys` creates and revokes keys. |
| `FR-LG-002` | Accounts | `POST /v1/accounts` creates tenant-scoped accounts in integer minor units (`BIGINT` paise) with overdraft policy flag. | Account created with `balance_minor = 0`, `held_minor = 0`, valid currency; floats rejected with `422`. |
| `FR-LG-003` | Statements | `GET /v1/accounts/{id}/statement` returns account history and cross-checks stored `balance_minor` against `SUM(journal_lines)`. | Response includes stored balance, computed `SUM(journal_lines)` balance, and `reconciled: true/false` indicator; tenant-scoped. |
| `FR-LG-004` | Double-Entry | Every financial movement creates 1 `journal_entries` row and `>= 2` `journal_lines`, each with strictly one positive side (`debit_minor > 0` XOR `credit_minor > 0`). | Unbalanced entries or single-line entries are rejected by DB constraints/triggers; non-overdraft accounts enforce `balance_minor >= 0`. |
| `FR-LG-005` | DB Immutability | PostgreSQL triggers block `UPDATE`, `DELETE`, `TRUNCATE` on posted journal entries/lines, reject line inserts after `posted_at` is set, seal `posted_at: NULL -> ts` only when balanced (`>=2` lines), and reject uncommitted drafts at commit. | Direct SQL `UPDATE`/`DELETE`/`TRUNCATE` on posted rows fails; inserting a draft without sealing fails at `COMMIT`; corrections require compensating reversal entries. |
| `FR-LG-006` | Direct Transfers | `POST /v1/transfers` atomically transfers minor units from Account A to Account B. | Debits A, credits B, creates balanced journal entry + outbox event in one transaction; rejects insufficient funds (`422`), same-account, or currency mismatch. |
| `FR-LG-007` | Idempotency | All mutating financial endpoints require `Idempotency-Key` and execute `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING` with SHA-256 `request_hash`. | Same key + same hash + `COMPLETED` replays exact stored HTTP status & JSON body; same key + different hash returns `409`; concurrent `IN_PROGRESS` returns `409` + `Retry-After`. |
| `FR-LG-008` | Concurrency & Retries | Posting locks all distinct account IDs in ascending order (`ORDER BY id FOR UPDATE`) and retries `40P01`/`40001` with bounded jittered backoff. | 100 concurrent workers / 5,000 transfers (20% duplicate keys, 10% opposite pairs) finish with `SUM(debits) == SUM(credits)`, 0 negative balances, 0 double charges. |
| `FR-LG-009` | Payment Chains | Support two-leg payment-chain FSM (`PENDING -> AUTHORIZED -> CAPTURED \| REVERSED \| FAILED`) via `POST /v1/payment-chains`, `/{id}/authorize`, `/{id}/capture`, `/{id}/reverse` using deterministic leg keys `chain_id:seq_no:op`. | `authorize` places atomic hold; `capture` posts final balanced entries + outbox event; `reverse` appends compensating reversal entries; insufficient funds commits `FAILED` state. |
| `FR-LG-010` | Rate Limiting | Per-tenant Redis 7 Lua token-bucket rate limiting on API requests. | Exceeding tenant bucket returns `429 Too Many Requests`; Redis failure behavior is explicitly handled without corrupting ledger truth. |
| `FR-LG-011` | Outbox & Webhooks | Write `outbox_events` in the same DB transaction as journal entries; separate `outbox_relay` worker claims via `FOR UPDATE SKIP LOCKED`, signs `HMAC-SHA256` (`f"{ts}.{body}"`), retries with exponential backoff + jitter, moves exhausted events to DLQ, and supports `POST /v1/outbox/{id}/replay`. | Killing `outbox_relay` mid-burst and restarting 30s later results in 0 lost events; demo receiver verifies HMAC and deduplicates by `event_id`. |
| `FR-LG-012` | Settlement Recon | `POST /v1/recon/batches` returns `202 Accepted`, streams CSV via generators + PostgreSQL `COPY`, runs set-based SQL CTEs (`ROW_NUMBER()`, `settled_at BETWEEN posted_at - 1d AND posted_at + 3d`), classifies 5 discrepancy types, and exposes cursor-paginated `GET /v1/recon/batches/{id}/discrepancies`. | Accurately classifies `MISSING_IN_GATEWAY`, `MISSING_IN_LEDGER`, `AMOUNT_MISMATCH`, `DUPLICATE_SETTLEMENT`, `TIMING_DRIFT` with flat memory usage. |
| `FR-LG-013` | Observability | Expose `GET /health` (DB & Redis readiness) and `GET /metrics` (lightweight counters). | `/health` returns `200` when DB+Redis are reachable and `503` otherwise; `/metrics` returns valid counters. |

---

## 6. Non-Functional, Security & Performance Requirements

| ID | Category | Requirement | Verification Target |
| :--- | :--- | :--- | :--- |
| `NFR-LG-001` | Reliability | PostgreSQL 16 is the sole source of financial truth; Redis never caches authoritative balances or idempotency keys. | Architecture & code review + Redis-flush recovery test. |
| `NFR-LG-002` | Precision | All money represented as `BIGINT` minor units; zero `float` usage in schemas, models, or services. | `mypy` strict check + Pydantic `StrictInt` negative tests. |
| `NFR-LG-003` | Bounded Payloads | Enforce request body size limits via FastAPI native `max_body_size` (`HTTP 413` on overshoot). | Oversized JSON/CSV payload integration tests. |
| `SEC-LG-001` | Auth Security | API keys hashed with SHA-256, verified with `hmac.compare_digest`, never logged in plaintext. | Unit & security tests + log redaction checks. |
| `SEC-LG-002` | SSRF Defense | Block private-CIDR, loopback, link-local, and cloud-metadata IPs on webhook registration and delivery; disable redirects. | SSRF unit/integration tests covering IPv4, IPv6, redirects, and DNS rebinding. |
| `PERF-LG-001` | Concurrency Proof | 100 async workers, 5,000 transfers (20% retries, 10% opposite pairs) pass all invariants. | Committed report in `benchmarks/`. |
| `PERF-LG-002` | SQL Query Plans | 100k–250k seeded ledger rows + noisy CSV; before/after `EXPLAIN (ANALYZE, BUFFERS)` committed. | Committed raw SQL plan logs in `benchmarks/`. |
| `PERF-LG-003` | Load Testing | Locust steady read/write mix + hot-account burst documenting TPS, P50/P95/P99, and exact machine specs. | Committed Locust report in `benchmarks/`. |

---

## 7. Non-Goals (Summary)
Excluded: hash-chain audit logs, PostgreSQL RLS, human JWT/Argon2 login, Prometheus/Grafana stack, multi-currency FX, Kafka, microservices, custom frontend UI. (See [SCOPE_AND_NON_GOALS.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/SCOPE_AND_NON_GOALS.md)).
