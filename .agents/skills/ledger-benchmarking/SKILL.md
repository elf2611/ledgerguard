---
name: ledger-benchmarking
description: Reproducible benchmarking procedure for LedgerGuard concurrency invariants, outbox worker-kill recovery, SQL EXPLAIN ANALYZE BUFFERS, and Locust load tests.
---

# Ledger Benchmarking Skill

Follow this procedure for all four proof suites in [BENCHMARK_PLAN.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/BENCHMARK_PLAN.md):

1. **Record Environment & Hardware:** Document OS, CPU cores, RAM, Docker resource limits, Python version, PostgreSQL 16 & Redis 7 versions.
2. **Record Dataset & Parameters:** Log seeded row counts, worker concurrency, duplicate-retry %, opposite-pair %, and Locust user/spawn-rate parameters.
3. **Run & Capture Raw Results:** Save unmodified stdout, JSON reports, `EXPLAIN (ANALYZE, BUFFERS)` plans, and Locust CSVs under `benchmarks/`.
4. **Verify Financial Invariants Post-Run:** Assert `SUM(debit_minor) == SUM(credit_minor)`, zero negative balances, zero double charges, and zero lost outbox events.
5. **Document Failures & Limitations:** Report any deadlocks retried (`40P01`/`40001`), HTTP `409`/`429` counts, bottlenecks, and hardware constraints honestly.
6. **Zero Fabrication:** Never invent, round favorably, or extrapolate benchmark metrics.
