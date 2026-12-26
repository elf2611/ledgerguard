# Requirements Traceability Matrix — LedgerGuard

| Req ID | PRD Section | Architecture Component | API / DB Component | Test Case | Benchmark / Evidence |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `FR-LG-001` | PRD §5 | `api` auth + `infrastructure` repos | `POST /v1/api-keys`; `tenants`, `api_keys` | Tenant isolation & key revocation tests | Unit/Integration CI |
| `FR-LG-002` | PRD §5 | `schemas` + `application` | `POST /v1/accounts`; `accounts` (`normal_side`) | Account creation & float-rejection tests | Integration CI |
| `FR-LG-003` | PRD §5 | `application` + `infrastructure` | `GET /v1/accounts/{id}/statement` | Balance vs. `SUM(journal_lines)` cross-check test | Integration CI |
| `FR-LG-004` | PRD §5 | `domain` + `infrastructure` | `journal_entries`, `journal_lines` (currency FK + `CHECK`s) | Double-entry, currency-mismatch & overdraft tests | DB/Unit CI |
| `FR-LG-005` | PRD §5 | `infrastructure` / Alembic SQL | PG `BEFORE` + `DEFERRABLE` triggers + `SECURITY DEFINER` | Direct SQL `UPDATE`/`DELETE`/`TRUNCATE`, role-perm & unposted-draft tests | DB Trigger CI |
| `FR-LG-006` | PRD §5 | `application` + `infrastructure` | `POST /v1/transfers` | Atomic transfer & insufficient-funds tests | Integration CI |
| `FR-LG-007` | PRD §5 | `application` + `infrastructure` | `idempotency_keys` (`ON CONFLICT`, scoped `lock_timeout`) | Replay, `409` hash mismatch, `55P03` -> `409 Retry-After` tests | Idempotency CI |
| `FR-LG-008` | PRD §5 | `infrastructure` + `application` | `ORDER BY id FOR UPDATE` + `40P01`/`40001` retries | Opposite `A<->B` concurrency tests | Proof 1 (`benchmarks/`) |
| `FR-LG-009` | PRD §5 | `domain` FSM + `application` | `POST /v1/payment-chains*`; `payment_chains`, `payment_legs` | `authorize`/`capture`/`reverse`/`FAILED` & hold-invariant tests | Integration CI |
| `FR-LG-010` | PRD §5 | `infrastructure` Redis Lua | Redis 7 `EVALSHA` token bucket | `429` rate-limit & Redis-down tests | Integration CI |
| `FR-LG-011` | PRD §5 | `workers/outbox_relay` | `outbox_events` (`lease_until`, `claim_token`), `/replay` | Lease recovery, stale fencing, HMAC, DLQ, demo receiver dedup | Proof 2 (`benchmarks/`) |
| `FR-LG-012` | PRD §5 | `workers/recon_worker` | `POST /v1/recon/batches`, `GET .../discrepancies`; `recon_*` | All 5 discrepancy classes, composite FK & cursor pagination | Proof 3 (`benchmarks/`) |
| `FR-LG-013` | PRD §5 | `api` observability | `GET /health`, `GET /metrics` | DB/Redis up/down readiness tests | Integration CI |
| `NFR-LG-001` | PRD §6 | `infrastructure` + `application` | PostgreSQL truth; Redis ephemeral | Redis-flush balance preservation test | Architecture + CI |
| `NFR-LG-002` | PRD §6 | `schemas` + `domain` | `StrictInt` + `BIGINT` minor units | `mypy --strict` + float rejection tests | Static + Unit CI |
| `NFR-LG-003` | PRD §6 | `api` FastAPI config | Native `max_body_size` (`fastapi>=0.164.0`) | `413 Content Too Large` tests | Integration CI |
| `SEC-LG-001` | PRD §6 | `infrastructure/security` | `SHA-256`, `AES-256-GCM` webhook secrets, redaction | Key hash, AAD-tamper, rotation & log-redaction tests | Security CI |
| `SEC-LG-002` | PRD §6 | `infrastructure/ssrf` + `outbox_relay` | `trust_env=False`, IP pinning, `sni_hostname` | IPv4/IPv6/mapped, 302, DNS rebind & proxy-bypass tests | Security CI |
| `PERF-LG-001` | PRD §6 | End-to-end API | `POST /v1/transfers` + `idempotency_keys` | 100 workers / 5,000 transfers suite | Proof 1 (`benchmarks/`) |
| `PERF-LG-002` | PRD §6 | `recon_worker` SQL | `journal_*` + `recon_*` indexes | 100k–250k row `EXPLAIN (ANALYZE, BUFFERS)` | Proof 3 (`benchmarks/`) |
| `PERF-LG-003` | PRD §6 | Full Docker stack | Read/write mix + hot-account burst | Locust TPS & P50/P95/P99 report | Proof 4 (`benchmarks/`) |
