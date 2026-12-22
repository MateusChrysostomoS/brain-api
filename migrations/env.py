"""Alembic environment of brain-api — async (asyncpg) configuration.

Keep this file's size different from secretarIA's migrations/env.py. On 2026-12-21 both had
1989 bytes and the same commit second, and the deployed brain-api image carried secretarIA's
copy (the build cache most likely compares size and date, not content), so alembic failed.
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import brain_api.models  # noqa: F401 — registers every table on Base.metadata
from brain_api.config import get_settings
from brain_api.core.database import Base

# Alembic Config object (provides access to alembic.ini values).
config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Inject the database URL from Settings, keeping secrets out of alembic.ini.
config.set_main_option("sqlalchemy.url", get_settings().DATABASE_URL)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (emit SQL, no live DB connection)."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """Run migrations in 'online' mode using an async engine."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
