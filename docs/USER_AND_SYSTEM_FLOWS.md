# User and System Flows — LedgerGuard

## 1. API-Key Creation, Revocation & Tenant Authentication
- **Create (`POST /v1/api-keys`):** Admin-scoped key authenticates -> generates `lg_live_<random>` -> stores `SHA-256(key)` + 12-char prefix -> returns plaintext **once** (`201 Created`).
- **Revoke (`POST /v1/api-keys` with revoke action or key ID):** Marks `revoked_at = NOW()` -> subsequent requests fail with `401 Unauthorized`.
- **Authenticate:** Extract `Authorization: Bearer lg_live_...` -> compute `SHA-256(token)` -> lookup active key by hash -> verify with `hmac.compare_digest` -> inject `tenant_id` into request context -> run Redis Lua token-bucket check (`429` if exhausted).

---

## 2. Account Creation & Direct Balanced Transfers
- **Account Creation (`POST /v1/accounts`):** Validate `currency`, `allow_overdraft`, `name` -> insert `accounts` row (`balance_minor = 0`, `held_minor = 0`) -> return `201 Created`.
- **Direct Transfer (`POST /v1/transfers`):**
  - *Happy Path:* Validate `Idempotency-Key` & `StrictInt amount_minor > 0` -> begin TX -> `INSERT idempotency_keys ... ON CONFLICT DO NOTHING` -> sort `[from_id, to_id]` ascending -> `SELECT ... ORDER BY id FOR UPDATE` -> verify `available_minor >= amount_minor` -> update balances -> insert `journal_entries` (draft) + 2 `journal_lines` -> seal `posted_at = NOW()` -> insert `outbox_events` -> update `idempotency_keys` (`COMPLETED`, status `201`, body) -> `COMMIT`.
  - *Insufficient Funds:* `available_minor < amount_minor` -> rollback -> return `422 Unprocessable Entity`.
  - *Deadlock (`40P01` / `40001`):* Rollback -> jittered sleep -> retry up to bounded max attempts -> `503` if exhausted.

---

## 3. Idempotency Handling Flow

```mermaid
sequenceDiagram
    participant C as Client
    participant API as FastAPI
    participant DB as PostgreSQL

    C->>API: POST /v1/transfers (Idempotency-Key: K1)
    API->>DB: BEGIN + SET LOCAL lock_timeout = '200ms'
    API->>DB: INSERT idempotency_keys (K1, hash, IN_PROGRESS) ON CONFLICT DO NOTHING
    alt Inserted 1 row (New Key)
        API->>DB: Execute transfer + seal journal + outbox
        API->>DB: UPDATE idempotency_keys SET status='COMPLETED', response=...
        API->>DB: COMMIT
        API-->>C: 201 Created (Response)
    else Conflict (Existing Key)
        API->>DB: SELECT ... FROM idempotency_keys WHERE tenant_id=... AND key=K1 FOR UPDATE
        alt Lock timeout (55P03) or IN_PROGRESS
            API-->>C: 409 Conflict + Retry-After: 1
        else request_hash != stored_hash
            API-->>C: 409 Conflict (Payload Mismatch)
        else status == COMPLETED
            API-->>C: Replay stored HTTP status & JSON body
        end
    end
```

---

## 4. Payment-Chain Orchestration (`authorize` -> `capture` / `reverse`)
1. **Create (`POST /v1/payment-chains`):** Creates `payment_chains` (`PENDING`) and 1–2 `payment_legs` with deterministic keys `chain_id:seq_no:op`.
2. **Authorize (`POST /v1/payment-chains/{id}/authorize`):** Locks chain + source account(s) (`ORDER BY id FOR UPDATE`).
   - *Sufficient available funds:* Increments `accounts.held_minor += amount_minor`, transitions chain to `AUTHORIZED`.
   - *Insufficient funds:* Explicitly commits `status = 'FAILED'` and `failure_reason = 'INSUFFICIENT_FUNDS'` (returns `422` or `200` with `FAILED` state — see `API_CONTRACTS.md`) instead of rolling back unhandled errors.
3. **Capture (`POST /v1/payment-chains/{id}/capture`):** Locks chain (`AUTHORIZED`) + accounts -> decrements `held_minor` & `balance_minor` on source, credits destination(s), posts balanced `journal_entries`/`journal_lines`, writes `outbox_events`, transitions to `CAPTURED`.
4. **Reverse (`POST /v1/payment-chains/{id}/reverse`):**
   - From `AUTHORIZED`: Releases `held_minor`, transitions to `REVERSED`.
   - From `CAPTURED`: Appends compensating reversal `journal_entries`/`journal_lines` + `outbox_events`, transitions to `REVERSED`.

---

## 5. Outbox Relay & Webhook Delivery
1. `outbox_relay` polls: `SELECT ... FROM outbox_events WHERE status = 'PENDING' AND next_attempt_at <= NOW() ORDER BY created_at LIMIT :batch FOR UPDATE SKIP LOCKED`.
2. For each event: validate destination URL against SSRF rules -> compute `ts = int(time.time())`, `sig = HMAC_SHA256(secret, f"{ts}.{raw_body}")` -> `POST` with `follow_redirects=False` and timeout.
3. *Success (`2xx`):* Mark `DELIVERED`, `delivered_at = NOW()`.
4. *Failure (`4xx`/`5xx`/timeout):* Increment `attempts`. If `attempts >= max_attempts`, move to `DLQ`; else schedule `next_attempt_at = NOW() + backoff_with_jitter(attempts)`.
5. *Manual Replay (`POST /v1/outbox/{id}/replay`):* Resets `DLQ` event to `PENDING`, `attempts = 0`, `next_attempt_at = NOW()`.

---

## 6. Async T+1 Settlement CSV Reconciliation
1. **Upload (`POST /v1/recon/batches`):** Validates `max_body_size` and CSV header -> creates `recon_batches` (`PENDING`) -> streams CSV via Python generator + `asyncpg` `copy_records_to_table` into temp/staging -> returns `202 Accepted`.
2. **Reconcile (Background Task/Worker):** Runs set-based SQL CTEs with `ROW_NUMBER()` and `settled_at BETWEEN posted_at - INTERVAL '1 day' AND posted_at + INTERVAL '3 days'`.
3. **Classify Discrepancies:** Inserts `recon_items` for `MISSING_IN_GATEWAY`, `MISSING_IN_LEDGER`, `AMOUNT_MISMATCH`, `DUPLICATE_SETTLEMENT`, `TIMING_DRIFT`; marks batch `COMPLETED`.
4. **Read (`GET /v1/recon/batches/{id}/discrepancies`):** Cursor-paginated (`after_id`, `limit`) query over `recon_items`.
