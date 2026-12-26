# System Architecture — LedgerGuard

## 1. Architectural Style: Clean Modular Monolith (Dependency Inversion)
LedgerGuard is a **Python 3.12+ modular monolith** backed by **PostgreSQL 16** (single source of financial truth) and **Redis 7** (ephemeral per-tenant rate limiting only). It avoids premature microservices, Kafka, and external monitoring stacks.

Dependency arrows point **strictly inward** toward `domain` and `application` abstractions; `api` and `infrastructure` are wired together at the **composition root** via dependency injection:

```mermaid
flowchart LR
    API["API & Composition Root (FastAPI)"] -->|calls| App["Application Use Cases"]
    App -->|defines| Ports["Application Ports (Repository, UoW, WebhookGateway)"]
    App -->|uses| Domain["Domain Layer (Pure Financial Rules & FSM)"]
    Infra["Infrastructure Adapters (PG/asyncpg, Redis, HTTPX, AES-GCM)"] -->|implements| Ports
    Infra -->|maps| Domain
    API -->|wires DI| Infra
```

---

## 2. Layer & Module Boundaries

```text
app/
  domain/         # Pure financial entities, invariants, FSM transitions, value objects, domain errors
                  # ZERO imports from FastAPI, SQLAlchemy, PostgreSQL, Redis, or HTTPX
  application/    # Use cases (transfers, payment chains, idempotency, recon, outbox) + abstract Ports/UoW
  infrastructure/ # Concrete adapters: SQLAlchemy/asyncpg repos, Redis Lua rate limiter, HTTPX SSRF client, AES-GCM
  api/            # FastAPI routers, DI composition root, auth/rate-limit deps, max_body_size, HTTP error mapping
  schemas/        # Pydantic v2 strict request/response DTOs (StrictInt, no floats)
  workers/        # outbox_relay (SKIP LOCKED + lease), recon_worker (invoking application use cases)
  core/           # Config, structlog redaction setup, security helpers
```

### Key Boundaries
- **Domain Layer:** Contains pure Python financial rules, `PaymentChain` FSM transitions, lock-ID sorting, and domain exceptions. Never imports framework or I/O libraries.
- **Application Layer:** Orchestrates use cases against abstract repository/unit-of-work/webhook-sender protocols (`typing.Protocol`), keeping business workflows testable without live DB/Redis/HTTP.
- **Infrastructure Layer:** Implements `application` ports using `sqlalchemy[asyncio]` + `asyncpg` (`postgresql+asyncpg://`), Alembic async migrations, `redis.asyncio` Lua scripts, `httpx` (`trust_env=False`, IP-pinned), and `AESGCM`.
- **API Layer & Composition Root:** Parses strict Pydantic v2 schemas, enforces native `max_body_size` (`fastapi>=0.164.0` minimum compatible; `0.168+` target baseline), authenticates API keys (`hmac.compare_digest`), runs Redis Lua rate limit, and injects concrete adapters into use cases.

---

## 3. Cross-Cutting Concerns
- **Error Handling:** Domain/application exceptions map deterministically in `api` to JSON error envelopes (`400`, `401`, `403`, `404`, `409`, `413`, `422`, `429`, `503`).
- **Observability:**
  - `structlog` JSON logging with mandatory redaction of `Authorization`, API keys, and encrypted/plaintext webhook secrets.
  - `GET /health` checks live PostgreSQL (`SELECT 1`) and Redis (`PING`) readiness.
  - `GET /metrics` exposes lightweight counters (transfers, outbox pending/processing/DLQ, retries).
- **Deployment Model:** Docker Compose with `api`, `outbox_relay`, `postgres` (16), `redis` (7), and `demo_webhook_receiver`.
