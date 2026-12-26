---
trigger: model_decision
description: LedgerGuard financial domain invariants, double-entry accounting rules, payment-chain FSM, idempotency, and outbox semantics.
---

# LedgerGuard Domain Invariants

- **Double-Entry:** Every movement creates 1 `journal_entries` row and `>= 2` `journal_lines` (`debit_minor > 0 XOR credit_minor > 0`) with `SUM(debit_minor) == SUM(credit_minor)`.
- **Immutability:** Posted journal entries/lines are append-only; corrections use compensating reversal entries.
- **Idempotency:** Mutating financial endpoints require `Idempotency-Key`, executing `INSERT ... ON CONFLICT (tenant_id, key) DO NOTHING` with SHA-256 `request_hash` conflict detection (`409`).
- **Payment-Chain FSM:** `PENDING -> AUTHORIZED -> CAPTURED | REVERSED | FAILED`, up to 2 legs (`chain_id:seq_no:op`). Insufficient funds commits `FAILED`.
- **Outbox:** `outbox_events` are written in the same transaction as journal entries, claimed via `FOR UPDATE SKIP LOCKED` (`PENDING -> PROCESSING` with `lease_until` + `claim_token`), delivered outside DB TXs, signed with `HMAC-SHA256`, and delivered **at-least-once** (never claim exactly-once).
