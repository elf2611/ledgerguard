from __future__ import annotations

import asyncio
import os
from collections.abc import MutableMapping
from logging.config import fileConfig
from typing import Literal

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from app.core.config import Settings
from app.infrastructure.db import models as _models  # noqa: F401
from app.infrastructure.db.base import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _get_migrator_url() -> str:
    """Return migration URL, giving MIGRATOR_DATABASE_URL precedence over alembic.ini."""
    if os.environ.get("MIGRATOR_DATABASE_URL"):
        return Settings().migrator_database_url
    configured = config.get_main_option("sqlalchemy.url")
    if configured:
        return configured
    return Settings().migrator_database_url


def _include_name(
    name: str | None,
    type_: Literal[
        "schema",
        "table",
        "column",
        "index",
        "unique_constraint",
        "foreign_key_constraint",
        "check_constraint",
    ],
    parent_names: MutableMapping[
        Literal["schema_name", "table_name", "schema_qualified_table_name"],
        str | None,
    ],
) -> bool:
    if type_ == "schema":
        return name == "ledgerguard"
    return True


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (--sql)."""
    url = _get_migrator_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema="ledgerguard_meta",
        include_schemas=True,
        include_name=_include_name,
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table_schema="ledgerguard_meta",
        include_schemas=True,
        include_name=_include_name,
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations online using asyncpg."""
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _get_migrator_url()

    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
