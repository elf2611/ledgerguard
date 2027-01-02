# Database Design — LedgerGuard (PostgreSQL 16)

> **Inventory Note (`OQ-001`):** All **11 explicitly specified physical tables** are preserved below. Settlement CSV `COPY` uses a session-scoped `TEMP` staging table (`ON COMMIT DROP`).

---

## 1. Complete Entity-Relationship Diagram

```mermaid
erDiagram
    tenants {
        uuid id PK
        text name
        text webhook_url
        text webhook_secret_ciphertext
        text webhook_secret_kid
        timestamptz created_at
    }
    api_keys {
        uuid id PK
        uuid tenant_id FK
        text key_prefix
        text key_hash UK
        text scope
        timestamptz revoked_at
        timestamptz created_at
    }
    accounts {
        uuid id PK
        uuid tenant_id FK
        char_3 currency
        text normal_side
        text name
        bigint balance_minor
        bigint held_minor
        boolean allow_overdraft
        timestamptz created_at
    }
    journal_entries {
        uuid id PK
        uuid tenant_id FK
        char_3 currency
        text reference_type
        uuid reference_id
        timestamptz posted_at
        timestamptz created_at
    }
    journal_lines {
        uuid id PK
        uuid tenant_id FK
        uuid entry_id FK
        uuid account_id FK
        char_3 currency
        bigint debit_minor
        bigint credit_minor
    }
    payment_chains {
        uuid id PK
        uuid tenant_id FK
        char_3 currency
        bigint amount_minor
        text status
        text failure_reason
        timestamptz created_at
    }
    payment_legs {
        uuid id PK
        uuid tenant_id FK
        uuid chain_id FK
        char_3 currency
        smallint seq_no
        text op
        text leg_key UK
        uuid source_account_id FK
        uuid dest_account_id FK
        bigint amount_minor
        text status
    }
    idempotency_keys {
        uuid id PK
        uuid tenant_id FK
        text key
        text request_hash
        text status
        smallint response_status
        jsonb response_body
        timestamptz created_at
    }
    outbox_events {
        uuid id PK
        uuid tenant_id FK
        text event_type
        jsonb payload
        text status
        int attempts
        timestamptz lease_until
        uuid claim_token
        text last_error
        timestamptz next_attempt_at
        timestamptz delivered_at
        timestamptz created_at
    }
    recon_batches {
        uuid id PK
        uuid tenant_id FK
        text filename
        text status
        int total_rows
        timestamptz created_at
        timestamptz completed_at
    }
    recon_items {
        uuid id PK
        uuid tenant_id FK
        uuid batch_id FK
        text discrepancy_type
        uuid journal_entry_id FK
        text gateway_ref
        bigint ledger_amount_minor
        bigint gateway_amount_minor
        text details
    }

    tenants ||--o{ api_keys : ""
    tenants ||--o{ accounts : ""
    tenants ||--o{ journal_entries : ""
    tenants ||--o{ payment_chains : ""
    tenants ||--o{ idempotency_keys : ""
    tenants ||--o{ outbox_events : ""
    tenants ||--o{ recon_batches : ""
    journal_entries ||--|{ journal_lines : ""
    accounts ||--o{ journal_lines : ""
    payment_chains ||--|{ payment_legs : ""
    accounts ||--o{ payment_legs : ""
    recon_batches ||--o{ recon_items : ""
    journal_entries |o--o{ recon_items : ""
```

---

## 2. Table Specifications & Tenant-Scoped Constraints

