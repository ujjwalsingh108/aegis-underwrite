import asyncio
import os
import uuid

import asyncpg
import pytest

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

    schema_connection = await asyncpg.connect(PG_URL, statement_cache_size=0)
    decision_id = f"migration-{uuid.uuid4().hex}"
    case_id = f"migration-{uuid.uuid4().hex}"
    try:
        await asyncio.to_thread(run_upgrade, "head")
        version = await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT version_num FROM alembic_version"
        )
        assert version == "0011_versioned_evaluation_engine"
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
        ) == "0011_versioned_evaluation_engine"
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
@pytest.mark.asyncio
async def test_versioned_evaluation_migration_preserves_legacy_rows_through_cycle():
    from alembic.config import Config

    from alembic import command

    schema = f"aegis_evaluation_{uuid.uuid4().hex}"
    conn = await asyncpg.connect(PG_URL, statement_cache_size=0)
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    previous_schema = os.environ.get("ALEMBIC_SCHEMA")
    case_id = f"case-{uuid.uuid4().hex}"
    snapshot_id = f"snapshot-{uuid.uuid4().hex}"
    evaluation_id = f"evaluation-{uuid.uuid4().hex}"

    def migrate(action: str, revision: str) -> None:
        getattr(command, action)(Config("alembic.ini"), revision)

    try:
        os.environ["ALEMBIC_SCHEMA"] = schema
        await asyncio.to_thread(migrate, "upgrade", "0010_human_review_workflow")
        await conn.execute(
            f"""
            INSERT INTO "{schema}".application_cases
                (case_id, applicant_id, created_by, created_at, updated_at, state)
            VALUES ($1, 'APP-MIGRATION', 'migration-test', now(), now(), 'CONFIRMED')
            """,
            case_id,
        )
        await conn.execute(
            f"""
            INSERT INTO "{schema}".case_input_snapshots
                (snapshot_id, case_id, confirmed_at, expires_at, snapshot)
            VALUES ($1, $2, now(), now() + interval '90 days', '{{}}'::jsonb)
            """,
            snapshot_id,
            case_id,
        )
        await conn.execute(
            f"""
            INSERT INTO "{schema}".case_evaluations
                (snapshot_id, evaluation_id, evaluation)
            VALUES ($1, $2, '{{"legacy": true}}'::jsonb)
            """,
            snapshot_id,
            evaluation_id,
        )

        await asyncio.to_thread(migrate, "upgrade", "0011_versioned_evaluation_engine")
        assert await conn.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0011_versioned_evaluation_engine"
        legacy_row = await conn.fetchrow(
            f"""
            SELECT case_id, policy_version, rules_hash, idempotency_key, evaluation::text
            FROM "{schema}".case_evaluations WHERE evaluation_id = $1
            """,
            evaluation_id,
        )
        assert tuple(legacy_row) == (
            case_id,
            "legacy-unversioned",
            "",
            None,
            '{"legacy": true}',
        )

        await asyncio.to_thread(migrate, "downgrade", "0010_human_review_workflow")
        assert await conn.fetchval(
            f'SELECT count(*) FROM "{schema}".case_evaluations WHERE evaluation_id = $1',
            evaluation_id,
        ) == 1
        await asyncio.to_thread(migrate, "upgrade", "0011_versioned_evaluation_engine")
        assert await conn.fetchval(
            f'SELECT case_id FROM "{schema}".case_evaluations WHERE evaluation_id = $1',
            evaluation_id,
        ) == case_id
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()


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

    schema_connection = await asyncpg.connect(PG_URL, statement_cache_size=0)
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
        ) == "0011_versioned_evaluation_engine"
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


