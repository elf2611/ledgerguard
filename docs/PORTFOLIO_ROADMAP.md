# Portfolio Roadmap — Project 2: EvalGate (Days 29–49 Target)

> **Scope Boundary:** EvalGate is the **subsequent** portfolio project and is **strictly separate** from LedgerGuard. Do not add EvalGate tables, endpoints, or code into the LedgerGuard codebase. Recommended repository layout (`OQ-009`, `PROPOSED — AWAITING HUMAN APPROVAL`): separate `evalgate` repository + separate `evalgate-demo-app` repository.

---

## 1. Product Summary
EvalGate is a self-hostable, evaluation-first CI/CD regression gate and cost-latency control plane for LLM applications. On pull requests that modify prompts or model configs, it runs asynchronously against immutable golden datasets, compares quality, uncached P95 latency, and token cost against a pinned production baseline, posts a Markdown comparison to the PR, and exits non-zero if any independent threshold is breached.

## 2. Target Stack
- **Runtime/API:** Python 3.12+, FastAPI, Pydantic v2, `httpx`, `tenacity`.
- **Data/Cache:** PostgreSQL 16, SQLAlchemy 2.x (`sqlalchemy[asyncio]` + `asyncpg`), Alembic, Redis 7.
- **Automation/Testing:** `cli/evalgate_ci.py`, GitHub Actions, Pytest (100% offline mocked CI), Docker Compose.

## 3. Core Database Tables (5 Tables — Separate DB)
1. `apps`
2. `dataset_versions`
3. `eval_cases` (with `risk_tier`: `LOW` | `HIGH`, `expected_tool`, adversarial/edge cases)
4. `eval_runs`
5. `eval_results` (tracks `prompt_tokens`, `completion_tokens`, cost, raw `latency_ms`, `cache_hit`)

## 4. Core Capabilities & API/CLI Surface
- **Auth & Policy:** `eg_ci_...` (trigger/read) and `eg_admin_...` (register/pin baseline) SHA-256 keys verified with `hmac.compare_digest`; version-controlled `evalgate.yaml` (no policy CRUD UI).
- **Providers:** Abstract `LLMProvider` protocol, deterministic offline `MockProvider` (configurable jitter, injectable HTTP 429/500), and one live OpenAI/Gemini-compatible async adapter.
- **Scorers:** Strict Pydantic v2 JSON Schema scorer, sandboxed dry-run tool-call scorer, deterministic/LLM-judge answer-quality scorer.
- **Async Worker & Crash-Resume:** `POST /v1/apps/{id}/runs` (`202 Accepted`) -> `FOR UPDATE SKIP LOCKED` worker -> `asyncio.Semaphore` concurrency bound -> Tenacity 429 backoff honoring `Retry-After` -> per-case commits so a crash at case 50 resumes at case 51.
- **PII Redaction:** Mandatory redaction of emails, Indian phone numbers (`+91`/10-digit), card/PAN patterns, and Bearer tokens before persistence or external LLM calls.
- **Redis Caching & RPM/TPM Limiting:** Built **only after** uncached runs work; `sha256(provider:model:temp=0:prompt)` cache; `cache_hit` excluded from `p95_latency_ms`; `bypass_cache=true` supported.
- **Independent Hard Gates (No Weighted Blending):** Quality floor & HIGH-risk regression cap, uncached P95 ceiling & relative jump cap, cost/1k ceiling & relative jump cap. *(Example values in brief are provisional in `evalgate.yaml` pending approval).*
- **Endpoints & CLI:** `POST /v1/apps`, `PATCH /v1/apps/{id}/baseline`, `POST /v1/apps/{id}/datasets`, `POST /v1/apps/{id}/runs`, `GET /v1/runs/{id}`, `GET /v1/runs/{id}/compare?baseline={bid}`, `python cli/evalgate_ci.py --config evalgate.yaml`.

## 5. Required EvalGate Proofs (`benchmarks/`)
1. **Real blocked GitHub PR** in `evalgate-demo-app` (plus one green PR).
2. **429 storm & crash-resume proof** (100-case `MockProvider`, 15% 429s, 500ms jitter, kill at case 50, resume 51–100).
3. **Uncached vs. cached honesty report** (uncached P95 vs. repeat-run Redis savings).
4. **100% offline CI badge** (green Pytest with zero live LLM calls).
