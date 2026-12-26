# Benchmark Plan — LedgerGuard

All benchmark scripts, raw outputs, and hardware specs must be committed under `benchmarks/`. **Never fabricate or extrapolate benchmark results.**

---

## 1. Required Proof Categories

### Proof 1: Concurrency Invariant Suite
- **Setup:** 100 parallel async workers executing 5,000 random transfers, with 20% duplicate `Idempotency-Key` retries and 10% opposite `A <-> B` pairs.
- **Pass Criteria:**
  - `SUM(journal_lines.debit_minor) == SUM(journal_lines.credit_minor)`
  - Zero accounts with `balance_minor < 0` (when `allow_overdraft = false`)
  - Zero double charges on duplicate `Idempotency-Key` retries
  - `accounts.balance_minor == computed SUM(journal_lines)` for every account
- **Artifacts:** `benchmarks/concurrency_invariant_report.json` + stdout log.

### Proof 2: Outbox Worker-Kill Recovery
- **Setup:** Generate a burst of transfers/captures while `outbox_relay` is running; kill `outbox_relay` (`SIGKILL`) mid-burst while API stays live; restart 30 seconds later.
- **Pass Criteria:**
  - Zero lost `outbox_events` (all events reach `DELIVERED` at demo receiver, including expired `PROCESSING` leases recovered after `lease_until < NOW()` and stale-worker fencing)
  - Demo webhook receiver verifies 100% of HMAC signatures and deduplicates any redeliveries by `event_id`.
- **Artifacts:** `benchmarks/outbox_recovery_log.txt`.

### Proof 3: SQL Query-Plan Proof
- **Setup:** Seed 100,000–250,000 ledger rows plus a noisy settlement CSV covering all 5 discrepancy types (`MISSING_IN_GATEWAY`, `MISSING_IN_LEDGER`, `AMOUNT_MISMATCH`, `DUPLICATE_SETTLEMENT`, `TIMING_DRIFT`).
- **Pass Criteria:** Raw `EXPLAIN (ANALYZE, BUFFERS)` logs committed showing before-indexing vs. after-indexing plans, shared buffer reads, and execution runtime.
- **Artifacts:** `benchmarks/sql_explain_before.txt`, `benchmarks/sql_explain_after.txt`.

### Proof 4: Locust Load Test
- **Setup:** Steady read/write mix (`GET /statement`, `POST /transfers`) plus a hot-account burst against Docker Compose deployment.
- **Pass Criteria:** Document exact machine/VPS specs (CPU, RAM, OS, Docker limits), TPS, P50, P95, P99, and error rate transparently.
- **Artifacts:** `benchmarks/locust_report.md` + raw CSV stats.
