# Second Independent Technical Review — LedgerGuard

- **Date:** 2026-12-26
- **Scope:** Pre-Milestone-0 technical audit of architecture, runtime compatibility, test-loop safety, financial balance consistency, webhook SSRF defense, and idempotency transaction boundaries.
- **Status:** All critical decisions remain **`PROPOSED — AWAITING HUMAN APPROVAL`**. Zero application code, migrations, package installs, Docker configs, or CI workflows were modified.

---

## 1. Findings & Severity Matrix

| ID | Area | Severity | Finding | Supporting Official Sources |
| :--- | :--- | :--- | :--- | :--- |
| `STR-01` | `pytest-asyncio` Loop Scope | **Critical (Bug)** | Earlier docs paired `asyncio_default_test_loop_scope = "function"` with `asyncio_default_fixture_loop_scope = "session"`. Session-scoped `AsyncEngine`/`asyncpg` pools bind futures to the session loop; running tests in function-scoped loops causes `RuntimeError: Task ... got Future attached to a different loop`. | [pytest-asyncio Event Loop Scope](https://pytest-asyncio.readthedocs.io/en/latest/concepts.html#event-loop-scope) |
| `STR-02` | Idempotency `IN_PROGRESS` Observability | **High (Design Precision)** | Under single-transaction `INSERT ... ON CONFLICT DO NOTHING`, PostgreSQL MVCC hides uncommitted `IN_PROGRESS` rows from `SELECT`. Concurrent contenders block on the unique-index lock rather than reading `IN_PROGRESS`, and must hit `SET LOCAL lock_timeout = '200ms'` (`55P03`) and **roll back** before returning `409 Retry-After: 1`. | [PostgreSQL MVCC & Concurrency](https://www.postgresql.org/docs/16/mvcc-intro.html) |
| `STR-03` | Webhook SSRF (TOCTOU & IPv4-Mapped IPv6) | **High (Security)** | Checking DNS before `httpx.post(url)` leaves a DNS-rebinding TOCTOU window, and naive `ipaddress` checks can miss IPv4-mapped IPv6 addresses (`::ffff:127.0.0.1`, `::ffff:169.254.169.254`). | [HTTPX Request Extensions / SNI](https://www.python-httpx.org/) |
| `STR-04` | Financial Balance Consistency | **High (Domain Clarity)** | `GET /v1/accounts/{id}/statement` comparing `balance_minor` to `SUM(journal_lines)` is a **detection/audit** check, not a runtime integrity guarantee. `accounts.balance_minor` is an **authoritative materialized balance** requiring DB `CHECK` constraints, sorted `FOR UPDATE` locking, and least-privilege DB role restrictions. | [PostgreSQL Constraints & Locking](https://www.postgresql.org/docs/16/explicit-locking.html) |
| `STR-05` | FastAPI `max_body_size` Version | **Medium (Accuracy)** | Earlier docs cited `0.163.2 / 0.164.0`. Official FastAPI release notes confirm `max_body_size` was introduced in **FastAPI 0.163** (PR #16781). Distinguish **minimum compatible** (`>=0.163.0`) from **selected baseline** (`>=0.168.0` per brief). | [FastAPI Release Notes](https://fastapi.tiangolo.com/release-notes/) |
| `STR-06` | Python 3.15 Compatibility | **Medium (Runtime)** | `pydantic-core` (`>=2.14`), `SQLAlchemy` (`2.0.52+`/`2.1`), and `greenlet` (`3.5.6+`) support Python 3.15; `asyncpg` and Locust's `gevent` depend on `cp315` PyPI wheels for the target OS/arch (Linux x86_64/arm64, macOS arm64). | [Python Downloads](https://www.python.org/downloads/), [Pydantic](https://docs.pydantic.dev/) |

---

## 2. Corrected Technical Recommendations

1. **FastAPI Version (`STR-05`):**
   - **Verified Fact:** `max_body_size` (app, router, endpoint) was introduced in FastAPI `0.163` (PR #16781), returning `HTTP 413 Content Too Large`.
   - **Proposed Decision:** Minimum compatible `fastapi>=0.163.0`; selected baseline `fastapi>=0.168.0` (exact patch pinned at Milestone 0).
2. **`pytest-asyncio` Event Loop Architecture (`STR-01`):**
   - **Proposed Decision:** Configure `pyproject.toml` with:
     ```toml
     [tool.pytest.ini_options]
     asyncio_mode = "auto"
     asyncio_default_test_loop_scope = "session"
     asyncio_default_fixture_loop_scope = "session"
     ```
     Session-scoped `AsyncEngine` + `asyncpg` pool shares the session loop with all tests; test isolation uses per-test DB transaction rollback or per-test `tenant_id`. *(Fallback if function-scoped test loops are ever needed: `poolclass=NullPool` on test `AsyncEngine`).*
3. **Python Runtime & CI Matrix (`STR-06`):**
   - **Proposed Decision:** `requires-python = ">=3.12"`. Primary Docker/deployment runtime: **Python 3.12** (or **3.13**). GitHub Actions CI matrix: `["3.12", "3.13"]`, adding `3.15` once `pip install --only-binary=:all:` succeeds for `asyncpg` and `gevent`/`locust` on Linux.
4. **Financial Balance Consistency (`STR-04`):**
   - **Proposed Decision:** `accounts.balance_minor` is an **authoritative materialized balance** updated atomically in the same ACID transaction as `journal_entries`/`journal_lines` after `SELECT ... ORDER BY id FOR UPDATE`. Protected by DB `CHECK (allow_overdraft OR (balance_minor >= 0 AND balance_minor - held_minor >= 0))` and a least-privilege DB role for the app (no ad-hoc `UPDATE accounts` outside ledger services). Inconsistencies are detected via `GET /v1/accounts/{id}/statement` (`SUM(journal_lines)` cross-check) and repaired only via compensating journal entries or supervised admin audit.
5. **Webhook SSRF Protection (`STR-03`):**
   - **Proposed Decision:** At registration **and** delivery time: resolve DNS once (`socket.getaddrinfo`), inspect **all** returned IPs, unwrap IPv4-mapped IPv6 (`ip.ipv4_mapped`), reject loopback/private/link-local/cloud-metadata CIDRs (`0.0.0.0/8`, `10.0.0.0/8`, `127.0.0.0/8`, `169.254.0.0/16`, `172.16.0.0/12`, `192.168.0.0/16`, `::1/128`, `fc00::/7`, `fe80::/10`), pin the validated IP in `httpx` (`pinned_url = url.copy_with(host=resolved_ip)` + `Host: original_host` + `extensions={"sni_hostname": original_host}` for HTTPS), and set `follow_redirects=False`. Gate local demo receiver behind `ALLOW_LOCAL_WEBHOOKS=true` (default `false`).
6. **Idempotency Transaction Boundaries (`STR-02`):**
   - **Proposed Decision:** Single-transaction `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING` with `SET LOCAL lock_timeout = '200ms'`:
     - *Identical concurrent keys:* Contender blocks on uncommitted unique-index lock -> hits `55P03` -> **rolls back** -> returns `409 Retry-After: 1`.
     - *Different payload after commit:* Contender locks committed row, detects `request_hash != stored_hash`, rolls back, returns `409 Conflict`.
     - *Completed replay:* Returns stored `response_status` and `response_body`.
     - *Process crash mid-flight:* PostgreSQL automatically rolls back the uncommitted `IN_PROGRESS` row—zero orphaned locks.
     - *External observability:* `IN_PROGRESS` is **not** externally visible via `SELECT` under this model (unlike two-phase autocommit `IN_PROGRESS` + TTL).

---

## 3. Updated Unresolved Decisions (`PROPOSED — AWAITING HUMAN APPROVAL`)
All 11 items in [OPEN_QUESTIONS.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/OPEN_QUESTIONS.md) (`OQ-001`–`OQ-011`) and [ADR-0001.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DECISIONS/ADR-0001.md) / [ADR-0002.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DECISIONS/ADR-0002.md) remain **`PROPOSED — AWAITING HUMAN APPROVAL`**.

---

## 4. Required Tests to Prove Each Critical Design

| Design Area | Required Verification Tests |
| :--- | :--- |
| **`pytest-asyncio` Loop Safety** | Multi-test async suite reusing session-scoped `AsyncEngine`/`asyncpg` pool across >= 10 sequential and concurrent tests with zero `RuntimeError: different loop`. |
| **FastAPI `max_body_size`** | Integration test sending oversized JSON to `/v1/transfers` and oversized CSV to `/v1/recon/batches` (both `Content-Length` and chunked) asserting `HTTP 413`. |
| **Balance Consistency** | 100-worker opposite `A<->B` concurrency test asserting `SUM(debit) == SUM(credit)`, `balance_minor >= 0`, and `balance_minor == SUM(journal_lines)` for every account. |
| **Journal Immutability & Deferred Triggers** | Direct SQL tests proving `UPDATE`/`DELETE`/`TRUNCATE` on posted rows fail, late `journal_lines` inserts fail, unbalanced seals fail, and uncommitted drafts fail at `COMMIT`. |
| **Idempotency** | Concurrent identical-key test (`409 Retry-After: 1` after rollback), different-payload test (`409`), completed-replay test, and simulated mid-TX crash/rollback leaving zero orphaned `IN_PROGRESS` rows. |
| **Webhook SSRF** | Tests for IPv4/IPv6 private/loopback/metadata literals, `::ffff:127.0.0.1` & `::ffff:169.254.169.254`, `302` redirect to `169.254.169.254`, and mocked DNS rebinding (asserting connection targets pinned public IP only). |

---

## 5. Remaining Risks
1. **Python 3.15 Wheel Lag:** If `asyncpg` or `gevent` lacks `cp315` wheels on a developer's OS, local `.venv` (currently `3.15.3`) may require Python 3.12/3.13 or source build tools (`libpq`, C compiler).
2. **Idempotency `lock_timeout` Tuning:** `200ms` is a starting proposal; under heavy hot-account contention, legitimate retries could hit `409 Retry-After: 1` slightly more often—will be tuned/observed in Milestone 2 & 6.
3. **IP-Pinned HTTPS SNI Edge Cases:** `httpx` `sni_hostname` extension behavior with custom proxies or redirects must be verified in Milestone 4 integration tests.
