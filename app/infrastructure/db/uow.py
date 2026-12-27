from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ports import (
    AccountRepositoryPort,
    ApiKeyRepositoryPort,
    TenantRepositoryPort,
    UnitOfWorkPort,
)
from app.infrastructure.db.repositories.accounts import SqlAlchemyAccountRepository
from app.infrastructure.db.repositories.api_keys import SqlAlchemyApiKeyRepository
from app.infrastructure.db.repositories.tenants import SqlAlchemyTenantRepository


class SqlAlchemyUnitOfWork:
    """Async SQLAlchemy implementation of UnitOfWorkPort."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None
        self.tenants: TenantRepositoryPort
        self.api_keys: ApiKeyRepositoryPort
        self.accounts: AccountRepositoryPort

    async def __aenter__(self) -> UnitOfWorkPort:
        self._session = self._session_factory()
        self.tenants = SqlAlchemyTenantRepository(self._session)
        self.api_keys = SqlAlchemyApiKeyRepository(self._session)
        self.accounts = SqlAlchemyAccountRepository(self._session)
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

    async def commit(self) -> None:
        if self._session is None:
            raise RuntimeError("UnitOfWork session is not active")
        await self._session.commit()

    async def rollback(self) -> None:
        if self._session is None:
            raise RuntimeError("UnitOfWork session is not active")
        await self._session.rollback()
