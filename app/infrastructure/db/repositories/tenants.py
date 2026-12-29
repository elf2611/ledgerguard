from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.entities import Tenant


class SqlAlchemyTenantRepository:
    """PostgreSQL repository for tenant lookups and row-level serialization locks."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, *, tenant_id: UUID) -> Tenant | None:
        row = (
            await self._session.execute(
                text(
                    "SELECT id, name, webhook_url, created_at "
                    "FROM ledgerguard.tenants WHERE id = :tid"
                ),
                {"tid": tenant_id},
            )
        ).one_or_none()
        if row is None:
            return None
        return Tenant(
            id=row.id,
            name=row.name,
            webhook_url=row.webhook_url,
            created_at=row.created_at,
        )

    async def lock_tenant(self, *, tenant_id: UUID) -> bool:
        """Acquire a transaction-scoped FOR NO KEY UPDATE lock on the tenant row.

        Serializes concurrent admin-key revocations while remaining compatible with
        PostgreSQL FOR KEY SHARE foreign-key locks from concurrent child inserts.
        """
        row = (
            await self._session.execute(
                text("SELECT id FROM ledgerguard.tenants WHERE id = :tid FOR NO KEY UPDATE"),
                {"tid": tenant_id},
            )
        ).one_or_none()
        return row is not None
