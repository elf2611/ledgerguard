# Milestone 2 Implementation Plan — LedgerGuard

- **Milestone:** M2 — Idempotency, Ordered Locking & Direct Transfers
- **Status:** `APPROVED` (OQ-004 and Decisions D-1 through D-4 signed off)
- **Baseline:** Branch `feat/m0-foundation`, HEAD `ed246c2` (`test: complete M1 operational release hardening`), clean working tree.
- **Architecture:** Clean Modular Monolith (`api -> application -> domain <- infrastructure`, wired at `app/main.py` composition root). `app/domain/` remains strictly stdlib-only.
- **Mentorship Lane Alignment (`AGENTS.md`):**
  - **Core Lane (User implements critical retry, idempotency, ordered-locking, and transaction orchestration logic in `M2.2`–`M2.4`; assistant provides design, pseudocode, hints, failing tests, and strict diff review — never generates those implementations upfront):**
    1. Bounded `40P01`/`40001` retry loop with full-transaction rollback and jitter (`M2.2`).
    2. `INSERT ... ON CONFLICT DO NOTHING` idempotency acquisition, scoped `200ms` `lock_timeout` (`55P03`), and exact replay/conflict handling (`M2.3`).
    3. Ascending UUID account lock ordering (`ORDER BY id FOR UPDATE`) and transfer transaction orchestration (`M2.4`).
  - **Boilerplate & Domain Foundation Lane:** Pure domain rules (`M2.1`), migration `004` scaffolding, Pydantic v2 transfer schemas, error handlers, FastAPI router wiring, metrics counters, and integration test fixtures.

---

## 1. Scope & Non-Goals

### In Scope (M2)
1. **Deterministic Idempotency Framework** backed by `ledgerguard.idempotency_keys`:
   - Required `Idempotency-Key` header on `POST /v1/transfers`.
   - Tenant-scoped key uniqueness `(tenant_id, key)`.
   - Deterministic SHA-256 `request_hash` over `(method, route_template, canonical_json_payload)`.
   - Single-transaction `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING` with scoped `200ms` `lock_timeout`.
   - Exact replay (`201` + stored JSON body) on same key + same hash, `409 Conflict` on same key + different hash, and `409 Conflict` + `Retry-After: 1` on `55P03` during key acquisition.
2. **Ordered Account Locking & Transfer Validation:**
   - Tenant-scoped `SELECT ... FROM ledgerguard.accounts WHERE tenant_id = :tid AND id = ANY(:ids) ORDER BY id FOR UPDATE`.
   - Reject identical `from_account_id == to_account_id`, cross-tenant or missing accounts (`404`), currency mismatch (`422`), incompatible `normal_side` combinations (`422`), non-positive/float amounts (`422`), and insufficient `available_minor` (`422`).
3. **Direct Transfers (`POST /v1/transfers`):**
   - Atomic Account A -> Account B transfer creating exactly 1 balanced `journal_entries` row and 2 `journal_lines` via `ledgerguard.post_journal(...)` (`SECURITY DEFINER`).
   - Returns `201 Created` with `{"journal_entry_id": "...", "status": "POSTED"}`.
4. **Bounded Retry Policy for Transient Concurrency Errors:**
   - Retries **only** PostgreSQL SQLSTATE `40P01` (`deadlock_detected`) and `40001` (`serialization_failure`).
   - Full transaction rollback before each retry, bounded max attempts with exponential backoff + full jitter, and `503 Service Unavailable` on exhaustion.
5. **Observability:**
   - Add secret-free, zero-cardinality counters to `OperationalMetrics` (`transfers_total`, `db_retries_total`).

### Non-Goals (Explicitly Excluded from M2)
- Payment-chain FSM (`POST /v1/payment-chains`, `authorize`, `capture`, `reverse`) — **M3**.
- Outbox relay worker, `SKIP LOCKED`, HMAC signing, SSRF guard, demo receiver — **M4**.
- T+1 settlement CSV reconciliation — **M5**.
- Locust load tests and 100-worker/5,000-transfer benchmark reports — **M6**.
- Redis caching of balances or idempotency keys (strictly forbidden).
- Multi-currency FX, funding/deposit endpoints, or custom UIs.

---

## 2. Current Implementation Inspection Summary

Inspected on `feat/m0-foundation` @ `ed246c2`:

