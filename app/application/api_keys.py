from __future__ import annotations

import uuid
from dataclasses import dataclass
from uuid import UUID

from app.application.ports import UnitOfWorkPort
from app.core.security.api_keys import (
    extract_key_prefix,
    generate_api_key,
    verify_api_key_digest,
)
from app.domain.entities import ApiKey, ApiKeyScope
from app.domain.exceptions import (
    AuthenticationError,
    AuthorizationError,
    CannotRevokeLastAdminKeyError,
    ResourceNotFoundError,
)


@dataclass(frozen=True, slots=True)
class CreatedApiKeyResult:
    api_key: ApiKey
    raw_key: str


class AuthenticateApiKeyUseCase:
    """Authenticate a Bearer lg_live_... token using prefix lookup + constant-time SHA-256."""

    def __init__(self, uow: UnitOfWorkPort) -> None:
        self._uow = uow

    async def execute(self, *, raw_key: str) -> ApiKey:
        prefix = extract_key_prefix(raw_key)
        if prefix is None:
            raise AuthenticationError("Invalid API key format")

        async with self._uow:
            candidates = await self._uow.api_keys.find_active_by_prefix(key_prefix=prefix)
            for candidate in candidates:
                if candidate.is_active and verify_api_key_digest(raw_key, candidate.key_hash):
                    return candidate
        raise AuthenticationError("Invalid or revoked API key")


class CreateApiKeyUseCase:
    """Create a scoped API key for the authenticated tenant (admin scope required)."""

    def __init__(self, uow: UnitOfWorkPort) -> None:
        self._uow = uow

    async def execute(self, *, actor: ApiKey, scope: ApiKeyScope) -> CreatedApiKeyResult:
        if actor.scope != "admin":
            raise AuthorizationError("Admin scope required to manage API keys")

        generated = generate_api_key()
        async with self._uow:
            locked = await self._uow.tenants.lock_tenant(tenant_id=actor.tenant_id)
            if not locked:
                raise ResourceNotFoundError("Tenant not found")

            created = await self._uow.api_keys.create(
                key_id=uuid.uuid4(),
                tenant_id=actor.tenant_id,
                key_prefix=generated.key_prefix,
                key_hash=generated.key_hash,
                scope=scope,
            )
            await self._uow.commit()
            return CreatedApiKeyResult(api_key=created, raw_key=generated.raw_key)


class RevokeApiKeyUseCase:
    """Revoke an API key for the authenticated tenant, protecting the last active admin key."""

    def __init__(self, uow: UnitOfWorkPort) -> None:
        self._uow = uow

    async def execute(self, *, actor: ApiKey, target_key_id: UUID) -> ApiKey:
        if actor.scope != "admin":
            raise AuthorizationError("Admin scope required to manage API keys")

        async with self._uow:
            locked = await self._uow.tenants.lock_tenant(tenant_id=actor.tenant_id)
            if not locked:
                raise ResourceNotFoundError("Tenant not found")

            target = await self._uow.api_keys.get_by_id(
                tenant_id=actor.tenant_id,
                key_id=target_key_id,
            )
            if target is None:
                raise ResourceNotFoundError("API key not found")

            if not target.is_active:
                return target

            if target.scope == "admin":
                active_admins = await self._uow.api_keys.count_active_admin_keys(
                    tenant_id=actor.tenant_id
                )
                if active_admins <= 1:
                    raise CannotRevokeLastAdminKeyError(
                        "Cannot revoke the final active admin API key for tenant"
                    )

            revoked = await self._uow.api_keys.revoke(
                tenant_id=actor.tenant_id,
                key_id=target_key_id,
            )
            if revoked is None:
                raise ResourceNotFoundError("API key not found")
            await self._uow.commit()
            return revoked
