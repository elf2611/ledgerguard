---
trigger: always_on
---

# LedgerGuard Engineering Baseline

- **Financial Truth:** PostgreSQL 16 is the sole source of financial truth. Redis 7 is strictly for ephemeral per-tenant rate limiting—never cache balances or idempotency records in Redis.
- **Money Representation:** Always use `BIGINT` integer minor units (paise) and Pydantic `StrictInt`. Never use `float` or `Decimal` approximations for persisted ledger amounts.
- **Tenant Isolation:** Every query, foreign key, and API endpoint must enforce `tenant_id` scoping derived from the authenticated API key—never trust client-supplied `tenant_id`.
- **No Secrets in Repo:** Never commit plaintext API keys, HMAC secrets, or `.env` files.
- **Verification Discipline:** Never claim tests, type checks, or benchmarks pass without running them after the final edit and reporting real output.
- **Scope Discipline:** Do not introduce Kafka, microservices, PostgreSQL RLS, human JWT login, multi-currency FX, or custom UIs without an approved scope change.