1. **`tenants`**: `id UUID PK`, `name TEXT NOT NULL`, `webhook_url TEXT`, `webhook_secret_ciphertext TEXT` (AES-256-GCM encrypted), `webhook_secret_kid TEXT`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`.
2. **`api_keys`**: `id UUID PK`, `tenant_id UUID NOT NULL FK -> tenants(id)`, `key_prefix TEXT NOT NULL`, `key_hash TEXT NOT NULL UNIQUE`, `scope TEXT NOT NULL CHECK (scope IN ('read_write','admin'))`, `revoked_at TIMESTAMPTZ`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`. Index: `(tenant_id, revoked_at)`.
3. **`accounts`**: `id UUID PK`, `tenant_id UUID NOT NULL FK -> tenants(id)`, `currency CHAR(3) NOT NULL`, `normal_side TEXT NOT NULL DEFAULT 'CREDIT' CHECK (normal_side IN ('CREDIT','DEBIT'))`, `name TEXT NOT NULL`, `balance_minor BIGINT NOT NULL DEFAULT 0`, `held_minor BIGINT NOT NULL DEFAULT 0`, `allow_overdraft BOOLEAN NOT NULL DEFAULT false`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`.
   - **Unique:** `UNIQUE (tenant_id, id, currency)`.
   - **Checks:** `CHECK (held_minor >= 0)`, `CHECK (allow_overdraft OR (balance_minor >= 0 AND balance_minor - held_minor >= 0))`.
4. **`journal_entries`**: `id UUID PK`, `tenant_id UUID NOT NULL FK -> tenants(id)`, `currency CHAR(3) NOT NULL`, `reference_type TEXT NOT NULL`, `reference_id UUID NOT NULL`, `external_reference TEXT NULL` *(added in migration `004`)*, `posted_at TIMESTAMPTZ NULL`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`.
   - **Unique:** `UNIQUE (tenant_id, id)`, `UNIQUE (tenant_id, id, currency)`.
5. **`journal_lines`**: `id UUID PK`, `tenant_id UUID NOT NULL`, `entry_id UUID NOT NULL`, `account_id UUID NOT NULL`, `currency CHAR(3) NOT NULL`, `debit_minor BIGINT NOT NULL DEFAULT 0`, `credit_minor BIGINT NOT NULL DEFAULT 0`.
   - **Composite FKs:** `(tenant_id, entry_id, currency) -> journal_entries(tenant_id, id, currency)` (prevents cross-currency lines in one entry!), `(tenant_id, account_id, currency) -> accounts(tenant_id, id, currency)`.
   - **Check:** `CHECK ((debit_minor > 0 AND credit_minor = 0) OR (credit_minor > 0 AND debit_minor = 0))`.
   - **Index:** `(tenant_id, account_id, entry_id)`.
6. **`payment_chains`**: `id UUID PK`, `tenant_id UUID NOT NULL FK -> tenants(id)`, `currency CHAR(3) NOT NULL`, `amount_minor BIGINT NOT NULL CHECK (amount_minor > 0)`, `status TEXT NOT NULL CHECK (status IN ('PENDING','AUTHORIZED','CAPTURED','REVERSED','FAILED'))`, `failure_reason TEXT`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`.
   - **Unique:** `UNIQUE (tenant_id, id, currency)` (required target for `payment_legs` composite FK).
7. **`payment_legs`**: `id UUID PK`, `tenant_id UUID NOT NULL`, `chain_id UUID NOT NULL`, `currency CHAR(3) NOT NULL`, `seq_no SMALLINT NOT NULL CHECK (seq_no IN (1, 2))`, `op TEXT NOT NULL CHECK (op IN ('DEBIT_HOLD','CAPTURE','REVERSE'))`, `leg_key TEXT NOT NULL UNIQUE`, `source_account_id UUID NOT NULL`, `dest_account_id UUID NOT NULL`, `amount_minor BIGINT NOT NULL CHECK (amount_minor > 0)`, `status TEXT NOT NULL CHECK (status IN ('PENDING','AUTHORIZED','CAPTURED','REVERSED','FAILED'))`.
   - **Unique:** `UNIQUE (tenant_id, chain_id, seq_no)`.
   - **Check:** `CHECK (source_account_id <> dest_account_id)`.
   - **Composite FKs:**
     - `(tenant_id, chain_id, currency) -> payment_chains(tenant_id, id, currency)`
     - `(tenant_id, source_account_id, currency) -> accounts(tenant_id, id, currency)`
     - `(tenant_id, dest_account_id, currency) -> accounts(tenant_id, id, currency)`
   - **Chain Completion Guard:** Capture/completion transitions verify `COUNT(*) BETWEEN 1 AND 2` legs with matching `SUM(amount_minor)` or valid leg states before committing `CAPTURED`.
8. **`idempotency_keys`**: `id UUID PK`, `tenant_id UUID NOT NULL FK -> tenants(id)`, `key TEXT NOT NULL`, `request_hash TEXT NOT NULL`, `status TEXT NOT NULL CHECK (status IN ('IN_PROGRESS','COMPLETED'))`, `response_status SMALLINT`, `response_body JSONB`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`.
   - **Unique:** `UNIQUE (tenant_id, key)`.
