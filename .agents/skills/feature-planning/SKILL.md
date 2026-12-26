---
name: feature-planning
description: Structured 10-step planning workflow before implementing any LedgerGuard feature, ensuring requirements alignment, dependency checks, DB/security analysis, and human approval.
---

# Feature Planning Skill

When a feature is requested, execute these steps before writing any implementation code:

1. **Read Relevant Requirements:** Review [PRD.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/PRD.md), [DOMAIN_MODEL.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DOMAIN_MODEL.md), [DATABASE.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/DATABASE.md), [API_CONTRACTS.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/API_CONTRACTS.md), and [OPEN_QUESTIONS.md](file:///Users/prashikbhagat/Developer/ledgerguard/docs/OPEN_QUESTIONS.md).
2. **Inspect Current Code:** Check existing `app/` modules, `alembic/` migrations, and `tests/`.
3. **Identify Dependencies:** Verify upstream milestones and Python/DB/Redis dependencies.
4. **Identify Files Affected:** List exact files to create or modify (keep slices small: 1–4 files per logical step).
5. **Identify Database Implications:** Check schema, composite FKs, indexes, lock ordering, and trigger interactions.
6. **Identify Security Implications:** Verify `tenant_id` scoping, API-key/HMAC handling, `StrictInt` validation, `max_body_size`, and SSRF rules.
7. **Design the Implementation:** Follow `api -> services -> domain -> infrastructure` boundaries and `AGENTS.md` mentorship rules (do not write mentor-reserved core implementations upfront unless `show solution` is requested).
8. **Define Tests:** Specify unit, negative, concurrency, idempotency, and tenant-isolation tests.
9. **Create a Reviewable Plan:** Present the plan clearly with risks and acceptance criteria.
10. **Wait for Approval:** Stop and wait for explicit human approval (`go`) before editing code.