@requires_db
async def test_document_security_migration_upgrade_downgrade_and_reupgrade():
    schema = f"aegis_document_security_{uuid.uuid4().hex}"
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

    schema_connection = await asyncpg.connect(PG_URL, statement_cache_size=0)
    document_id = str(uuid.uuid4())
    try:
        await asyncio.to_thread(run_upgrade, "0003_identity_rbac_maker_checker")
        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO document_extractions
                (document_id, uploaded_by, filename, content_type, object_key, extracted_at,
                 expires_at, candidates, status)
            VALUES ($1, 'user-1', 'statement.pdf', 'application/pdf', 'legacy/key',
                    now(), now() + interval '1 day', '{}'::jsonb, 'PENDING_CONFIRMATION')
            """,
            document_id,
        )
        await asyncio.to_thread(run_upgrade, "head")
        assert await _schema_fetchval(
            schema_connection, schema, "SELECT version_num FROM alembic_version"
        ) == "0011_versioned_evaluation_engine"
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT scan_status FROM document_extractions WHERE document_id = $1",
            document_id,
        ) == "PENDING"
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM pg_indexes WHERE schemaname = $1 "
            "AND indexname = 'ix_document_extractions_scan_expiry'",
            schema,
        ) == 1

        await asyncio.to_thread(run_downgrade, "0003_identity_rbac_maker_checker")
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_schema = $1 AND table_name = 'document_extractions' "
            "AND column_name = 'scan_status'",
            schema,
        ) == 0
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM document_extractions WHERE document_id = $1",
            document_id,
        ) == 1

        await asyncio.to_thread(run_upgrade, "head")
        assert await _schema_fetchval(
            schema_connection, schema, "SELECT version_num FROM alembic_version"
        ) == "0011_versioned_evaluation_engine"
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
async def test_sanctions_migration_upgrade_downgrade_and_reupgrade():
    schema = f"aegis_sanctions_{uuid.uuid4().hex}"
    connection = await asyncpg.connect(PG_URL)
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    await connection.close()
    previous_schema = os.environ.get("ALEMBIC_SCHEMA")
    os.environ["ALEMBIC_SCHEMA"] = schema

    def migrate(action, revision):
        from alembic.config import Config

        from alembic import command

        getattr(command, action)(Config("alembic.ini"), revision)

    conn = await asyncpg.connect(PG_URL, statement_cache_size=0)
    try:
        await asyncio.to_thread(migrate, "upgrade", "0005_kyc_entity_metadata")
        await _schema_execute(
            conn, schema,
            "INSERT INTO application_cases (case_id, applicant_id, created_by, created_at, updated_at, state) "
            "VALUES ('case-before', 'APP-1', 'user-1', now(), now(), 'DRAFT')",
        )
        await asyncio.to_thread(migrate, "upgrade", "head")
        assert await _schema_fetchval(conn, schema, "SELECT version_num FROM alembic_version") == "0011_versioned_evaluation_engine"
        assert await _schema_fetchval(conn, schema, "SELECT COUNT(*) FROM application_cases") == 1
        await asyncio.to_thread(migrate, "downgrade", "0005_kyc_entity_metadata")
        assert await _schema_fetchval(conn, schema, "SELECT version_num FROM alembic_version") == "0005_kyc_entity_metadata"
        await asyncio.to_thread(migrate, "upgrade", "head")
        assert await _schema_fetchval(conn, schema, "SELECT COUNT(*) FROM application_cases") == 1
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await conn.close()
        cleanup = await asyncpg.connect(PG_URL)
        try:
            await cleanup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await cleanup.close()


@requires_db
async def test_kyc_entity_metadata_migration_upgrade_downgrade_and_reupgrade():
    schema = f"aegis_kyc_metadata_{uuid.uuid4().hex}"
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

    schema_connection = await asyncpg.connect(PG_URL, statement_cache_size=0)
    case_id = f"kyc-case-{uuid.uuid4().hex}"
    try:
        await asyncio.to_thread(run_upgrade, "0004_document_security_quarantine")
        await asyncio.to_thread(run_upgrade, "head")
        assert await _schema_fetchval(
            schema_connection, schema, "SELECT version_num FROM alembic_version"
        ) == "0011_versioned_evaluation_engine"
        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO application_cases
                (case_id, applicant_id, created_by, created_at, updated_at, state)
            VALUES ($1, 'APP-KYC', 'test-user', now(), now(), 'DRAFT')
            """,
            case_id,
        )
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT ubo_required FROM application_cases WHERE case_id = $1",
            case_id,
        ) is True
        trust_constraint = await _schema_fetchval(
            schema_connection,
            schema,
            """
            SELECT pg_get_constraintdef(c.oid)
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = $1 AND t.relname = 'verification_results'
              AND c.conname = 'ck_verification_result_source_trust_level'
            """,
            schema,
        )
        assert "SYSTEM_DETERMINISTIC" in trust_constraint

        await asyncio.to_thread(run_downgrade, "0004_document_security_quarantine")
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_schema = $1 AND table_name = 'application_cases' "
            "AND column_name IN ('decoded_entity_type', 'ubo_required')",
            schema,
        ) == 0
        await asyncio.to_thread(run_upgrade, "head")
        assert await _schema_fetchval(
            schema_connection, schema, "SELECT version_num FROM alembic_version"
        ) == "0011_versioned_evaluation_engine"
        assert await _schema_fetchval(
            schema_connection,
            schema,
            "SELECT COUNT(*) FROM application_cases WHERE case_id = $1",
            case_id,
        ) == 1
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
async def test_identity_maker_checker_constraints_and_append_only_audit():
    schema = f"aegis_identity_{uuid.uuid4().hex}"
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

    schema_connection = await asyncpg.connect(PG_URL, statement_cache_size=0)
    maker_id = f"maker-{uuid.uuid4().hex}"
    checker_id = f"checker-{uuid.uuid4().hex}"
    case_id = f"case-{uuid.uuid4().hex}"
    request_id = str(uuid.uuid4())
    try:
        await asyncio.to_thread(run_upgrade, "head")
        for user_id in (maker_id, checker_id):
            await _schema_execute(
                schema_connection,
                schema,
                """
                INSERT INTO users (user_id, external_subject, email, display_name, role, mfa_enabled)
                VALUES ($1, $2, $3, $4, 'ADMIN', TRUE)
                """,
                user_id,
                user_id,
                f"{user_id}@example.test",
                user_id,
            )
        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO application_cases
                (case_id, applicant_id, created_by, created_at, updated_at, state)
            VALUES ($1, 'APP-MAKER', $2, now(), now(), 'DRAFT')
            """,
            case_id,
            maker_id,
        )
        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO maker_checker_requests
                (request_id, case_id, action_type, payload_json, status, maker_user_id,
                 maker_reason, created_at, expires_at)
            VALUES ($1, $2, 'INCOME_EVIDENCE_OVERRIDE', '{}'::jsonb, 'PENDING',
                    $3, 'reason', now(), now() + interval '1 day')
            """,
            request_id,
            case_id,
            maker_id,
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await _schema_execute(
                schema_connection,
                schema,
                """
                UPDATE maker_checker_requests
                SET status = 'APPROVED', checker_user_id = maker_user_id,
                    checker_reason = 'self approval', decided_at = now()
                WHERE request_id = $1
                """,
                request_id,
            )
        await _schema_execute(
            schema_connection,
            schema,
            """
            INSERT INTO security_audit_events
                (event_id, event_type, actor_user_id, actor_role, outcome, mfa_verified,
                 metadata_json, created_at)
            VALUES ($1, 'TEST', $2, 'ADMIN', 'SUCCEEDED', TRUE, '{}'::jsonb, now())
            """,
            str(uuid.uuid4()),
            maker_id,
        )
        with pytest.raises(asyncpg.PostgresError, match="append-only"):
            await _schema_execute(
                schema_connection,
                schema,
                "DELETE FROM security_audit_events WHERE event_type = 'TEST'",
            )

        await asyncio.to_thread(run_downgrade, "0002_verification_persistence")
        assert await _schema_fetchval(
            schema_connection, schema, "SELECT to_regclass('users')"
        ) is None
        assert await _schema_fetchval(
            schema_connection, schema, "SELECT to_regclass('verification_results')"
        ) == "verification_results"
        await asyncio.to_thread(run_upgrade, "head")
        assert await _schema_fetchval(
            schema_connection, schema, "SELECT version_num FROM alembic_version"
        ) == "0011_versioned_evaluation_engine"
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