9. **`outbox_events`**: `id UUID PK`, `tenant_id UUID NOT NULL FK -> tenants(id)`, `event_type TEXT NOT NULL`, `payload JSONB NOT NULL`, `status TEXT NOT NULL CHECK (status IN ('PENDING','PROCESSING','DELIVERED','DLQ'))`, `attempts INT NOT NULL DEFAULT 0`, `lease_until TIMESTAMPTZ`, `claim_token UUID`, `last_error TEXT`, `next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `delivered_at TIMESTAMPTZ`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`.
   - **Partial Indexes:**
     - `ix_outbox_claimable ON outbox_events (next_attempt_at, created_at) WHERE status = 'PENDING'`
     - `ix_outbox_expired_lease ON outbox_events (lease_until) WHERE status = 'PROCESSING'`
10. **`recon_batches`**: `id UUID PK`, `tenant_id UUID NOT NULL FK -> tenants(id)`, `filename TEXT NOT NULL`, `status TEXT NOT NULL CHECK (status IN ('PENDING','PROCESSING','COMPLETED','FAILED'))`, `total_rows INT NOT NULL DEFAULT 0`, `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `completed_at TIMESTAMPTZ`.
    - **Unique:** `UNIQUE (tenant_id, id)`.
11. **`recon_items`**: `id UUID PK`, `tenant_id UUID NOT NULL`, `batch_id UUID NOT NULL`, `discrepancy_type TEXT NOT NULL CHECK (discrepancy_type IN ('MISSING_IN_GATEWAY','MISSING_IN_LEDGER','AMOUNT_MISMATCH','DUPLICATE_SETTLEMENT','TIMING_DRIFT'))`, `journal_entry_id UUID`, `gateway_ref TEXT`, `ledger_amount_minor BIGINT`, `gateway_amount_minor BIGINT`, `details TEXT`.
    - **Composite FKs:**
      - `(tenant_id, batch_id) -> recon_batches(tenant_id, id)`
      - `(tenant_id, journal_entry_id) -> journal_entries(tenant_id, id)` (enforced when `journal_entry_id IS NOT NULL`).
    - **Index:** `(tenant_id, batch_id, id)` for cursor pagination.

- **Migrations & Metadata Isolation:** Alembic async `env.py` uses `async_engine_from_config` + `connection.run_sync()` over `postgresql+asyncpg://` (`MIGRATOR_DATABASE_URL`), with `version_table_schema="ledgerguard_meta"`, `include_schemas=True`, and an `include_name` filter scoping inspection to `ledgerguard` only (preserving exactly 11 application tables in `ledgerguard`).
- **Role Provisioning & Least-Privilege Grants:**
  - Cluster roles (`ledgerguard_migrator`, `ledgerguard_definer` `NOLOGIN`, `ledgerguard_app`) are provisioned idempotently via `scripts/bootstrap_roles.sql` and `scripts/bootstrap_schemas.sql` (outside Alembic, no hardcoded passwords).
  - `ledgerguard_app` has zero `TRUNCATE`/`DELETE`, zero writes on `journal_entries`/`journal_lines`, zero `UPDATE` on `accounts` (column-restricted `INSERT` forcing `0` defaults), column-restricted `SELECT` on `tenants` (excluding `webhook_secret_ciphertext`/`kid`), `SELECT, INSERT` only on `outbox_events` (until `ledgerguard_worker` in M4), and column-restricted `UPDATE` on operational tables.
  - **Row-Level Isolation Note:** Composite FKs enforce tenant-consistent *relationships* only; PostgreSQL RLS is out of scope, so `tenant_id` filtering is enforced in every repository query.
  - **M0.3 `SECURITY DEFINER` Ownership Handoff:** Before running `002_triggers_and_posting_fn`, admin runs `scripts/m03_grant_handoff.sql` (`GRANT ledgerguard_definer TO ledgerguard_migrator; GRANT CREATE ON SCHEMA ledgerguard TO ledgerguard_definer;`). `002` creates `ledgerguard.post_journal(...)`, transfers ownership to `ledgerguard_definer`, revokes `PUBLIC EXECUTE`, and grants `EXECUTE` to `ledgerguard_app` atomically. Immediately after, admin runs `scripts/m03_revoke_handoff.sql` to revoke the temporary membership and `CREATE` privilege.
  - **`ledgerguard.post_journal(...)` Signature & Error Contract (Migrations `002`, `004`, `005`):**
    ```sql
    ledgerguard.post_journal(
        p_tenant_id UUID,
        p_currency CHAR(3),
        p_reference_type TEXT,
        p_reference_id UUID,
        p_lines JSONB,           -- [{"account_id": uuid, "debit_minor": int, "credit_minor": int}, ...]
        p_outbox_event_type TEXT DEFAULT NULL,
        p_outbox_payload JSONB DEFAULT NULL,
        p_external_reference TEXT DEFAULT NULL
    ) RETURNS UUID
    ```
    - Validates non-null params, trimmed `1..255` `p_external_reference` (when set), `>= 2` lines, strictly positive single-side integer minor units, `SUM(debit) == SUM(credit)` (`22023`), matching currency (`22023`), and non-overdraft available funds (`P0001`).
    - Filters `WHERE a.tenant_id = p_tenant_id` **before** locking distinct accounts ascending (`ORDER BY a.id FOR UPDATE OF a`) so foreign-tenant rows are never locked and both foreign and nonexistent accounts return identical `P0002` (no existence oracle).
    - Updates `accounts.balance_minor` per `normal_side` (`CREDIT`: `credits - debits`; `DEBIT`: `debits - credits`), inserts draft entry (with `external_reference`) + lines, seals `posted_at = pg_catalog.now()`, and when `p_outbox_event_type IS NOT NULL`, inserts `outbox_events` with server-generated `journal_entry_id` authoritatively merged into `payload` (`p_outbox_payload || jsonb_build_object('journal_entry_id', v_entry_id::TEXT)`).
  - **`ledgerguard.lock_accounts_for_transfer(...)` Helper (Migration `004`):**
    ```sql
    ledgerguard.lock_accounts_for_transfer(
        p_tenant_id UUID,
        p_account_ids UUID[]
    ) RETURNS TABLE (id, tenant_id, currency VARCHAR(3), normal_side, name, balance_minor, held_minor, allow_overdraft, created_at)
    ```
    - Narrowly scoped `SECURITY DEFINER` function owned by `ledgerguard_definer` (`SET search_path = pg_catalog, ledgerguard, pg_temp`, `PUBLIC` revoked, `EXECUTE` granted only to `ledgerguard_app`). Locks tenant-scoped accounts in ascending UUID order (`ORDER BY a.id ASC FOR UPDATE OF a`) inside the caller's transaction without granting `UPDATE` on `accounts` to `ledgerguard_app`.
  - **`ledgerguard.adjust_account_holds(...)` & Payment-Chain Grants (Migration `006`):**
    ```sql
    ledgerguard.adjust_account_holds(
        p_tenant_id UUID,
        p_currency CHAR(3),
        p_adjustments JSONB      -- [{"account_id": "<uuid>", "delta_minor": <signed_int>}, ...]
    ) RETURNS TABLE (applied BOOLEAN, outcome_code TEXT, failed_account_id UUID)
    ```
    - `SECURITY DEFINER` function owned by `ledgerguard_definer` (`SET search_path = pg_catalog, ledgerguard, pg_temp`, zero dynamic SQL, all references schema-qualified, `PUBLIC` revoked, `EXECUTE` granted only to `ledgerguard_app`). Migration `006` grants `UPDATE (held_minor)` on `ledgerguard.accounts` strictly to `ledgerguard_definer` (`ledgerguard_app` retains zero table- or column-level `UPDATE` on `accounts`).
    - Validates strict JSONB typing (`jsonb_typeof`, `trunc(value) = value`, exact `{account_id, delta_minor}` keys, signed 64-bit `BIGINT` bounds in `NUMERIC`), filters `WHERE a.tenant_id = p_tenant_id` **before** `ORDER BY a.id ASC FOR UPDATE OF a` (tenant isolation enforced in SQL predicates — PostgreSQL RLS remains out of scope), and uses two-phase validate-then-apply so expected `INSUFFICIENT_FUNDS` returns `(FALSE, 'INSUFFICIENT_FUNDS', failed_account_id)` with zero row mutations and a healthy transaction.
    - Column-restricted operational grants for `ledgerguard_app`: `UPDATE (status, failure_reason)` on `ledgerguard.payment_chains` and `UPDATE (status)` on `ledgerguard.payment_legs`.
    - Partial unique index `uq_journal_entries_payment_chain_ref` on `ledgerguard.journal_entries (tenant_id, reference_type, reference_id) WHERE reference_type IN ('PAYMENT_CHAIN_CAPTURE', 'PAYMENT_CHAIN_REVERSAL')` enforces at most one capture and one reversal entry per chain.

