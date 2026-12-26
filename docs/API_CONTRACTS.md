# API Contracts — LedgerGuard

## 1. Conventions
- **Authentication:** `Authorization: Bearer lg_live_<token>` (except `GET /health` and `GET /metrics`).
- **Tenant Scope:** Derived exclusively from the authenticated API key (`tenant_id`); never trusted from request body.
- **Idempotency:** Required `Idempotency-Key: <uuid-or-string>` header on all mutating financial endpoints (`POST /v1/transfers`, `POST /v1/payment-chains`, `/{id}/authorize`, `/{id}/capture`, `/{id}/reverse`).
- **Monetary Values:** `StrictInt` minor units (`paise`). Any `float` returns `422 Unprocessable Entity`.
- **Standard Error Envelope:**
  ```json
  {"error": {"code": "INSUFFICIENT_FUNDS", "message": "Available balance is insufficient", "request_id": "..."}}
  ```

---

## 2. Endpoint Specifications

### `POST /v1/api-keys`
- **Purpose:** Create or revoke scoped API keys for the tenant.
- **Auth:** Admin-scoped API key.
- **Request:** `{ "action": "create", "scope": "read_write" | "admin", "name": "ci-runner" }` or `{ "action": "revoke", "key_id": "uuid" }`.
- **Responses:** `201 Created` (returns plaintext `api_key` **once** on create) | `200 OK` (on revoke) | `401` | `403` | `404` | `409` (cannot revoke final active `admin` key).

### `POST /v1/accounts`
- **Purpose:** Create a tenant-scoped ledger account with zero opening balance (`balance_minor = 0`, `held_minor = 0`).
- **Request:** `{ "name": "Customer Wallet", "currency": "INR", "normal_side": "CREDIT" | "DEBIT", "allow_overdraft": false }` (`normal_side` required; `extra="forbid"` rejects client-supplied `balance_minor`/`held_minor`).
- **Responses:** `201 Created` (`id`, `normal_side`, `balance_minor: 0`, `held_minor: 0`, `available_minor: 0`, `currency`) | `401` | `422` | `429` | `503`.

### `GET /v1/accounts/{id}/statement`
- **Purpose:** Return account balance, keyset-paginated posted `journal_lines` (`(posted_at DESC, line_id DESC)`), and full-ledger `SUM(journal_lines)` reconciliation.
- **Query Params:** `cursor` (optional opaque base64 `(posted_at, line_id)`), `limit` (default `50`, max `200`).
- **Responses:** `200 OK` (`balance_minor`, `held_minor`, `available_minor`, `computed_balance_minor`, `reconciled: true`, `lines: [...]`, `next_cursor`) | `401` | `404` | `429` | `503`.

### `POST /v1/transfers`
- **Purpose:** Atomic Account A -> Account B transfer.
- **Headers:** `Idempotency-Key` (required).
- **Request:** `{ "from_account_id": "uuid", "to_account_id": "uuid", "amount_minor": 50000, "currency": "INR", "reference": "inv-123" }`.
- **Responses:** `201 Created` (`journal_entry_id`, `status: "POSTED"`) | `409 Conflict` (hash mismatch or `IN_PROGRESS` with `Retry-After`) | `413` | `422` (insufficient funds / float / same account) | `429` | `503` (retries exhausted).

### `POST /v1/payment-chains`
- **Purpose:** Create a 1-to-2-leg payment chain in `PENDING` state.
- **Headers:** `Idempotency-Key` (required).
- **Request:** `{ "currency": "INR", "legs": [{ "seq_no": 1, "op": "DEBIT_HOLD", "source_account_id": "uuid", "dest_account_id": "uuid", "amount_minor": 50000 }] }`.
- **Responses:** `201 Created` (`id`, `status: "PENDING"`, `legs` with `chain_id:seq_no:op` keys) | `409` | `422`.

### `POST /v1/payment-chains/{id}/authorize`
- **Purpose:** Place atomic balance hold (`PENDING -> AUTHORIZED`, or commit `FAILED` on insufficient funds).
- **Headers:** `Idempotency-Key` (required).
- **Responses:** `200 OK` (`status: "AUTHORIZED"` or `status: "FAILED"`, `failure_reason`) | `404` | `409` (invalid state transition / idempotency conflict).

### `POST /v1/payment-chains/{id}/capture`
- **Purpose:** Post final balanced journal entries and queue outbox event (`AUTHORIZED -> CAPTURED`).
- **Headers:** `Idempotency-Key` (required).
- **Responses:** `200 OK` (`status: "CAPTURED"`, `journal_entry_id`) | `404` | `409`.

### `POST /v1/payment-chains/{id}/reverse`
- **Purpose:** Release hold (`AUTHORIZED -> REVERSED`) or append compensating reversal entries (`CAPTURED -> REVERSED`).
- **Headers:** `Idempotency-Key` (required).
- **Responses:** `200 OK` (`status: "REVERSED"`, `reversal_entry_id`) | `404` | `409`.

### `POST /v1/recon/batches`
- **Purpose:** Upload T+1 gateway settlement CSV (`max_body_size` enforced) and enqueue async reconciliation.
- **Request:** `multipart/form-data` CSV file.
- **Responses:** `202 Accepted` (`batch_id`, `status: "PENDING"`) | `400` (malformed CSV) | `413` | `429`.

### `GET /v1/recon/batches/{id}/discrepancies`
- **Purpose:** Cursor-paginated discrepancy report (`MISSING_IN_GATEWAY`, `MISSING_IN_LEDGER`, `AMOUNT_MISMATCH`, `DUPLICATE_SETTLEMENT`, `TIMING_DRIFT`).
- **Query Params:** `cursor` (optional UUID/ID), `limit` (default `50`, max `200`).
- **Responses:** `200 OK` (`items: [...]`, `next_cursor`) | `404`.

### `POST /v1/outbox/{id}/replay`
- **Purpose:** Manually re-queue a `DLQ` outbox event back to `PENDING`.
- **Responses:** `202 Accepted` (`id`, `status: "PENDING"`) | `404` | `409` (not in `DLQ`).

### `GET /health` and `GET /metrics`
- **`GET /health`:** Checks PostgreSQL (`SELECT 1`) and Redis (`PING`). Returns `200 OK` or `503 Service Unavailable`.
- **`GET /metrics`:** Returns lightweight JSON/text counters (transfers, outbox pending/DLQ, deadlock retries).
