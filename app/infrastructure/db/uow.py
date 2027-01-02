from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ports import (
    AccountRepositoryPort,
    ApiKeyRepositoryPort,
    IdempotencyRepositoryPort,
    LedgerRepositoryPort,
    PaymentChainRepositoryPort,
    TenantRepositoryPort,
    UnitOfWorkPort,
)
from app.infrastructure.db.errors import (
    raise_if_transient_concurrency_error as raise_if_transient_concurrency_error,
)
from app.infrastructure.db.repositories.accounts import SqlAlchemyAccountRepository
from app.infrastructure.db.repositories.api_keys import SqlAlchemyApiKeyRepository
from app.infrastructure.db.repositories.tenants import SqlAlchemyTenantRepository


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
        self.payment_chains: PaymentChainRepositoryPort

    async def __aenter__(self) -> UnitOfWorkPort:
        from app.infrastructure.db.repositories.idempotency import SqlAlchemyIdempotencyRepository
        from app.infrastructure.db.repositories.ledger import SqlAlchemyLedgerRepository
        from app.infrastructure.db.repositories.payment_chains import (
            SqlAlchemyPaymentChainRepository,
        )

        self._session = self._session_factory()
        self.tenants = SqlAlchemyTenantRepository(self._session)
        self.api_keys = SqlAlchemyApiKeyRepository(self._session)
        self.accounts = SqlAlchemyAccountRepository(self._session)
        self.idempotency = SqlAlchemyIdempotencyRepository(
            self._session,
            set_local_lock_timeout=self.set_local_lock_timeout,
            lock_timeout_ms=self._idempotency_lock_timeout_ms,
        )
        self.ledger = SqlAlchemyLedgerRepository(self._session)
        self.payment_chains = SqlAlchemyPaymentChainRepository(self._session)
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
