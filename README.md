# LedgerGuard

> **Portfolio Positioning:** LedgerGuard is a **simulated** multi-tenant double-entry financial ledger, payment-chain orchestration engine, transactional outbox, and T+1 settlement reconciliation API built for backend engineering demonstration—not a live banking core or regulated payment system.

## Current Project Phase
**Documentation & Architecture Setup (Pre-Implementation).** All specifications, database schemas, API contracts, security threat models, and agent engineering workflows live under [`docs/`](file:///Users/prashikbhagat/Developer/ledgerguard/docs/README.md).

## Target Stack
- **API & Runtime:** Python 3.12+, FastAPI (`>=0.164.0` min, `>=0.168.0` baseline, native `max_body_size`), Pydantic v2 (strict mode), Uvicorn/Gunicorn
- **Database & Cache:** PostgreSQL 16 (ACID primary store), SQLAlchemy 2.x (`sqlalchemy[asyncio]` + `asyncpg`), Alembic, Redis 7 (ephemeral per-tenant token-bucket rate limiting only)
- **Quality & Load Testing:** Pytest, `pytest-asyncio`, Ruff, mypy, Locust, Docker Compose, GitHub Actions

## Documentation
Start at the [Documentation Index](file:///Users/prashikbhagat/Developer/ledgerguard/docs/README.md).
