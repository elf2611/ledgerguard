from __future__ import annotations

import pytest

from app.application.retry import (
    RetryConfig,
    compute_backoff_delay_seconds,
    extract_pg_sqlstate,
    is_retryable_sqlstate,
    run_with_db_retry,
)
from app.domain.exceptions import (
    InsufficientFundsError,
    TransactionRetryExhaustedError,
    TransientConcurrencyError,
)
from app.infrastructure.db.uow import raise_if_transient_concurrency_error


class _FakeAsyncpgError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(f"PG error {sqlstate}")
        self.sqlstate = sqlstate


class _FakePsycopgError(Exception):
    def __init__(self, pgcode: str) -> None:
        super().__init__(f"PG error {pgcode}")
        self.pgcode = pgcode


class _FakeDBAPIError(Exception):
    def __init__(self, orig: BaseException) -> None:
        super().__init__("Wrapped DBAPI error")
        self.orig = orig


def test_extract_pg_sqlstate_from_direct_wrapped_and_chained_errors() -> None:
    assert extract_pg_sqlstate(_FakeAsyncpgError("40P01")) == "40P01"
    assert extract_pg_sqlstate(_FakePsycopgError("40001")) == "40001"
    assert extract_pg_sqlstate(_FakeDBAPIError(_FakeAsyncpgError("40P01"))) == "40P01"
    assert extract_pg_sqlstate(_FakeDBAPIError(_FakePsycopgError("55P03"))) == "55P03"

    chained = RuntimeError("outer")
    chained.__cause__ = _FakeAsyncpgError("40001")
    assert extract_pg_sqlstate(chained) == "40001"

    context_chained = RuntimeError("outer-context")
    context_chained.__context__ = _FakeAsyncpgError("40P01")
    assert extract_pg_sqlstate(context_chained) == "40P01"

    # Guard against cyclic exception chains without infinite recursion/looping.
    cycle_a = RuntimeError("a")
    cycle_b = RuntimeError("b")
    cycle_a.__context__ = cycle_b
    cycle_b.__context__ = cycle_a
    assert extract_pg_sqlstate(cycle_a) is None

    assert extract_pg_sqlstate(ValueError("plain python error")) is None


def test_retry_config_and_backoff_reject_invalid_values() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        RetryConfig(max_attempts=0)
    with pytest.raises(ValueError, match="base_delay_ms"):
        RetryConfig(base_delay_ms=0)
    with pytest.raises(ValueError, match="max_delay_ms"):
        RetryConfig(base_delay_ms=50, max_delay_ms=10)
    with pytest.raises(ValueError, match="attempt"):
        compute_backoff_delay_seconds(attempt=0, base_delay_ms=10, max_delay_ms=200)


def test_uow_error_translation_converts_only_40p01_and_40001() -> None:
    for retryable in ("40P01", "40001"):
        with pytest.raises(TransientConcurrencyError) as exc_info:
            raise_if_transient_concurrency_error(_FakeDBAPIError(_FakeAsyncpgError(retryable)))
        assert exc_info.value.sqlstate == retryable

    # Non-retryable SQLSTATEs and plain errors are not translated.
    for non_retryable in ("55P03", "23505", "P0001"):
        raise_if_transient_concurrency_error(_FakeDBAPIError(_FakeAsyncpgError(non_retryable)))
    raise_if_transient_concurrency_error(ValueError("unrelated"))


@pytest.mark.parametrize("sqlstate", ["40P01", "40001"])
def test_is_retryable_sqlstate_accepts_only_deadlock_and_serialization(sqlstate: str) -> None:
    assert is_retryable_sqlstate(sqlstate) is True


@pytest.mark.parametrize("sqlstate", ["55P03", "23505", "P0001", "22023", "42501", "", None])
def test_is_retryable_sqlstate_rejects_non_retryable_errors(sqlstate: str | None) -> None:
    assert is_retryable_sqlstate(sqlstate) is False