---

## 3. Balance Consistency Approaches Evaluated (`OQ-002`, `PROPOSED — AWAITING HUMAN APPROVAL`)

| Dimension | A: App-Managed + Sorted `FOR UPDATE` | B: DB Trigger on `journal_lines` | C: `SECURITY DEFINER` Posting Function + Restricted Role |
| :--- | :--- | :--- | :--- |
| **Financial Correctness** | Relies on all writers using the posting service. | Enforced for all SQL writers, but hard to coordinate with `held_minor`. | **Strongest:** All ledger postings (`journal_entries`, `journal_lines`, `accounts.balance_minor`, `outbox_events`) execute in one controlled DB function. |
| **Concurrency & Deadlock Risk** | Deterministic (`ORDER BY id FOR UPDATE`). | **High risk:** Line-insertion order can deadlock if callers insert out of account-ID order. | Deterministic (`ORDER BY id FOR UPDATE` inside the function). |
| **DB Permissions & Direct SQL Risk** | App role has `UPDATE` on `accounts` (vulnerable to ad-hoc SQL bugs). | App role still needs `INSERT` on `journal_lines`. | `ledgerguard_app` has **no** direct `UPDATE` on `accounts`; executes only `ledgerguard.post_journal(...)`. |
| **Testability & Maintainability** | High (pure Python + SQLAlchemy). | Low (business logic split into SQL triggers). | Medium-High (SQL function tested via `pytest`, business validation still in domain/app). |