| Component | Observed Reality in Codebase | M2 Impact |
| :--- | :--- | :--- |
| **`idempotency_keys` (`001_initial_schema.py`)** | Exists with `UNIQUE (tenant_id, key)`, `CHECK (status IN ('IN_PROGRESS', 'COMPLETED'))`, consistency `CHECK`, and `ledgerguard_app` grants `SELECT, INSERT, UPDATE (status, response_status, response_body)` (no `DELETE`). | Ready to use without migration. Lack of `DELETE` grant aligns with single-TX rollback. |
| **`ledgerguard.post_journal(...)` (`002_triggers_and_posting_fn.py`)** | `SECURITY DEFINER` owned by `ledgerguard_definer`, `EXECUTE` granted to `ledgerguard_app`. Signature: `(p_tenant_id UUID, p_currency CHAR(3), p_reference_type TEXT, p_reference_id UUID, p_lines JSONB, p_outbox_event_type TEXT DEFAULT NULL, p_outbox_payload JSONB DEFAULT NULL) RETURNS UUID`. Internally locks accounts `ORDER BY a.id FOR UPDATE OF a`, validates balance/overdraft/currency/tenant, updates `balance_minor`, inserts draft + lines, seals `posted_at`, optionally writes `outbox_events`. | Ready to use. **Must** be preceded by a tenant-scoped `ORDER BY id FOR UPDATE` lock in the repository so cross-tenant IDs never get locked or leak `42501` instead of `404`, and so `normal_side` is known before building `p_lines`. |
| **`journal_entries.reference_id` (`001_initial_schema.py`)** | `reference_type TEXT NOT NULL`, `reference_id UUID NOT NULL`. **No text `reference` column exists on `journal_entries`.** | **Gap flagged in Section 12 (Decision D-1):** `POST /v1/transfers` accepts string `"reference": "inv-123"`. |
| **`accounts` & `Account` entity** | `balance_minor`, `held_minor`, `allow_overdraft`, `normal_side IN ('CREDIT', 'DEBIT')`. `Account.available_minor = balance_minor - held_minor`. DB `CHECK`: `allow_overdraft OR (balance_minor >= 0 AND balance_minor - held_minor >= 0)`. | Available-balance math is already aligned across DB check, `post_journal()`, and `app/domain/entities.py`. |
| **`SqlAlchemyUnitOfWork` (`app/infrastructure/db/uow.py`)** | Manages `AsyncSession` with `tenants`, `api_keys`, `accounts`, `begin_repeatable_read_readonly()`, `commit()`, `rollback()`. **No retry policy, no `lock_timeout` helper, no `idempotency` or `ledger` repos yet.** | Extend `UnitOfWorkPort` & `SqlAlchemyUnitOfWork` with `idempotency`, `ledger`, and `set_local_lock_timeout(...)`. |
| **Auth & Rate Limiting (`app/api/dependencies.py`)** | `get_rate_limited_api_key` authenticates `lg_live_...` via `hmac.compare_digest` and runs Redis 7 Lua fail-closed token bucket. | Reuse directly on `POST /v1/transfers` (`read_write` and `admin` scopes allowed). |
| **Error Handling (`app/api/errors.py`)** | Maps `DomainError` subclasses to `{"error": {"code": ..., "message": ...}}`. | Add handlers for M2 domain exceptions (`409` conflict, `409` + `Retry-After: 1`, `422` same-account/normal-side, `503` retry exhaustion). |
| **Test Infrastructure (`tests/integration/db_harness.py`)** | Disposable `ledgerguard_test_*` DBs on isolated `postgres_test` (`127.0.0.1:5433`), never touching dev port `5432`. | Reuse directly for all M2 integration & concurrency tests. |

---

## 3. Architecture & Dependency Flow

Dependency arrows remain strictly inward toward `domain` and `application`:

```mermaid
flowchart LR
    API["app/api/v1/transfers.py<br/>(POST /v1/transfers)"] -->|calls| UC["app/application/transfers.py<br/>(CreateTransferUseCase)"]
    UC -->|uses| Retry["app/application/retry.py<br/>(run_with_db_retry)"]
    UC -->|uses| Domain["app/domain/transfers.py<br/>(canonical hash, lock ordering,<br/>transfer line builder, validation)"]
    UC -->|depends on| Ports["app/application/ports.py<br/>(IdempotencyRepositoryPort,<br/>LedgerRepositoryPort,<br/>AccountRepositoryPort, UoW)"]
    Infra["app/infrastructure/db/<br/>(idempotency.py, ledger.py,<br/>accounts.py, uow.py)"] -->|implements| Ports
    Infra -->|calls| PG["PostgreSQL 16<br/>ledgerguard.idempotency_keys<br/>ledgerguard.accounts<br/>ledgerguard.post_journal()"]
```

