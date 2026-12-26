---
trigger: glob
globs: tests/**/*.py,benchmarks/**/*
---

# Testing & Benchmarking Standards

- **Pytest-Asyncio Config:** Use `asyncio_mode = "auto"`, `asyncio_default_test_loop_scope = "session"`, and `asyncio_default_fixture_loop_scope = "session"` (or `NullPool` for function-scoped loops) to avoid `asyncpg` cross-loop `Future` errors.
- **Mandatory Coverage:** Every financial invariant needs an invariant test; every tenant-scoped endpoint needs a cross-tenant negative test; every mutating financial endpoint needs idempotency tests; every worker needs crash-recovery tests.
- **Honest Benchmarks:** Commit raw outputs, hardware specs, dataset sizes, and failures in `benchmarks/`. Never fabricate or extrapolate metrics.
