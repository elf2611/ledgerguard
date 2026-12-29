from __future__ import annotations

from app.application.retry import extract_pg_sqlstate, is_retryable_sqlstate
from app.domain.exceptions import TransientConcurrencyError


def raise_if_transient_concurrency_error(exc: BaseException) -> None:
    """Translate retryable PostgreSQL concurrency DB errors into TransientConcurrencyError."""
    sqlstate = extract_pg_sqlstate(exc)
    if sqlstate is not None and is_retryable_sqlstate(sqlstate):
        raise TransientConcurrencyError(sqlstate=sqlstate) from exc