- **Recommended Approach (`PROPOSED — AWAITING HUMAN APPROVAL`):** **Approach C (`SECURITY DEFINER` posting function in dedicated `ledgerguard` schema) OR Approach A with a restricted DB role** if kept in Python. Specifically, if **Approach C** is adopted:
  - Dedicated trusted schema `ledgerguard` (`REVOKE CREATE ON SCHEMA ledgerguard FROM PUBLIC`).
  - Non-login, non-superuser owner role `ledgerguard_definer` (`NOLOGIN`), owning tables and functions.
  - Function defined with `SECURITY DEFINER SET search_path = pg_catalog, ledgerguard, pg_temp` (putting `pg_temp` last prevents temporary objects from shadowing trusted relations/types), and fully qualified object references (`ledgerguard.accounts`, `pg_catalog.now()`).
  - Atomic creation and privilege assignment in **one transaction**: `BEGIN; CREATE OR REPLACE FUNCTION ...; REVOKE ALL ON FUNCTION ... FROM PUBLIC; GRANT EXECUTE ON FUNCTION ... TO ledgerguard_app; COMMIT;`. `ledgerguard_app` has no direct `UPDATE` on `accounts`.

---

## 4. PostgreSQL 16 Triggers & Sealing (`PROPOSED — AWAITING HUMAN APPROVAL`)
1. **Immutability (`BEFORE UPDATE OR DELETE` + `BEFORE TRUNCATE`):** Blocks mutations on posted `journal_entries` (`OLD.posted_at IS NOT NULL`) and `journal_lines`.
2. **No Late Lines (`BEFORE INSERT` on `journal_lines`):** Locks parent `journal_entries` (`FOR UPDATE`); rejects if `posted_at IS NOT NULL`.
3. **Draft-to-Posted Seal (`BEFORE UPDATE` on `journal_entries`):** Permits `OLD.posted_at IS NULL AND NEW.posted_at IS NOT NULL` only if `COUNT(*) >= 2` and `SUM(debit_minor) = SUM(credit_minor)` on `journal_lines`.
4. **Deferred Unposted-Draft Guard (`CREATE CONSTRAINT TRIGGER ... AFTER INSERT OR UPDATE ON journal_entries DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.posted_at IS NULL)`):** Re-queries `posted_at` at `COMMIT`; aborts if still `NULL`.
