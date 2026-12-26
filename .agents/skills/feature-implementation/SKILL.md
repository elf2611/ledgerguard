---
name: feature-implementation
description: Implement an approved LedgerGuard feature as a bounded vertical slice covering API, business logic, database, validation, error handling, tests, and documentation.
---

# Feature Implementation Skill

Execute only after the feature plan is approved:

1. **Bounded Vertical Slice:** Implement one approved feature slice across:
   - **API:** FastAPI router, `max_body_size`, auth/rate-limit dependencies, HTTP status mapping.
   - **Validation:** Strict Pydantic v2 schemas (`StrictInt`, no floats).
   - **Business Logic:** Domain rules, state machine transitions, idempotency, sorted locking.
   - **Database:** SQLAlchemy 2.x async models/repositories aligned with Alembic migrations.
   - **Error Handling:** Deterministic error envelopes (`400`, `401`, `403`, `404`, `409`, `413`, `422`, `429`, `503`).
   - **Tests:** Failing/negative tests, concurrency/idempotency/isolation tests.
   - **Documentation:** Update `DECISIONS.md` and relevant `docs/` if contracts or behavior changed.
2. **Respect Mentorship Rules:** For core algorithms listed in `AGENTS.md` §2 (lock ordering & `40P01`/`40001` retries, `ON CONFLICT` idempotency, payment FSM, `SKIP LOCKED` outbox relay), provide design, pseudocode, and failing tests for the user to implement unless `show solution` is given.
3. **No Scope Creep:** Do not implement unrelated features or unapproved dependencies.
