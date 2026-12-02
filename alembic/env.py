"""Async Alembic environment using the application's PostgreSQL asyncpg URL."""

import asyncio
import os
import re
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from src.common.config import settings

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

schema = os.environ.get("ALEMBIC_SCHEMA")
if schema and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
    raise RuntimeError("ALEMBIC_SCHEMA must be a simple PostgreSQL identifier.")

database_url = os.environ.get("DATABASE_URL")
if not database_url and settings.database_url is not None:
    database_url = settings.database_url.get_secret_value()
if not database_url:
    raise RuntimeError("DATABASE_URL is required to run Alembic migrations.")

url = make_url(database_url)
if url.drivername in {"postgres", "postgresql"}:
    url = url.set(drivername="postgresql+asyncpg")
if url.drivername == "postgresql+asyncpg" and "sslmode" in url.query:
    query = dict(url.query)
    query["ssl"] = query.pop("sslmode")
    url = url.set(query=query)
config.set_main_option(
    "sqlalchemy.url",
    url.render_as_string(hide_password=False).replace("%", "%%"),
)


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=None,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=None,
        compare_type=True,
        version_table_schema=schema,
    )
    with context.begin_transaction():
        if schema:
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            version_table = f'"{schema}".alembic_version'
        else:
            version_table = "alembic_version"
        connection.exec_driver_sql(
            f"CREATE TABLE IF NOT EXISTS {version_table} "
            "(version_num VARCHAR(64) NOT NULL PRIMARY KEY)"
        )
        connection.exec_driver_sql(
            f"ALTER TABLE {version_table} ALTER COLUMN version_num TYPE VARCHAR(64)"
        )
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        connect_args={
            "prepared_statement_cache_size": 0,
            "statement_cache_size": 0,
        },
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
