from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings
from app.core.security.api_keys import generate_api_key

EXPECTED_MIGRATION_HEAD = "003_webhook_key_usage_seq"
LOCAL_HOSTS = {"127.0.0.1", "localhost"}


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    created: bool
    tenant_id: uuid.UUID
    raw_api_key: str | None


def validate_local_settings(
    settings: Settings,
    *,
    expected_db_name: str = "ledgerguard",
) -> None:
    """Abort unless ENVIRONMENT=local and MIGRATOR_DATABASE_URL targets local DB."""
    if settings.environment != "local":
        raise ValueError(
            f"Refusing tenant bootstrap outside local environment (got {settings.environment!r})"
        )

    url = make_url(settings.migrator_database_url)
    if url.host not in LOCAL_HOSTS:
        raise ValueError(f"Refusing tenant bootstrap against non-local database host {url.host!r}")
    if url.database != expected_db_name:
        raise ValueError(f"Refusing tenant bootstrap against unexpected database {url.database!r}")


async def bootstrap_local_tenant(
    settings: Settings,
    *,
    expected_db_name: str = "ledgerguard",
    expected_role: str = "ledgerguard_migrator",
) -> BootstrapResult:
    """Idempotently create the local bootstrap tenant and one-time admin API key."""
    validate_local_settings(settings, expected_db_name=expected_db_name)

    engine = create_async_engine(settings.migrator_database_url, pool_pre_ping=True)
    try:
        async with engine.begin() as conn:
            identity = (
                await conn.execute(
                    text("SELECT current_database() AS db_name, current_user AS role_name")
                )
            ).one()
            if identity.db_name != expected_db_name:
                raise ValueError(f"Connected database {identity.db_name!r} != {expected_db_name!r}")
            if identity.role_name != expected_role:
                raise ValueError(f"Connected role {identity.role_name!r} != {expected_role!r}")

            version = (
                await conn.execute(text("SELECT version_num FROM ledgerguard_meta.alembic_version"))
            ).scalar_one_or_none()
            if version != EXPECTED_MIGRATION_HEAD:
                raise ValueError(
                    f"Expected migration head {EXPECTED_MIGRATION_HEAD!r}, got {version!r}"
                )

            existing = (
                await conn.execute(
                    text("SELECT id, name FROM ledgerguard.tenants WHERE id = :tid FOR UPDATE"),
                    {"tid": settings.bootstrap_tenant_id},
                )
            ).one_or_none()

            if existing is not None:
                if existing.name != settings.bootstrap_tenant_name:
                    raise ValueError(
                        f"Existing tenant {settings.bootstrap_tenant_id} has name "
                        f"{existing.name!r}, expected {settings.bootstrap_tenant_name!r}"
                    )
                return BootstrapResult(
                    created=False,
                    tenant_id=settings.bootstrap_tenant_id,
                    raw_api_key=None,
                )

            generated = generate_api_key()
            await conn.execute(
                text("INSERT INTO ledgerguard.tenants (id, name) VALUES (:tid, :name)"),
                {"tid": settings.bootstrap_tenant_id, "name": settings.bootstrap_tenant_name},
            )
            await conn.execute(
                text(
                    "INSERT INTO ledgerguard.api_keys "
                    "(id, tenant_id, key_prefix, key_hash, scope) "
                    "VALUES (:kid, :tid, :prefix, :key_hash, 'admin')"
                ),
                {
                    "kid": uuid.uuid4(),
                    "tid": settings.bootstrap_tenant_id,
                    "prefix": generated.key_prefix,
                    "key_hash": generated.key_hash,
                },
            )
            return BootstrapResult(
                created=True,
                tenant_id=settings.bootstrap_tenant_id,
                raw_api_key=generated.raw_key,
            )
    finally:
        await engine.dispose()


def main() -> None:
    settings = Settings()
    result = asyncio.run(bootstrap_local_tenant(settings))
    if not result.created:
        print(
            f"Bootstrap tenant {result.tenant_id} already exists; "
            "no duplicate created and existing plaintext keys are never redisplayed."
        )
        return

    print(f"Created bootstrap tenant: {result.tenant_id}")
    print(f"One-time admin API key (save now, shown once): {result.raw_api_key}")


if __name__ == "__main__":
    main()
