---
trigger: glob
globs: alembic/**/*.py,app/models/**/*.py,app/repositories/**/*.py
---

# PostgreSQL 16 & SQLAlchemy 2.x Standards

- **Driver & URLs:** Always use `sqlalchemy[asyncio]` and explicit `postgresql+asyncpg://` URLs (SQLAlchemy 2.1 does not install `greenlet` automatically and defaults bare `postgresql://` to `psycopg`).
- **Schema Alignment:** Keep SQLAlchemy ORM models and Alembic migrations strictly aligned across all 11 physical tables.
- **Locking & Retries:** Sort distinct account IDs ascending and lock in one query (`ORDER BY id FOR UPDATE`). Wrap postings in bounded jittered retries for SQLSTATE `40P01` (deadlock) and `40001` (serialization failure).
- **Triggers:** Preserve `BEFORE` immutability triggers, `BEFORE INSERT` late-line rejection, draft-to-posted sealing checks, and `DEFERRABLE INITIALLY DEFERRED` unposted-draft guards.