@pytest.mark.parametrize(
    ("attempt", "expected_cap_ms"),
    [
        (1, 10.0),
        (2, 20.0),
        (3, 40.0),
        (4, 80.0),
        (5, 160.0),
        (6, 200.0),
        (10, 200.0),
    ],
)
def test_compute_backoff_delay_exponential_caps_and_full_jitter_bounds(
    attempt: int,
    expected_cap_ms: float,
) -> None:
    seen_bounds: list[tuple[float, float]] = []

    def fake_uniform_high(low: float, high: float) -> float:
        seen_bounds.append((low, high))
        return high

    delay_high = compute_backoff_delay_seconds(
        attempt=attempt,
        base_delay_ms=10,
        max_delay_ms=200,
        uniform=fake_uniform_high,
    )
    assert seen_bounds == [(0.0, expected_cap_ms)]
    assert delay_high == pytest.approx(expected_cap_ms / 1000.0)

    delay_low = compute_backoff_delay_seconds(
        attempt=attempt,
        base_delay_ms=10,
        max_delay_ms=200,
        uniform=lambda low, _high: low,
    )
    assert delay_low == 0.0
    assert 0.0 <= delay_low <= delay_high <= 0.2


@pytest.mark.parametrize("sqlstate", ["40P01", "40001"])
async def test_run_with_db_retry_succeeds_on_fifth_attempt_with_four_sleeps(
    sqlstate: str,
) -> None:
    attempts = 0
    sleeps: list[float] = []
    retry_events: list[tuple[int, str]] = []

    async def flaky_op() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 5:
            raise TransientConcurrencyError(sqlstate=sqlstate)
        return "ok"

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    result = await run_with_db_retry(
        flaky_op,
        config=RetryConfig(max_attempts=5, base_delay_ms=10, max_delay_ms=200),
        on_retry=lambda attempt, code: retry_events.append((attempt, code)),
        sleep=fake_sleep,
        uniform=lambda _low, high: high,
    )

    assert result == "ok"
    assert attempts == 5
    assert len(sleeps) == 4
    assert sleeps == pytest.approx([0.01, 0.02, 0.04, 0.08])
    assert retry_events == [
        (1, sqlstate),
        (2, sqlstate),
        (3, sqlstate),
        (4, sqlstate),
    ]


@pytest.mark.parametrize("sqlstate", ["40P01", "40001"])
async def test_run_with_db_retry_exhausts_without_final_sleep(sqlstate: str) -> None:
    attempts = 0
    sleeps: list[float] = []
    retry_events: list[tuple[int, str]] = []

    async def always_failing_op() -> str:
        nonlocal attempts
        attempts += 1
        raise TransientConcurrencyError(sqlstate=sqlstate)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with pytest.raises(TransactionRetryExhaustedError) as exc_info:
        await run_with_db_retry(
            always_failing_op,
            config=RetryConfig(max_attempts=5, base_delay_ms=10, max_delay_ms=200),
            on_retry=lambda attempt, code: retry_events.append((attempt, code)),
            sleep=fake_sleep,
            uniform=lambda _low, high: high,
        )

    assert exc_info.value.attempts == 5
    assert exc_info.value.last_sqlstate == sqlstate
    assert attempts == 5
    assert len(sleeps) == 4
    assert len(retry_events) == 4


@pytest.mark.parametrize("non_retryable_sqlstate", ["55P03", "23505", "P0001"])
async def test_run_with_db_retry_never_retries_non_retryable_sqlstates(
    non_retryable_sqlstate: str,
) -> None:
    attempts = 0
    sleeps: list[float] = []
    retry_events: list[tuple[int, str]] = []

    async def op() -> None:
        nonlocal attempts
        attempts += 1
        raise TransientConcurrencyError(sqlstate=non_retryable_sqlstate)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with pytest.raises(TransientConcurrencyError):
        await run_with_db_retry(
            op,
            config=RetryConfig(max_attempts=5, base_delay_ms=10, max_delay_ms=200),
            on_retry=lambda attempt, code: retry_events.append((attempt, code)),
            sleep=fake_sleep,
        )

    assert attempts == 1
    assert sleeps == []
    assert retry_events == []


async def test_run_with_db_retry_never_retries_domain_or_arbitrary_errors() -> None:
    attempts = 0
    sleeps: list[float] = []

    async def op() -> None:
        nonlocal attempts
        attempts += 1
        raise InsufficientFundsError("not enough available funds")

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with pytest.raises(InsufficientFundsError):
        await run_with_db_retry(op, sleep=fake_sleep)

    assert attempts == 1
    assert sleeps == []
