---
name: verification
description: Run full verification suite (unit, integration, DB, API, type checking, linting, and build checks) after implementation and report actual observed results.
---

# Verification Skill

Never declare a feature or fix complete until all applicable checks pass after the final edit:

1. **Linting & Formatting:** `ruff check .` and `ruff format --check .`.
2. **Type Checking:** `mypy app tests`.
3. **Unit & Integration Tests:** `pytest` (including DB trigger tests, API tests, idempotency tests, tenant-isolation tests, and concurrency tests).
4. **Database & Migration Check:** Verify `alembic upgrade head` (and `downgrade` where applicable) matches SQLAlchemy models.
5. **Runtime / Container Check (when applicable):** Verify `docker compose build` / `GET /health` readiness.
6. **Git Diff Review:** Inspect `git diff` for regressions, secret leaks, float money, or missing `tenant_id` filters.
7. **Honest Reporting:** Report exact commands run, pass/fail counts, and any skipped or failed checks. Never extrapolate or fabricate results.
