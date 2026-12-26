# Domain Model — LedgerGuard

## 1. Accounting Convention & Normal-Balance Semantics (`OQ-012`, `PROPOSED — AWAITING HUMAN APPROVAL`)
LedgerGuard models customer wallets (liabilities) and internal/external clearing accounts (which may behave as asset/contra or clearing accounts in two-leg chains):
- **Option A (Explicit `normal_side` per Account — Recommended, `PROPOSED — AWAITING HUMAN APPROVAL`):**
  - Each `accounts` row has `normal_side IN ('CREDIT', 'DEBIT')`.
  - **Credit-normal (`CREDIT` — Customer Liability / Wallet Accounts):** `balance = total_credits - total_debits` (`SUM(credit_minor - debit_minor)`). Credits increase balance; debits decrease balance.
  - **Debit-normal (`DEBIT` — Asset / External Clearing / Fee-Expense Accounts):** `balance = total_debits - total_credits` (`SUM(debit_minor - credit_minor)`). Debits increase balance; credits decrease balance.
- **Option B (Uniform Credit-Normal Signed Convention — Alternative Limitation):** All accounts are treated as credit-normal (`balance = total_credits - total_debits`), and clearing/settlement accounts must set `allow_overdraft = true` to permit negative balances. If Option B is selected, LedgerGuard explicitly documents that it only supports credit-normal customer liability semantics.
- **Definitions (both options):**
  - `balance_minor`: Authoritative materialized settled balance in integer minor units (`BIGINT` paise).
  - `held_minor`: Non-negative reserved funds locked by `AUTHORIZED` payment chains (`held_minor >= 0`).
  - `available_minor`: Spendable funds = `balance_minor - held_minor`. Non-overdraft accounts enforce `balance_minor >= 0` and `available_minor >= 0`.

---

## 2. Core Financial Invariants
- **Integer Minor Units (`BIGINT` paise):** Zero floats at Pydantic, domain, SQLAlchemy, and `mypy` layers.
- **Double-Entry Bookkeeping:** Every financial movement creates 1 `journal_entries` header (with entry-level `currency`) and `>= 2` `journal_lines` of the **same currency**. Each line has strictly one positive side (`debit_minor > 0 XOR credit_minor > 0`). Across any posted entry, `SUM(debit_minor) == SUM(credit_minor)`.
- **Posted Immutability:** Posted journal entries and lines cannot be updated, deleted, or truncated. Corrections require compensating reversal entries.
- **Tenant Isolation:** Every entity belongs to a single `tenant_id`, enforced by composite foreign keys and mandatory `tenant_id` scoping.

---

## 3. Payment-Chain Finite State Machine & Hold Invariants

```mermaid
stateDiagram-v2
    [*] --> PENDING : "POST /v1/payment-chains"
    PENDING --> AUTHORIZED : "authorize (held_minor += amount)"
    PENDING --> FAILED : "authorize (insufficient available_minor)"
    AUTHORIZED --> CAPTURED : "capture (held_minor -= amount, journal posted + outbox)"
    AUTHORIZED --> REVERSED : "reverse (held_minor -= amount)"
    CAPTURED --> REVERSED : "reverse (compensating reversal journal + outbox)"
    CAPTURED --> [*]
    REVERSED --> [*]
    FAILED --> [*]
```

- **Authorization (`PENDING -> AUTHORIZED` or `FAILED`):** Locks `payment_chains` + sorted `accounts` (`FOR UPDATE`). If `available_minor >= amount_minor`, increments `held_minor += amount_minor` and sets `AUTHORIZED`. If insufficient funds, commits `FAILED` (`failure_reason = 'INSUFFICIENT_FUNDS'`) without modifying `held_minor`. Repeated `authorize` calls on `AUTHORIZED`/`CAPTURED`/`REVERSED`/`FAILED` without the same `Idempotency-Key` return `409 Conflict` (no double hold).
- **Capture (`AUTHORIZED -> CAPTURED`):** Locks chain + sorted accounts. Decrements `held_minor -= amount_minor`, updates `balance_minor` per leg, posts balanced `journal_entries`/`journal_lines`, writes `outbox_events`, transitions to `CAPTURED`. Calling `capture` twice without the same `Idempotency-Key` fails (`409` invalid state, preventing double capture).
- **Reversal (`AUTHORIZED -> REVERSED` or `CAPTURED -> REVERSED`):**
  - From `AUTHORIZED`: Decrements `held_minor -= amount_minor`, transitions to `REVERSED`.
  - From `CAPTURED`: Appends compensating reversal `journal_entries`/`journal_lines` + `outbox_events`, updates `balance_minor`, transitions to `REVERSED`.
  - Reversing `PENDING`, `FAILED`, or already `REVERSED` chains fails (`409`, preventing double release or invalid reversal).
- **Partial / Failed Downstream Operations:** All DB mutations within a step (`authorize`, `capture`, `reverse`) occur in one atomic PostgreSQL transaction; any DB error rolls back cleanly.

---

## 4. Outbox Event Lifecycle (Lease-Based At-Least-Once)

```mermaid
stateDiagram-v2
    [*] --> PENDING : "Inserted in ledger TX"
    PENDING --> PROCESSING : "Claim TX (SKIP LOCKED, lease_until, claim_token)"
    PROCESSING --> DELIVERED : "HTTP 2xx -> Completion TX (claim_token match)"
    PROCESSING --> PENDING : "HTTP 4xx/5xx/timeout -> Retry TX (backoff + jitter)"
    PROCESSING --> PENDING : "Lease expired (lease_until < NOW()) -> Re-claimed"
    PROCESSING --> DLQ : "attempts >= max_attempts -> DLQ TX"
    DLQ --> PENDING : "POST /v1/outbox/{id}/replay"
    DELIVERED --> [*]
```

---

## 5. Domain Entity Relationships

```mermaid
erDiagram
    TENANTS ||--o{ API_KEYS : "owns"
    TENANTS ||--o{ ACCOUNTS : "owns"
    TENANTS ||--o{ JOURNAL_ENTRIES : "records"
    TENANTS ||--o{ PAYMENT_CHAINS : "orchestrates"
    TENANTS ||--o{ IDEMPOTENCY_KEYS : "deduplicates"
    TENANTS ||--o{ OUTBOX_EVENTS : "emits"
    TENANTS ||--o{ RECON_BATCHES : "reconciles"

    ACCOUNTS ||--o{ JOURNAL_LINES : "referenced by"
    JOURNAL_ENTRIES ||--|{ JOURNAL_LINES : "contains >= 2 (same currency)"
    PAYMENT_CHAINS ||--|{ PAYMENT_LEGS : "contains 1..2 (same currency)"
    RECON_BATCHES ||--o{ RECON_ITEMS : "produces"
```
