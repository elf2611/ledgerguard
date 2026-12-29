from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.retry import extract_pg_sqlstate
from app.domain.entities import IdempotencyRecord, IdempotencyStatus
from app.domain.exceptions import IdempotencyInProgressError
from app.infrastructure.db.errors import raise_if_transient_concurrency_error

LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"
DEFAULT_IDEMPOTENCY_LOCK_TIMEOUT_MS = 200
DEFAULT_RETRY_AFTER_SECONDS = 1


def _parse_response_body(raw_body: Any) -> dict[str, Any] | None:
    if raw_body is None:
        return None
    if isinstance(raw_body, dict):
        return cast(dict[str, Any], raw_body)
    if isinstance(raw_body, str):
        parsed: Any = json.loads(raw_body)
        if not isinstance(parsed, dict):
            raise ValueError("Stored idempotency response_body must be a JSON object")
        return cast(dict[str, Any], parsed)
    raise ValueError(f"Unexpected response_body type: {type(raw_body).__name__}")


def _row_to_record(row: Row[Any]) -> IdempotencyRecord:
    return IdempotencyRecord(
        id=row.id,
        tenant_id=row.tenant_id,
        key=row.key,
        request_hash=row.request_hash,
        status=cast(IdempotencyStatus, row.status),
        response_status=int(row.response_status) if row.response_status is not None else None,
        response_body=_parse_response_body(row.response_body),
        created_at=row.created_at,
    )


class SqlAlchemyIdempotencyRepository:
    """PostgreSQL repository implementing single-transaction OQ-004 idempotency."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        set_local_lock_timeout: Callable[[int], Awaitable[None]],
        lock_timeout_ms: int = DEFAULT_IDEMPOTENCY_LOCK_TIMEOUT_MS,
        retry_after_seconds: int = DEFAULT_RETRY_AFTER_SECONDS,
    ) -> None:
        if (
            isinstance(lock_timeout_ms, bool)
            or not isinstance(lock_timeout_ms, int)
            or lock_timeout_ms < 1
        ):
            raise ValueError("lock_timeout_ms must be a positive integer")
        self._session = session
        self._set_local_lock_timeout = set_local_lock_timeout
        self._lock_timeout_ms = lock_timeout_ms
        self._retry_after_seconds = max(1, retry_after_seconds)

    async def acquire(
        self,
        *,
        record_id: UUID,
        tenant_id: UUID,
        key: str,
        request_hash: str,
    ) -> bool:
        """Acquire a tenant-scoped idempotency key with a strictly scoped lock_timeout.

        Returns True if this transaction inserted the IN_PROGRESS row, or False if a
        committed row already exists for (tenant_id, key). Raises IdempotencyInProgressError
        strictly when SQLSTATE 55P03 occurs during the INSERT statement.
        """
        await self._set_local_lock_timeout(self._lock_timeout_ms)
        try:
            row = (
                await self._session.execute(
                    text(
                        "INSERT INTO ledgerguard.idempotency_keys "
                        "(id, tenant_id, key, request_hash, status, "
                        "response_status, response_body) "
                        "VALUES (:id, :tid, :key, :request_hash, 'IN_PROGRESS', NULL, NULL) "
                        "ON CONFLICT (tenant_id, key) DO NOTHING "
                        "RETURNING id"
                    ),
                    {
                        "id": record_id,
                        "tid": tenant_id,
                        "key": key,
                        "request_hash": request_hash,
                    },
                )
            ).one_or_none()
        except DBAPIError as exc:
            sqlstate = extract_pg_sqlstate(exc)
            if sqlstate == LOCK_NOT_AVAILABLE_SQLSTATE:
                raise IdempotencyInProgressError(
                    retry_after_seconds=self._retry_after_seconds
                ) from exc
            raise_if_transient_concurrency_error(exc)
            raise

        # Reset lock_timeout immediately after both acquired and 0-row conflict paths.
        await self._set_local_lock_timeout(0)
        return row is not None

    async def get_by_key(
        self,
        *,
        tenant_id: UUID,
        key: str,
    ) -> IdempotencyRecord | None:
        """Fetch an existing tenant-scoped idempotency record."""
        try:
            row = (
                await self._session.execute(
                    text(
                        "SELECT id, tenant_id, key, request_hash, status, "
                        "response_status, response_body, created_at "
                        "FROM ledgerguard.idempotency_keys "
                        "WHERE tenant_id = :tid AND key = :key"
                    ),
                    {"tid": tenant_id, "key": key},
                )
            ).one_or_none()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            raise

        if row is None:
            return None
        return _row_to_record(row)

    async def complete(
        self,
        *,
        tenant_id: UUID,
        key: str,
        response_status: int,
        response_body: dict[str, Any],
    ) -> None:
        """Mark an acquired IN_PROGRESS record COMPLETED with its exact replay response."""
        try:
            row = (
                await self._session.execute(
                    text(
                        "UPDATE ledgerguard.idempotency_keys "
                        "SET status = 'COMPLETED', "
                        "    response_status = :response_status, "
                        "    response_body = CAST(:response_body AS JSONB) "
                        "WHERE tenant_id = :tid AND key = :key AND status = 'IN_PROGRESS' "
                        "RETURNING id"
                    ),
                    {
                        "tid": tenant_id,
                        "key": key,
                        "response_status": response_status,
                        "response_body": json.dumps(response_body, separators=(",", ":")),
                    },
                )
            ).one_or_none()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            raise

        if row is None:
            raise RuntimeError(
                f"Cannot complete idempotency key {key!r}: no IN_PROGRESS record found"
            )
