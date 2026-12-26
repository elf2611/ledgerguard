# Project Requirements Brief

Source: User-provided Apple Pages document `IMP Projects (2).pages`, inspected on 26 December 2026.

This file is a clean transcription/organization of the project details in the source. It does not add new product requirements. Any conflicts or questions are listed at the end for explicit resolution.

---

# Project 1: LedgerGuard

**Flagship backend project — planned Days 1–28**

## What it is

LedgerGuard is a self-hostable, multi-tenant, simulated double-entry financial ledger, payment-chain orchestration engine, transactional outbox, and T+1 settlement reconciliation API.

**Mandatory positioning:** This is a financial ledger simulation for portfolio demonstration, not a live banking product or regulated payment gateway.

## Problem it solves

Early-stage fintechs, digital wallets, B2B credit platforms, and marketplaces can encounter production failures when using naive account-balance updates:

- **Double charges:** Network timeouts cause clients to retry POST requests and debit a user twice.
- **Deadlocks and race conditions:** Concurrent transfers in opposite directions (A → B while B → A) or bursts against a shared merchant/fee account can corrupt balances or trigger database deadlocks.
- **Lost notifications (dual-write bug):** A database transfer commits, then the server crashes before firing the webhook, leaving downstream services permanently out of sync.
- **Silent settlement drift:** Internal ledger records drift from external bank/payment-gateway settlement CSVs because of missing entries, duplicate settlements, amount mismatches, or date shifts.

LedgerGuard addresses these problems in a disciplined Python modular monolith, with PostgreSQL as the single source of financial truth.

## Target stack from source brief

- **Runtime and API:** Python 3.12+, FastAPI (source says 0.168+ with native request body size limits), Pydantic v2 with strict typing, Uvicorn/Gunicorn.
- **Data and cache:** PostgreSQL 16 as ACID primary store; SQLAlchemy 2.0/2.1 with `sqlalchemy[asyncio]` and `asyncpg`; Alembic migrations; Redis 7, strictly for ephemeral rate limiting.
- **Reliability, testing, operations:** `httpx`, `structlog`, Pytest, `pytest-asyncio`, Locust, Ruff, mypy, Docker Compose, GitHub Actions.

The exact package versions must be checked against current official compatibility documentation before pinning. Preserve the source's intended major-version choices unless an incompatibility is demonstrated and approved.

## Detailed features

### 1. Multi-tenant ledger and scoped API-key authentication

- Isolate every company (`tenant_id`) across accounts, journals, payment chains, idempotency keys, outbox events, and reconciliation batches.
- Use composite `(tenant_id, id, currency)` foreign keys and strict, tested application-layer `tenant_id` scoping in every repository query.
- Authenticate machine clients using prefixed random API keys such as `lg_live_...`.
- Show plaintext only once at key creation; store only the SHA-256 digest and prefix.
- Verify keys using constant-time `hmac.compare_digest`.

### 2. Double-entry accounting in integer minor units (BIGINT paise)

- Store all amounts as BIGINT minor units. Example: ₹500.00 = 50,000 paise.
- Reject floats at Pydantic schema and mypy type levels to eliminate floating-point rounding drift.
- Every financial movement creates one `journal_entries` header and two or more `journal_lines`.
- Each journal line must contain strictly one positive amount (`debit_minor` or `credit_minor`) and zero in the other field.
- Enforce overdraft protection using `balance_minor >= 0` for non-overdraft accounts.
- Provide a statement endpoint that cross-checks stored balances against `SUM(journal_lines)`.

### 3. Database-enforced immutability and balance seals

- PostgreSQL triggers block `UPDATE`, `DELETE`, and `TRUNCATE` of posted journal entries and lines. Corrections use new compensating reversal entries.
- A `BEFORE INSERT` trigger locks the parent entry and rejects adding lines after `posted_at` is set.
- A draft-to-posted transition allows one controlled update (`posted_at: NULL → timestamp`) and verifies at least two lines and equal debit/credit sums before sealing.
- A deferred commit check on `journal_entries` must prevent an unposted draft from being committed.

