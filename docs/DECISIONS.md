# Architecture & Engineering Decisions — LedgerGuard

> **Note:** LedgerGuard is a simulated double-entry financial ledger portfolio project, not a regulated payment system. Entries follow: **What we built | Why this design | Alternatives rejected | What broke & how we fixed it**.

---

## M0 — Database Schema, Triggers & `SECURITY DEFINER` Posting
- **What we built:** 11 physical tables in dedicated `ledgerguard` schema, composite `(tenant_id, id, currency)` FKs, immutability + deferred unposted-draft triggers, least-privilege roles (`ledgerguard_definer` `NOLOGIN`, `ledgerguard_app`, `ledgerguard_migrator`), and `SECURITY DEFINER` `ledgerguard.post_journal(...)`.
- **Why this design:** PostgreSQL 16 is the sole source of financial truth. Blocking direct `UPDATE` on `accounts` and direct `INSERT`/`UPDATE`/`DELETE` on `journal_entries`/`journal_lines` for `ledgerguard_app` prevents ad-hoc app bugs from drifting materialized balances from journal lines.
- **Alternatives rejected:** App-managed balance updates with broad `UPDATE accounts` grants (weaker DB enforcement); trigger-maintained balances on `journal_lines` (high deadlock risk when callers insert lines out of account-ID order).
- **What broke & how we fixed it:** Temporary ownership handoff (`m03_grant_handoff.sql` / `m03_revoke_handoff.sql`) was added so `ledgerguard_migrator` can create `ledgerguard_definer`-owned functions during migrations without retaining `definer` membership afterward.

## M1 — Tenancy, API Keys, Fail-Closed Redis Rate Limiting & Accounts
- **What we built:** `lg_live_...` SHA-256 hashed API keys (`hmac.compare_digest`), `admin`/`read_write` scopes, last-admin protection, Redis 7 Lua `TIME` token-bucket rate limiter (fail-closed `503`), zero-opening-balance `CREDIT`/`DEBIT` accounts, keyset-paginated statements with `REPEATABLE READ READ ONLY` full-ledger reconciliation, and 1 MiB `max_body_size` enforcement.
- **Why this design:** Tenant identity is derived exclusively from the authenticated key; Redis is used strictly for ephemeral rate limiting (never authoritative balances or idempotency keys).
- **Alternatives rejected:** Fail-open rate limiting (risks abuse during Redis outages); offset pagination (O(N) degradation and page drift); client-supplied opening balances.
- **What broke & how we fixed it:** `tenants.lock_tenant()` initially used `FOR UPDATE`, which conflicted with PostgreSQL `FOR KEY SHARE` FK locks from concurrent `idempotency_keys` inserts (see M2 Hardening F-03).

## M2 — Idempotency (`OQ-004`), Ordered Locking, Bounded Retries & `POST /v1/transfers`
- **What we built:**
  - Pure stdlib-only transfer domain rules (`CREDIT->CREDIT` and `DEBIT->DEBIT` only, signed `BIGINT` bounds, stripped external references, canonical `(method, route_template, payload)` SHA-256 request hashing).
  - Bounded `40P01`/`40001` retry runner (`max_attempts=5`, `base=10ms`, `max=200ms`, full jitter, fresh Unit of Work per attempt).
  - Single-transaction `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING` idempotency with scoped `200ms` `lock_timeout` (`55P03` -> `409 Retry-After: 1` on acquisition only, immediately reset to `'0'`).
  - Migration `004` (`journal_entries.external_reference`, 8-arg `post_journal`, narrowly scoped `SECURITY DEFINER` `ledgerguard.lock_accounts_for_transfer`) and Migration `005` (M2 hardening).
  - `POST /v1/transfers` returning `201 Created` with `journal_entry_id`, emitting versioned `transfer.posted` (`schema_version: 1`) outbox events atomically.
- **Why this design:** Single-transaction idempotency eliminates orphaned `IN_PROGRESS` rows on crash without needing a TTL sweeper. Keeping `ledgerguard_app` without `UPDATE` on `accounts` required `lock_accounts_for_transfer` (`SECURITY DEFINER`) so the app can inspect fresh `normal_side`/balances under `ORDER BY id FOR UPDATE` while preserving least privilege.
- **Alternatives rejected:** Granting `UPDATE` on `accounts` to `ledgerguard_app` (weakens DB write protection); allowing mixed `CREDIT <-> DEBIT` direct transfers (mathematically unbalanced for a 2-line value-conserving transfer); retrying all `DBAPIError`s or `55P03` (masks bugs and breaks `OQ-004`).
- **What broke & how we fixed it (M2 Hardening F-01 through F-09):**
  1. **F-01 (`post_journal` cross-tenant locking):** `post_journal()` originally locked matched `accounts` rows before checking `tenant_id` (`42501`). Migration `005` filters `WHERE a.tenant_id = p_tenant_id` **before** `FOR UPDATE`, so foreign accounts are never locked and return `P0002` identically to nonexistent accounts.
  2. **F-02 (Missing `journal_entry_id` in outbox payload):** `CreateTransferUseCase` built the outbox payload before `post_journal()` generated `v_entry_id`. Migration `005` authoritatively merges `journal_entry_id` inside `post_journal()` (`p_outbox_payload || jsonb_build_object('journal_entry_id', v_entry_id::TEXT)`), preventing caller spoofing.
  3. **F-03 (`tenants.lock_tenant` FK contention):** Changed `lock_tenant()` from `FOR UPDATE` to `FOR NO KEY UPDATE` so concurrent admin-key revocations remain serialized without blocking `FOR KEY SHARE` FK inserts on `idempotency_keys`.
  4. **F-04 & F-05 (Real concurrency proof):** Replaced/augmented mocked retry & single-session lock tests with real PostgreSQL `40001` (`REPEATABLE READ` conflict) retry recovery and `pg_stat_activity` lock-wait observation on `lock_accounts_for_transfer`.
  5. **F-06 (Locking round-trip trade-off & retry dispatch):** Retained `lock_accounts_for_transfer` (1 extra DB round-trip per transfer) as a deliberate security/domain-purity trade-off (also reused for M3 holds); simplified 4-way retry dispatch in `CreateTransferUseCase`.
  6. **F-07 & F-08 (`lock_timeout` centralization & `22003` mapping):** Centralized `SET LOCAL lock_timeout` through `SqlAlchemyUnitOfWork.set_local_lock_timeout`, and mapped SQLSTATE `22003` (`numeric_value_out_of_range`) in `SqlAlchemyLedgerRepository` to `InvalidTransferAmountError`.

