from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ports import (
    AccountRepositoryPort,
    ApiKeyRepositoryPort,
    IdempotencyRepositoryPort,
    LedgerRepositoryPort,
    TenantRepositoryPort,
    UnitOfWorkPort,
)
from app.application.retry import extract_pg_sqlstate, is_retryable_sqlstate
from app.domain.exceptions import TransientConcurrencyError
from app.infrastructure.db.repositories.accounts import SqlAlchemyAccountRepository
from app.infrastructure.db.repositories.api_keys import SqlAlchemyApiKeyRepository
from app.infrastructure.db.repositories.tenants import SqlAlchemyTenantRepository


def raise_if_transient_concurrency_error(exc: BaseException) -> None:
    """Translate retryable PostgreSQL concurrency DB errors into TransientConcurrencyError.

    Delegates SQLSTATE extraction and classification to app.application.retry (M2.2 core).
    """
    sqlstate = extract_pg_sqlstate(exc)
    if sqlstate is not None and is_retryable_sqlstate(sqlstate):
        raise TransientConcurrencyError(sqlstate=sqlstate) from exc


class SqlAlchemyUnitOfWork:
    """Async SQLAlchemy implementation of UnitOfWorkPort."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        idempotency_lock_timeout_ms: int = 200,
    ) -> None:
        self._session_factory = session_factory
        self._idempotency_lock_timeout_ms = idempotency_lock_timeout_ms
        self._session: AsyncSession | None = None
        self.tenants: TenantRepositoryPort
        self.api_keys: ApiKeyRepositoryPort
        self.accounts: AccountRepositoryPort
        self.idempotency: IdempotencyRepositoryPort
        self.ledger: LedgerRepositoryPort

    async def __aenter__(self) -> UnitOfWorkPort:
        from app.infrastructure.db.repositories.idempotency import SqlAlchemyIdempotencyRepository

        self._session = self._session_factory()
        self.tenants = SqlAlchemyTenantRepository(self._session)
        self.api_keys = SqlAlchemyApiKeyRepository(self._session)
        self.accounts = SqlAlchemyAccountRepository(self._session)
        self.idempotency = SqlAlchemyIdempotencyRepository(
            self._session,
            lock_timeout_ms=self._idempotency_lock_timeout_ms,
        )
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._session is None:
            return
        try:
            if exc_type is not None:
                await self._session.rollback()
        finally:
            await self._session.close()
            self._session = None

    async def begin_repeatable_read_readonly(self) -> None:
        if self._session is None:
            raise RuntimeError("UnitOfWork session is not active")
        await self._session.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )

    async def set_local_lock_timeout(self, timeout_ms: int) -> None:
        """Set PostgreSQL SET LOCAL lock_timeout for the current transaction (0 disables)."""
        if self._session is None:
            raise RuntimeError("UnitOfWork session is not active")
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms < 0:
            raise ValueError("lock_timeout must be a non-negative integer in milliseconds")
        timeout_literal = "0" if timeout_ms == 0 else f"{timeout_ms}ms"
        await self._session.execute(text(f"SET LOCAL lock_timeout = '{timeout_literal}'"))

    async def commit(self) -> None:
        if self._session is None:
            raise RuntimeError("UnitOfWork session is not active")
        try:
            await self._session.commit()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            raise

    async def rollback(self) -> None:
        if self._session is None:
            raise RuntimeError("UnitOfWork session is not active")
        await self._session.rollback()