### 4. Direct balanced transfers (before the state machine)

- `POST /v1/transfers` performs an atomic Account A → Account B debit/credit transfer.
- Validate core locking, idempotency, and double-entry invariants end-to-end before adding payment-chain complexity.

### 5. Payload-fingerprinted idempotency (`ON CONFLICT`)

- Every mutating endpoint requires an `Idempotency-Key` header.
- Each transaction starts with an insert into `idempotency_keys` using `(tenant_id, key, request_hash, status='IN_PROGRESS') ON CONFLICT (tenant_id, key) DO NOTHING`.
- On conflict, lock the existing key row.
- Different SHA-256 `request_hash`: return HTTP 409 to prevent key reuse with changed accounts or amounts.
- `COMPLETED`: replay the stored HTTP status and JSON response body without executing the transfer again.
- `IN_PROGRESS`: return HTTP 409 with a `Retry-After` header.

### 6. Concurrency control and bounded deadlock retries

- Collect all distinct account IDs involved in a posting, sort ascending, and lock them in one ordered query: `SELECT ... FROM accounts WHERE id = ANY(:ids) ORDER BY id FOR UPDATE`.
- Use bounded whole-transaction retries with jitter for PostgreSQL error codes `40P01` (deadlock detected) and `40001` (serialization failure), since other database conflicts may still occur.

### 7. Two-leg payment-chain finite state machine

- States: `PENDING → AUTHORIZED → CAPTURED | REVERSED | FAILED`.
- Support up to two legs, such as customer wallet plus external clearing account.
- Use deterministic leg keys: `chain_id:seq_no:op`.
- Authorize places an atomic balance hold.
- Capture posts final balanced entries and queues an outbox event.
- Reverse appends compensating reversal journal entries.
- Insufficient funds explicitly commits a `FAILED` state instead of repeatedly rolling back unhandled failures.

### 8. Per-tenant Redis rate limiting

- Use an atomic Redis Lua token-bucket script to throttle tenant traffic.
- Redis must never cache account balances or idempotency truth; those remain in PostgreSQL.

### 9. Transactional outbox and at-least-once HMAC webhooks

- Write `outbox_events` in the same PostgreSQL transaction as journal entries.
- A separate outbox relay claims pending events using `FOR UPDATE SKIP LOCKED`.
- Sign payloads using HMAC-SHA256 over `f"{timestamp}.{raw_body}"`.
- Apply exponential backoff with jitter on receiver errors; move exhausted events to a DLQ.
- Provide manual `POST /v1/outbox/{id}/replay`.
- Block private-CIDR, loopback, and cloud-metadata IPs during webhook URL registration (basic SSRF defense).
- Include a lightweight demo webhook receiver that verifies HMAC signatures and deduplicates by `event_id`.
- Explicitly demonstrate at-least-once delivery; do not claim exactly-once delivery across HTTP boundaries.

### 10. Async T+1 settlement CSV reconciliation

- `POST /v1/recon/batches` returns HTTP 202 Accepted.
- Stream uploaded gateway settlement CSVs using Python generators and PostgreSQL `COPY` into a staging table to keep memory usage flat.
- Use set-based SQL CTEs with `ROW_NUMBER()` and bounded settlement date-window joins: `settled_at BETWEEN posted_at - 1d AND posted_at + 3d`.
- Classify rows into exactly these five discrepancy classes:
  - `MISSING_IN_GATEWAY`
  - `MISSING_IN_LEDGER`
  - `AMOUNT_MISMATCH`
  - `DUPLICATE_SETTLEMENT`
  - `TIMING_DRIFT`
- Expose cursor-paginated discrepancy reports using `GET /v1/recon/batches/{id}/discrepancies`.

## Core tables and API surface

Source lists these LedgerGuard tables:

