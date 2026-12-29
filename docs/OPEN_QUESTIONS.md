# Open Questions & Unresolved Decisions

All critical architectural, schema, security, and governance decisions not settled in [PROJECT_REQUIREMENTS_BRIEF.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/source/PROJECT_REQUIREMENTS_BRIEF.md) are tracked here.

> **Governance Rule:** Items marked **`PROPOSED — AWAITING HUMAN APPROVAL`** must not be silently finalized.

---

## Critical Questions

### OQ-001: LedgerGuard Table Count Discrepancy (10 vs. 11 Tables)
- **Classification:** Critical | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** Preserve all **11 physical tables** (`tenants`, `api_keys`, `accounts`, `journal_entries`, `journal_lines`, `payment_chains`, `payment_legs`, `idempotency_keys`, `outbox_events`, `recon_batches`, `recon_items`), plus a session-scoped `TEMP` staging table (`ON COMMIT DROP`) for CSV `COPY`.

### OQ-002: Financial Balance Consistency (`accounts.balance_minor` vs. `journal_lines`)
- **Classification:** Critical | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Context:** `accounts.balance_minor` is an authoritative materialized balance. `CHECK (balance_minor >= 0)` does not guarantee equality with `journal_lines`, and `/statement` cross-checks only detect drift.
- **Recommended Solution:** Compare Approach A (app-managed under `ORDER BY id FOR UPDATE`), Approach B (trigger-maintained), and Approach C (dedicated `ledgerguard` schema `SECURITY DEFINER` posting function owned by `NOLOGIN`, non-superuser `ledgerguard_definer` with `SET search_path = pg_catalog, ledgerguard, pg_temp`, `REVOKE CREATE ON SCHEMA ledgerguard FROM PUBLIC`, atomic `REVOKE ALL FROM PUBLIC` + `GRANT EXECUTE` to `ledgerguard_app`, and no direct `UPDATE accounts` for `ledgerguard_app`). **Recommend Approach C** for strongest DB-level write protection, awaiting human sign-off.

### OQ-003: Deferred Constraint Trigger Mechanism for Draft-to-Posted Sealing
- **Classification:** Critical | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** Hybrid `BEFORE` immutability triggers + `BEFORE INSERT` late-line check + `BEFORE UPDATE` balanced-lines seal check + `AFTER INSERT OR UPDATE ... DEFERRABLE INITIALLY DEFERRED` unposted-draft guard.

### OQ-004: Idempotency `IN_PROGRESS` Transaction Visibility & `lock_timeout` Scope
- **Classification:** Critical | **Status:** `APPROVED`
- **Approved Solution:** Single-transaction `INSERT ... ON CONFLICT DO NOTHING` with `SET LOCAL lock_timeout = '200ms'` scoped **strictly** to idempotency key acquisition, immediately reset (`SET LOCAL lock_timeout = '0'`) before account locking. Only `55P03` during key acquisition maps to `ROLLBACK` + `409 Retry-After: 1`. Uncommitted `IN_PROGRESS` rows are hidden by MVCC; crashed writers roll back automatically. `request_hash` includes `(method, route_template, canonical_json_body)` and `40P01`/`40001` retries restart from idempotency acquisition after full rollback.

### OQ-005: Webhook SSRF Protection Depth & `trust_env=False`
- **Classification:** Critical | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** `httpx.AsyncClient(trust_env=False, follow_redirects=False)` + single DNS resolution (`socket.getaddrinfo`) + unwrapping IPv4-mapped IPv6 (`ip.ipv4_mapped`) + blocking private/loopback/link-local/metadata CIDRs + IP pinning (`pinned_url` + `Host` + `sni_hostname` extension), with `ALLOW_LOCAL_WEBHOOKS=true` only in local Docker Compose.

### OQ-012: Account Normal-Balance Convention (`normal_side` vs. Uniform Credit-Normal)
- **Classification:** Critical | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Context:** Two-leg payment chains involve both customer wallets (liabilities, credit-normal) and external clearing accounts (potentially asset/debit-normal).
- **Recommended Solution:** Add `accounts.normal_side IN ('CREDIT', 'DEBIT')` (default `'CREDIT'` for customer liability wallets; `'DEBIT'` for asset/external clearing/fee accounts), computing `balance = total_credits - total_debits` for `CREDIT` and `balance = total_debits - total_credits` for `DEBIT`. *(If uniform credit-normal is chosen instead, clearing accounts must use `allow_overdraft=true`, which is a documented limitation.)*

### OQ-013: Outbox Lease Recovery & Encrypted Webhook Secrets
- **Classification:** Critical | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** Outbox `PENDING -> PROCESSING (lease_until=60s, claim_token) -> DELIVERED | PENDING | DLQ` with short claim/completion TXs and strict `15s` total HTTP deadline outside TX, plus stable `event_id` receiver deduplication; `tenants.webhook_secret_ciphertext` encrypted with **AES-256-GCM** (`base64(nonce_12B || ciphertext_tag)`, `os.urandom(12)` probabilistic uniqueness, NIST $2^{32}$ limit, rotate `kid` at $10^6$ encryptions or 90 days cumulatively across all workers, tenant-bound AAD `f"{tenant_id}:{kid}"`, key in env/secret manager).

---

## High, Medium & Low Questions

### OQ-006: Python Runtime Target (`3.12` / `3.13` vs. `3.15.3`)
- **Classification:** High | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** `requires-python = ">=3.12"`, primary Docker target **Python 3.12/3.13**, GitHub Actions CI matrix `["3.12", "3.13"]` (plus `3.15` once `--only-binary=:all:` wheel availability for `asyncpg` and `gevent`/`locust` is confirmed).

### OQ-007: FastAPI Version & Native `max_body_size`
- **Classification:** High | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** Minimum compatible **`0.164.0`** (verified from official Nov 18, 2026 release notes, PR #16781); target baseline **`0.168+`** per brief; exact patch pinned at Milestone 0.

### OQ-008: SQLAlchemy 2.1 `asyncio` Installation Requirement
- **Classification:** High | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** Require `sqlalchemy[asyncio]` (`greenlet` not auto-installed in 2.1) and explicit `postgresql+asyncpg://` URLs.

### OQ-009: Repository Boundaries (LedgerGuard vs. EvalGate)
- **Classification:** High | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** Separate repositories (`ledgerguard`, `evalgate`, `evalgate-demo-app`).

### OQ-010 & OQ-011: Existing Starter Code in `app/` & Provisional EvalGate Thresholds
- **Classification:** Medium / Low | **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Recommended Solution:** Preserve `app/` untouched until Milestone 1; keep EvalGate thresholds provisional in `evalgate.yaml`.