## M3 — Two-Leg Payment-Chain FSM (`authorize` -> `capture` / `reverse`)
- **What we built:**
  - Pure stdlib-only payment-chain domain FSM (`app/domain/payment_chains.py`: 1–2 legs, `DEBIT_HOLD`-only creation, deterministic `chain_id:seq_no:op` leg keys, chain-wide single-tenant & `normal_side` validation, per-source hold aggregation, capture/reversal line builders, structured reversal feasibility pre-validation).
  - Migration `006_payment_chain_holds_and_grants.py`: `SECURITY DEFINER` `ledgerguard.adjust_account_holds(UUID, CHAR(3), JSONB)` owned by `ledgerguard_definer` (`GRANT UPDATE (held_minor)` to `ledgerguard_definer` only; zero `UPDATE` on `accounts` for `ledgerguard_app`), column-restricted `UPDATE (status, failure_reason)` on `payment_chains` and `UPDATE (status)` on `payment_legs`, and partial unique index `uq_journal_entries_payment_chain_ref` preventing duplicate capture/reversal entries per chain.
  - Application use cases (`CreatePaymentChainUseCase`, `AuthorizePaymentChainUseCase`, `CapturePaymentChainUseCase`, `ReversePaymentChainUseCase`) enforcing global lock order `idempotency_keys -> payment_chains -> accounts (asc)`, bounded `40P01`/`40001` retries, and versioned `payment_chain.captured` / `payment_chain.reversed` outbox events.
  - Thin `/v1/payment-chains` FastAPI router with `StrictInt` schemas, non-empty transition body rejection (`422 INVALID_PAYMENT_CHAIN`), post-commit zero-cardinality metrics, and full HTTP E2E/concurrency tests.
- **Why this design:**
  - Returning a structured `(applied, outcome_code, failed_account_id)` result from `adjust_account_holds()` instead of raising `P0001` keeps the PostgreSQL transaction healthy on expected insufficient funds so `payment_chains='FAILED'`, `payment_legs='FAILED'`, and `idempotency_keys='COMPLETED' (200)` commit atomically in one transaction without `25P02` or `SAVEPOINT` XID overhead.
  - Locking **all** distinct leg accounts (`source ∪ dest`) in ascending UUID order before releasing holds and calling `post_journal()` eliminates `B -> A` vs `A -> B` deadlock cycles against concurrent M2 direct transfers and prevents concurrent drains between hold release and journal posting.
  - Pre-validating `CAPTURED -> REVERSED` feasibility under held `FOR UPDATE` locks lets insufficient destination funds commit a deterministic `422 INSUFFICIENT_FUNDS` idempotency record cleanly (same key replays `422`; new key retries once funded) while keeping `post_journal()` unweakened as the authoritative DB posting boundary.
- **Alternatives rejected:** Raising `P0001` inside `adjust_account_holds()` (aborts TX with `25P02`); using `SAVEPOINT` subtransactions (extra XID overhead under concurrency); granting direct `UPDATE (held_minor)` to `ledgerguard_app` (breaks Approach C least privilege); ignoring unexpected bodies on transition endpoints (risks silent misinterpretation of partial-capture payloads).
- **What broke & how we fixed it:**
  - `test_m0_2_schema.py` (`alembic check`) caught missing `uq_journal_entries_payment_chain_ref` in SQLAlchemy `JournalEntry.__table_args__`; aligned `models.py` with Migration `006`.
  - `test_m2_hardening.py` and `scripts/bootstrap_tenant.py` referenced the previous head `005_harden_post_journal`; pinned `test_m2_hardening.py` to `005_harden_post_journal` and updated `bootstrap_tenant.py` `EXPECTED_MIGRATION_HEAD` to `006_payment_chain_holds`.
  - Concurrent `capture` vs. `reverse` on an `AUTHORIZED` chain has two legal serialized FSM outcomes (`capture -> CAPTURED` then `reverse -> REVERSED` both `200`, OR `reverse -> REVERSED` `200` then `capture -> 409`); E2E concurrency tests verify both legal paths and final ledger/outbox state.
