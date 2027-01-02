# Milestone 3 Implementation Plan — LedgerGuard

- **Milestone:** M3 — Two-Leg Payment-Chain FSM (`authorize` -> `capture` / `reverse`)
- **Status:** `APPROVED` (All 5 design decisions locked and signed off)
- **Baseline:** Branch `feat/m0-foundation`, M3.2 starting HEAD `7b74b86` (`feat: implement M3.1 payment chain domain and FSM`).
- **Architecture:** Clean Modular Monolith (`api -> application -> domain <- infrastructure`, wired at `app/main.py` composition root). `app/domain/` remains strictly stdlib-only.
- **Mentorship Lane Alignment (`AGENTS.md` §2):**
  - **Core Lane (User implements; assistant provides design, pseudocode, hints, failing tests, and strict diff review — never generates upfront unless `show solution` is requested):**
    - Payment-chain FSM state transitions, leg validation, hold-delta aggregation, and capture/reversal journal-line builders (`M3.1` in `app/domain/payment_chains.py`).
  - **Boilerplate & Infrastructure Lane:** Migration `006` (`adjust_account_holds` + column-restricted status grants), SQLAlchemy repository adapter, Pydantic v2 schemas, FastAPI router wiring, error mapping, metrics counters, and integration/concurrency test harnesses.

---

## 1. Verified Existing Behavior vs. Proposed M3 Behavior

Everything below in the **Verified Existing** column was inspected directly in `alembic/versions/001..005`, `app/domain/`, `app/application/`, and `app/infrastructure/`.

| Component | Verified Existing Behavior (M0–M2) | Proposed M3 Behavior |
| :--- | :--- | :--- |
| **`payment_chains` table (`001`)** | Columns: `id`, `tenant_id`, `currency`, `amount_minor (>0)`, `status` (`PENDING`, `AUTHORIZED`, `CAPTURED`, `REVERSED`, `FAILED`, default `'PENDING'`), `failure_reason`, `created_at`. `UNIQUE (tenant_id, id, currency)`. Grants for `ledgerguard_app`: `SELECT`, `INSERT (id, tenant_id, currency, amount_minor, created_at)` — **no `UPDATE` grant**. | Keep table schema unchanged. In Migration `006`, grant column-restricted `UPDATE (status, failure_reason)` on `ledgerguard.payment_chains` to `ledgerguard_app`. |
| **`payment_legs` table (`001`)** | Columns: `id`, `tenant_id`, `chain_id`, `currency`, `seq_no IN (1, 2)`, `op IN ('DEBIT_HOLD','CAPTURE','REVERSE')`, `leg_key`, `source_account_id`, `dest_account_id`, `amount_minor (>0)`, `status` (same 5 states, default `'PENDING'`). `UNIQUE (tenant_id, chain_id, seq_no)`, `UNIQUE (tenant_id, leg_key)`, `CHECK (source_account_id <> dest_account_id)`, composite FKs on `(tenant_id, chain_id/account_id, currency)`. Grants for `ledgerguard_app`: `SELECT`, `INSERT (...)` — **no `UPDATE` grant**. | Keep table schema unchanged. In Migration `006`, grant column-restricted `UPDATE (status)` on `ledgerguard.payment_legs` to `ledgerguard_app`. |
| **`accounts` table & grants (`001`)** | `balance_minor`, `held_minor (>=0)`, `allow_overdraft`, `normal_side IN ('CREDIT','DEBIT')`, `CHECK (allow_overdraft OR (balance_minor >= 0 AND balance_minor - held_minor >= 0))`. `ledgerguard_app` has `SELECT` and column-restricted `INSERT` only — **zero `UPDATE` on `accounts`**. | **Preserve zero `UPDATE` on `accounts` for `ledgerguard_app`.** All `held_minor` changes go through a new `SECURITY DEFINER` function `ledgerguard.adjust_account_holds(...)` owned by `ledgerguard_definer`. |
| **`ledgerguard.post_journal(...)` (`005`)** | `SECURITY DEFINER` owned by `ledgerguard_definer`. Filters `WHERE a.tenant_id = p_tenant_id` **before** `ORDER BY a.id FOR UPDATE OF a`. Checks `NOT allow_overdraft AND (new_balance < 0 OR new_balance - held_minor < 0)` -> `P0001`. Inserts draft `journal_entries` (with `reference_type`, `reference_id`, `external_reference`), `journal_lines`, seals `posted_at`, and merges `journal_entry_id` into `outbox_events.payload`. | Reuse `post_journal(...)` unmodified for both `capture` (`PAYMENT_CHAIN_CAPTURE`) and `CAPTURED -> REVERSED` (`PAYMENT_CHAIN_REVERSAL`). |
| **`ledgerguard.lock_accounts_for_transfer(...)` (`004`)** | `SECURITY DEFINER` locking tenant-scoped accounts in ascending UUID order (`ORDER BY a.id ASC FOR UPDATE OF a`). | Reuse directly in `CapturePaymentChainUseCase` and `ReversePaymentChainUseCase` to lock all distinct chain accounts in ascending UUID order **before** any hold adjustment or journal posting. |
| **`journal_entries` (`001`, `004`)** | Has `reference_type TEXT`, `reference_id UUID`, `external_reference TEXT NULL` (1..255 trimmed chars), `posted_at TIMESTAMPTZ`. | Link capture and reversal entries via `reference_id = chain.id` and `external_reference = 'reversal_of:<capture_entry_id>'`. Add partial unique index in Migration `006` preventing >1 capture or >1 reversal entry per chain. |
| **Idempotency (`001`, `idempotency.py`)** | Single-TX `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING` with scoped `200ms` `lock_timeout` (`55P03` -> `409 Retry-After: 1`), immediately reset to `0`. `request_hash` hashes `(method, route_template, payload)`. | Reuse directly across all 4 M3 endpoints. Include `chain_id` in the canonical payload for `/{id}/authorize`, `/{id}/capture`, and `/{id}/reverse` so the same key cannot silently target a different chain. |
| **Retries (`retry.py`, `uow.py`)** | `run_with_db_retry` catches only `TransientConcurrencyError` (`40P01`, `40001`), opens a fresh Unit of Work per attempt, jittered backoff (`max_attempts=5`), `503` on exhaustion. | Reuse directly for all 4 M3 use cases. |
| **Error handlers (`app/api/errors.py`)** | Already maps `InvalidStateTransitionError -> 409 INVALID_STATE`, `InsufficientFundsError -> 422 INSUFFICIENT_FUNDS`, `ResourceNotFoundError -> 404 NOT_FOUND`, `IdempotencyConflictError -> 409`, `IdempotencyInProgressError -> 409 Retry-After: 1`, `TransactionRetryExhaustedError -> 503`. | Add handlers for any new M3 validation errors (e.g., `InvalidPaymentChainError -> 422`). |

---

## 2. Critical Correction: Transaction-Safe Insufficient-Funds Authorization

### Why the Earlier Design Was Broken
In PostgreSQL, any unhandled `RAISE EXCEPTION` inside a PL/pgSQL function (such as `RAISE EXCEPTION ... USING ERRCODE = 'P0001'`) **immediately aborts the current transaction**. Catching the resulting `DBAPIError` in Python does **not** make the transaction usable again; any subsequent SQL statement (`UPDATE payment_chains SET status = 'FAILED'`, `UPDATE idempotency_keys SET status = 'COMPLETED'`) fails with `SQLSTATE 25P02 (in_failed_sql_transaction)`.

### Rejected Workaround: `SAVEPOINT` (`session.begin_nested()`)
Wrapping `adjust_account_holds()` in a PostgreSQL `SAVEPOINT` would allow rolling back the `P0001` error, but subtransactions allocate extra XIDs and degrade PostgreSQL MVCC performance under high concurrency. More fundamentally, **insufficient funds during `authorize` is an expected business outcome that must commit state (`FAILED`)**, not an exceptional DB invariant failure.