### Layer Responsibilities
- **`app/domain/` (Pure Python, stdlib only):**
  - `app/domain/transfers.py`:
    - `MAX_BIGINT_MINOR = 9_223_372_036_854_775_807` (`2^63 - 1`, PostgreSQL `BIGINT` max) and `MAX_EXTERNAL_REFERENCE_LENGTH = 255`.
    - `normalize_external_reference(reference: str) -> str`: Strips surrounding whitespace and rejects blank or > 255-character references.
    - `validate_transfer_amount(amount_minor: int) -> int`: Rejects `bool`, non-`int`, `<= 0`, and `> MAX_BIGINT_MINOR`.
    - `canonical_request_hash(*, method: str, route_template: str, payload: Mapping[str, Any]) -> str`: Deterministic SHA-256 hex digest using `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
    - `ordered_account_ids(account_ids: Iterable[UUID]) -> list[UUID]`: Deduplicates and sorts UUIDs ascending (`sorted(set(account_ids))`).
    - `build_transfer_journal_lines(*, from_account: Account, to_account: Account, amount_minor: int, currency: str) -> tuple[JournalLineSpec, JournalLineSpec]`: Pure financial validation (positive `BIGINT`-bounded int, distinct accounts, currency match, same `normal_side` only, sufficient `available_minor` unless `allow_overdraft`) and balanced debit/credit line construction.
  - `app/domain/entities.py`: Add `IdempotencyRecord`, `JournalLineSpec`, `TransferResult`.
  - `app/domain/exceptions.py`: Add `SameAccountTransferError`, `IncompatibleNormalSideError`, `InvalidTransferAmountError`, `InvalidExternalReferenceError`, `IdempotencyConflictError`, `IdempotencyInProgressError`, `TransientConcurrencyError`, `TransactionRetryExhaustedError`, `MissingIdempotencyKeyError`.
- **`app/application/` (Use Cases & Ports):**
  - `app/application/ports.py`: Extend `AccountRepositoryPort` with `lock_accounts_by_ids(...)`; add `IdempotencyRepositoryPort`, `LedgerRepositoryPort`, and `UnitOfWorkPort.set_local_lock_timeout(timeout_ms: int)`.
  - `app/application/retry.py`: Bounded retry runner catching **only** `TransientConcurrencyError` (mapped by infrastructure strictly from SQLSTATE `40P01` and `40001`).
  - `app/application/transfers.py`: `CreateTransferUseCase` orchestrating retry -> idempotency acquire -> ordered lock -> domain validation -> `post_journal()` -> idempotency complete -> commit.
- **`app/infrastructure/db/` (PostgreSQL Adapters):**
  - `repositories/idempotency.py`: `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING RETURNING id` using `uow.set_local_lock_timeout(200)` / `(0)`, `SELECT` existing record, `UPDATE` to `COMPLETED`, translating `55P03` **exclusively** on acquire into `IdempotencyInProgressError`.
  - `repositories/accounts.py`: `lock_accounts_by_ids` invokes `SECURITY DEFINER` `ledgerguard.lock_accounts_for_transfer(:tid, :ids)` (preserving zero `UPDATE` privilege on `accounts` for `ledgerguard_app`).
  - `repositories/ledger.py`: Calls `SELECT ledgerguard.post_journal(...)` and maps PostgreSQL SQLSTATEs (`P0001` -> `InsufficientFundsError`, `22003` -> `InvalidTransferAmountError`, `22023` -> `DomainError`, `P0002` -> `ResourceNotFoundError`, `40P01`/`40001` -> `TransientConcurrencyError`).
  - `repositories/tenants.py`: `lock_tenant` uses `FOR NO KEY UPDATE` so concurrent admin-key revocations remain serialized without blocking `FOR KEY SHARE` FK inserts on `idempotency_keys`.
  - `uow.py`: Centralizes `set_local_lock_timeout(timeout_ms: int)` (`SET LOCAL lock_timeout = '200ms'` / `'0'`), wires `idempotency` and `ledger` repositories, translates `40P01`/`40001` on `commit()` into `TransientConcurrencyError`.
- **`app/api/` & `app/schemas/`:**
  - `app/schemas/transfer.py`: Strict Pydantic v2 `TransferCreateRequest` (`StrictInt` `amount_minor > 0`, `extra="forbid"`) and `TransferResponse` (`journal_entry_id: UUID`, `status: Literal["POSTED"]`).
  - `app/api/v1/transfers.py`: `POST /v1/transfers` requiring `Idempotency-Key` header and `get_rate_limited_api_key`.
  - `app/api/errors.py` & `app/main.py`: Register new exception handlers and `/v1/transfers` router.

---

## 4. Slice-by-Slice Implementation Plan (`M2.1`–`M2.5`)

Each slice touches 1–4 logical files and is verified independently before moving to the next.

### Slice M2.1: Domain Transfer Rules, Exceptions & Canonical Request Hashing
- **Lane:** Boilerplate + Domain Core
- **Files:**
  - `app/domain/entities.py` (add `IdempotencyRecord`, `JournalLineSpec`, `TransferResult`)
  - `app/domain/exceptions.py` (add M2 domain exceptions)
  - `app/domain/transfers.py` (pure validation, `ordered_account_ids`, `canonical_request_hash`, `build_transfer_journal_lines`)
  - `tests/unit/test_m2_1_transfer_domain.py`
- **Verification:** Unit tests proving canonical JSON hashing determinism, ascending UUID sorting, `CREDIT->CREDIT` & `DEBIT->DEBIT` line generation, mixed `normal_side` rejection, same-account rejection, currency mismatch, overdraft vs `held_minor` available balance, and stdlib-only domain boundary.

### Slice M2.2: Bounded `40P01`/`40001` Retry Policy & Unit of Work Extensions
- **Lane:** **Mentorship Core** (user writes retry runner & SQLSTATE classification with failing tests first)
- **Files:**
  - `app/application/retry.py` (bounded retry policy with full jitter, SQLSTATE `40P01`/`40001` only, metrics hook)
  - `app/application/ports.py` (add `IdempotencyRepositoryPort`, `LedgerRepositoryPort`, `lock_accounts_by_ids`, `set_local_lock_timeout`)
  - `app/infrastructure/db/uow.py` (wire new repos, `set_local_lock_timeout`, SQLSTATE `40P01`/`40001` translation)
  - `app/core/config.py` (add `db_retry_max_attempts=5`, `db_retry_base_delay_ms=10`, `db_retry_max_delay_ms=200`, `idempotency_lock_timeout_ms=200`)
  - `tests/unit/test_m2_2_retry_policy.py`
- **Verification:** Unit tests proving retry on `40P01` and `40001`, zero retries on arbitrary DB errors (`23505`, `22023`, `P0001`, `55P03`), bounded jitter delay, and `TransactionRetryExhaustedError` after max attempts.

### Slice M2.3: Single-Transaction Idempotency Repository (`OQ-004`)
- **Lane:** **Mentorship Core** (user writes `INSERT ... ON CONFLICT DO NOTHING` + scoped `lock_timeout` acquisition flow)
- **Files:**
  - `app/infrastructure/db/repositories/idempotency.py`
  - `tests/integration/test_m2_3_idempotency.py`
- **Verification:** Integration tests against real PostgreSQL 16 proving: acquire new key, replay `COMPLETED` key, detect `request_hash` mismatch, `200ms` `lock_timeout` (`55P03`) -> `IdempotencyInProgressError` while `TX1` is open, `lock_timeout` reset to `'0'` immediately after acquisition, and clean rollback on crash leaving zero orphaned `IN_PROGRESS` rows.

### Slice M2.4: Ordered Account Locking & `post_journal()` Ledger Repository
- **Lane:** **Mentorship Core** (user writes ascending `ORDER BY id FOR UPDATE` lock + `post_journal()` wrapper)
- **Files:**
  - `app/infrastructure/db/repositories/accounts.py` (add `lock_accounts_by_ids`)
  - `app/infrastructure/db/repositories/ledger.py` (add `SqlAlchemyLedgerRepository.post_journal(...)`)
  - `app/application/transfers.py` (`CreateTransferUseCase`)
  - `tests/integration/test_m2_4_transfers_usecase.py`
- **Verification:** Integration tests proving balanced journal entries, exact materialized balance updates, `held_minor` enforcement, cross-tenant account isolation (`404`), opposite-direction concurrent transfers without unrecovered deadlocks, and `40P01`/`40001` retry recovery without duplicate journal entries.

### Slice M2.5: `POST /v1/transfers` API Endpoint, Error Mapping, Metrics & Full E2E Suite
- **Lane:** Boilerplate + Full Verification
- **Files:**
  - `app/schemas/transfer.py`
  - `app/api/v1/transfers.py`
  - `app/api/errors.py`, `app/core/metrics.py`, `app/main.py`
  - `tests/integration/test_m2_5_transfers_api.py`
- **Verification:** Full HTTP E2E tests via `httpx.AsyncClient(ASGITransport(app=app))` covering all 16 test scenarios in Section 10, plus `ruff check`, `ruff format --check`, `mypy --strict`, and full `pytest`.

---

## 5. Database Changes (Approved Migration `004`)

Per approved **Decision D-1 (Option B)**, **migration `004_journal_external_reference.py`** (implemented prior to/with `M2.4`, **not** in `M2.1`) will add `external_reference TEXT NULL` to `ledgerguard.journal_entries` and update `ledgerguard.post_journal(...)` to accept `p_external_reference TEXT DEFAULT NULL`.

### Security Requirements for Replacing `SECURITY DEFINER` `ledgerguard.post_journal(...)` in Migration `004`
1. **Controlled Role Handoff:** Admin runs `scripts/m03_grant_handoff.sql` before `alembic upgrade head` and immediately runs `scripts/m03_revoke_handoff.sql` after, ensuring `ledgerguard_migrator` does not retain `ledgerguard_definer` membership or `CREATE` on `ledgerguard`.
2. **Ownership & Execution Context:** Execute `SET LOCAL ROLE ledgerguard_definer;` before creating the updated function and `RESET ROLE;` afterward so `proowner` remains the non-login, non-superuser `ledgerguard_definer`.
3. **Hardened `search_path` & Qualified References:** Retain `SECURITY DEFINER SET search_path = pg_catalog, ledgerguard, pg_temp` (`pg_temp` last) and fully schema-qualified table/function references (`ledgerguard.journal_entries`, `pg_catalog.now()`, etc.).
4. **No Stale Overload Left Behind:** Because adding `p_external_reference TEXT DEFAULT NULL` changes the PostgreSQL function signature (8 parameters instead of 7), migration `004` **must atomically `REVOKE` and `DROP` the old 7-argument overload** in the same transaction as creating the 8-argument function, preventing ambiguous calls or stale-overload bypasses.
5. **Atomic Least-Privilege Grants:** In the same transaction, execute `REVOKE ALL ON FUNCTION ledgerguard.post_journal(...) FROM PUBLIC;` and `GRANT EXECUTE ON FUNCTION ledgerguard.post_journal(...) TO ledgerguard_app;`. Never grant `UPDATE` on `ledgerguard.accounts` or direct `INSERT` on `ledgerguard.journal_entries` to `ledgerguard_app`.
6. **Immutability Trigger Alignment:** Update `fn_journal_entries_immutability()` so `NEW.external_reference IS DISTINCT FROM OLD.external_reference` is also blocked during draft-to-posted sealing.
7. **SQLAlchemy Model Sync:** Add `external_reference: Mapped[str | None] = mapped_column(Text, nullable=True)` to `JournalEntry` in `app/infrastructure/db/models.py` and keep `downgrade()` symmetric (recreating the 7-argument function and dropping the column cleanly).

### Transactional Outbox Event Payload (`transfer.posted`, Approved Decision D-3 + Hardening F-02)
`POST /v1/transfers` passes `p_outbox_event_type = 'transfer.posted'` and a versioned JSON payload to `ledgerguard.post_journal(...)`, which authoritatively merges the server-generated `journal_entry_id` inside the database function (`p_outbox_payload || jsonb_build_object('journal_entry_id', v_entry_id::TEXT)`):
```json
{
  "schema_version": 1,
  "event_type": "transfer.posted",
  "journal_entry_id": "<server-generated entry uuid>",
  "transfer_id": "<reference_id uuid>",
  "from_account_id": "<uuid>",
  "to_account_id": "<uuid>",
  "amount_minor": 50000,
  "currency": "INR",
  "external_reference": "inv-123"
}
```
*(Written atomically in the same DB transaction as `journal_entries`, `journal_lines`, `accounts.balance_minor`, and `idempotency_keys`. See [DECISIONS.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DECISIONS.md) for M2 hardening decisions F-01 through F-09 and the `lock_accounts_for_transfer` round-trip trade-off.)*

---

## 6. API Request / Response Contract (`POST /v1/transfers`)

- **Route:** `POST /v1/transfers`
- **Auth & Rate Limit:** `Authorization: Bearer lg_live_...` (`read_write` or `admin` scope) + per-tenant Redis 7 Lua fail-closed rate limit.
- **Required Header:** `Idempotency-Key: <non-empty string, 1..255 chars, stripped>`
  - Missing or blank `Idempotency-Key` -> `422 Unprocessable Entity` (`MISSING_IDEMPOTENCY_KEY` or FastAPI validation envelope).
- **Request Body (`TransferCreateRequest`, `ConfigDict(strict=True, extra="forbid")`):**
  ```json
  {
    "from_account_id": "uuid",
    "to_account_id": "uuid",
    "amount_minor": 50000,
    "currency": "INR",
    "reference": "inv-123"
  }
  ```
  - `from_account_id`: `UUID` (parsed strictly from UUID string)
  - `to_account_id`: `UUID`
  - `amount_minor`: `StrictInt = Field(gt=0, le=9_223_372_036_854_775_807)` (rejects floats, bools, strings, `<= 0`, and `> BIGINT max` with `422`)
  - `currency`: `str = Field(pattern=r"^[A-Z]{3}$")`
  - `reference`: `str` stripped and validated (`1..255` non-whitespace chars; blank/whitespace-only rejected with `422`)
- **Responses:**
  - `201 Created`: `{"journal_entry_id": "<uuid>", "status": "POSTED"}` (also returned identically on idempotent replay).
  - `401 Unauthorized`: Invalid/missing/revoked API key.
  - `404 Not Found`: Either account does not exist or belongs to a different tenant (no cross-tenant existence leak).
  - `409 Conflict`:
    - `code: "IDEMPOTENCY_CONFLICT"`: Same `(tenant_id, Idempotency-Key)` reused with a different `request_hash`.
    - `code: "IDEMPOTENCY_IN_PROGRESS"` + header `Retry-After: 1`: Original request with same key is still executing beyond `200ms` `lock_timeout`.
  - `413 Payload Too Large`: Request body > 1 MiB.
  - `422 Unprocessable Entity`: Float/invalid schema, `amount_minor <= 0`, `from_account_id == to_account_id` (`SAME_ACCOUNT_TRANSFER`), currency mismatch (`CURRENCY_MISMATCH`), incompatible `normal_side` (`INCOMPATIBLE_NORMAL_SIDE`), or insufficient `available_minor` (`INSUFFICIENT_FUNDS`).
  - `429 Too Many Requests` + `Retry-After`: Tenant rate limit exceeded.
  - `503 Service Unavailable`: Redis rate limiter unavailable OR `40P01`/`40001` retry budget exhausted (`RETRY_EXHAUSTED`).

---

## 7. Transaction, Locking Sequence & Idempotency Lifecycle (`OQ-004` Analysis)

### Exact Single-Transaction Sequence (Inside Retry Loop)

```mermaid
sequenceDiagram
    participant C as Client
    participant UC as CreateTransferUseCase
    participant PG as PostgreSQL 16

    C->>UC: POST /v1/transfers (Idempotency-Key: K)
    UC->>UC: Compute SHA-256 request_hash(method, route, body)
    loop attempt = 1..max_attempts (on 40P01/40001 only)
        UC->>PG: BEGIN
        UC->>PG: SET LOCAL lock_timeout = '200ms'
        UC->>PG: INSERT INTO idempotency_keys (..., 'IN_PROGRESS', NULL, NULL)<br/>ON CONFLICT (tenant_id, key) DO NOTHING RETURNING id
        alt SQLSTATE 55P03 (lock_not_available)
            UC->>PG: ROLLBACK
            UC-->>C: 409 Conflict + Retry-After: 1
        end
        UC->>PG: SET LOCAL lock_timeout = '0'
        alt 0 rows returned (already committed)
            UC->>PG: SELECT request_hash, status, response_status, response_body<br/>FROM idempotency_keys WHERE tenant_id=:tid AND key=:k
            UC->>PG: ROLLBACK (read-only)
            alt request_hash == stored.request_hash
                UC-->>C: Replay stored response_status & response_body
            else request_hash != stored.request_hash
                UC-->>C: 409 Conflict (IDEMPOTENCY_CONFLICT)
            end
        else 1 row returned (acquired ownership)
            UC->>PG: SELECT ... FROM accounts<br/>WHERE tenant_id=:tid AND id = ANY(:sorted_ids)<br/>ORDER BY id FOR UPDATE
            UC->>UC: Validate both found, currency match, normal_side, available_minor
            UC->>PG: SELECT ledgerguard.post_journal(...)
            UC->>PG: UPDATE idempotency_keys<br/>SET status='COMPLETED', response_status=201, response_body=:resp<br/>WHERE tenant_id=:tid AND key=:k
            UC->>PG: COMMIT
            UC-->>C: 201 Created {journal_entry_id, status: "POSTED"}
        end
    end
