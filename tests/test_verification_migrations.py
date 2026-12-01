import asyncio
import os
import uuid

import asyncpg

from tests.conftest import PG_URL, requires_db


async def _schema_execute(connection, schema: str, statement: str, *args):
    async with connection.transaction():
        await connection.execute(f'SET LOCAL search_path TO "{schema}"')
        return await connection.execute(statement, *args)


async def _schema_fetchval(connection, schema: str, statement: str, *args):
    async with connection.transaction():
        await connection.execute(f'SET LOCAL search_path TO "{schema}"')
        return await connection.fetchval(statement, *args)


@requires_db
async def test_clean_install_and_existing_baseline_migrations_preserve_rows():
    schema = f"aegis_migration_{uuid.uuid4().hex}"
    connection = await asyncpg.connect(PG_URL)
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    await connection.close()

    previous_schema = os.environ.get("ALEMBIC_SCHEMA")
    os.environ["ALEMBIC_SCHEMA"] = schema

    def run_upgrade(revision: str) -> None:
        from alembic.config import Config

        from alembic import command

        command.upgrade(Config("alembic.ini"), revision)

    def run_downgrade(revision: str) -> None:
        from alembic.config import Config

        from alembic import command

        command.downgrade(Config("alembic.ini"), revision)

    schema_connection = await asyncpg.connect(PG_URL)
    decision_id = f"migration-{uuid.uuid4().hex}"
    case_id = f"migration-{uuid.uuid4().hex}"
    try:
        await asyncio.to_thread(run_upgrade, "head")
        version = await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT version_num FROM alembic_version"
        )
        assert version == "0002_verification_persistence"
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM verification_results"
        ) == 0

        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO decisions (
                decision_id, application_id, decision, decided_at, decided_by, record
            ) VALUES ($1, 'APP-MIGRATION', 'MANUAL_REVIEW', now(), 'migration-test', '{}'::jsonb)
            """,
            decision_id,
        )
        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO application_cases (
                case_id, applicant_id, created_by, created_at, updated_at, state
            ) VALUES ($1, 'APP-MIGRATION', 'migration-test', now(), now(), 'DRAFT')
            """,
            case_id,
        )

        await asyncio.to_thread(run_downgrade, "base")
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM application_cases WHERE case_id = $1", case_id
        ) == 1
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM decisions WHERE decision_id = $1", decision_id
        ) == 1
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT to_regclass('verification_results')"
        ) is None

        await asyncio.to_thread(run_upgrade, "head")
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT version_num FROM alembic_version"
        ) == "0002_verification_persistence"
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM application_cases WHERE case_id = $1", case_id
        ) == 1
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM decisions WHERE decision_id = $1", decision_id
        ) == 1
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM verification_history"
        ) == 0
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await schema_connection.close()
        cleanup = await asyncpg.connect(PG_URL)
        try:
            await cleanup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await cleanup.close()


@requires_db
async def test_upgrade_existing_seven_table_schema_preserves_rows():
    schema = f"aegis_legacy_{uuid.uuid4().hex}"
    connection = await asyncpg.connect(PG_URL)
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    await connection.close()

    previous_schema = os.environ.get("ALEMBIC_SCHEMA")
    os.environ["ALEMBIC_SCHEMA"] = schema

    def run_upgrade(revision: str) -> None:
        from alembic.config import Config

        from alembic import command

        command.upgrade(Config("alembic.ini"), revision)

    schema_connection = await asyncpg.connect(PG_URL)
    decision_id = f"legacy-{uuid.uuid4().hex}"
    case_id = f"legacy-{uuid.uuid4().hex}"
    try:
        await asyncio.to_thread(run_upgrade, "0001_baseline")
        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO decisions (
                decision_id, application_id, decision, decided_at, decided_by, record
            ) VALUES ($1, 'APP-LEGACY', 'MANUAL_REVIEW', now(), 'migration-test', '{}'::jsonb)
            """,
            decision_id,
        )
        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO application_cases (
                case_id, applicant_id, created_by, created_at, updated_at, state
            ) VALUES ($1, 'APP-LEGACY', 'migration-test', now(), now(), 'DRAFT')
            """,
            case_id,
        )

        await _schema_execute(
            schema_connection, schema, "DROP TABLE alembic_version"
        )
        await asyncio.to_thread(run_upgrade, "head")

        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT version_num FROM alembic_version"
        ) == "0002_verification_persistence"
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM application_cases WHERE case_id = $1", case_id
        ) == 1
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM decisions WHERE decision_id = $1", decision_id
        ) == 1
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM verification_requests"
        ) == 0
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await schema_connection.close()
        cleanup = await asyncpg.connect(PG_URL)
        try:
            await cleanup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await cleanup.close()