### Revised Design: Structured Return Value + Two-Phase Validate-Then-Apply
`ledgerguard.adjust_account_holds(...)` returns a structured single-row result:
```sql
RETURNS TABLE (
    applied BOOLEAN,
    outcome_code TEXT,        -- 'APPLIED' | 'INSUFFICIENT_FUNDS'
    failed_account_id UUID    -- NULL when APPLIED; first failing account_id when INSUFFICIENT_FUNDS
)
```
- **Expected business outcome (`INSUFFICIENT_FUNDS`):** Detected in **Phase 1** (after locking all target accounts in ascending UUID order, **before** any `UPDATE` runs). The function performs **zero row mutations** and returns `(applied=false, outcome_code='INSUFFICIENT_FUNDS', failed_account_id=<uuid>)`.
- **Transaction remains healthy:** Because no SQL exception was raised, the caller continues in the **same atomic PostgreSQL transaction**:
  1. `UPDATE ledgerguard.payment_chains SET status = 'FAILED', failure_reason = 'INSUFFICIENT_FUNDS' WHERE tenant_id = :tid AND id = :cid`
  2. `UPDATE ledgerguard.payment_legs SET status = 'FAILED' WHERE tenant_id = :tid AND chain_id = :cid`
  3. `UPDATE ledgerguard.idempotency_keys SET status = 'COMPLETED', response_status = 200, response_body = :body WHERE ...`
  4. `COMMIT`
- **Genuine errors & invariant violations still `RAISE EXCEPTION` (aborting the transaction):**
  - `22023`: NULL/malformed JSONB, empty adjustments array, non-object item, unexpected or missing object fields (anything other than exact keys `account_id`, `delta_minor`), non-string or invalid-UUID `account_id`, non-number JSON type for `delta_minor` (including numeric JSON strings `"100"`, booleans, `null`), non-integral numeric values (`trunc(value) <> value`, e.g. `10.5`), zero `delta_minor` or zero aggregated `total_delta`, currency mismatch, or `held_minor + total_delta < 0` (attempting to release more hold than exists).
  - `22003`: Explicit signed 64-bit `BIGINT` range overflow (`< -9223372036854775808` or `> 9223372036854775807`) checked in `NUMERIC` **before** casting to `BIGINT`, for per-item `delta_minor`, aggregated duplicate-account `SUM(delta_minor)`, and `held_minor + total_delta`.
  - `P0002`: Referenced account missing or belongs to another tenant.

---

## 3. Locked Design Decisions

All five M3 product and accounting decisions are locked as follows:

### Decision 1 — Chain Amount Aggregation & Hold Aggregation
- `POST /v1/payment-chains` accepts `1 <= len(legs) <= 2` with contiguous `seq_no` (`[1]` for 1-leg; `[1, 2]` for 2-leg).
- `payment_chains.amount_minor` is computed server-side as `SUM(leg.amount_minor)`. Python arbitrary-precision summation is explicitly checked against `1 <= total <= MAX_BIGINT_MINOR` (`9,223,372,036,854,775,807`) before DB persistence; overflow raises `InvalidTransferAmountError` (`422`). Client does not supply a top-level `amount_minor` (matching [API_CONTRACTS.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/API_CONTRACTS.md#L44-L47)).
- On `authorize`, holds are aggregated **per distinct `source_account_id`**: `hold_delta[acc_id] = SUM(leg.amount_minor for leg in legs if leg.source_account_id == acc_id)`.
  - **Marketplace split (same source):** Leg 1 `Customer -> Merchant` (`45000`), Leg 2 `Customer -> PlatformFee` (`5000`) -> `chain.amount_minor = 50000`; `Customer` receives one aggregated hold `+50000`.
  - **Multi-source / Pass-through (`A -> B`, `B -> C`):** Clearing/intermediate accounts without overdraft (`allow_overdraft = false`) **must** have sufficient `available_minor` at `authorize` time; otherwise `authorize` commits `FAILED` with zero holds placed. Clearing accounts intended to pass through without pre-funding must be created with `allow_overdraft = true`. (Full numerical walkthrough in Section 4.B.)

### Decision 2 — Allowed `payment_legs.op` Values on Creation
- **Verified DB Constraint (`001_initial_schema.py`):** `CHECK (op IN ('DEBIT_HOLD', 'CAPTURE', 'REVERSE'))`.
- **Locked Policy:** `POST /v1/payment-chains` accepts **only** `op = 'DEBIT_HOLD'` on creation (matching [API_CONTRACTS.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/API_CONTRACTS.md#L46)). Passing `'CAPTURE'` or `'REVERSE'` on creation returns `422`.

### Decision 3 — Normal-Side & Currency Validation
- **Currency:** Every leg's `source_account_id` and `dest_account_id` must match `payment_chains.currency` (`422 CURRENCY_MISMATCH` in domain + DB composite FKs `(tenant_id, account_id, currency)`).
- **Locked Policy (`normal_side`):** Every leg must satisfy `source.normal_side == dest.normal_side` (`422 INCOMPATIBLE_NORMAL_SIDE`, matching M2 [transfers.py](file:///Users/prashikbhagat/Developer/ledgerguard/app/domain/transfers.py#L168-L189)):
  - `CREDIT -> CREDIT`: debit source, credit destination.
  - `DEBIT -> DEBIT`: credit source, debit destination.

### Decision 4 — Reversal When Destination Funds Have Already Been Spent
- **Verified Existing Constraint:** `ledgerguard.post_journal(...)` enforces `IF NOT v_acc.allow_overdraft AND (v_new_balance < 0 OR (v_new_balance - v_acc.held_minor) < 0) THEN RAISE P0001`.
- **Locked Policy:** Reversal must **never** violate account balance invariants. When `dest_account.allow_overdraft == false` and `dest.available_minor < net_reversal_debit`:
  - The chain remains in `CAPTURED` state, zero journal entries and zero outbox events are written, and the API returns `422 INSUFFICIENT_FUNDS`.
  - **Deterministic Idempotency Persistence (Transaction-Safe):** Rather than calling `post_journal()` and catching a transaction-aborting `P0001`, `ReversePaymentChainUseCase` performs structured pre-validation while holding `FOR UPDATE` locks on all distinct chain accounts (Section 4.E), persists the deterministic `422 INSUFFICIENT_FUNDS` response as `idempotency_keys.status = 'COMPLETED'`, and commits cleanly. Reusing the same key replays `422`; a **new** `Idempotency-Key` may retry reversal once `dest_account` is funded.

### Decision 5 — Outbox Event Contracts
- **Verified Existing Mechanism:** `ledgerguard.post_journal(...)` inserts into `ledgerguard.outbox_events` in the same transaction and authoritatively merges `journal_entry_id` into `payload` (`p_outbox_payload || jsonb_build_object('journal_entry_id', v_entry_id::TEXT)`).
- **Locked Policy:** Outbox events are emitted **only** on successful `AUTHORIZED -> CAPTURED` and successful `CAPTURED -> REVERSED` (the two journal-posting transitions, matching [DOMAIN_MODEL.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DOMAIN_MODEL.md#L39-L44)). Failed reversals, `PENDING -> AUTHORIZED`, `PENDING -> FAILED`, and `AUTHORIZED -> REVERSED` emit zero outbox events.
- **Versioned Payloads (`schema_version: 1`):**
  1. **`payment_chain.captured`** (emitted on `AUTHORIZED -> CAPTURED` via `post_journal`):
     ```json
     {
       "schema_version": 1,
       "event_type": "payment_chain.captured",
       "chain_id": "<uuid>",
       "journal_entry_id": "<uuid — authoritatively merged by post_journal>",
       "currency": "INR",
       "amount_minor": 50000,
       "legs": [
         {
           "seq_no": 1,
           "leg_key": "<chain_id>:1:DEBIT_HOLD",
           "source_account_id": "<uuid>",
           "dest_account_id": "<uuid>",
           "amount_minor": 45000
         }
       ]
     }
     ```
  2. **`payment_chain.reversed`** (emitted on `CAPTURED -> REVERSED` via `post_journal`):
     ```json
     {
       "schema_version": 1,
       "event_type": "payment_chain.reversed",
       "chain_id": "<uuid>",
       "journal_entry_id": "<reversal_entry_id — authoritatively merged by post_journal>",
       "original_journal_entry_id": "<capture_entry_id>",
       "currency": "INR",
       "amount_minor": 50000,
       "reversal_mode": "COMPENSATING_JOURNAL"
     }
     ```

---

## 4. Detailed Design Sections (A–G)

### A. State Machine

#### States (Identical Domain Across `payment_chains.status` and `payment_legs.status`)
| State | Meaning | Holds Active? | Journal Posted? | Terminal? |
| :--- | :--- | :---: | :---: | :---: |
| `PENDING` | Chain & legs created; no funds reserved yet. | No | No | No |
| `AUTHORIZED` | Atomic holds placed on all source accounts. | Yes | No | No |
| `CAPTURED` | Holds released; capture journal + outbox committed. | No | Yes (capture) | No (can be reversed) |
| `REVERSED` | Either hold released (from `AUTHORIZED`) or compensating reversal journal + outbox committed (from `CAPTURED`). | No | Only if reversed from `CAPTURED` | **Yes** |
| `FAILED` | Authorization failed due to `INSUFFICIENT_FUNDS`; no holds placed. | No | No | **Yes** |

- **Chain-to-leg synchronization:** Every valid transition updates `payment_chains.status` and **all** of its `payment_legs.status` to the same target state in the same PostgreSQL transaction.
- **Is `FAILED` terminal?** **Yes.** Per [DOMAIN_MODEL.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DOMAIN_MODEL.md#L36), `FAILED --> [*]`. A failed authorization cannot be re-authorized, captured, or reversed; the client must create a new payment chain if retrying after funding the account.

#### Complete Transition Matrix
| Current State | `authorize` | `capture` | `reverse` |
| :--- | :--- | :--- | :--- |
| **`PENDING`** | **Allowed:** `AUTHORIZED` (sufficient funds) or `FAILED` (`INSUFFICIENT_FUNDS`), both `200 OK` | **Rejected:** `409 INVALID_STATE` | **Rejected:** `409 INVALID_STATE` |
| **`AUTHORIZED`** | **Rejected:** `409 INVALID_STATE` *(unless idempotent replay)* | **Allowed:** `CAPTURED` (`200 OK`, releases holds + posts journal + outbox) | **Allowed:** `REVERSED` (`200 OK`, releases holds, `reversal_entry_id: null`) |
| **`CAPTURED`** | **Rejected:** `409 INVALID_STATE` | **Rejected:** `409 INVALID_STATE` *(unless idempotent replay)* | **Allowed:** `REVERSED` (`200 OK`, posts compensating journal + outbox, `reversal_entry_id: <uuid>`) |
| **`REVERSED`** | **Rejected:** `409 INVALID_STATE` | **Rejected:** `409 INVALID_STATE` | **Rejected:** `409 INVALID_STATE` *(unless idempotent replay)* |
| **`FAILED`** | **Rejected:** `409 INVALID_STATE` *(unless idempotent replay)* | **Rejected:** `409 INVALID_STATE` | **Rejected:** `409 INVALID_STATE` |

- **Reversal behavior from every permitted starting state:**
  1. `AUTHORIZED -> REVERSED`: Calls `adjust_account_holds` with negative per-source deltas (`-SUM(leg.amount_minor)`), updates chain + legs to `REVERSED`, commits idempotency (`200 OK`, `reversal_entry_id: null`). Zero journal entries written.
  2. `CAPTURED -> REVERSED`: Queries original `PAYMENT_CHAIN_CAPTURE` `journal_entries.id`, locks all distinct chain accounts ascending, builds flipped compensating journal lines (every debit becomes a credit of the same amount on the same account and vice versa), calls `post_journal(...)` with `reference_type = 'PAYMENT_CHAIN_REVERSAL'`, `reference_id = chain.id`, `external_reference = f"reversal_of:{original_entry_id}"`, `outbox_event_type = 'payment_chain.reversed'`, updates chain + legs to `REVERSED`, commits idempotency (`200 OK`, `reversal_entry_id: <uuid>`).

---

### B. Accounting Model

All examples assume `INR` (`paise`), `CREDIT`-normal accounts (`balance = credits - debits`, `available = balance - held`), `allow_overdraft = false`.

#### Example 1: One-Leg Chain (`Customer -> Merchant`, `50000` paise)
Initial state: `Customer (bal=100000, held=0, avail=100000)`, `Merchant (bal=0, held=0, avail=0)`.

| Stage | Operation | `Customer` `(bal / held / avail)` | `Merchant` `(bal / held / avail)` | Journal Lines Posted |
| :--- | :--- | :--- | :--- | :--- |
| 1. Create | `POST /v1/payment-chains` | `100000 / 0 / 100000` | `0 / 0 / 0` | None |
| 2. Authorize | `POST /{id}/authorize` | `100000 / 50000 / 50000` | `0 / 0 / 0` | None (`held_minor += 50000`) |
| 3a. Reverse (from `AUTHORIZED`) | `POST /{id}/reverse` | `100000 / 0 / 100000` | `0 / 0 / 0` | None (`held_minor -= 50000`) |
| 3b. Capture (from `AUTHORIZED`) | `POST /{id}/capture` | `50000 / 0 / 50000` | `50000 / 0 / 50000` | Entry `E_cap`: `DR Customer 50000`, `CR Merchant 50000` (`SUM DR = SUM CR = 50000`) |
| 4. Reverse (from `CAPTURED`) | `POST /{id}/reverse` | `100000 / 0 / 100000` | `0 / 0 / 0` | Entry `E_rev` (`external_reference = "reversal_of:<E_cap>"`): `DR Merchant 50000`, `CR Customer 50000` |

#### Example 2: Two-Leg Marketplace Split Chain (`Customer -> Merchant 45000` + `Customer -> PlatformFee 5000`)
Initial state: `Customer (bal=100000, held=0, avail=100000)`, `Merchant (0 / 0 / 0)`, `PlatformFee (0 / 0 / 0)`.

| Stage | `Customer` `(bal/held/avail)` | `Merchant` `(bal/held/avail)` | `PlatformFee` `(bal/held/avail)` | Journal Lines Posted |
| :--- | :--- | :--- | :--- | :--- |
| 1. Create | `100000 / 0 / 100000` | `0 / 0 / 0` | `0 / 0 / 0` | None (`chain.amount_minor = 50000`) |
| 2. Authorize | `100000 / 50000 / 50000` | `0 / 0 / 0` | `0 / 0 / 0` | None (aggregated hold `+45000 + 5000 = +50000` on `Customer`) |
| 3. Capture | `50000 / 0 / 50000` | `45000 / 0 / 45000` | `5000 / 0 / 5000` | Single balanced entry `E_cap` (4 lines):<br>• `DR Customer 45000` (Leg 1)<br>• `CR Merchant 45000` (Leg 1)<br>• `DR Customer 5000` (Leg 2)<br>• `CR PlatformFee 5000` (Leg 2)<br>`SUM DR = 50000 == SUM CR = 50000` |
| 4. Reverse (from `CAPTURED`) | `100000 / 0 / 100000` | `0 / 0 / 0` | `0 / 0 / 0` | Single balanced entry `E_rev` (`external_reference = "reversal_of:<E_cap>"`, 4 lines):<br>• `DR Merchant 45000`, `CR Customer 45000`<br>• `DR PlatformFee 5000`, `CR Customer 5000`<br>`SUM DR = 50000 == SUM CR = 50000` |

*(For `DEBIT`-normal pairs, `DEBIT -> DEBIT` flips sides: capture credits source and debits dest; reversal debits source and credits dest.)*

#### Example 3: Two-Leg Pass-Through Chain (`Leg 1: A -> B 50000` + `Leg 2: B -> C 50000`)
`chain.amount_minor = 100000`, all `CREDIT`-normal `INR`, `A` starts with `(bal=50000, held=0, avail=50000, allow_overdraft=false)`, `C` starts with `(0 / 0 / 0, allow_overdraft=false)`.

| Scenario for Intermediate `B` | `authorize` Outcome | `capture` Outcome & Final `(bal / held / avail)` |
| :--- | :--- | :--- |
| **3a. `B` funded, no overdraft** (`B: 50000/0/50000, overdraft=false`) | `AUTHORIZED`: holds `+50000` on `A` (`avail=0`) and `+50000` on `B` (`avail=0`). | `CAPTURED`: releases holds (`A.held=0, B.held=0`); posts 4 lines (`DR A 50000, CR B 50000, DR B 50000, CR C 50000`). Final: `A (0/0/0)`, `B (50000/0/50000)`, `C (50000/0/50000)`. |
| **3b. `B` unfunded, no overdraft** (`B: 0/0/0, overdraft=false`) | `FAILED` (`failure_reason='INSUFFICIENT_FUNDS'`, `200 OK`): Phase 1 detects `B` fails (`0 - 50000 < 0`) **before** any update. **Zero holds placed** (`A.held=0, B.held=0`). | Rejected (`409 INVALID_STATE` — `FAILED` is terminal). |
| **3c. `B` unfunded, overdraft enabled** (`B: 0/0/0, overdraft=true`) | `AUTHORIZED`: `A` passes (`50000 >= 50000`); `B` passes because `allow_overdraft=true` (`B.held=50000, avail=-50000`). | `CAPTURED`: releases holds (`A.held=0, B.held=0`); posts 4 lines (`DR A 50000, CR B 50000, DR B 50000, CR C 50000`). Net delta on `B` is `+50000 - 50000 = 0`. Final: `A (0/0/0)`, `B (0/0/0)`, `C (50000/0/50000)`. |

#### Original-to-Reversal Journal Entry Linkage
1. Both entries have `tenant_id = chain.tenant_id` and `reference_id = chain.id`.
2. Capture entry has `reference_type = 'PAYMENT_CHAIN_CAPTURE'`; reversal entry has `reference_type = 'PAYMENT_CHAIN_REVERSAL'`.
3. Reversal entry sets `external_reference = f"reversal_of:{original_journal_entry_id}"` (48 chars, immutable once sealed by `fn_journal_entries_immutability`).
4. `payment_chain.reversed` outbox payload includes both `journal_entry_id` (reversal) and `original_journal_entry_id` (capture).

---

### C. Database Design (Migration `006_payment_chain_holds_and_grants.py`)

No new tables are added (preserving the exact 11 tables in `ledgerguard`). No existing migrations (`001`–`005`) are modified.

#### 1. `ledgerguard.adjust_account_holds(...)` Contract
```sql
CREATE FUNCTION ledgerguard.adjust_account_holds(
    p_tenant_id UUID,
    p_currency CHAR(3),
    p_adjustments JSONB  -- [{"account_id": "<uuid>", "delta_minor": <signed_int>}, ...]
)
RETURNS TABLE (
    applied BOOLEAN,
    outcome_code TEXT,
    failed_account_id UUID
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, ledgerguard, pg_temp
```
- **SECURITY DEFINER Hardening, Ownership & Privileges:**
  - Created under `SET LOCAL ROLE ledgerguard_definer;` ... `RESET ROLE;` (using `m03_grant_handoff.sql` / `m03_revoke_handoff.sql` in production/staging).
  - Requires `GRANT UPDATE (held_minor) ON ledgerguard.accounts TO ledgerguard_definer;` (as `ledgerguard_migrator`, since Migration `002` only granted `UPDATE (balance_minor)` to `ledgerguard_definer`).
  - **Fully qualified references:** Every table and catalog function is schema-qualified (`ledgerguard.accounts`, `pg_catalog.jsonb_typeof`, `pg_catalog.jsonb_array_length`, `pg_catalog.jsonb_array_elements`, `pg_catalog.jsonb_object_keys`, `pg_catalog.trunc`).
  - **Zero dynamic SQL:** No `EXECUTE` SQL strings anywhere in the function body.
  - **Exact privilege assignment:** Atomically executes `REVOKE ALL ON FUNCTION ledgerguard.adjust_account_holds(UUID, CHAR(3), JSONB) FROM PUBLIC;` and `GRANT EXECUTE ON FUNCTION ledgerguard.adjust_account_holds(UUID, CHAR(3), JSONB) TO ledgerguard_app;` ONLY.
- **Strict JSONB & BIGINT Input Validation (All Checked Before Locking/Mutating):**
  - Reject any NULL parameter (`p_tenant_id IS NULL OR p_currency IS NULL OR p_adjustments IS NULL` -> `22023`), invalid currency (`p_currency !~ '^[A-Z]{3}$'` -> `22023`), non-array or empty `p_adjustments` (`22023`), or any non-object element (`22023`).
  - **Exact key allowlist per object (rejects unexpected or missing fields):**
    ```sql
    SELECT COUNT(*), COUNT(*) FILTER (WHERE k IN ('account_id', 'delta_minor'))
    INTO v_key_count, v_allowed_key_count
    FROM pg_catalog.jsonb_object_keys(v_item) AS k;

    IF v_key_count <> 2 OR v_allowed_key_count <> 2 THEN
        RAISE EXCEPTION 'Each adjustment must contain exactly account_id and delta_minor'
            USING ERRCODE = '22023';
    END IF;
    ```
  - **`account_id` validation:** Must satisfy `pg_catalog.jsonb_typeof(v_item -> 'account_id') = 'string'` and match UUID syntax `^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$` (case-insensitive) before casting `::UUID`; otherwise raise `22023`.
  - **`delta_minor` validation:**
    - Must satisfy `pg_catalog.jsonb_typeof(v_item -> 'delta_minor') = 'number'` (explicitly rejects JSON strings such as `"100"`, booleans `true`/`false`, `null`, arrays, and objects -> `22023`).
    - Parse as `NUMERIC`: `v_delta_num := (v_item ->> 'delta_minor')::NUMERIC`.
    - Require mathematical integrality using `pg_catalog.trunc(v_delta_num) = v_delta_num` (rejects fractional values such as `10.5` -> `22023`).
    - Reject zero (`v_delta_num = 0` -> `22023`).
    - Explicitly check signed 64-bit `BIGINT` bounds (`v_delta_num < -9223372036854775808::NUMERIC OR v_delta_num > 9223372036854775807::NUMERIC` -> `22003`) before casting to `BIGINT`.
    - *Lexical-notation boundary note:* PostgreSQL `JSONB` stores numeric values internally as `NUMERIC` and does not reliably preserve original lexical notation (for example, `1e3` may extract as `1000`), so the database function cannot reliably distinguish `1000` from `1e3` after `JSONB` parsing. Rejecting lexical scientific notation (such as `1e3`, which JSON parsers decode as float `1000.0`) is enforced at the API input boundary (Pydantic `StrictInt` -> `422`) before conversion to `JSONB`.
  - **Explicit `BIGINT` Range Validation on Aggregation (`SUM(bigint)` Returns `NUMERIC`!):**
    - PostgreSQL `SUM(BIGINT)` returns `NUMERIC`, **not** `BIGINT`, so `SUM` itself does **not** automatically raise `22003` when duplicate account adjustments exceed signed 64-bit bounds.
    - Therefore, `adjust_account_holds()` aggregates in `NUMERIC` (`v_agg_num := SUM(delta_num)` per `account_id`) and explicitly validates **before** casting to `BIGINT`:
      1. Mixed positive and negative deltas for the same account are summed deterministically in `NUMERIC` (e.g., `+500` and `-200` -> net `+300`); if `v_agg_num = 0` (e.g., `+500` and `-500`) -> raise `22023` (net adjustment cannot be zero).
      2. If `v_agg_num < -9223372036854775808::NUMERIC OR v_agg_num > 9223372036854775807::NUMERIC` -> raise `22003` (`Aggregated hold delta exceeds BIGINT range`).
      3. Only after passing this check is `v_agg_num::BIGINT` used.
    - Similarly, for `held_minor + total_delta`, compute `v_new_held_num := a.held_minor::NUMERIC + agg.total_delta::NUMERIC` in `NUMERIC`:
      1. If `v_new_held_num < 0` -> raise `22023` (invariant violation: cannot release more than held).
      2. If `v_new_held_num > 9223372036854775807::NUMERIC` -> raise `22003` (`Resulting held_minor exceeds BIGINT range`).
      3. Check available funds in `NUMERIC` (`a.balance_minor::NUMERIC - v_new_held_num < 0`) to prevent subtraction overflow on extreme overdraft balances.
      4. Cast `v_new_held_num::BIGINT` only in Phase 2 `UPDATE`.
- **Tenant Isolation & Lock Ordering:**
  - Joins `ledgerguard.accounts a` with aggregated deltas using `WHERE a.tenant_id = p_tenant_id` **before** `ORDER BY a.id ASC FOR UPDATE OF a`.
  - Foreign-tenant rows are **never locked**; if `v_locked_count <> v_distinct_count` (including an invalid/missing/foreign second account after a valid first account), raises `P0002` with **zero** writes to any account (identical for nonexistent and foreign-tenant accounts — zero existence oracle).
- **Two-Phase Atomicity Across Multiple Accounts:**
  - **Phase 1 (Validate all locked rows, zero writes):**
    - Currency mismatch (`a.currency <> p_currency`) -> `RAISE EXCEPTION ... USING ERRCODE = '22023'`.
    - `v_new_held_num < 0` -> `22023`; `v_new_held_num > MAX_BIGINT` -> `22003`.
    - If `agg.total_delta > 0` AND `NOT a.allow_overdraft` AND `(a.balance_minor < 0 OR (a.balance_minor::NUMERIC - v_new_held_num) < 0)`: record first `v_insufficient_account_id := a.id` (deterministic ascending UUID order) while continuing to validate remaining accounts so genuine `22023`/`22003`/`P0002` errors are never masked.
  - **Decision:** If `v_insufficient_account_id IS NOT NULL`, return `(false, 'INSUFFICIENT_FUNDS', v_insufficient_account_id)` immediately — **zero accounts updated, transaction stays healthy**.
  - **Phase 2 (Apply all):** `UPDATE ledgerguard.accounts SET held_minor = (held_minor::NUMERIC + agg.total_delta::NUMERIC)::BIGINT WHERE tenant_id = p_tenant_id AND id = agg.account_id`; return `(true, 'APPLIED', NULL)`.

#### 2. Column-Level Privileges, Repository Contract & Safety Index
- `GRANT UPDATE (held_minor) ON ledgerguard.accounts TO ledgerguard_definer;`
- `GRANT UPDATE (status, failure_reason) ON ledgerguard.payment_chains TO ledgerguard_app;`
- `GRANT UPDATE (status) ON ledgerguard.payment_legs TO ledgerguard_app;`
- **Explicit Confirmation:** `ledgerguard_app` receives **NO** table-level `UPDATE` privilege on `accounts`, `payment_chains`, or `payment_legs`, and **NO** column-level `UPDATE` privilege on **any** `ledgerguard.accounts` column (neither `balance_minor` nor `held_minor`).
- **`PaymentChainRepository.update_status(...)` Explicit Semantics:**
  - Raises `ResourceNotFoundError` if `(tenant_id, chain_id)` does not exist (0 rows updated on `payment_chains`).
  - Explicitly clears `failure_reason = NULL` for all non-`FAILED` statuses (`PENDING`, `AUTHORIZED`, `CAPTURED`, `REVERSED`); persists non-empty `failure_reason` when `status == 'FAILED'`.
  - Updates `payment_chains` and **every** associated `payment_legs` row atomically in the caller's transaction, verifying the updated leg row count matches the expected leg count (`1 <= count <= 2`, raising `RuntimeError` if inconsistent).
- **Partial Unique Index on `journal_entries`:**
  ```sql
  CREATE UNIQUE INDEX uq_journal_entries_payment_chain_ref
      ON ledgerguard.journal_entries (tenant_id, reference_type, reference_id)
      WHERE reference_type IN ('PAYMENT_CHAIN_CAPTURE', 'PAYMENT_CHAIN_REVERSAL');
  ```
  Provides a DB-level backstop against duplicate capture or duplicate reversal entries and indexes capture-entry lookup during `CAPTURED -> REVERSED`.

---

### D. Locking and Concurrency

#### Global Lock Order Across M2 & M3
Every mutating transaction in LedgerGuard acquires row locks in this strict global hierarchy:
1. `ledgerguard.idempotency_keys` (`INSERT ... ON CONFLICT DO NOTHING`, scoped `200ms` `lock_timeout`, immediately reset to `0`)
2. `ledgerguard.payment_chains` (`SELECT ... WHERE tenant_id = :tid AND id = :cid FOR UPDATE`) — *M3 transition endpoints only*
3. `ledgerguard.accounts` (`ORDER BY a.id ASC FOR UPDATE OF a`) — *always **all** distinct accounts touched by the transaction in ascending UUID order*

#### Critical Capture Locking Rule (Preventing M2 <-> M3 Deadlocks)
Suppose a chain has `Leg 1: source = B, dest = A` where `UUID(A) < UUID(B)`.
- If `capture` called `adjust_account_holds([B])` first (locking `B`) and then `post_journal([B, A])` (locking `A` then `B`), `capture` would acquire locks in order `B -> A`, which **could deadlock** against a concurrent M2 transfer `A -> B` (`A -> B`).
- **Mandatory Rule:** `CapturePaymentChainUseCase` and `ReversePaymentChainUseCase` (from `CAPTURED`) MUST call `uow.accounts.lock_accounts_by_ids(tenant_id, all_leg_source_and_dest_ids)` **first** (locking `[A, B]` in ascending UUID order). Subsequent calls to `adjust_account_holds` (subset `[B]`) and `post_journal` (`[A, B]`) only re-acquire already-held locks in the same transaction.
- `AuthorizePaymentChainUseCase` and `ReversePaymentChainUseCase` (from `AUTHORIZED`) only touch `source_account_id`s, which `adjust_account_holds` locks in ascending UUID order (`ORDER BY a.id ASC FOR UPDATE`).

#### Why Opposite-Direction Transfers & Concurrent Chain Ops Cannot Form a Lock Cycle
- **M2 vs. M2 (`A -> B` and `B -> A`):** Both lock `accounts` in ascending UUID order (`min(A,B) -> max(A,B)`).
- **M2 vs. M3:** M2 locks `idempotency_keys -> accounts (asc)`. M3 locks `idempotency_keys -> payment_chains -> accounts (asc)`. No transaction ever locks `accounts` before `payment_chains`, so no `payment_chains <-> accounts` cycle exists.
- **Concurrent `authorize`/`capture`/`reverse` on the same chain:** Serialized at step 2 (`SELECT ... FROM payment_chains WHERE tenant_id = :tid AND id = :cid FOR UPDATE`). The winner commits the new state; the waiter unblocks, re-reads the committed state (PostgreSQL `READ COMMITTED` re-evaluates locked row), sees the new state, and fails with `409 INVALID_STATE` (or replays if same `Idempotency-Key`).
- **Residual `40P01`/`40001`:** Handled by `run_with_db_retry` with full rollback + fresh Unit of Work per attempt (`503` if exhausted).

---

### E. Idempotency

All 4 M3 endpoints require `Idempotency-Key` (1..255 trimmed chars) and compute `request_hash` via `canonical_request_hash(method="POST", route_template=..., payload=...)`:
- `POST /v1/payment-chains`: `route_template = "/v1/payment-chains"`, `payload = {"currency": ..., "legs": [...]}`.
- `POST /v1/payment-chains/{id}/authorize`: `route_template = "/v1/payment-chains/{id}/authorize"`, `payload = {"chain_id": str(chain_id)}`.
- `POST /v1/payment-chains/{id}/capture`: `route_template = "/v1/payment-chains/{id}/capture"`, `payload = {"chain_id": str(chain_id)}`.
- `POST /v1/payment-chains/{id}/reverse`: `route_template = "/v1/payment-chains/{id}/reverse"`, `payload = {"chain_id": str(chain_id)}`.

| Outcome | Idempotency Record Fate | HTTP Response | Subsequent Retry with Same Key + Same Payload |
| :--- | :--- | :--- | :--- |
| **Success** (`create`, `authorize->AUTHORIZED`, `capture->CAPTURED`, `reverse->REVERSED`) | **Committed** as `COMPLETED` with exact `response_status` (`201` or `200`) and `response_body` in same TX. | `201` / `200` | Replays exact stored status & JSON body without re-executing mutations. |
| **Expected Business Failure: `authorize` Insufficient Funds** (`PENDING -> FAILED`) | **Committed** as `COMPLETED` (`response_status = 200`, `response_body = {"id": ..., "status": "FAILED", "failure_reason": "INSUFFICIENT_FUNDS"}`) in same TX. | `200 OK` | Replays exact `FAILED` JSON body (does not return `409 INVALID_STATE`). |
| **Expected Business Failure: `CAPTURED -> REVERSED` Insufficient Destination Funds** | **Committed** as `COMPLETED` (`response_status = 422`, `response_body = {"error": {"code": "INSUFFICIENT_FUNDS", "message": "Available balance is insufficient for reversal"}}`) in same TX; chain stays `CAPTURED`. | `422 Unprocessable Content` | Replays exact stored `422` JSON body even if destination is later funded. A **new** `Idempotency-Key` may retry reversal once funded. |
| **Invalid State Transition (`409`), Not Found (`404`), Schema/Domain Validation Error (`422`)** | **Rolled back** (no `idempotency_keys` row persisted, matching M2 behavior). | `409` / `404` / `422` | Re-evaluates cleanly. |
| **Same Key + Different Payload/Route/Chain** | Read existing `COMPLETED` row, rollback. | `409 IDEMPOTENCY_CONFLICT` | Same `409`. |
| **Concurrent In-Flight Same Key (`55P03`)** | Rollback immediately on `200ms` `lock_timeout`. | `409 IDEMPOTENCY_IN_PROGRESS` + `Retry-After: 1` | Replays once winner commits (or proceeds if winner rolled back). |
| **Transient DB Error (`40P01` / `40001`)** | Rolled back completely; `run_with_db_retry` opens a fresh UoW and retries from `idempotency.acquire()`. | Succeeds on retry, or `503 RETRY_EXHAUSTED` | Standard idempotency replay if committed. |

#### Transaction-Safe Reversal Insufficient-Funds Flow (`CAPTURED -> REVERSED`)
1. `uow.idempotency.acquire(...)` (`lock_timeout = 200ms`, reset to `0`). If conflict + `COMPLETED` + matching hash, replay the exact stored `(response_status, response_body)` — returning `200` or `422` identically.
2. Lock `payment_chains` (`SELECT ... WHERE tenant_id = :tid AND id = :cid FOR UPDATE`) and verify `status == 'CAPTURED'`.
3. Lock **all** distinct leg accounts (`source_account_id ∪ dest_account_id`) in ascending UUID order via `uow.accounts.lock_accounts_by_ids(tenant_id, all_account_ids)`.
4. Run pure domain structured pre-validation (`validate_reversal_feasibility(locked_accounts, legs, currency)`), aggregating net reversal `debits` (`SUM(debit_minor)`) and `credits` (`SUM(credit_minor)`) per distinct account across all reversal lines (handling multi-leg shared accounts) and computing the exact resulting balance per account `normal_side`:
   - **`CREDIT`-normal account:** `new_balance = current_balance + credits - debits`
   - **`DEBIT`-normal account:** `new_balance = current_balance + debits - credits`
   - Account for existing `held_minor` and enforce the exact same balance, available-funds, and `BIGINT` bounds invariants as `post_journal()`:
     - Reject (insufficient funds) if `NOT allow_overdraft AND (new_balance < 0 OR (new_balance - held_minor) < 0)`.
     - Reject (`InvalidTransferAmountError`, `422`) if `new_balance` falls outside signed 64-bit `BIGINT` bounds (`MIN_BIGINT_MINOR .. MAX_BIGINT_MINOR`).
   - **If insufficient funds:** Do **not** invoke `post_journal()` (no `P0001`, transaction stays healthy). Leave `payment_chains` and `payment_legs` in `CAPTURED`, emit zero outbox events, call `uow.idempotency.complete(response_status=422, response_body={"error": {"code": "INSUFFICIENT_FUNDS", "message": "..."}})`, and `COMMIT`.
   - **If feasible:** Call `uow.ledger.post_journal(...)` as the **authoritative DB journal-posting boundary** (defense-in-depth re-check + atomic journal + `payment_chain.reversed` outbox), update chain + legs to `REVERSED`, complete `idempotency_keys` (`200`), and `COMMIT`.
- **Correctness Analysis:** Because all distinct accounts referenced by the reversal remain locked `FOR UPDATE` in ascending UUID order from step 3 through `COMMIT`, no concurrent transaction can mutate `balance_minor` or `held_minor` between pre-validation (step 4) and `post_journal()` (step 5). `post_journal()` is never weakened and remains the sole authoritative writer of `accounts.balance_minor`, `journal_entries`, and `journal_lines`.

---

### F. Failure and Crash Scenarios

Because every M3 endpoint executes all state changes in **one atomic PostgreSQL transaction** (and never uses Redis for state):
1. **Crash before `adjust_account_holds` during `authorize`:** TX rolls back -> chain stays `PENDING`, `held_minor` unchanged, no `idempotency_keys` row persisted. Client retry succeeds cleanly.
2. **Crash after `adjust_account_holds` (`APPLIED`) but before `COMMIT` during `authorize`:** TX rolls back -> PostgreSQL reverts `accounts.held_minor`, `payment_chains.status`, `payment_legs.status`, and `idempotency_keys`. Zero leaked holds.
3. **Crash after `adjust_account_holds` (`INSUFFICIENT_FUNDS`) and `UPDATE payment_chains SET status='FAILED'` but before `COMMIT`:** TX rolls back -> chain stays `PENDING`, no `idempotency_keys` row persisted. Client retry re-evaluates cleanly.
4. **Crash during `capture` after hold release (`held_minor -= amount`) and `post_journal` but before `COMMIT`:** TX rolls back -> `held_minor` is restored, `balance_minor` is restored, `journal_entries`/`journal_lines` and `outbox_events` vanish, chain stays `AUTHORIZED`, `idempotency_keys` rolls back. Zero lost funds, zero orphaned holds, zero phantom outbox events.
5. **Crash during `reverse` (from `AUTHORIZED` or `CAPTURED`) before `COMMIT`:** TX rolls back -> chain stays `AUTHORIZED` or `CAPTURED`, holds/balances/journals/outbox/idempotency all remain untouched.
6. **Crash after `COMMIT` before HTTP response reaches client:** Client retries with the same `Idempotency-Key` -> hits `COMPLETED` row -> receives exact stored response (`201`/`200`) with zero duplicate holds, captures, or reversals.

---

### G. Testing Strategy

#### 1. Unit Tests (`tests/unit/test_m3_1_payment_chain_domain.py`)
- Valid 1-leg and 2-leg chain construction (`chain_id:seq_no:op`, `amount_minor = SUM(legs)`).
- Reject 0 legs, >2 legs, non-contiguous/duplicate `seq_no`, same source & dest, `<= 0` / float / bool / `> MAX_BIGINT_MINOR` amounts, currency mismatch, incompatible `normal_side`.
- Exhaustive FSM transition matrix: every `(state, action)` pair (5 states × 3 actions = 15 cases).
- Per-source hold aggregation (same-source split vs. multi-source).
- Capture journal lines (2 lines for 1-leg, 4 lines for 2-leg; `CREDIT->CREDIT` & `DEBIT->DEBIT`) and compensating reversal line flipping (`SUM(debit) == SUM(credit)`).
- Pure stdlib-only import boundary check on `app/domain/payment_chains.py`.

#### 2. Real PostgreSQL Integration Tests (`tests/integration/test_m3_2_holds_and_repo.py`)
- **Catalog-Level `SECURITY DEFINER` Ownership & Permissions Proof:**
  - Verify `006` downgrade/upgrade (`005 <-> 006`).
  - Query `pg_proc` + `pg_namespace` to verify exact function signature `adjust_account_holds(uuid, character, jsonb)`, `prosecdef = true`, owner `ledgerguard_definer`, `proconfig` contains `search_path=pg_catalog, ledgerguard, pg_temp`, `PUBLIC` `EXECUTE` revoked (`proacl` / `has_function_privilege('public', ...)` is `False`), and `EXECUTE` granted **only** to `ledgerguard_app`.
- **Comprehensive Least-Privilege Proof (Catalog + Runtime as `ledgerguard_app`):**
  - Catalog checks (`has_table_privilege` / `has_column_privilege` across all `information_schema.columns`): confirm `ledgerguard_app` has **no** table-level `UPDATE` on `accounts`, `payment_chains`, or `payment_legs`, and **no** column-level `UPDATE` on **any** `accounts` column.
  - Runtime checks as `ledgerguard_app`: assert `42501 (insufficient_privilege)` on `UPDATE` for every immutable column of `accounts` (`held_minor`, `balance_minor`), `payment_chains` (`id`, `tenant_id`, `currency`, `amount_minor`, `created_at`), and `payment_legs` (`id`, `tenant_id`, `chain_id`, `currency`, `seq_no`, `op`, `leg_key`, `source_account_id`, `dest_account_id`, `amount_minor`), plus `DELETE` on `payment_chains`/`payment_legs`.
- **Critical Transaction Test (Real PG):** Call `adjust_account_holds()` with insufficient funds inside an open transaction; assert it returns `(applied=False, outcome_code='INSUFFICIENT_FUNDS', failed_account_id=...)`, assert **zero** `accounts.held_minor` rows changed (including on a 2-account call where account 1 had funds and account 2 did not), and prove that subsequent `UPDATE payment_chains SET status='FAILED'`, `UPDATE idempotency_keys SET status='COMPLETED'`, and `COMMIT` succeed in the **same transaction** without `SQLSTATE 25P02`.
- **Strict JSONB, `NUMERIC`/`BIGINT` Overflow & Edge-Case Validation Tests (Real PG):**
  - Reject NULL parameters (`p_tenant_id`, `p_currency`, `p_adjustments` -> `22023`) and invalid currency (`"us"`, `"INVALID"`, or account currency mismatch -> `22023`, zero writes).
  - Reject JSON string numeric text (`"delta_minor": "100"`), booleans (`true`/`false`), non-integral numeric values (`10.5`, failing `trunc(value) = value`), `null`, and `0` (`22023`). *(Lexical scientific notation such as `1e3` is tested at the API `StrictInt` boundary in `test_m3_4_payment_chains_api.py`, since PostgreSQL `JSONB` normalizes `1e3` to numeric `1000`.)*
  - Reject unexpected object fields (`{"account_id": ..., "delta_minor": 100, "extra": 1}`) and missing fields (`22023`).
  - Reject non-string or malformed UUID `account_id` (`22023`).
  - Duplicate account adjustments aggregating to zero (`+500` and `-500` -> `22023`, zero writes).
  - Mixed positive and negative deltas for the same account (`+500` and `-200` -> deterministically nets to `+300` and applies `held_minor += 300`).
  - Invalid/missing/foreign second account after a valid first account -> `P0002`, **zero** writes to first account.
  - Reject aggregated duplicate-account `delta_minor` exceeding signed 64-bit `BIGINT` max/min (`22003`), e.g. two entries of `6_000_000_000_000_000_000` for the same `account_id`.
  - Reject `held_minor + total_delta > MAX_BIGINT` (`22003`).
  - Reject releasing more than `held_minor` (`held_minor + total_delta < 0` -> `22023`, aborts TX).
- **Repository Correctness (`SqlAlchemyPaymentChainRepository`):**
  - `update_status()` raises `ResourceNotFoundError` for missing or foreign-tenant `chain_id`.
  - `update_status()` updates both `payment_chains` and all associated `payment_legs` atomically and verifies expected leg row count.
  - `update_status()` explicitly clears `failure_reason` to `NULL` for non-`FAILED` transitions.
- **Tenant Isolation & Non-Locking Proof:** Passing a foreign-tenant `account_id` to `adjust_account_holds` raises `P0002` (identical to nonexistent UUID) and does not lock the foreign row (`pg_locks` / concurrent session check).
- **Partial Unique Index:** Attempting a second `PAYMENT_CHAIN_CAPTURE` or `PAYMENT_CHAIN_REVERSAL` journal entry for the same `chain_id` fails with `23505 (unique_violation)`.
- **Concurrency & Rollback Proofs (Real PG):**
  - Two concurrent sessions calling `get_by_id_for_update()` on the same chain serialize cleanly.
  - Two concurrent sessions racing `+700` holds on a `balance=1000` account -> 1 `APPLIED`, 1 `INSUFFICIENT_FUNDS`, `available_minor >= 0`.
  - Rollback after `adjust_account_holds` (`APPLIED`) + `update_status('AUTHORIZED')` atomically reverts `held_minor` and `status`.

#### 3. Use-Case & Failure-Injection Integration Tests (`tests/integration/test_m3_3_payment_chains_usecase.py`)
- Full lifecycle tests against real PostgreSQL:
  - `PENDING -> AUTHORIZED -> CAPTURED` (1-leg and 2-leg; verifies `balance_minor`, `held_minor`, `available_minor`, `journal_entries`, `journal_lines`, `outbox_events`, and `/statement` `reconciled: true`).
  - `PENDING -> AUTHORIZED -> REVERSED` (verifies hold release, zero journal entries, zero outbox events).
  - `PENDING -> AUTHORIZED -> CAPTURED -> REVERSED` (verifies compensating journal entry, `external_reference = 'reversal_of:<id>'`, `payment_chain.reversed` outbox event, restored balances).
  - `PENDING -> FAILED` on insufficient funds (verifies `200`, `status='FAILED'`, `failure_reason='INSUFFICIENT_FUNDS'`, zero hold change, zero outbox events, and idempotent replay returns `200 FAILED` while a new key returns `409 INVALID_STATE`).
- **Explicit Pass-Through Chain (`A -> B`, `B -> C`) Tests (Real PG):**
  1. `B` has sufficient balance and `allow_overdraft = false` -> `authorize` holds both `A` and `B`, `capture` succeeds, `B` net balance unchanged, `A -= amount`, `C += amount`, `/statement` reconciled.
  2. `B` has insufficient balance and `allow_overdraft = false` -> `authorize` commits `FAILED` (`INSUFFICIENT_FUNDS`) with **zero** hold on `A` and **zero** hold on `B`, no `25P02`; `capture` returns `409 INVALID_STATE`.
  3. `B` has `balance = 0` and `allow_overdraft = true` -> `authorize` succeeds (`B.held = amount, avail = -amount`), `capture` succeeds (`A = 0, B = 0, C = amount`), `/statement` reconciled.
- **Reversal Insufficient-Funds Idempotency Tests (Real PG):**
  - `CAPTURED` chain where `dest_account` (`allow_overdraft = false`) spent funds:
    1. Reversal with `Key-1` returns `422 INSUFFICIENT_FUNDS`, commits `idempotency_keys` as `COMPLETED` (`422`) without `25P02`, leaves chain `CAPTURED`, zero reversal journal, zero outbox event.
    2. Fund `dest_account`, then retry with the **same** `Key-1` -> replays stored `422 INSUFFICIENT_FUNDS` (chain still `CAPTURED`).
    3. Retry with a **new** `Key-2` -> succeeds (`200 REVERSED`, compensating journal + `payment_chain.reversed` outbox committed).
  - `CAPTURED` chain where `dest_account` has `allow_overdraft = true` and `balance = 0` -> reversal succeeds (`200 REVERSED`).
- **Failure-Injection Rollback Tests (Real PG, Verified from a Separate Independent Session):**
  1. **Authorization failure injection:** Wrap `uow.commit()` to raise after `adjust_account_holds` (`APPLIED`), `payment_chains.update_status('AUTHORIZED')`, and `idempotency.complete(200)` execute, before `COMMIT`. Verify from a separate session: `held_minor` is unchanged (`0`), chain and legs remain `PENDING`, and zero `idempotency_keys` row remains.
  2. **Capture failure injection:** Wrap `uow.commit()` to raise after `adjust_account_holds` (hold release), `post_journal` (balance updates + capture journal + `payment_chain.captured` outbox), `payment_chains.update_status('CAPTURED')`, and `idempotency.complete(200)` execute, before `COMMIT`. Verify from a separate session: released holds are restored, account balances are unchanged, chain and legs remain `AUTHORIZED`, zero `PAYMENT_CHAIN_CAPTURE` journal entries/lines, zero `payment_chain.captured` outbox events, and zero capture `idempotency_keys` row remain.
  3. **Captured-reversal failure injection:** Wrap `uow.commit()` to raise after compensating `post_journal` (`PAYMENT_CHAIN_REVERSAL` + `payment_chain.reversed` outbox), `payment_chains.update_status('REVERSED')`, and `idempotency.complete(200)` execute, before `COMMIT`. Verify from a separate session: chain and legs remain `CAPTURED`, account balances are unchanged from pre-reversal values, zero `PAYMENT_CHAIN_REVERSAL` journal entries/lines, zero `payment_chain.reversed` outbox events, and zero reversal `idempotency_keys` row remain.
- **Genuine PostgreSQL `40001` Serialization Retry Proof (Real PG — No Mocked `TransientConcurrencyError`):**
  - Use a test-only `uow_factory` wrapper around `SqlAlchemyUnitOfWork` that retains strong references to every created UoW instance (`created_uows: list[SqlAlchemyUnitOfWork]`) and coordinates with a concurrent PostgreSQL session (`TX2`) using two explicit `asyncio.Event` barriers (`snapshot_ready`, `tx2_committed`) — **zero `asyncio.sleep` or timing assumptions**:
    1. **Attempt 1 (`SERIALIZABLE` before any SQL statement):** Verify `SqlAlchemyUnitOfWork.__aenter__()` executes no SQL, then inside the wrapped `__aenter__()` immediately execute `SET TRANSACTION ISOLATION LEVEL SERIALIZABLE` as the **very first SQL statement** in the transaction — strictly **before** `uow.idempotency.acquire()` executes `SET LOCAL lock_timeout` or `INSERT INTO idempotency_keys` — followed by a snapshot-establishing read on the target account (`SELECT id FROM ledgerguard.accounts WHERE tenant_id = :tid AND id = :acc_id`), then signal `snapshot_ready.set()`.
    2. **Barrier-coordinated conflicting `TX2`:** Running concurrently via `asyncio.gather` on an independent `asyncpg` connection, `TX2` awaits `snapshot_ready.wait()`, commits a conflicting update on that same account row, and signals `tx2_committed.set()`.
    3. **Deterministic real `40001` & origin capture:** A thin wrapper around `uow.accounts.adjust_holds` / `lock_accounts_by_ids` awaits `tx2_committed.wait()` on Attempt 1 before delegating to the real PostgreSQL call. PostgreSQL 16 deterministically aborts Attempt 1 with real `SQLSTATE 40001 (serialization_failure)`; the wrapper captures the real PostgreSQL `40001` origin (proving it was raised by PostgreSQL, not mocked) before re-raising `TransientConcurrencyError("40001")`.
    4. **Rollback & fresh UoW at normal isolation level:** `SqlAlchemyUnitOfWork.__aexit__()` rolls back Attempt 1's transaction and closes its session; `on_retry` records `(1, "40001")`. On **Attempt 2**, `uow_factory` creates a fresh `SqlAlchemyUnitOfWork` (`assert len(created_uows) == 2 and created_uows[0] is not created_uows[1]`) and leaves it at the **normal configured isolation level** (`READ COMMITTED`, no `SET TRANSACTION`), allowing Attempt 2 to acquire the same `Idempotency-Key` cleanly and commit.
    5. **Independent session verification:** Query from a separate session to assert zero duplicate holds, exactly 1 `idempotency_keys` row (`COMPLETED`), and (for capture) exactly 1 `journal_entries` row and 1 `outbox_events` row.

#### 4. API E2E & Concurrency Tests (`tests/integration/test_m3_4_payment_chains_api.py`)
- **HTTP Contracts & Boundary Validation:**
  - All 4 endpoints (`201`, `200`, `401`, `404` cross-tenant, `409` invalid state / idempotency conflict / `IN_PROGRESS` `Retry-After: 1`, `422` float / lexical scientific notation `1e3` / boolean / numeric string / bad legs / extra fields / missing `Idempotency-Key` / insufficient reversal funds).
  - **Unexpected transition request bodies (Explicit Decision):** Transition endpoints (`/{id}/authorize`, `/{id}/capture`, `/{id}/reverse`) **reject any non-empty request body** with `422 INVALID_PAYMENT_CHAIN` (preventing silent misinterpretation of client-supplied partial amounts or extra fields), tested explicitly.
  - **Replay fidelity:** Verify replayed responses preserve exact stored HTTP status and JSON body on all 4 endpoints, including `create` after capture (`201`), `authorize` `FAILED` (`200`), and `reverse` deterministic `422 INSUFFICIENT_FUNDS`.
- **Metrics Accuracy (Baseline-Delta Assertions):**
  - Increment counters **strictly after commit** using exact conditions:
    - `payment_chains_created_total`: `not replayed`
    - `payment_chains_authorized_total`: `not replayed and status == "AUTHORIZED"`
    - `payment_chains_failed_total`: `not replayed and status == "FAILED"`
    - `payment_chains_captured_total`: `not replayed`
    - `payment_chains_reversed_total`: `not replayed and http_status == 200` (a fresh `422 INSUFFICIENT_FUNDS` reversal MUST NOT increment `payment_chains_reversed_total`)
  - Assert counter **deltas from a baseline snapshot** (never absolute counts) so test order cannot affect results.
- **Rate-Limit Isolation:** Exhaust rate limit on a **dedicated test tenant** (or isolated rate-limit config) so `429` testing never interferes with other E2E tests.
- **Concurrency Race Tests (Real PostgreSQL, `AsyncClient` + `asyncio.gather`):**
  1. Concurrent `authorize` with different `Idempotency-Key`s on the same `PENDING` chain -> exactly 1 succeeds (`200 AUTHORIZED`), all others get `409 INVALID_STATE`, single hold placed.
  2. Concurrent `capture` vs. `reverse` on the same `AUTHORIZED` chain -> accept **both legal serialized FSM outcomes**:
     - **Scenario A (`capture` locks first):** `capture` returns `200 CAPTURED` and `reverse` returns `200 REVERSED` (non-null `reversal_entry_id`) -> verify 2 posted journal entries (capture + reversal), 2 outbox events (`payment_chain.captured` + `payment_chain.reversed`), final status `REVERSED`, `held_minor == 0`, balances restored, statements `reconciled: true`.
     - **Scenario B (`reverse` locks first):** `reverse` returns `200 REVERSED` (`reversal_entry_id: null`) and `capture` returns `409 INVALID_STATE` -> verify 0 journal entries, 0 outbox events, final status `REVERSED`, `held_minor == 0`, balances unchanged, statements `reconciled: true`.
  3. Concurrent `capture` (`high -> low`) against opposite-direction M2 direct transfers (`low -> high`) -> both succeed (`200` & `201`), zero deadlocks or clean `40P01` retry recovery, `SUM(debits) == SUM(credits)`, `reconciled == true` on all accounts.
  4. Concurrent `authorize` of multiple chains drawing from the same wallet with limited funds -> exact subset authorized, rest committed `FAILED`, `available_minor >= 0` always preserved.

---

## 5. Vertical Slices (`M3.1`–`M3.4`)

1. **M3.1 — Domain FSM & Entities (Mentorship Core):**
   - `app/domain/entities.py` (add `PaymentChain`, `PaymentLeg`, result dataclasses)
   - `app/domain/exceptions.py` (add `InvalidPaymentChainError` if needed)
   - `app/domain/payment_chains.py` *(user implements FSM transitions against failing tests)*
   - `tests/unit/test_m3_1_payment_chain_domain.py`
2. **M3.2 — Migration `006` & Repositories:**
   - `alembic/versions/006_payment_chain_holds_and_grants.py`
   - `app/application/ports.py` (`PaymentChainRepositoryPort`, `AccountRepositoryPort.adjust_holds`, `UnitOfWorkPort.payment_chains`)
   - `app/infrastructure/db/repositories/payment_chains.py` + `accounts.py` (`adjust_holds`) + `uow.py`
   - `tests/integration/test_m3_2_holds_and_repo.py`
3. **M3.3 — Application Use Cases:**
   - `app/application/payment_chains.py` (`CreatePaymentChainUseCase`, `AuthorizePaymentChainUseCase`, `CapturePaymentChainUseCase`, `ReversePaymentChainUseCase`)
   - `tests/integration/test_m3_3_payment_chains_usecase.py`
4. **M3.4 — API Layer, Metrics, Wiring & E2E Concurrency:**
   - `app/schemas/payment_chain.py`, `app/api/v1/payment_chains.py`, `app/api/errors.py`, `app/core/metrics.py`, `app/main.py`
   - `tests/integration/test_m3_4_payment_chains_api.py`
   - Update `docs/DECISIONS.md` (M3 entry) and `docs/DATABASE.md` (document Migration `006`, `ledgerguard.adjust_account_holds(...)` `SECURITY DEFINER`, column-restricted privileges, and partial unique index — explicitly without implying PostgreSQL RLS) after verification passes.

---

## 6. Remaining Open Questions

**None.** All five M3 design decisions are resolved and locked in Section 3. Plan is `APPROVED` for execution starting with `M3.1`.
