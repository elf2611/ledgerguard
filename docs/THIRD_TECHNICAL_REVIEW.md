# Third Technical Review — LedgerGuard

- **Date:** 2026-12-26
- **Scope:** Pre-implementation architecture, database tenant-isolation, balance consistency, payment holds, outbox lease recovery, webhook secret encryption, FastAPI `0.164.0`, scoped idempotency, SSRF `trust_env=False`, and test strategy corrections.
- **Status:** All critical engineering recommendations remain **`PROPOSED — AWAITING HUMAN APPROVAL`**. Zero application code, migrations, or package installations were performed.

---

## 1. Corrections Applied & Official Verification

| Area | Issue Identified | Correction Applied | Official Verification |
| :--- | :--- | :--- | :--- |
| **Architecture Dependency Direction** | `ARCHITECTURE.md` had `application/services -> domain -> infrastructure` (coupling domain to infra). | Redesigned to Clean Dependency Inversion (`api -> application -> domain <- infrastructure`, wired at composition root). `domain` has zero framework/I/O imports. | Updated `ARCHITECTURE.md` & `REQUIREMENTS_TRACEABILITY.md`. |
| **DB Tenant Isolation & Currency Consistency** | `payment_legs` lacked `currency` and FKs to `accounts`; `payment_chains` lacked `UNIQUE (tenant_id, id, currency)`; `recon_items` lacked composite FKs; `journal_entries` lacked `currency`. | Added `currency` + `UNIQUE (tenant_id, id, currency)` on `payment_chains` and `journal_entries`; composite FKs on `payment_legs`, `journal_lines`, and `recon_items`; `UNIQUE (tenant_id, chain_id, seq_no)` and `source_account_id <> dest_account_id`. Preserved all 11 physical tables. | Updated `DATABASE.md` & `DOMAIN_MODEL.md`. |
| **Balance Consistency & Accounting Convention** | Needed comparison of app-managed vs. triggers vs. `SECURITY DEFINER` function, plus explicit normal-balance convention. | Evaluated A, B, and C (`ledgerguard` schema, `NOLOGIN` `ledgerguard_definer` owner, `REVOKE CREATE ON SCHEMA ... FROM PUBLIC`, `SET search_path = pg_catalog, ledgerguard`, qualified names, `REVOKE ALL FROM PUBLIC`, `GRANT EXECUTE` to `ledgerguard_app`). Added `normal_side IN ('CREDIT','DEBIT')` (`OQ-012`). | [PostgreSQL 16 SECURITY DEFINER](https://www.postgresql.org/docs/16/sql-createfunction.html) |
| **Payment Hold Invariants** | Needed exact hold lifecycle and double-capture/double-release guards. | Documented `held_minor`, `available_minor = balance_minor - held_minor`, `authorize`, `capture`, `reverse` (`AUTHORIZED` vs. `CAPTURED`), `FAILED`, and DB/lock invariants. | Updated `DOMAIN_MODEL.md` & `TEST_STRATEGY.md`. |
| **Outbox Worker Reliability** | Lacked `PROCESSING` lease, stale-worker fencing, and non-TX HTTP boundary. | Added `PROCESSING`, `lease_until`, `claim_token`, `last_error`; 3-phase lifecycle (short Claim TX -> bounded HTTP outside TX -> fenced Outcome TX); at-least-once receiver dedup. | Updated `DATABASE.md`, `DOMAIN_MODEL.md`, `RELIABILITY_AND_OPERATIONS.md`. |
| **Webhook Secret Encryption** | `tenants.webhook_secret TEXT` was plaintext. | Replaced with `webhook_secret_ciphertext` + `webhook_secret_kid` using **AES-256-GCM**, unique 96-bit nonce, tenant-bound AAD (`f"{tenant_id}:{kid}"`), env keyring, rotation, and log/API redaction (`OQ-013`). | Updated `DATABASE.md`, `SECURITY_THREAT_MODEL.md`, `ADR-0002.md`. |
| **FastAPI Version** | Cited `0.163.0` instead of `0.164.0`. | Corrected to **`0.164.0`** (Nov 18, 2026, PR #16781) as minimum compatible, **`0.168+`** as target baseline, exact pin at Milestone 0. | [FastAPI Release Notes](https://fastapi.tiangolo.com/release-notes/) |
| **Idempotency `lock_timeout`** | `200ms` timeout could leak into account locking. | Scoped `SET LOCAL lock_timeout = '200ms'` strictly to key acquisition, immediately reset to `'0'` before account locking; only key-acquisition `55P03` maps to `ROLLBACK` + `409 Retry-After: 1`. | Updated `RELIABILITY_AND_OPERATIONS.md`, `ADR-0002.md`, `OPEN_QUESTIONS.md`. |
| **SSRF `trust_env=False` & `sni_hostname`** | Needed proxy-bypass defense and verified TLS SNI behavior. | Verified `httpx.AsyncClient(trust_env=False, follow_redirects=False)` ignores `HTTP_PROXY`/`HTTPS_PROXY`/`SSL_CERT_FILE`, and `extensions={"sni_hostname": host}` preserves TLS cert verification when connecting to pinned IP. | [HTTPX Docs](https://www.python-httpx.org/) |

---

## 2. Decisions Remaining `PROPOSED — AWAITING HUMAN APPROVAL`
All 13 items in [OPEN_QUESTIONS.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/OPEN_QUESTIONS.md) (`OQ-001`–`OQ-013`) and [ADR-0001.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DECISIONS/ADR-0001.md) / [ADR-0002.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DECISIONS/ADR-0002.md) await your sign-off before Milestone 0 begins.