- `tenants`
- `api_keys`
- `accounts`
- `journal_entries`
- `journal_lines`
- `payment_chains`
- `payment_legs`
- `idempotency_keys`
- `outbox_events`
- `recon_batches`
- `recon_items`

Endpoints:

- `POST /v1/api-keys` — create/revoke scoped keys.
- `POST /v1/accounts`.
- `GET /v1/accounts/{id}/statement`.
- `POST /v1/transfers` — requires `Idempotency-Key`.
- `POST /v1/payment-chains` and `/{id}/authorize`, `/{id}/capture`, `/{id}/reverse` — mutating calls require `Idempotency-Key`.
- `POST /v1/recon/batches`.
- `GET /v1/recon/batches/{id}/discrepancies`.
- `POST /v1/outbox/{id}/replay`.
- `GET /health` — DB and Redis readiness.
- `GET /metrics` — lightweight counters.

## Required proof and benchmarks (committed in `benchmarks/`)

1. **Concurrency invariant suite:** 100 parallel async workers, 5,000 random transfers, 20% duplicate `Idempotency-Key` retries and 10% opposite A↔B pairs. Assert `SUM(debits) == SUM(credits)`, zero negative balances, and zero double charges.
2. **Worker-kill recovery:** Kill `outbox_relay` during a burst while API remains live, restart 30 seconds later, and verify zero lost events and receiver deduplication of redeliveries.
3. **SQL query-plan proof:** Seed 100k–250k ledger rows plus noisy CSV data covering all five discrepancy types. Commit raw `EXPLAIN (ANALYZE, BUFFERS)` logs with before/after indexing execution plans, buffer reads, and runtime.
4. **Locust load test:** Steady read/write mix plus hot-account burst; document TPS, P50/P95/P99 latency, and exact VPS specs transparently.

## Explicitly out of scope

- Hash-chain audit logs.
- PostgreSQL RLS.
- Human JWT/Argon2 login.
- Separate Prometheus/Grafana stack.
- Multi-currency FX.
- Kafka.
- Microservices.
- Any custom frontend UI.

Optional bonus only if the required scope finishes before Day 26: SERIALIZABLE vs. ordered-lock benchmark and an eight-shard hot clearing-account experiment.

---

# Project 2: EvalGate

**Complementary AI backend project — planned Days 29–49**

## What it is

EvalGate is a self-hostable, evaluation-first CI/CD regression gate and cost-latency control plane for LLM applications.

It runs inside GitHub Actions. Every pull request that changes prompts or model configurations runs asynchronously against an immutable golden dataset, compares quality, uncached P95 latency, and token cost against a pinned production baseline, posts a Markdown comparison to the PR, and exits non-zero to block merges when any independent threshold is breached.

## Target stack from source brief

- **Runtime/API:** Python 3.12+, FastAPI, Pydantic v2, `httpx`, `tenacity`.
- **Data/cache:** PostgreSQL 16, SQLAlchemy 2.0/2.1 with asyncio and asyncpg, Alembic, Redis 7.
- **Automation/testing:** Lightweight Python CLI (`evalgate_ci.py`), GitHub Actions workflow, Pytest with 100% offline mocked CI, Docker Compose.
- Reuse appropriate FastAPI/SQLAlchemy/Docker/CI patterns from LedgerGuard without coupling the two products' domain models or databases.

## Detailed features

### 1. Scoped API auth and version-controlled YAML policy

- Two SHA-256-hashed bearer key scopes:
  - `eg_ci_...` to trigger/read runs.
  - `eg_admin_...` to register apps and pin baselines.
- Verify using `hmac.compare_digest`.
- Load thresholds from version-controlled `evalgate.yaml`.
- Do not add unnecessary policy CRUD APIs or a UI.

### 2. Immutable versioned golden datasets

- Upload 50–100 curated JSONL cases per dataset version.
- Cover normal inputs, edge cases, structured tool-call assertions (`expected_tool`), and adversarial prompts.
- Tag every case with `risk_tier` (`LOW` or `HIGH`).
- Dataset versions are immutable so baseline and candidate runs compare identical inputs.

