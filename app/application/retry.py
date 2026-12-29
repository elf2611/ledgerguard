from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.domain.exceptions import TransactionRetryExhaustedError, TransientConcurrencyError

RETRYABLE_SQLSTATES: frozenset[str] = frozenset({"40P01", "40001"})

SleepFn = Callable[[float], Awaitable[None]]
UniformFn = Callable[[float, float], float]
OnRetryFn = Callable[[int, str], None]


@dataclass(frozen=True, slots=True)
class RetryConfig:
    """Configuration for bounded transient PostgreSQL concurrency retries."""

    max_attempts: int = 5
    base_delay_ms: int = 10
    max_delay_ms: int = 200

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or self.max_attempts < 1:
            raise ValueError("max_attempts must be an integer >= 1")
        if isinstance(self.base_delay_ms, bool) or self.base_delay_ms < 1:
            raise ValueError("base_delay_ms must be an integer >= 1")
        if isinstance(self.max_delay_ms, bool) or self.max_delay_ms < self.base_delay_ms:
            raise ValueError("max_delay_ms must be an integer >= base_delay_ms")


def extract_pg_sqlstate(exc: BaseException) -> str | None:
    """Extract a 5-character PostgreSQL SQLSTATE from asyncpg/SQLAlchemy exceptions.

    Traverses direct attributes (`sqlstate`, `pgcode`), SQLAlchemy `.orig`, and chained
    `__cause__` / `__context__` links while guarding against cyclic exception graphs.
    """
    visited: set[int] = set()
    stack: list[BaseException] = [exc]

    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in visited:
            continue
        visited.add(obj_id)

        for attr in ("sqlstate", "pgcode"):
            raw = getattr(current, attr, None)
            if isinstance(raw, str) and len(raw) == 5:
                return raw

        for next_attr in ("__context__", "__cause__", "orig"):
            nxt = getattr(current, next_attr, None)
            if isinstance(nxt, BaseException) and id(nxt) not in visited:
                stack.append(nxt)

    return None


def is_retryable_sqlstate(sqlstate: str | None) -> bool:
    """Return True strictly for retryable concurrency SQLSTATEs (40P01, 40001)."""
    return sqlstate in RETRYABLE_SQLSTATES


def compute_backoff_delay_seconds(
    *,
    attempt: int,
    base_delay_ms: int,
    max_delay_ms: int,
    uniform: UniformFn = random.uniform,
) -> float:
    """Compute exponential backoff delay in seconds with full jitter."""
    if isinstance(attempt, bool) or attempt < 1:
        raise ValueError("attempt must be an integer >= 1")
    if isinstance(base_delay_ms, bool) or base_delay_ms < 1:
        raise ValueError("base_delay_ms must be an integer >= 1")
    if isinstance(max_delay_ms, bool) or max_delay_ms < base_delay_ms:
        raise ValueError("max_delay_ms must be an integer >= base_delay_ms")

    exponent = min(attempt - 1, 30)
    cap_ms = float(min(max_delay_ms, base_delay_ms * (1 << exponent)))
    return uniform(0.0, cap_ms) / 1000.0


async def run_with_db_retry[T](
    operation: Callable[[], Awaitable[T]],
    *,
    config: RetryConfig | None = None,
    on_retry: OnRetryFn | None = None,
    sleep: SleepFn = asyncio.sleep,
    uniform: UniformFn = random.uniform,
) -> T:
    """Execute an async DB operation with bounded retries on 40P01/40001 only.

    The caller's `operation` must open and manage a fresh Unit of Work per attempt
    so every failed transaction is completely rolled back and closed before retrying.
    """
    cfg = config or RetryConfig()

    for attempt in range(1, cfg.max_attempts + 1):
        try:
            return await operation()
        except TransientConcurrencyError as exc:
            if not is_retryable_sqlstate(exc.sqlstate):
                raise
            if attempt == cfg.max_attempts:
                raise TransactionRetryExhaustedError(
                    attempts=attempt,
                    last_sqlstate=exc.sqlstate,
                ) from exc
            if on_retry is not None:
                on_retry(attempt, exc.sqlstate)
            delay_seconds = compute_backoff_delay_seconds(
                attempt=attempt,
                base_delay_ms=cfg.base_delay_ms,
                max_delay_ms=cfg.max_delay_ms,
                uniform=uniform,
            )
            await sleep(delay_seconds)

    raise AssertionError("Unreachable: max_attempts is guaranteed >= 1")
