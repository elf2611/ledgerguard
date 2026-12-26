# Test Strategy — LedgerGuard

## 1. Test Pyramid, Loop Config & Temporary PostgreSQL Setup
- **Framework:** `pytest` + `pytest-asyncio` (`asyncio_mode = "auto"`, `asyncio_default_test_loop_scope = "session"`, `asyncio_default_fixture_loop_scope = "session"`). Matching `session` loop scopes prevent `asyncpg` cross-loop `Future` errors.
- **Temporary PostgreSQL & Multi-Worker Setup:**
  - Ephemeral per-test-module disposable databases (`ledgerguard_test_*`) on the dedicated isolated **`postgres_test`** Docker Compose container (`127.0.0.1:5433`, separate volume `ledgerguard_pgdata_test`), never touching the persistent development `postgres` container (`127.0.0.1:5432`).
  - `tests/integration/db_harness.py` fails safely if `LEDGERGUARD_TEST_PG_PORT == 5432`, `LEDGERGUARD_TEST_PG_SERVICE == "postgres"`, or host is non-local, and never falls back to `DATABASE_URL` or `MIGRATOR_DATABASE_URL`.
  - Single-connection tests isolate state via transaction rollback or unique `tenant_id` per test.
  - **Multi-worker / concurrency / lease-recovery tests** use independent `AsyncEngine` connection pools (committing real transactions across concurrent asyncio tasks or separate worker processes) and clean up by `tenant_id` or schema truncation.
- **Static Gates:** `ruff check`, `ruff format --check`, `mypy --strict` (plus `domain` import-boundary test ensuring zero `fastapi`/`sqlalchemy`/`redis`/`httpx` imports in `app/domain/`).

---

## 2. Mandatory Test Categories & Negative Coverage

| Category | Required Verification Cases |
| :--- | :--- |
| **Auth, Scopes & Rate Limiting** | `lg_live_...` creation (one-time plaintext), explicit revocation, concurrent admin-key revocation serialization (`FOR UPDATE` tenant lock, `409` on last active admin), `admin` vs `read_write` (`403`), Redis Lua `TIME` token bucket (`EVALSHA` + `SCRIPT FLUSH` `NoScriptError` recovery), concurrent workers, fail-closed `503` on Redis outage. |
| **Accounts, Statements & Ops** | Required `normal_side` (`CREDIT`/`DEBIT`), overdraft rules, zero opening balance (`extra="forbid"`), keyset pagination boundaries, two-tenant isolation (`404`), full-ledger reconciliation + mismatch detection, `/health` (`200`/`503`), secret-free `/metrics`, normal & chunked `413` `max_body_size`, `404` regression tests for retired starter routes. |
| **Tenant Isolation & Composite FKs** | Cross-tenant `payment_legs` (`source_account_id`, `dest_account_id`, `chain_id`) must fail; cross-tenant `recon_items` (`batch_id`, `journal_entry_id`) must fail; journal currency mismatch must fail; duplicate `payment_legs` `seq_no` must fail; invalid chain completion (0 or >2 legs / mismatched sum) must fail. |
| **DB Triggers & Permissions** | Posted `UPDATE`/`DELETE`/`TRUNCATE` fails; late `journal_lines` insert fails; unbalanced seal fails; uncommitted draft fails at `COMMIT`; direct `UPDATE accounts` by `ledgerguard_app` fails; `SECURITY DEFINER` `SET search_path = pg_catalog, ledgerguard, pg_temp` blocks `pg_temp` table/type shadowing and `PUBLIC` `EXECUTE` is revoked. |
| **Concurrency & Holds** | 100-worker `A<->B` transfers reconcile `balance_minor` against `SUM(journal_lines)` with zero negative `available_minor`; payment holds reconcile across `authorize` -> `capture` -> `reverse`, preventing double capture, double release, spending held funds, and invalid reversals. |
| **Idempotency & Lock Timeout** | Scoped `200ms` `lock_timeout` (`55P03`) maps to rollback + `409 Retry-After: 1`; `lock_timeout` resets before account locking; unrelated lock errors are not mapped to idempotency conflicts; payload mismatch returns `409`; completed replay returns stored status/body; mid-TX crash leaves zero orphaned keys. |
| **Outbox Leases & Webhooks** | Expired `PROCESSING` leases (`lease_until < NOW()`) recover and re-claim; stale worker with outdated `claim_token` is fenced (`0` rows updated); bounded HTTP timeouts (`~20s` < `60s` lease); duplicate webhook deliveries deduplicated by demo receiver on stable `event_id`. |
| **Security & SSRF** | Encrypted `webhook_secret_ciphertext` never appears in API responses or `structlog` logs; concurrent encryptions produce distinct 96-bit nonces; tampered ciphertext & wrong-tenant AAD fail; key rotation (`kid`) works; SSRF blocks IPv4/IPv6 private/loopback/metadata, `::ffff:127.0.0.1`, `302` redirects, DNS rebinding, and `HTTP_PROXY` env bypass (`trust_env=False`). |