### 3. Pluggable LLMProvider protocol and offline MockProvider

- Define an abstract `LLMProvider` protocol.
- **Offline MockProvider:** deterministic responses, configurable latency jitter, and injectable HTTP 429 rate-limit / HTTP 500 transient errors. Enables ₹0 CI runs and reproducible stress testing.
- **Live HTTP adapter:** one real OpenAI/Gemini-compatible async adapter for selective real-model showcase runs.

### 4. Composable scorers and token/cost accounting

- **JSON Schema scorer:** strict Pydantic v2 validation of structured outputs.
- **Sandboxed tool-call scorer:** verify predicted tool names and JSON arguments against `expected_tool` in a dry-run registry; never execute side-effecting actions.
- **Answer-quality scorer:** deterministic rule/grounding checks plus optional versioned LLM-judge grading with strict Pydantic output parsing.
- Track exact `prompt_tokens`, `completion_tokens`, USD/INR cost, and raw `latency_ms` per case.

### 5. Async backpressure, HTTP 429 backoff, and crash-resume worker

- `POST /v1/apps/{id}/runs` enqueues runs immediately and returns HTTP 202 Accepted.
- A dedicated async worker claims runs using PostgreSQL `FOR UPDATE SKIP LOCKED`.
- Bound in-flight model calls with `asyncio.Semaphore`.
- Retry upstream HTTP 429 using Tenacity exponential backoff and honor `Retry-After` headers.
- Commit each `eval_results` row as soon as it finishes, so a worker crash after case 50 of 100 resumes at case 51 without paying again for completed calls.

### 6. Mandatory PII redaction middleware

- Scrub emails, Indian phone numbers (+91 / 10-digit), card/PAN patterns, and Bearer tokens before persisting evaluation traces or forwarding payloads to external LLM APIs.
- Test redaction on adversarial and overlapping input patterns; do not store unredacted samples in logs.

### 7. Redis caching and provider RPM/TPM limiting (only after uncached runs work)

- Build only after uncached evaluation is working, so caching cannot hide real model latency.
- Cache deterministic calls in Redis using `sha256(provider:model:temp=0:prompt)`.
- Enforce shared Redis provider RPM/TPM token-bucket limits across overlapping PR runs.
- Record `cache_hit` on every `eval_results` row.
- Exclude cached rows from `p95_latency_ms`.
- Support `bypass_cache=true` for clean latency benchmarks.
- Report actual API spend separately from cache-saved spend.

### 8. Independent hard gates (absolute and baseline-relative)

Never blend quality, latency, and cost into one weighted average.

Evaluate independent rules against hard SLO ceilings and the pinned baseline:

- Overall quality floor (example: >= 90%) and HIGH-risk slice regression cap (example: maximum 2% drop).
- Uncached P95 latency absolute ceiling and relative jump cap (example: no more than +20% vs. baseline).
- Cost per 1,000 requests absolute ceiling and relative jump cap (example: no more than +20% vs. baseline).

The example values above are illustrative defaults from the brief, not necessarily final thresholds. Make them explicit in `evalgate.yaml` and mark them provisional until approved.

### 9. CLI runner and real blocked GitHub pull request

- Lightweight `cli/evalgate_ci.py` (source describes approximately 120 lines) triggers an evaluation run, polls `GET /v1/runs/{id}` until completion, fetches `GET /v1/runs/{id}/compare`, prints/posts a Markdown regression table explaining failed gates, and exits 1 when a gate is breached.
- Wire it into a separate small demo repository named `evalgate-demo-app`.
- Demonstrate one green passing PR and one real red blocked PR where a bloated prompt causes latency/cost gate failure.

## Core tables and API/CLI surface

Tables:

- `apps`
- `dataset_versions`
- `eval_cases`
- `eval_runs`
- `eval_results`

