# Reliability and Operations — LedgerGuard

## 1. Source-of-Truth & Transaction Guarantees
- **PostgreSQL 16 is the single source of financial truth.** Redis 7 is strictly ephemeral (rate limiting only).
- **Atomic Transactions:** Ledger postings (`accounts`, `journal_entries`, `journal_lines`, `outbox_events`, `idempotency_keys`) commit or roll back atomically.
- **Deadlock & Serialization Retries:** Sorted `ORDER BY id FOR UPDATE` locking + bounded retries (max 3 attempts with jitter) on SQLSTATE `40P01` and `40001`.

## 2. Scoped Idempotency Recovery (`OQ-004`, `PROPOSED — AWAITING HUMAN APPROVAL`)
1. Begin TX -> `SET LOCAL lock_timeout = '200ms'` scoped **strictly** to `INSERT INTO idempotency_keys ... ON CONFLICT DO NOTHING` / `SELECT ... FOR UPDATE`.
2. Immediately `SET LOCAL lock_timeout = '0'` once the idempotency row is acquired so later account locking is unrestricted.
3. **Only** `55P03` (`lock_not_available`) raised during idempotency acquisition triggers `ROLLBACK` -> `409 Conflict` + `Retry-After: 1`. Unrelated lock errors follow normal retry/error paths.
4. Uncommitted `IN_PROGRESS` rows are hidden by MVCC (not externally visible via `SELECT`). Process crashes mid-request are rolled back automatically by PostgreSQL (zero orphaned locks).

## 3. Outbox Worker Lease Recovery (`OQ-013`, `PROPOSED — AWAITING HUMAN APPROVAL`)
- **Zero Long-Held DB Transactions:** Never hold a PostgreSQL transaction open during HTTP calls.
- **Phase 1 — Claim TX:** `SELECT ... FROM outbox_events WHERE (status = 'PENDING' AND next_attempt_at <= NOW()) OR (status = 'PROCESSING' AND lease_until < NOW()) ORDER BY created_at LIMIT :batch FOR UPDATE SKIP LOCKED`. Update `status = 'PROCESSING'`, `lease_until = NOW() + INTERVAL '60 seconds'`, `claim_token = gen_random_uuid()`, `COMMIT`.
- **Phase 2 — HTTP Delivery (Outside TX):** Wrap the entire `httpx` request in a strict `asyncio.timeout(15.0)` **total delivery deadline** (with `connect=3.0s`, `read=10.0s`), fitting safely inside the **60-second** `lease_until` duration (`4x` margin). External HTTP is **never** executed inside a DB transaction.
- **Phase 3 — Outcome TX (Fenced):** `UPDATE outbox_events SET ... WHERE id = :id AND status = 'PROCESSING' AND claim_token = :token`.
  - **Worker Pauses, Expired Leases & Stale-Token Fencing:** If Worker A pauses (GC/network/process stall) past `lease_until` (60s), Worker B re-claims the expired row with a new `claim_token`. When Worker A resumes, its fenced update matches `0` rows and is discarded.
  - **At-Least-Once Semantics & Receiver Idempotency:** Each event carries a stable `event_id` (`outbox_events.id`). If Worker A delivers HTTP `2xx` right as its lease expires, Worker B redelivers the same `event_id`; receivers (including the demo receiver) deduplicate on `event_id`.
- **DLQ & Replay:** Exhausted events move to `DLQ` with `last_error`; `POST /v1/outbox/{id}/replay` resets to `PENDING`.

## 4. Webhook Secret Key Rotation Runbook
1. Generate a new 32-byte base64 key for `k2` and add it to `WEBHOOK_SECRET_KEYS_JSON` + `WEBHOOK_SECRET_KEY_METADATA_JSON` (`activated_at` UTC), retaining `k1` in `WorkerWebhookDecryptor` until all rows are migrated.
2. Run `scripts/provision_webhook_key_seq.sql -v kid=k2` as admin (verifies `MAXVALUE 1000000 NO CYCLE CACHE 1`, grants `USAGE` only to `ledgerguard_app`).
3. Switch `WEBHOOK_SECRET_ACTIVE_KID=k2` across API instances.
4. Run `WebhookKeyRotationTool` to decrypt `k1` ciphertexts and re-encrypt with `k2` + fresh `nextval()`.
5. Remove `k1` from the keyring only after zero `k1` rows remain in `ledgerguard.tenants`.

## 5. Health, Metrics & Logging
- `GET /health`: Checks PostgreSQL (`SELECT 1`) and Redis (`PING`) -> `200` or `503`.
- `GET /metrics`: Aggregate, zero-label counters (`requests_total`, `rate_limited_total`, `auth_failures_total`, `payload_too_large_total`, `server_errors_total`).
  - **Access Control:** Deployment must restrict `/metrics` to an internal network, localhost, or reverse-proxy allowlist.
  - **Per-Process Limitation:** Counters are stored in-memory per process, reset on restart, and are not aggregated across multiple workers.
- `structlog` JSON logs with `request_id`, `tenant_id`, and secret redaction.