```

### Detailed `OQ-004` Technical Analysis

1. **Simultaneous `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING`:**
   - `TX1` inserts `(tenant_id, key, 'IN_PROGRESS')` and holds a unique-index conflict lock until `TX1` commits or rolls back.
   - Concurrent `TX2` attempts the same `INSERT`. PostgreSQL sees the uncommitted conflicting tuple in the unique index `uq_idempotency_keys_tenant_key` and **blocks `TX2`** until `TX1` resolves (because whether `DO NOTHING` triggers depends on whether `TX1` commits or aborts).
2. **Why uncommitted `IN_PROGRESS` rows are invisible to other transactions:**
   - Under PostgreSQL MVCC (`READ COMMITTED`), an uncommitted `INSERT` is invisible to any other transaction's `SELECT` snapshot. A naive `SELECT`-then-`INSERT` would see 0 rows and race. Relying on `INSERT ... ON CONFLICT DO NOTHING` uses PostgreSQL's unique-index conflict arbitration instead of MVCC visibility.
3. **How the `200ms` `lock_timeout` works:**
   - `SET LOCAL lock_timeout = '200ms'` bounds how long `TX2` waits on `TX1`'s unique-index lock.
   - If `TX1` commits within 200 ms -> `TX2`'s `INSERT` yields 0 rows; `TX2`'s subsequent `SELECT` gets a fresh `READ COMMITTED` snapshot, sees `COMPLETED`, verifies `request_hash`, and replays or returns `409`.
   - If `TX1` rolls back within 200 ms -> `TX2`'s `INSERT` succeeds and `TX2` executes the transfer.
   - If `TX1` is still running after 200 ms -> PostgreSQL aborts `TX2`'s statement with SQLSTATE `55P03`.
4. **Why `lock_timeout` MUST be reset immediately after acquisition:**
   - Executing `SET LOCAL lock_timeout = '0'` immediately after `INSERT ... ON CONFLICT` ensures subsequent `accounts ... ORDER BY id FOR UPDATE` locks do **not** inherit the 200 ms timeout. Under hot-account contention (e.g. 100 workers hitting Account A with distinct keys), legitimate lock waits > 200 ms must queue normally instead of spuriously failing with `55P03`.
5. **Why ONLY SQLSTATE `55P03` during key acquisition maps to `409` + `Retry-After: 1`:**
   - During the `INSERT ... ON CONFLICT` statement, the only lock being waited on is the unique-index conflict for `(tenant_id, key)`. Thus `55P03` at that exact call site unambiguously means *"this idempotency key is currently `IN_PROGRESS`"*.
   - A `55P03` raised elsewhere in the transaction (e.g., if a DB-level timeout ever fires during account locking) is **not** an idempotency conflict and must never be misclassified as `409`.
6. **How rollback protects against partially completed transfers:**
   - Because idempotency insertion, account locking, `post_journal()`, and `UPDATE idempotency_keys SET status = 'COMPLETED'` share **one** ACID transaction, any exception, `40P01`/`40001` abort, or worker crash rolls back **everything** atomically—zero orphaned `IN_PROGRESS` rows and zero unrecorded transfers.
7. **How exact response replay works after commit:**
   - After `TX1` commits, `idempotency_keys` stores `status = 'COMPLETED'`, `response_status = 201`, and `response_body = {"journal_entry_id": "...", "status": "POSTED"}`. Any subsequent request with the same `(tenant_id, key)` and matching `request_hash` returns that exact status code and JSON payload without locking accounts or calling `post_journal()`.

### Identified Weaknesses & Trade-offs in `OQ-004`
1. **Hash mismatch during concurrent `IN_PROGRESS`:** While `TX1` is uncommitted, `TX2` cannot see `TX1`'s `request_hash`. If `TX2` has a *different* payload for the same key and times out at 200 ms, `TX2` receives `409 IDEMPOTENCY_IN_PROGRESS` (`Retry-After: 1`) first, and only receives `409 IDEMPOTENCY_CONFLICT` on retry after `TX1` commits. *(Acceptable trade-off; documented.)*
2. **Pool connection hold up to 200 ms per concurrent duplicate:** A burst of simultaneous duplicate requests holds pool connections for up to 200 ms each. *(Mitigated by per-tenant Redis rate limiting and sub-10ms transfer execution.)*
3. **No committed `IN_PROGRESS` audit row or failed-request caching:** `IN_PROGRESS` is only transitional inside the TX; `422` validation failures roll back cleanly and do not consume the `Idempotency-Key`. *(Matches Stripe's pre-execution error semantics; differs from M3 `authorize` where `FAILED` is intentionally committed.)*
4. **Retry-loop interaction:** If `TX1` hits `40P01`/`40001` after acquiring the idempotency row, `TX1` rolls back completely and re-executes **from idempotency acquisition** on the next attempt—ensuring that if a concurrent duplicate `TX2` slipped in and committed during backoff, `TX1` replays `TX2`'s result instead of double-posting.
5. **Cross-endpoint key reuse:** Because the unique constraint is `(tenant_id, key)` (not per-endpoint), `request_hash` **must** include HTTP method + route template (`POST /v1/transfers`) so reusing a key on a different endpoint in M3 cleanly returns `409 IDEMPOTENCY_CONFLICT`.

**Decision on `OQ-004`:** **APPROVED** — single-transaction `OQ-004` with scoped `200ms` `lock_timeout`, `(method, route_template, body)` hash prefix, and full-TX restart on `40P01`/`40001`.

---

## 8. Financial Domain Analysis

1. **How `normal_side` affects debit/credit balance calculations:**
   - `CREDIT`-normal account (customer liability wallet): `delta = credit_minor - debit_minor`. **Debit decreases** balance; **credit increases** balance.
   - `DEBIT`-normal account (asset / clearing / expense): `delta = debit_minor - credit_minor`. **Debit increases** balance; **credit decreases** balance.
   - Matches `compute_normal_balance()` in `app/domain/entities.py` and `ledgerguard.post_journal()` in `002_triggers_and_posting_fn.py`.
2. **Which `normal_side` combinations are valid for a direct transfer (`from -= amount`, `to += amount`):**
   - **`CREDIT -> CREDIT`:** `DEBIT from_account` (`-amount`), `CREDIT to_account` (`+amount`). `SUM(debit) == SUM(credit) == amount`. **VALID.**
   - **`DEBIT -> DEBIT`:** `CREDIT from_account` (`-amount`), `DEBIT to_account` (`+amount`). `SUM(debit) == SUM(credit) == amount`. **VALID.**
   - **`CREDIT -> DEBIT` and `DEBIT -> CREDIT`:** **MATHEMATICALLY INVALID** for a 2-line value-conserving transfer (`from -= amount`, `to += amount`), because decreasing `CREDIT` + increasing `DEBIT` requires **two debits** (unbalanced), and decreasing `DEBIT` + increasing `CREDIT` requires **two credits** (unbalanced). Cross-side balanced entries increase *both* accounts (funding/issuance) or decrease *both* accounts (redemption/payout), which is a different financial operation than a direct transfer.
   - **Proposed Rule (Decision D-2):** Reject mixed `normal_side` pairs on `POST /v1/transfers` with `422 Unprocessable Entity` (`INCOMPATIBLE_NORMAL_SIDE`). Initial funding of `CREDIT` wallets in tests/operations uses a `CREDIT`-normal treasury/funding account with `allow_overdraft = true`.
3. **Available balance when `held_minor > 0`:**
   - `available_minor = balance_minor - held_minor`.
   - For `allow_overdraft = false`: a transfer of `amount_minor` is allowed **iff** `(balance_minor - amount_minor) >= 0` AND `(balance_minor - amount_minor - held_minor) >= 0` (equivalently `available_minor >= amount_minor`, since `held_minor >= 0`).
   - Enforced in **three layers**: pure domain check (`app/domain/transfers.py`), `ledgerguard.post_journal()` (`P0001`), and `accounts` table `CHECK (allow_overdraft OR (balance_minor >= 0 AND balance_minor - held_minor >= 0))`.
4. **Preventing concurrent transfers from spending the same available balance:**
   - Every transfer locks its distinct accounts via `SELECT ... FROM ledgerguard.accounts WHERE tenant_id = :tid AND id = ANY(:ids) ORDER BY id FOR UPDATE`.
   - Under `READ COMMITTED`, `FOR UPDATE` blocks concurrent transactions attempting to lock the same account row and re-evaluates the latest committed `balance_minor` and `held_minor` once the lock is acquired. Two simultaneous transfers of `800` from an account with `available_minor = 1000` serialize cleanly: the first commits `balance_minor = 200`, the second reads `200 < 800` and fails with `422 INSUFFICIENT_FUNDS`.
5. **How `post_journal()` updates materialized balances:**
   - Aggregates `sum_debit` and `sum_credit` per distinct `account_id`, locks accounts ascending (`ORDER BY a.id FOR UPDATE OF a`), computes `v_delta` per `normal_side`, verifies `allow_overdraft` / `v_new_balance - held_minor >= 0`, executes `UPDATE ledgerguard.accounts SET balance_minor = v_new_balance` as `ledgerguard_definer`, inserts draft `journal_entries` + `journal_lines`, and seals `posted_at = pg_catalog.now()`. `ledgerguard_app` never updates `accounts` directly.

---

## 9. Bounded Retry Policy & Security Requirements

### Bounded Retry Policy
- **Retryable Errors ONLY:** PostgreSQL SQLSTATE `40P01` (`deadlock_detected`) and `40001` (`serialization_failure`).
- **Non-Retryable Errors:** All other DB errors (`55P03`, `23505`, `23503`, `23514`, `22023`, `42501`, `P0001`, `P0002`, connection errors) fail immediately without retrying.
- **Defaults (configurable via `Settings`):**
  - `db_retry_max_attempts = 5` (1 initial + up to 4 retries)
  - `db_retry_base_delay_ms = 10`, `db_retry_max_delay_ms = 200`
  - **Full jitter:** `sleep_ms = random.uniform(0, min(max_delay_ms, base_delay_ms * (2 ** (attempt - 1))))`
- **Rollback Discipline:** Complete transaction rollback (`await uow.rollback()` + fresh UoW context) occurs **before** sleeping and retrying from Step 1 (idempotency acquire).
- **Exhaustion:** Raises `TransactionRetryExhaustedError` -> `HTTP 503 Service Unavailable` (`{"error": {"code": "RETRY_EXHAUSTED", "message": "..."}}`).

### Security & Concurrency Invariants
- **Tenant Isolation:** `tenant_id` derived exclusively from `ApiKey`. All queries (`idempotency_keys`, `accounts`, `post_journal`) scope by `actor.tenant_id`. Cross-tenant account IDs return `404` without locking foreign rows.
- **Money Precision:** `StrictInt` + `gt=0` in Pydantic, `int` in domain, `BIGINT` in PostgreSQL. Zero `float`.
- **Body Size & Rate Limit:** Existing 1 MiB `OperationalMiddleware` (`413`) and Redis Lua token bucket (`429`/`503`) apply automatically.
- **Zero Secrets in Logs/Metrics:** `Idempotency-Key` values are operational metadata (safe), API keys remain redacted; `OperationalMetrics` adds only aggregate `transfers_total` and `db_retries_total` (no `tenant_id` labels).
- **Invariants:** `SUM(debit_minor) == SUM(credit_minor)` across all entries, `accounts.balance_minor == computed_balance_minor` on `/statement`, `available_minor >= 0` for non-overdraft accounts, and 0 duplicate journal entries per `(tenant_id, key)`.

---

## 10. Detailed Test Plan (Real PostgreSQL 16 + `postgres_test` Harness)

All integration tests run against disposable `ledgerguard_test_*` databases on `postgres_test` (`127.0.0.1:5433`) via `ledgerguard_app`, calling the real FastAPI app (`ASGITransport(app=app)`) and multi-connection `asyncio.gather` pools where concurrency is tested.

| # | Test Scenario | Expected Outcome & Invariants Verified |
| :--- | :--- | :--- |
| 1 | **Successful transfer (`CREDIT->CREDIT` & `DEBIT->DEBIT`)** | `201 Created`, `journal_entry_id`, `status: "POSTED"`, 1 posted `journal_entries` row, 2 balanced `journal_lines`, exact updated balances, `/statement` shows `reconciled: true`. |
| 2 | **Insufficient funds (including non-zero `held_minor`)** | `422 INSUFFICIENT_FUNDS`, zero journal rows created, balances unchanged, no `idempotency_keys` row committed. |
| 3 | **Overdraft-enabled source account** | Succeeds when `allow_overdraft = true` even when balance goes negative; rejected when `allow_overdraft = false`. |
| 4 | **Same-account transfer rejection** | `422 SAME_ACCOUNT_TRANSFER`, no DB mutation. |
| 5 | **Cross-tenant account rejection** | `404 NOT_FOUND` when `from_account_id` or `to_account_id` belongs to Tenant B; Tenant B balances untouched. |
| 6 | **Currency mismatch** | `422 CURRENCY_MISMATCH` (account currency vs request currency, or source vs destination currency). |
| 7 | **Mixed `normal_side` (`CREDIT <-> DEBIT`)** | `422 INCOMPATIBLE_NORMAL_SIDE`, zero DB mutation. |
| 8 | **Float / zero / negative amount / missing `Idempotency-Key`** | `422` validation error; zero DB mutation. |
| 9 | **Same idempotency key + same payload (sequential replay)** | Second call returns exact `201` + identical `journal_entry_id`; `COUNT(journal_entries) == 1`; balances debited/credited once. |
| 10 | **Same idempotency key + different payload** | `409 IDEMPOTENCY_CONFLICT`; original transfer untouched. |
| 11 | **Concurrent identical requests (`OQ-004`)** | Hold `TX1` open > 200 ms -> concurrent `TX2` returns `409 IDEMPOTENCY_IN_PROGRESS` + `Retry-After: 1`; after `TX1` commits, retry of `TX2` replays `201` with exact `journal_entry_id`; `COUNT(journal_entries) == 1`. Also test `TX1` finishing < 200 ms -> `TX2` replays `201` directly. |
| 12 | **Concurrent opposite-direction transfers (`A->B` & `B->A`)** | 20+ concurrent paired tasks finish with zero unrecovered deadlocks, conserved total balance (`A + B` constant), and `reconciled: true`. |
| 13 | **Simultaneous transfers spending the same balance** | Account with `1000` receives 10 concurrent `400` transfers -> exactly 2 succeed (`201`), 8 fail (`422`), final balance `200`, `available_minor >= 0`. |
| 14 | **Deadlock retry (`40P01`)** | Injected `40P01` on attempt 1 rolls back cleanly and succeeds on attempt 2; `db_retries_total` increments; exactly 1 journal entry created. |
| 15 | **Serialization-failure retry (`40001`)** | Injected `40001` on attempt 1 rolls back cleanly and succeeds on attempt 2; exactly 1 journal entry created; non-retryable DB error (`23505`/`P0001`) does NOT retry. |
| 16 | **Retry exhaustion** | Persistent `40P01`/`40001` across all 5 attempts returns `503 RETRY_EXHAUSTED` with zero journal entries and zero orphaned idempotency rows. |
| 17 | **Crash / mid-TX rollback behavior** | Simulated exception after `post_journal()` (before `COMMIT`) rolls back journal entry, balance update, and `IN_PROGRESS` idempotency row; subsequent retry with same key succeeds cleanly. |
| 18 | **`lock_timeout` reset verification** | Verify `lock_timeout` is reset to `'0'` before account locking so a slow lock holder on Account A (> 250 ms) with a *different* idempotency key causes `TX2` to wait and succeed (NOT fail with `409`). |

---

## 11. Acceptance Criteria

M2 is complete when:
1. All human decisions in Section 12 are approved.
2. Slices `M2.1`–`M2.5` are implemented with clean layer boundaries (`app/domain/` stdlib-only).
3. All unit and integration tests in Section 10 pass against real PostgreSQL 16 (`postgres_test`, port `5433`) via `ledgerguard_app`.
4. `ruff check .`, `ruff format --check .`, `mypy --strict app tests`, and full `pytest` pass with zero errors.
5. No direct `UPDATE ledgerguard.accounts` by `ledgerguard_app`; all postings flow through `ledgerguard.post_journal(...)`.
6. Complete Git diff inspected and `DECISIONS.md` updated with M2 design choices.

---

## 12. Approved M2 Decisions Log

All M2 design decisions have been explicitly approved:

1. **`OQ-004` — APPROVED:** Single-transaction `INSERT ... ON CONFLICT DO NOTHING` idempotency with scoped `200ms` `lock_timeout` (`55P03` -> `409` + `Retry-After: 1` on acquisition only, immediately reset to `'0'` before account locking), `(method, route_template, canonical_json_body)` SHA-256 `request_hash`, and full-TX retry restart on `40P01`/`40001`.
2. **Decision D-1 — APPROVED (Option B):** Add nullable `external_reference TEXT` to `ledgerguard.journal_entries` and optional `p_external_reference TEXT DEFAULT NULL` to `ledgerguard.post_journal(...)` via migration `004` (following the `SECURITY DEFINER` replacement rules in Section 5). Strip and validate external references (non-empty, max 255 chars).
3. **Decision D-2 — APPROVED:** Allow `CREDIT -> CREDIT` and `DEBIT -> DEBIT` only on `POST /v1/transfers`; reject mixed `CREDIT <-> DEBIT` with `422 INCOMPATIBLE_NORMAL_SIDE`.
4. **Decision D-3 — APPROVED:** Emit `transfer.posted` transactionally inside `ledgerguard.post_journal(...)` in M2 with a versioned JSON payload (`schema_version: 1`).
5. **Decision D-4 — APPROVED:** `max_attempts = 5`, `base_delay_ms = 10`, `max_delay_ms = 200`, full jitter, `lock_timeout_ms = 200`, `Retry-After: 1`.
6. **Additional Guardrails — APPROVED:** Reject `amount_minor > 9_223_372_036_854_775_807` (PostgreSQL `BIGINT` max); preserve `M2.2`–`M2.4` mentorship lane (user implements retry, idempotency, ordered locking, and transfer TX orchestration).