Endpoints and CLI:

- `POST /v1/apps`.
- `PATCH /v1/apps/{id}/baseline`.
- `POST /v1/apps/{id}/datasets` — immutable JSONL upload.
- `POST /v1/apps/{id}/runs` — 202 Accepted; supports `dry_run=true` and `bypass_cache=true`.
- `GET /v1/runs/{id}` — status, completed count, verdict.
- `GET /v1/runs/{id}/compare?baseline={bid}` — SQL delta report and failed gate rules.
- `python cli/evalgate_ci.py --config evalgate.yaml`.

## Required proof and benchmarks (committed in `benchmarks/`)

1. **Real blocked GitHub PR:** public link to the red PR in the demo repository, including EvalGate's Markdown diff and non-zero GitHub Actions exit.
2. **429 storm and crash-resume proof:** 100-case MockProvider run injecting 15% HTTP 429s and 500 ms jitter; kill the worker at case 50; restart; verify clean completion of cases 51–100 and zero duplicate executions.
3. **Uncached vs. cached honesty report:** side-by-side proof of uncached model P95 latency and repeat-run Redis token/cost savings percentage.
4. **100% offline CI badge:** green Pytest run in GitHub Actions with zero live LLM API calls.

---

# Items the planning agent must flag for decision (do not silently resolve)

1. **LedgerGuard table count discrepancy:** the brief heading says “10 Tables,” but the explicit table list contains 11 physical tables. Use the explicit list as the working inventory and record the count mismatch as an open question.
2. **FastAPI version/body-size feature:** verify the source's `0.168+` version claim against current official FastAPI documentation and package releases. Do not pin that literal version without verification. Confirm exactly which FastAPI release supports the required `max_body_size` behavior and what behavior is available at app/router/endpoint level.
3. **SQLAlchemy version:** the brief allows 2.0/2.1. Verify current stable version, async driver compatibility, Alembic compatibility, and Python/PostgreSQL support before recommending a pin.
4. **Ledger balance representation:** specify how `accounts.balance_minor` stays transactionally consistent with immutable journal lines, and which database-level and application-level checks prove it.
5. **Deferred posting invariant:** validate the feasibility and exact PostgreSQL trigger mechanism for draft-to-posted balance sealing and rejecting unposted entries at transaction commit. Distinguish ordinary CHECK constraints from deferred constraint triggers.
6. **Idempotency transaction semantics:** specify exactly when `IN_PROGRESS` is committed/visible, how concurrent requests behave, how stale in-progress keys recover, and how response status/body are stored atomically.
7. **Outbox/webhook SSRF controls:** design defense against DNS rebinding, redirects to blocked IP ranges, IPv4/IPv6 variants, and cloud metadata endpoints. The source explicitly names private-CIDR, loopback, and cloud-metadata blocking; make the implementation approach precise and testable.
8. **EvalGate threshold values:** the quality/cost/latency values in the brief are examples; keep policy in YAML and label defaults provisional pending approval.
9. **Timeline:** Days 1–28 and 29–49 are planning targets, not guaranteed delivery dates. Produce dependency-aware estimates and identify the highest-risk tasks.
10. **Repository boundaries:** recommend whether LedgerGuard and EvalGate should live in separate repositories or a portfolio monorepo. Keep `evalgate-demo-app` as a distinct demo application. Explain the recommendation before implementation.

## Global guardrails

- Preserve the portfolio-demo nature of both projects; do not present LedgerGuard as a real banking/payment product.
- No frontend UI unless a future written scope change explicitly approves it.
- No microservices, Kafka, FX, human login/JWT, PostgreSQL RLS, or other LedgerGuard out-of-scope items.
- EvalGate must have a fully offline MockProvider test path; ordinary CI must not make live LLM API calls.
- Never use real customer financial/PII data. Use generated synthetic test fixtures.
- Do not weaken an invariant, remove a test, or mark an unverified requirement complete to make a build pass.
