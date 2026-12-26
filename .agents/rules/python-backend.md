---
trigger: glob
globs: app/**/*.py
---

# Python Backend Standards

- **Target Runtime:** Python 3.12+ with strict type hints (`mypy`-clean) and Ruff formatting.
- **Layering:** Enforce clean dependency inversion (`api -> application -> domain <- infrastructure`, wired at the composition root). Keep `domain` free of FastAPI, SQLAlchemy, Redis, or HTTPX imports.
- **FastAPI & Pydantic v2:** Use native `max_body_size` (`fastapi>=0.164.0` min, `>=0.168.0` baseline) for payload bounds and `ConfigDict(strict=True)` / `StrictInt` on financial DTOs. Convert `asyncpg.Record` via `dict(row)` before strict validation.
- **Security:** Verify API keys with `hmac.compare_digest` over SHA-256 digests; encrypt webhook secrets with `AES-256-GCM`; redact secrets in `structlog`; use `httpx.AsyncClient(trust_env=False, follow_redirects=False)` with IP pinning and `sni_hostname` for SSRF defense.
