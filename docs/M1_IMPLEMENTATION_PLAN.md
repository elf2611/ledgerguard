# Milestone 1 Implementation Plan — LedgerGuard

- **Status:** `PROPOSED — AWAITING HUMAN APPROVAL`
- **Baseline:** Branch `feat/m0-foundation`, HEAD `5db394e` (M0.1–M0.4 complete, 15/15 tests passing).
- **Architecture:** Clean Dependency Inversion (`api -> application -> domain <- infrastructure`, wired at `app/main.py` composition root). `app/domain/` depends **only** on Python standard library and internal `app.domain.*`.
- **Scope:** Persistent DB activation, tenant/API-key auth (`lg_live_...`), Redis 7 Lua fail-closed rate limiting, account management & paginated statements, `app/main.py` & `app/schemas/account.py` refactoring, and `/health` + `/metrics`. **Zero M2 (transfers/idempotency), M3 (payment chains), M4 (outbox worker), or EvalGate work.**

---

## 1. Existing Starter Code Inspection & Refactoring Plan (`OQ-010`)

### Current State
- [app/main.py](file:///Users/prashikbhagat/Developer/ledgerguard/app/main.py) (48 lines, pre-existing modified): Defines an unversioned `FastAPI(title="LedgerGuard")` with `GET /health` (static JSON) and three exploratory routes: `POST /accounts`, `GET /accounts/{account_id}`, and `GET /test-transfer`.
- [app/schemas/account.py](file:///Users/prashikbhagat/Developer/ledgerguard/app/schemas/account.py) (6 lines, untracked): Defines `AccountCreate(BaseModel)` with `name: str` and `email: EmailStr`.
- `app/api/`, `app/models/`, `app/services/`: Empty directories.

### Safe Migration Path
1. **Explicitly Retire Three Toy Routes (in M1.5):** `POST /accounts`, `GET /accounts/{account_id}`, and `GET /test-transfer` are replaced by `/v1/accounts` (M1.4) and `/v1/transfers` (M2). M1.5 includes `404` regression tests for all three retired routes.
2. **Preserve & Upgrade `GET /health`:** Keep `GET /health` and upgrade it in M1.5 to live PostgreSQL (`SELECT 1`) and Redis (`PING`) readiness checks (`200` / `503`).
3. **Incremental Router Registration & Composition-Root Refactor:** M1.2 registers the API-key router in `app/main.py`; M1.4 registers the accounts router in `app/main.py` and replaces the `email: EmailStr` DTO in `app/schemas/account.py`; M1.5 completes the full composition-root and `lifespan` refactor of `app/main.py` (`FastAPI(title="LedgerGuard", max_body_size=1_048_576, lifespan=...)`).

---

## 2. Dependency-Ordered Vertical Slices (`M1.1`–`M1.5`)

### Slice M1.1: Persistent Local PostgreSQL Activation & Tenant Bootstrap
- **Objective:** Safely activate the persistent local `ledgerguard` Docker PostgreSQL database (never dropping/recreating/resetting an existing DB) and provide an idempotent, transactional tenant/admin-key bootstrap script reusing shared security helpers.
- **Files to Create:**
  - `app/core/security/__init__.py` & `app/core/security/api_keys.py` (shared stdlib-only helper: `generate_api_key()` -> `(raw_key, prefix, sha256_hex)`, `hash_api_key()`, `verify_api_key_digest()` using `hmac.compare_digest`)
  - `scripts/bootstrap_tenant.py` (admin CLI using `MIGRATOR_DATABASE_URL`)
- **DB Safety, Preflight & Recovery:**
  - Preflight checks `ENVIRONMENT == "local"`, host in `("127.0.0.1", "localhost")`, AND verifies live connected DB metadata via SQL (`current_database() == 'ledgerguard'`, `current_user == 'ledgerguard_migrator'`, `ledgerguard_meta.alembic_version` present, matching local Docker Compose DB configuration).
  - Runs `bootstrap_roles.sql`, `bootstrap_schemas.sql`, `m03_grant_handoff.sql`, `alembic upgrade head`, `m03_revoke_handoff.sql` (zero `DROP`/`RESET`).
  - `bootstrap_tenant.py` uses a stable **`BOOTSTRAP_TENANT_ID` UUID** from local config (never `tenants.name` alone, since `name` is not unique in `tenants`) as the tenant's idempotency identity inside a single transaction:
    - Looks up `tenants.id = BOOTSTRAP_TENANT_ID`; if found, verifies expected configuration (e.g., `name`), exits cleanly without creating duplicate tenants/keys or redisplaying any plaintext key.
    - On initial creation, inserts `tenants` + active `admin` `api_keys` row, prints plaintext `lg_live_...` **once** to stdout, and stores only `key_prefix` + `key_hash` (SHA-256); never logs or persists plaintext.
  - **Recovery (Lost Initial Plaintext Key):** Plaintext cannot be recovered from SHA-256. Recover via safe **key rotation / reissuance** (issue a new `admin` key and revoke the lost key's `id` via `POST /v1/api-keys` or controlled forward admin issuance); never casual tenant deletion, database reset, or Alembic downgrade.
- **Acceptance Criteria:** All 3 migrations (`001`–`003`), 11 tables in `ledgerguard`, `alembic_version` in `ledgerguard_meta`, `webhook_key_usage_seq_k1`, role ownership, `ledgerguard_app` grants, and revoked M0.3 handoff state verified; repeated `bootstrap_tenant.py` produces zero duplicates and zero plaintext output.

### Slice M1.2: API-Key Authentication, Revocation & Tenant Authorization (`POST /v1/api-keys`)
- **Dependencies:** M1.1 (`app/core/security/api_keys.py`).
- **Files to Create / Modify:**
  - `app/domain/entities.py` (`Tenant`, `ApiKey`, `Account`, `NormalSide`, `ApiKeyScope`)
  - `app/domain/exceptions.py` (add `AuthenticationError`, `AuthorizationError`, `CannotRevokeLastAdminKeyError`, `ResourceNotFoundError`)
  - `app/application/ports.py` (add `ApiKeyRepositoryPort`, `TenantRepositoryPort`)
  - `app/application/api_keys.py` (`CreateApiKeyUseCase`, `RevokeApiKeyUseCase`, `AuthenticateApiKeyUseCase`)
  - `app/infrastructure/db/repositories/api_keys.py`, `app/infrastructure/db/repositories/tenants.py`
  - `app/schemas/api_key.py`, `app/api/dependencies.py`, `app/api/errors.py`, `app/api/v1/api_keys.py`
  - `app/main.py` (register `/v1/api-keys` router)
- **Authorization Matrix, Concurrency & Invariants:**
  - `admin`: `POST /v1/api-keys` (create & revoke), `POST /v1/accounts`, `GET /v1/accounts/{id}/statement`.
  - `read_write`: `POST /v1/accounts`, `GET /v1/accounts/{id}/statement`; **denied (`403 Forbidden`)** on `POST /v1/api-keys`.
  - **Concurrent Admin-Key Serialization:** Admin-key creation and revocation lock the tenant row (`SELECT id FROM ledgerguard.tenants WHERE id = :tid FOR UPDATE`) before counting active `admin` keys and updating `revoked_at`, preventing concurrent revocations from leaving a tenant with zero active `admin` keys (`409 Conflict` `CannotRevokeLastAdminKeyError`).
  - **Auth Lookup:** Extract `lg_live_...` -> compute `key_prefix` (12 chars) + `SHA-256` digest -> query active (`revoked_at IS NULL`) keys by `key_prefix` -> verify with `hmac.compare_digest` -> derive `tenant_id` **exclusively** from the authenticated key. Every repository query enforces `WHERE tenant_id = :tid`.
- **Tests (`tests/integration/test_m1_2_api_keys.py`):** Calls the actual `app.main:app` via `httpx.AsyncClient(ASGITransport(app=app))`: creation (one-time plaintext, DB has SHA-256 only), explicit revocation, concurrent simultaneous revocation of two admin keys (one `200`, one `409`), invalid/revoked key (`401`), `read_write` scope denied (`403`), cross-tenant revocation/access blocked, zero raw key in `structlog`.
- **Acceptance Criteria:** All auth, scope, concurrent revocation, and cross-tenant tests pass against the actual FastAPI app and real PostgreSQL (`ledgerguard_app`).

### Slice M1.3: Per-Tenant Redis 7 Fail-Closed Lua Token-Bucket Rate Limiter
- **Dependencies:** M1.2 (requires authenticated `tenant_id`).
- **Files to Create / Modify:**
  - `app/application/ports.py` (add `RateLimiterPort`, `RateLimitDecision`)
  - `app/infrastructure/cache/__init__.py`, `app/infrastructure/cache/redis_rate_limiter.py`, `app/infrastructure/cache/token_bucket.lua`
  - `app/core/config.py` (add `rate_limit_capacity=100`, `rate_limit_refill_per_sec=50`, `rate_limit_redis_timeout_sec=1.0`)
  - `app/api/dependencies.py` (wire rate-limit check immediately after API-key auth)
- **Design:**
  - Key: `lg:ratelimit:{tenant_id}`.
  - Lua script uses **Redis server time** (`redis.call('TIME')`), updates `tokens` and `last_refill_ms` atomically, sets `EXPIRE` TTL = `ceil(capacity / refill_rate) * 2` seconds.
  - Invoked via `EVALSHA`, falling back to `EVAL` **only** on `redis.exceptions.NoScriptError`.
  - When exhausted: returns `429 Too Many Requests` with `Retry-After: ceil((1 - tokens) / refill_rate)`.
  - **Fail-Closed Outage Behavior:** Any Redis connection error or timeout raises `503 Service Unavailable`—never silently disables rate limiting.
- **Tests (`tests/integration/test_m1_3_rate_limit.py`):** Burst, refill, `429` + `Retry-After`, concurrent `asyncio.gather` across multiple workers, `SCRIPT FLUSH` (`NoScriptError` recovery), Redis outage/timeout (`503`).
- **Acceptance Criteria:** Token-bucket atomicity, `EVALSHA`/`NoScriptError` recovery, and fail-closed `503` verified on real Redis 7.

### Slice M1.4: Account Management & Paginated Statements (`POST /v1/accounts`, `GET /v1/accounts/{id}/statement`)
- **Dependencies:** M1.2, M1.3.
- **Files to Create / Modify:**
  - `app/application/accounts.py` (`CreateAccountUseCase`, `GetAccountStatementUseCase`)
  - `app/application/ports.py` (add `AccountRepositoryPort`)
  - `app/infrastructure/db/repositories/accounts.py`
  - `app/schemas/account.py` (replace `email: EmailStr` DTO with strict Pydantic v2 financial DTOs, `extra="forbid"`)
  - `app/api/v1/accounts.py`
  - `app/main.py` (register `/v1/accounts` router)
- **Contracts & Invariants:**
  - `POST /v1/accounts`: Accepts `name`, `currency` (3-letter uppercase ISO), **required** `normal_side` (`"CREDIT"` | `"DEBIT"`, no default), `allow_overdraft` (`bool`, default `false`). Opening balances are always `0`; client-supplied `balance_minor` or `held_minor` rejected (`422` via `extra="forbid"`). Preserves column-restricted `INSERT` on `ledgerguard.accounts`.
  - `GET /v1/accounts/{id}/statement`: Filters by authenticated `tenant_id`, `account_id`, and **posted** entries (`je.posted_at IS NOT NULL`).
  - **Keyset/Cursor Pagination:** Ordered by `(je.posted_at DESC, jl.id DESC)`, opaque base64 cursor `(posted_at_iso, line_id)`, `limit` default `50`, max `200`.
  - **Full-Ledger Reconciliation:** Computes `computed_balance_minor` over **all** posted `journal_lines` for `(tenant_id, account_id)` (`CREDIT`: `SUM(credit - debit)`, `DEBIT`: `SUM(debit - credit)`), **not** just the current page; returns `balance_minor`, `held_minor`, `available_minor`, `computed_balance_minor`, and `reconciled: bool`.
- **Tests (`tests/integration/test_m1_4_accounts.py`):** Calls the actual `app.main:app`: `CREDIT`/`DEBIT` creation, missing `normal_side` (`422`), overdraft rules, currency validation, float/extra-field `422` rejection, pagination boundaries, two-tenant isolation (`404`), and full-ledger reconciliation (including simulated mismatch detection).
- **Acceptance Criteria:** All account, normal-side, pagination, isolation, and reconciliation tests pass against the actual FastAPI app and real PostgreSQL.

### Slice M1.5: Composition Root (`app/main.py` Refactor) & Operational Endpoints (`GET /health`, `GET /metrics`)
- **Dependencies:** M1.2, M1.3, M1.4.
- **Files to Create / Modify:**
  - `app/main.py` (complete composition root & `lifespan` refactor, `max_body_size=1_048_576`, retire `POST /accounts`, `GET /accounts/{account_id}`, `GET /test-transfer`)
  - `app/api/ops.py` (upgrade `GET /health`, implement `GET /metrics`)
- **Design & Security:**
  - `GET /health`: Live PostgreSQL (`SELECT 1`) + Redis (`PING`) readiness (`200` / `503`).
  - `GET /metrics`: Aggregate, secret-free counters (`requests_total`, `rate_limited_total`, `auth_failures_total`) **without** `tenant_id`s, API keys, or DB credentials as labels. Deployment restricts `/metrics` to localhost/internal network or reverse-proxy allowlist.
- **Tests (`tests/integration/test_m1_5_ops_and_app.py`):** `/health` `200` up / `503` when DB or Redis down, `/metrics` zero secret/tenant labels, `max_body_size` `413` on both normal (`Content-Length`) and **chunked** (`Transfer-Encoding: chunked`) >1 MiB bodies, domain stdlib-only AST check, and explicit **`404` regression tests** for `POST /accounts`, `GET /accounts/1`, and `GET /test-transfer`.
- **Acceptance Criteria:** Full `pytest`, `ruff check`, `ruff format --check`, and `mypy --strict` green.

---

## 3. Decisions Requiring Human Approval
1. **Rate-limit defaults (`M1.3`):** `capacity = 100`, `refill_rate = 50` tokens/sec, `rate_limit_redis_timeout_sec = 1.0`, fail-closed `503`.
2. **`POST /v1/accounts` contract (`M1.4`):** `normal_side` (`"CREDIT" | "DEBIT"`) **required**, `allow_overdraft = false` default, `extra = "forbid"`.
3. **Retiring starter prototypes (`M1.5` / `OQ-010`):** Retire `POST /accounts`, `GET /accounts/{account_id}`, `GET /test-transfer` (`404` regression tests); preserve & upgrade `GET /health`; replace `email: EmailStr` DTO in `app/schemas/account.py` during M1.4.
