from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.entities import ApiKey, ApiKeyScope


def _row_to_api_key(row: Row[Any]) -> ApiKey:
    return ApiKey(
        id=row.id,
        tenant_id=row.tenant_id,
        key_prefix=row.key_prefix,
        key_hash=row.key_hash,
        scope=cast(ApiKeyScope, row.scope),
        revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


class SqlAlchemyApiKeyRepository:
    """PostgreSQL repository for tenant-scoped API keys."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_active_by_prefix(self, *, key_prefix: str) -> list[ApiKey]:
        rows = (
            await self._session.execute(
                text(
                    "SELECT id, tenant_id, key_prefix, key_hash, scope, revoked_at, created_at "
                    "FROM ledgerguard.api_keys "
                    "WHERE key_prefix = :prefix AND revoked_at IS NULL"
                ),
                {"prefix": key_prefix},
            )
        ).fetchall()
        return [_row_to_api_key(row) for row in rows]

    async def create(
        self,
        *,
        key_id: UUID,
        tenant_id: UUID,
        key_prefix: str,
        key_hash: str,
        scope: ApiKeyScope,
    ) -> ApiKey:
        row = (
            await self._session.execute(
                text(
                    "INSERT INTO ledgerguard.api_keys "
                    "(id, tenant_id, key_prefix, key_hash, scope) "
                    "VALUES (:id, :tid, :prefix, :key_hash, :scope) "
                    "RETURNING id, tenant_id, key_prefix, key_hash, scope, revoked_at, created_at"
                ),
                {
                    "id": key_id,
                    "tid": tenant_id,
                    "prefix": key_prefix,
                    "key_hash": key_hash,
                    "scope": scope,
                },
            )
        ).one()
        return _row_to_api_key(row)

    async def get_by_id(self, *, tenant_id: UUID, key_id: UUID) -> ApiKey | None:
        row = (
            await self._session.execute(
                text(
                    "SELECT id, tenant_id, key_prefix, key_hash, scope, revoked_at, created_at "
                    "FROM ledgerguard.api_keys "
                    "WHERE tenant_id = :tid AND id = :kid"
                ),
                {"tid": tenant_id, "kid": key_id},
            )
        ).one_or_none()
        if row is None:
            return None
        return _row_to_api_key(row)

    async def count_active_admin_keys(self, *, tenant_id: UUID) -> int:
        count = (
            await self._session.execute(
                text(
                    "SELECT COUNT(*) FROM ledgerguard.api_keys "
                    "WHERE tenant_id = :tid AND scope = 'admin' AND revoked_at IS NULL"
                ),
                {"tid": tenant_id},
            )
        ).scalar_one()
        return int(count)

    async def revoke(self, *, tenant_id: UUID, key_id: UUID) -> ApiKey | None:
        row = (
            await self._session.execute(
                text(
                    "UPDATE ledgerguard.api_keys "
                    "SET revoked_at = pg_catalog.now() "
                    "WHERE tenant_id = :tid AND id = :kid AND revoked_at IS NULL "
                    "RETURNING id, tenant_id, key_prefix, key_hash, scope, revoked_at, created_at"
                ),
                {"tid": tenant_id, "kid": key_id},
            )
        ).one_or_none()
        if row is None:
            return None
        return _row_to_api_key(row)
