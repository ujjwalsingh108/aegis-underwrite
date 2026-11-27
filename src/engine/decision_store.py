"""
Decision ledger: persists every underwriting decision for retrieval and audit.

Two interchangeable backends share one async interface (``DecisionRepository``):

* ``PostgresDecisionStore`` - production. Used whenever ``DATABASE_URL`` is set. Safe for many
  concurrent Modal containers: each holds a small asyncpg pool, and schema creation is serialised
  with a Postgres advisory lock so simultaneous cold starts cannot race.
* ``SQLiteDecisionStore`` - local development and tests (zero infrastructure). Do NOT use it on
  Modal: the container filesystem is ephemeral, and sharing one SQLite file across containers via a
  Volume corrupts it (no cross-host file locking).

``create_decision_store()`` picks the backend from settings, so the API and engine never care which
one is in use.
"""

import asyncio
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from src.common.config import AppSettings, settings
from src.common.schemas import (
    CASE_RETENTION_DAYS,
    ApplicationCase,
    ApplicationCaseState,
    CaseDocument,
    CaseEvaluation,
    ConfirmedInputSnapshot,
    DecisionPage,
    DecisionRecord,
    DocumentExtractionStatus,
    IncomeOverride,
    StoredDocumentExtraction,
    UnderwriteRequest,
    UnderwritingDecision,
)
from src.engine.income_policy import (
    BusinessIncomeEvidence,
    IncomePolicyResult,
    SalaryIncomeEvidence,
)

if TYPE_CHECKING:
    import asyncpg


class DecisionRepository(Protocol):
    """The contract every ledger backend implements."""

    backend: str

    async def aopen(self) -> None: ...
    async def aclose(self) -> None: ...
    async def save(self, record: DecisionRecord) -> None: ...
    async def save_document_extraction(self, record: StoredDocumentExtraction) -> None: ...
    async def delete_document_extraction(self, document_id: str) -> bool: ...
    async def get_document_extraction(self, document_id: str) -> StoredDocumentExtraction | None: ...
    async def save_confirmed_document_decision(
        self,
        record: DecisionRecord,
        document_id: str,
        decided_by: str,
        *,
        allow_other_uploader: bool = False,
    ) -> None: ...
    async def list_expired_document_extractions(
        self, now: datetime
    ) -> list[StoredDocumentExtraction]: ...
    async def delete_expired_document_extraction(self, document_id: str, now: datetime) -> bool: ...
    async def create_application_case(self, case: ApplicationCase) -> None: ...
    async def get_application_case(self, case_id: str) -> ApplicationCase | None: ...
    async def link_case_document(
        self, case_id: str, document_id: str, *, allow_other_uploader: bool = False
    ) -> None: ...
    async def unlink_case_document(self, case_id: str, document_id: str) -> None: ...
    async def list_case_documents(self, case_id: str) -> list[CaseDocument]: ...
    async def confirm_application_case(
        self, case_id: str, application: UnderwriteRequest, confirmed_by: str, currency: Literal["INR"],
        *, income_evidence: SalaryIncomeEvidence | BusinessIncomeEvidence | None = None,
        income_result: IncomePolicyResult | None = None, income_override: IncomeOverride | None = None,
        expected_document_ids: list[str] | None = None,
        confirmed_by_role: Literal["ADMIN", "UNDERWRITER"] | None = None,
    ) -> ConfirmedInputSnapshot: ...
    async def get_case_snapshot(self, case_id: str) -> ConfirmedInputSnapshot | None: ...
    async def list_case_snapshots(self, case_id: str) -> list[ConfirmedInputSnapshot]: ...
    async def mark_case_evaluated(self, case_id: str) -> None: ...
    async def save_case_evaluation(self, case_id: str, evaluation: CaseEvaluation) -> None: ...
    async def get_case_evaluation(self, case_id: str) -> CaseEvaluation | None: ...
    async def reopen_application_case(self, case_id: str) -> None: ...
    async def finalize_application_case(
        self, case_id: str, decision: DecisionRecord, *, expected_evaluation_id: str | None = None
    ) -> None: ...
    async def delete_expired_case_snapshots(self, now: datetime) -> int: ...
    async def get(self, decision_id: str) -> DecisionRecord | None: ...
    async def list(
        self,
        limit: int = 50,
        offset: int = 0,
        application_id: str | None = None,
        decision: UnderwritingDecision | None = None,
    ) -> DecisionPage: ...
    async def aping(self) -> bool: ...


class DocumentExtractionNotFoundError(Exception):
    """The requested document extraction is not in the ledger."""


class DocumentExtractionForbiddenError(Exception):
    """The caller cannot use this document extraction."""


class DocumentExtractionNotConfirmableError(Exception):
    """The document is expired or has already been confirmed."""


class ApplicationCaseNotFoundError(Exception):
    """The application case does not exist."""


class ApplicationCaseStateError(Exception):
    """The requested case transition or evidence operation is not allowed."""


class ApplicationCaseEvidenceError(Exception):
    """The case does not have eligible, unexpired evidence or a current snapshot."""


def _validate_new_case(case: ApplicationCase) -> None:
    if (
        case.state != ApplicationCaseState.DRAFT
        or case.active_snapshot_id is not None
        or case.final_decision_id is not None
        or case.updated_at != case.created_at
    ):
        raise ApplicationCaseStateError("A new case must be an unmodified draft.")


def _validate_document_retention(document: StoredDocumentExtraction) -> None:
    if document.extracted_at.utcoffset() is None or document.expires_at.utcoffset() is None:
        raise ValueError("Document timestamps must include a timezone.")
    if document.expires_at > document.extracted_at + timedelta(days=CASE_RETENTION_DAYS):
        raise ValueError("Document and extraction retention must not exceed 90 days.")


def _utc_time(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Retention cutoff must include a timezone.")
    return value.astimezone(timezone.utc)


def _validate_case_document(
    case: ApplicationCase, document: StoredDocumentExtraction, now: datetime,
    allow_other_uploader: bool,
) -> None:
    if case.state not in {ApplicationCaseState.DRAFT, ApplicationCaseState.EVIDENCE_UPLOADED}:
        raise ApplicationCaseStateError("Reopen the case before changing its documents.")
    if not allow_other_uploader and document.uploaded_by != case.created_by:
        raise DocumentExtractionForbiddenError(document.document_id)
    if (
        document.extracted_at.utcoffset() is None
        or document.expires_at.utcoffset() is None
    ):
        raise ApplicationCaseEvidenceError("Document timestamps must include a timezone.")
    if (
        document.status != DocumentExtractionStatus.PENDING_CONFIRMATION
        or document.expires_at <= now
        or document.extracted_at > now
        or document.expires_at > document.extracted_at + timedelta(days=CASE_RETENTION_DAYS)
    ):
        raise ApplicationCaseEvidenceError("Document is expired, used, or exceeds 90-day retention.")


def create_decision_store(cfg: AppSettings | None = None) -> DecisionRepository:
    """Postgres when DATABASE_URL is configured, otherwise SQLite at DECISION_STORE_PATH."""
    cfg = cfg or settings
    if cfg.database_url is not None:
        return PostgresDecisionStore(
            cfg.database_url.get_secret_value(),
            min_size=cfg.db_pool_min_size,
            max_size=cfg.db_pool_max_size,
            command_timeout=cfg.db_command_timeout_seconds,
        )
    return SQLiteDecisionStore(cfg.decision_store_path)


# --------------------------------------------------------------------------------------
# PostgreSQL (production)
# --------------------------------------------------------------------------------------

_PG_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS decisions (
        decision_id    TEXT PRIMARY KEY,
        application_id TEXT        NOT NULL,
        decision       TEXT        NOT NULL,
        decided_at     TIMESTAMPTZ NOT NULL,
        decided_by     TEXT        NOT NULL,
        request_id     TEXT,
        record         JSONB       NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_decisions_decided_at ON decisions (decided_at DESC, decision_id DESC)",
    "CREATE INDEX IF NOT EXISTS ix_decisions_application ON decisions (application_id, decided_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_decisions_decision ON decisions (decision, decided_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS document_extractions (
        document_id  TEXT PRIMARY KEY,
        uploaded_by  TEXT        NOT NULL,
        filename     TEXT        NOT NULL,
        content_type TEXT        NOT NULL,
        object_key   TEXT        NOT NULL,
        extracted_at TIMESTAMPTZ NOT NULL,
        expires_at   TIMESTAMPTZ NOT NULL,
        candidates   JSONB       NOT NULL,
        status       TEXT        NOT NULL
            CHECK (status IN ('PENDING_CONFIRMATION', 'CONFIRMED')),
        decision_id  TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_document_extractions_expiry "
    "ON document_extractions (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS application_cases (
        case_id TEXT PRIMARY KEY,
        applicant_id TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        state TEXT NOT NULL CHECK (state IN
            ('DRAFT', 'EVIDENCE_UPLOADED', 'CONFIRMED', 'EVALUATED', 'FINALIZED')),
        active_snapshot_id TEXT,
        final_decision_id TEXT UNIQUE REFERENCES decisions(decision_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_documents (
        case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
        document_id TEXT NOT NULL UNIQUE REFERENCES document_extractions(document_id) ON DELETE CASCADE,
        linked_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (case_id, document_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_input_snapshots (
        snapshot_id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
        confirmed_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        snapshot JSONB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_case_input_snapshots_expiry ON case_input_snapshots (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS case_evaluations (
        snapshot_id TEXT PRIMARY KEY REFERENCES case_input_snapshots(snapshot_id) ON DELETE CASCADE,
        evaluation_id TEXT NOT NULL UNIQUE,
        evaluation JSONB NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_protected_rejections (
        case_id TEXT PRIMARY KEY REFERENCES application_cases(case_id) ON DELETE CASCADE
    )
    """,
)
# Arbitrary constant: serialises CREATE TABLE/INDEX when several containers start at once.
_SCHEMA_LOCK_ID = 7_301_204_117


class PostgresDecisionStore:
    backend = "postgres"

    def __init__(
        self, dsn: str, *, min_size: int = 1, max_size: int = 5, command_timeout: float = 10.0
    ):
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._command_timeout = command_timeout
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> "asyncpg.Pool":
        if self._pool is None:
            raise RuntimeError("PostgresDecisionStore is not open; call aopen() first.")
        return self._pool

    async def aopen(self) -> None:
        if self._pool is not None:
            return
        import asyncpg  # gateway-only dependency; keep it out of GPU/training imports

        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=self._min_size,
            max_size=self._max_size,
            command_timeout=self._command_timeout,
            # Required behind PgBouncer-style poolers in transaction mode (Neon, Supabase,
            # RDS Proxy), where server-side prepared statements do not survive between queries.
            statement_cache_size=0,
        )
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK_ID)
            for statement in _PG_SCHEMA:
                await conn.execute(statement)

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def save(self, record: DecisionRecord) -> None:
        await self.pool.execute(
            "INSERT INTO decisions (decision_id, application_id, decision, decided_at, decided_by,"
            " request_id, record) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)",
            record.decision_id,
            record.memo.application_id,
            record.memo.decision.value,
            record.decided_at,
            record.decided_by,
            record.request_id,
            record.model_dump_json(),
        )

    @staticmethod
    def _extraction_from_row(row: Any) -> StoredDocumentExtraction:
        return StoredDocumentExtraction(
            document_id=row["document_id"],
            uploaded_by=row["uploaded_by"],
            filename=row["filename"],
            content_type=row["content_type"],
            object_key=row["object_key"],
            extracted_at=row["extracted_at"],
            expires_at=row["expires_at"],
            candidates=json.loads(row["candidates_json"]),
            status=row["status"],
            decision_id=row["decision_id"],
        )

    async def save_document_extraction(self, record: StoredDocumentExtraction) -> None:
        _validate_document_retention(record)
        await self.pool.execute(
            "INSERT INTO document_extractions "
            "(document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
            "expires_at, candidates, status, decision_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10)",
            record.document_id,
            record.uploaded_by,
            record.filename,
            record.content_type,
            record.object_key,
            record.extracted_at,
            record.expires_at,
            record.candidates.model_dump_json(),
            record.status.value,
            record.decision_id,
        )

    async def delete_document_extraction(self, document_id: str) -> bool:
        result = await self.pool.execute(
            "DELETE FROM document_extractions WHERE document_id = $1", document_id
        )
        return result.endswith(" 1")

    async def get_document_extraction(self, document_id: str) -> StoredDocumentExtraction | None:
        row = await self.pool.fetchrow(
            "SELECT document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
            "expires_at, candidates::text AS candidates_json, status, decision_id "
            "FROM document_extractions WHERE document_id = $1",
            document_id,
        )
        return self._extraction_from_row(row) if row is not None else None

    async def save_confirmed_document_decision(
        self,
        record: DecisionRecord,
        document_id: str,
        decided_by: str,
        *,
        allow_other_uploader: bool = False,
    ) -> None:
        if record.source_document_id != document_id:
            raise ValueError("Decision source document does not match the confirmed extraction.")
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT uploaded_by, expires_at, status FROM document_extractions "
                "WHERE document_id = $1 FOR UPDATE",
                document_id,
            )
            if row is None:
                raise DocumentExtractionNotFoundError(document_id)
            if not allow_other_uploader and row["uploaded_by"] != decided_by:
                raise DocumentExtractionForbiddenError(document_id)
            if (
                row["status"] != DocumentExtractionStatus.PENDING_CONFIRMATION.value
                or row["expires_at"] <= datetime.now(timezone.utc)
            ):
                raise DocumentExtractionNotConfirmableError(document_id)
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM case_documents WHERE document_id = $1)", document_id
            ):
                raise DocumentExtractionNotConfirmableError(document_id)

            await conn.execute(
                "INSERT INTO decisions (decision_id, application_id, decision, decided_at, decided_by,"
                " request_id, record) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)",
                record.decision_id,
                record.memo.application_id,
                record.memo.decision.value,
                record.decided_at,
                record.decided_by,
                record.request_id,
                record.model_dump_json(),
            )
            await conn.execute(
                "UPDATE document_extractions SET status = $2, decision_id = $3 "
                "WHERE document_id = $1",
                document_id,
                DocumentExtractionStatus.CONFIRMED.value,
                record.decision_id,
            )

    async def list_expired_document_extractions(
        self, now: datetime
    ) -> list[StoredDocumentExtraction]:
        rows = await self.pool.fetch(
            "SELECT document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
            "expires_at, candidates::text AS candidates_json, status, decision_id "
            "FROM document_extractions WHERE expires_at <= $1",
            now,
        )
        return [self._extraction_from_row(row) for row in rows]

    async def delete_expired_document_extraction(self, document_id: str, now: datetime) -> bool:
        async with self.pool.acquire() as conn, conn.transaction():
            case_id = await conn.fetchval(
                "SELECT case_id FROM case_documents WHERE document_id = $1", document_id
            )
            if case_id is not None:
                await conn.fetchrow(
                    "SELECT case_id FROM application_cases WHERE case_id = $1 FOR UPDATE", case_id
                )
            result = await conn.execute(
                "DELETE FROM document_extractions WHERE document_id = $1 AND expires_at <= $2",
                document_id, now,
            )
            deleted = result.endswith(" 1")
            if deleted and case_id is not None:
                await conn.execute(
                    "UPDATE application_cases SET state = $2, updated_at = $3 "
                    "WHERE case_id = $1 AND state = $4 "
                    "AND NOT EXISTS (SELECT 1 FROM case_documents WHERE case_id = $1)",
                    case_id, ApplicationCaseState.DRAFT.value, datetime.now(timezone.utc),
                    ApplicationCaseState.EVIDENCE_UPLOADED.value,
                )
            return deleted

    @staticmethod
    def _case_from_row(row: Any) -> ApplicationCase:
        return ApplicationCase(**dict(row))

    async def create_application_case(self, case: ApplicationCase) -> None:
        _validate_new_case(case)
        await self.pool.execute(
            "INSERT INTO application_cases VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            case.case_id, case.applicant_id, case.created_by, case.created_at, case.updated_at,
            case.state.value, case.active_snapshot_id, case.final_decision_id,
        )

    async def get_application_case(self, case_id: str) -> ApplicationCase | None:
        row = await self.pool.fetchrow("SELECT * FROM application_cases WHERE case_id = $1", case_id)
        return self._case_from_row(row) if row else None

    async def _lock_case(self, conn: "asyncpg.Connection", case_id: str) -> ApplicationCase:
        row = await conn.fetchrow(
            "SELECT * FROM application_cases WHERE case_id = $1 FOR UPDATE", case_id
        )
        if row is None:
            raise ApplicationCaseNotFoundError(case_id)
        return self._case_from_row(row)

    async def _case_evidence(
        self, conn: "asyncpg.Connection", case_id: str, now: datetime, *, allow_empty: bool = False
    ) -> list[str]:
        rows = await conn.fetch(
            "SELECT d.document_id, d.expires_at, d.status FROM case_documents c "
            "JOIN document_extractions d ON d.document_id = c.document_id "
            "WHERE c.case_id = $1 ORDER BY d.document_id FOR UPDATE OF d",
            case_id,
        )
        now = max(now, datetime.now(timezone.utc))
        if (not rows and not allow_empty) or any(
            row["expires_at"] <= now
            or row["status"] != DocumentExtractionStatus.PENDING_CONFIRMATION.value
            for row in rows
        ):
            raise ApplicationCaseEvidenceError("Case evidence is missing, expired, or used.")
        return [row["document_id"] for row in rows]

    async def _current_snapshot(
        self, conn: "asyncpg.Connection", case: ApplicationCase, now: datetime
    ) -> ConfirmedInputSnapshot:
        raw = await conn.fetchval(
            "SELECT snapshot::text FROM case_input_snapshots "
            "WHERE case_id = $1 AND snapshot_id = $2 AND expires_at > $3",
            case.case_id, case.active_snapshot_id, now,
        )
        if raw is None:
            raise ApplicationCaseEvidenceError("Confirmed input snapshot is missing or expired.")
        snapshot = ConfirmedInputSnapshot.model_validate_json(raw)
        if snapshot.document_ids != await self._case_evidence(
            conn, case.case_id, now, allow_empty=snapshot.income_override is not None
        ):
            raise ApplicationCaseEvidenceError("Confirmed source documents have changed or expired.")
        if snapshot.expires_at <= datetime.now(timezone.utc):
            raise ApplicationCaseEvidenceError("Confirmed input snapshot is missing or expired.")
        return snapshot

    async def link_case_document(
        self, case_id: str, document_id: str, *, allow_other_uploader: bool = False
    ) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            row = await conn.fetchrow(
                "SELECT document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
                "expires_at, candidates::text AS candidates_json, status, decision_id "
                "FROM document_extractions WHERE document_id = $1 FOR UPDATE",
                document_id,
            )
            if row is None:
                raise DocumentExtractionNotFoundError(document_id)
            now = datetime.now(timezone.utc)
            _validate_case_document(case, self._extraction_from_row(row), now, allow_other_uploader)
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM case_documents WHERE document_id = $1)", document_id
            ):
                raise ApplicationCaseEvidenceError("Document is already linked to a case.")
            await conn.execute(
                "INSERT INTO case_documents (case_id, document_id, linked_at) VALUES ($1, $2, $3)",
                case_id, document_id, now,
            )
            await conn.execute(
                "UPDATE application_cases SET state = $2, updated_at = $3 WHERE case_id = $1",
                case_id, ApplicationCaseState.EVIDENCE_UPLOADED.value, now,
            )

    async def unlink_case_document(self, case_id: str, document_id: str) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if case.state not in {ApplicationCaseState.DRAFT, ApplicationCaseState.EVIDENCE_UPLOADED}:
                raise ApplicationCaseStateError("Reopen the case before changing its documents.")
            result = await conn.execute(
                "DELETE FROM case_documents WHERE case_id = $1 AND document_id = $2",
                case_id, document_id,
            )
            if not result.endswith(" 1"):
                raise DocumentExtractionNotFoundError(document_id)
            has_docs = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM case_documents WHERE case_id = $1)", case_id
            )
            await conn.execute(
                "UPDATE application_cases SET state = $2, updated_at = $3 WHERE case_id = $1",
                case_id,
                (ApplicationCaseState.EVIDENCE_UPLOADED if has_docs else ApplicationCaseState.DRAFT).value,
                datetime.now(timezone.utc),
            )

    async def list_case_documents(self, case_id: str) -> list[CaseDocument]:
        if await self.get_application_case(case_id) is None:
            raise ApplicationCaseNotFoundError(case_id)
        rows = await self.pool.fetch(
            "SELECT d.document_id, d.uploaded_by, d.filename, d.content_type, d.object_key, "
            "d.extracted_at, d.expires_at, d.candidates::text AS candidates_json, d.status, "
            "d.decision_id, c.linked_at FROM case_documents c "
            "JOIN document_extractions d ON d.document_id = c.document_id "
            "WHERE c.case_id = $1 AND d.expires_at > $2 ORDER BY d.document_id",
            case_id, datetime.now(timezone.utc),
        )
        return [
            CaseDocument(case_id=case_id, document=self._extraction_from_row(row), linked_at=row["linked_at"])
            for row in rows
        ]

    async def confirm_application_case(
        self, case_id: str, application: UnderwriteRequest, confirmed_by: str, currency: Literal["INR"],
        *, income_evidence: SalaryIncomeEvidence | BusinessIncomeEvidence | None = None,
        income_result: IncomePolicyResult | None = None, income_override: IncomeOverride | None = None,
        expected_document_ids: list[str] | None = None,
        confirmed_by_role: Literal["ADMIN", "UNDERWRITER"] | None = None,
    ) -> ConfirmedInputSnapshot:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if case.state != ApplicationCaseState.EVIDENCE_UPLOADED and not (
                case.state == ApplicationCaseState.DRAFT and income_override is not None
            ):
                raise ApplicationCaseStateError("Only a case with evidence can be confirmed.")
            if application.applicant_id != case.applicant_id:
                raise ApplicationCaseEvidenceError("Confirmed applicant does not match the case.")
            now = datetime.now(timezone.utc)
            document_ids = await self._case_evidence(
                conn, case_id, now, allow_empty=income_override is not None
            )
            if expected_document_ids is not None and document_ids != sorted(expected_document_ids):
                raise ApplicationCaseEvidenceError("Case documents changed during confirmation.")
            snapshot = ConfirmedInputSnapshot(
                snapshot_id=str(uuid.uuid4()), case_id=case_id, currency=currency,
                application=application, document_ids=document_ids, confirmed_by=confirmed_by,
                confirmed_at=now, expires_at=now + timedelta(days=CASE_RETENTION_DAYS),
                income_evidence=income_evidence, income_result=income_result,
                income_override=income_override, confirmed_by_role=confirmed_by_role,
            )
            await conn.execute(
                "INSERT INTO case_input_snapshots VALUES ($1, $2, $3, $4, $5::jsonb)",
                snapshot.snapshot_id, case_id, now, snapshot.expires_at, snapshot.model_dump_json(),
            )
            await conn.execute(
                "UPDATE application_cases SET state = $2, active_snapshot_id = $3, updated_at = $4 "
                "WHERE case_id = $1",
                case_id, ApplicationCaseState.CONFIRMED.value, snapshot.snapshot_id, now,
            )
            return snapshot

    async def get_case_snapshot(self, case_id: str) -> ConfirmedInputSnapshot | None:
        raw = await self.pool.fetchval(
            "SELECT s.snapshot::text FROM application_cases c "
            "JOIN case_input_snapshots s ON s.snapshot_id = c.active_snapshot_id AND s.case_id = c.case_id "
            "WHERE c.case_id = $1 AND s.expires_at > $2",
            case_id, datetime.now(timezone.utc),
        )
        return ConfirmedInputSnapshot.model_validate_json(raw) if raw is not None else None

    async def list_case_snapshots(self, case_id: str) -> list[ConfirmedInputSnapshot]:
        if await self.get_application_case(case_id) is None:
            raise ApplicationCaseNotFoundError(case_id)
        rows = await self.pool.fetch(
            "SELECT snapshot::text AS snapshot FROM case_input_snapshots "
            "WHERE case_id = $1 AND expires_at > $2 ORDER BY confirmed_at, snapshot_id",
            case_id, datetime.now(timezone.utc),
        )
        return [ConfirmedInputSnapshot.model_validate_json(row["snapshot"]) for row in rows]

    async def mark_case_evaluated(self, case_id: str) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if case.state != ApplicationCaseState.CONFIRMED:
                raise ApplicationCaseStateError("Only a confirmed case can be marked evaluated.")
            now = datetime.now(timezone.utc)
            await self._current_snapshot(conn, case, now)
            await conn.execute(
                "UPDATE application_cases SET state = $2, updated_at = $3 WHERE case_id = $1",
                case_id, ApplicationCaseState.EVALUATED.value, now,
            )

    async def save_case_evaluation(self, case_id: str, evaluation: CaseEvaluation) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if case.state != ApplicationCaseState.CONFIRMED:
                raise ApplicationCaseStateError("Only a confirmed case can be evaluated.")
            now = datetime.now(timezone.utc)
            snapshot = await self._current_snapshot(conn, case, now)
            if evaluation.snapshot_id != snapshot.snapshot_id:
                raise ApplicationCaseEvidenceError("Case inputs changed during evaluation.")
            await conn.execute(
                "INSERT INTO case_evaluations VALUES ($1, $2, $3::jsonb)",
                snapshot.snapshot_id, evaluation.evaluation_id, evaluation.model_dump_json(),
            )
            if evaluation.record.memo.decision == UnderwritingDecision.REJECT_FRAUD:
                await conn.execute(
                    "INSERT INTO case_protected_rejections (case_id) VALUES ($1) "
                    "ON CONFLICT (case_id) DO NOTHING", case_id,
                )
            await conn.execute(
                "UPDATE application_cases SET state = $2, updated_at = $3 WHERE case_id = $1",
                case_id, ApplicationCaseState.EVALUATED.value, now,
            )

    async def get_case_evaluation(self, case_id: str) -> CaseEvaluation | None:
        raw = await self.pool.fetchval(
            "SELECT e.evaluation::text FROM application_cases c "
            "JOIN case_input_snapshots s ON s.snapshot_id = c.active_snapshot_id "
            "JOIN case_evaluations e ON e.snapshot_id = s.snapshot_id "
            "WHERE c.case_id = $1 AND c.state = $2 AND s.expires_at > $3",
            case_id, ApplicationCaseState.EVALUATED.value, datetime.now(timezone.utc),
        )
        return CaseEvaluation.model_validate_json(raw) if raw else None

    async def reopen_application_case(self, case_id: str) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if case.state not in {ApplicationCaseState.CONFIRMED, ApplicationCaseState.EVALUATED}:
                raise ApplicationCaseStateError("Only an unfinalized confirmed case can be reopened.")
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM case_protected_rejections WHERE case_id = $1)", case_id
            ):
                raise ApplicationCaseStateError("A fraud or sanctions rejection cannot be reopened.")
            has_docs = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM case_documents WHERE case_id = $1)", case_id
            )
            await conn.execute(
                "UPDATE application_cases SET state = $2, active_snapshot_id = NULL, updated_at = $3 "
                "WHERE case_id = $1",
                case_id,
                (ApplicationCaseState.EVIDENCE_UPLOADED if has_docs else ApplicationCaseState.DRAFT).value,
                datetime.now(timezone.utc),
            )

    async def finalize_application_case(
        self, case_id: str, decision: DecisionRecord, *, expected_evaluation_id: str | None = None
    ) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if case.state != ApplicationCaseState.EVALUATED:
                raise ApplicationCaseStateError("Only an evaluated case can be finalized.")
            if decision.memo.application_id != case.applicant_id:
                raise ApplicationCaseEvidenceError("Decision applicant does not match the case.")
            now = datetime.now(timezone.utc)
            snapshot = await self._current_snapshot(conn, case, now)
            if expected_evaluation_id is not None and await conn.fetchval(
                "SELECT evaluation_id FROM case_evaluations WHERE snapshot_id = $1",
                snapshot.snapshot_id,
            ) != expected_evaluation_id:
                raise ApplicationCaseEvidenceError("Case evaluation changed during finalization.")
            if decision.source_document_id and decision.source_document_id not in snapshot.document_ids:
                raise ApplicationCaseEvidenceError("Decision source document is not linked to the case.")
            await conn.execute(
                "INSERT INTO decisions (decision_id, application_id, decision, decided_at, decided_by,"
                " request_id, record) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)",
                decision.decision_id, decision.memo.application_id, decision.memo.decision.value,
                decision.decided_at, decision.decided_by, decision.request_id, decision.model_dump_json(),
            )
            await conn.execute(
                "UPDATE document_extractions SET status = $2, decision_id = $3 "
                "WHERE document_id = ANY($1::text[])",
                snapshot.document_ids, DocumentExtractionStatus.CONFIRMED.value, decision.decision_id,
            )
            await conn.execute(
                "UPDATE application_cases SET state = $2, final_decision_id = $3, updated_at = $4 "
                "WHERE case_id = $1",
                case_id, ApplicationCaseState.FINALIZED.value, decision.decision_id, now,
            )

    async def delete_expired_case_snapshots(self, now: datetime) -> int:
        now = _utc_time(now)
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "UPDATE application_cases SET active_snapshot_id = NULL "
                "WHERE active_snapshot_id IN "
                "(SELECT snapshot_id FROM case_input_snapshots WHERE expires_at <= $1)", now,
            )
            result = await conn.execute("DELETE FROM case_input_snapshots WHERE expires_at <= $1", now)
            return int(result.split()[-1])

    async def get(self, decision_id: str) -> DecisionRecord | None:
        raw = await self.pool.fetchval(
            "SELECT record::text FROM decisions WHERE decision_id = $1", decision_id
        )
        return DecisionRecord.model_validate_json(raw) if raw is not None else None

    async def list(
        self,
        limit: int = 50,
        offset: int = 0,
        application_id: str | None = None,
        decision: UnderwritingDecision | None = None,
    ) -> DecisionPage:
        where: list[str] = []
        params: list[Any] = []
        if application_id:
            params.append(application_id)
            where.append(f"application_id = ${len(params)}")
        if decision:
            params.append(decision.value)
            where.append(f"decision = ${len(params)}")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        n = len(params)

        async with self.pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT COUNT(*) FROM decisions {clause}", *params)
            rows = await conn.fetch(
                f"SELECT record::text AS record FROM decisions {clause} "
                f"ORDER BY decided_at DESC, decision_id DESC LIMIT ${n + 1} OFFSET ${n + 2}",
                *params,
                limit,
                offset,
            )
        return DecisionPage(
            items=[DecisionRecord.model_validate_json(r["record"]) for r in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def aping(self) -> bool:
        await self.pool.fetchval("SELECT 1")
        return True


# --------------------------------------------------------------------------------------
# SQLite (local development and tests)
# --------------------------------------------------------------------------------------

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    decision_id    TEXT PRIMARY KEY,
    application_id TEXT NOT NULL,
    decision       TEXT NOT NULL,
    decided_at     TEXT NOT NULL,
    decided_by     TEXT NOT NULL,
    request_id     TEXT,
    record_json    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_decisions_application ON decisions (application_id, decided_at);
CREATE INDEX IF NOT EXISTS ix_decisions_decided_at ON decisions (decided_at);
CREATE TABLE IF NOT EXISTS document_extractions (
    document_id  TEXT PRIMARY KEY,
    uploaded_by  TEXT NOT NULL,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,
    object_key   TEXT NOT NULL,
    extracted_at TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    candidates   TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('PENDING_CONFIRMATION', 'CONFIRMED')),
    decision_id  TEXT
);
CREATE INDEX IF NOT EXISTS ix_document_extractions_expiry ON document_extractions (expires_at);
CREATE TABLE IF NOT EXISTS application_cases (
    case_id TEXT PRIMARY KEY,
    applicant_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN
        ('DRAFT', 'EVIDENCE_UPLOADED', 'CONFIRMED', 'EVALUATED', 'FINALIZED')),
    active_snapshot_id TEXT,
    final_decision_id TEXT UNIQUE REFERENCES decisions(decision_id)
);
CREATE TABLE IF NOT EXISTS case_documents (
    case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
    document_id TEXT NOT NULL UNIQUE REFERENCES document_extractions(document_id) ON DELETE CASCADE,
    linked_at TEXT NOT NULL,
    PRIMARY KEY (case_id, document_id)
);
CREATE TABLE IF NOT EXISTS case_input_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
    confirmed_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    snapshot TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_case_input_snapshots_expiry ON case_input_snapshots (expires_at);
CREATE TABLE IF NOT EXISTS case_evaluations (
    snapshot_id TEXT PRIMARY KEY REFERENCES case_input_snapshots(snapshot_id) ON DELETE CASCADE,
    evaluation_id TEXT NOT NULL UNIQUE,
    evaluation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS case_protected_rejections (
    case_id TEXT PRIMARY KEY REFERENCES application_cases(case_id) ON DELETE CASCADE
);
"""


class SQLiteDecisionStore:
    """Single-process ledger. Calls run in a worker thread so the event loop never blocks."""

    backend = "sqlite"

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # -- lifecycle -----------------------------------------------------------------------
    def open(self) -> None:
        if self._conn is not None:
            return
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(_SQLITE_SCHEMA)
        self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    # -- sync operations -----------------------------------------------------------------
    def _save(self, record: DecisionRecord) -> None:
        with self._lock, self.conn:  # one transaction per decision
            self.conn.execute(
                "INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.decision_id,
                    record.memo.application_id,
                    record.memo.decision.value,
                    record.decided_at.isoformat(),
                    record.decided_by,
                    record.request_id,
                    record.model_dump_json(),
                ),
            )

    @staticmethod
    def _extraction_from_row(row: tuple[Any, ...]) -> StoredDocumentExtraction:
        return StoredDocumentExtraction(
            document_id=row[0],
            uploaded_by=row[1],
            filename=row[2],
            content_type=row[3],
            object_key=row[4],
            extracted_at=row[5],
            expires_at=row[6],
            candidates=json.loads(row[7]),
            status=row[8],
            decision_id=row[9],
        )

    def _save_document_extraction(self, record: StoredDocumentExtraction) -> None:
        _validate_document_retention(record)
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO document_extractions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.document_id,
                    record.uploaded_by,
                    record.filename,
                    record.content_type,
                    record.object_key,
                    record.extracted_at.isoformat(),
                    record.expires_at.isoformat(),
                    record.candidates.model_dump_json(),
                    record.status.value,
                    record.decision_id,
                ),
            )

    def _delete_document_extraction(self, document_id: str) -> bool:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "DELETE FROM document_extractions WHERE document_id = ?", (document_id,)
            )
            return cursor.rowcount == 1

    def _get_document_extraction(self, document_id: str) -> StoredDocumentExtraction | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
                "expires_at, candidates, status, decision_id FROM document_extractions "
                "WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        return self._extraction_from_row(row) if row else None

    def _save_confirmed_document_decision(
        self,
        record: DecisionRecord,
        document_id: str,
        decided_by: str,
        allow_other_uploader: bool,
    ) -> None:
        if record.source_document_id != document_id:
            raise ValueError("Decision source document does not match the confirmed extraction.")
        with self._lock, self.conn:
            row = self.conn.execute(
                "SELECT uploaded_by, expires_at, status FROM document_extractions "
                "WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            if row is None:
                raise DocumentExtractionNotFoundError(document_id)
            if not allow_other_uploader and row[0] != decided_by:
                raise DocumentExtractionForbiddenError(document_id)
            if (
                row[2] != DocumentExtractionStatus.PENDING_CONFIRMATION.value
                or datetime.fromisoformat(row[1]) <= datetime.now(timezone.utc)
            ):
                raise DocumentExtractionNotConfirmableError(document_id)
            if self.conn.execute(
                "SELECT 1 FROM case_documents WHERE document_id = ?", (document_id,)
            ).fetchone():
                raise DocumentExtractionNotConfirmableError(document_id)
            self.conn.execute(
                "INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.decision_id,
                    record.memo.application_id,
                    record.memo.decision.value,
                    record.decided_at.isoformat(),
                    record.decided_by,
                    record.request_id,
                    record.model_dump_json(),
                ),
            )
            self.conn.execute(
                "UPDATE document_extractions SET status = ?, decision_id = ? WHERE document_id = ?",
                (
                    DocumentExtractionStatus.CONFIRMED.value,
                    record.decision_id,
                    document_id,
                ),
            )

    def _list_expired_document_extractions(self, now: datetime) -> list[StoredDocumentExtraction]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
                "expires_at, candidates, status, decision_id FROM document_extractions "
                "WHERE expires_at <= ?",
                (now.isoformat(),),
            ).fetchall()
        return [self._extraction_from_row(row) for row in rows]

    def _delete_expired_document_extraction(self, document_id: str, now: datetime) -> bool:
        with self._lock, self.conn:
            row = self.conn.execute(
                "SELECT case_id FROM case_documents WHERE document_id = ?", (document_id,)
            ).fetchone()
            cursor = self.conn.execute(
                "DELETE FROM document_extractions WHERE document_id = ? AND expires_at <= ?",
                (document_id, now.isoformat()),
            )
            deleted = cursor.rowcount == 1
            if deleted and row is not None:
                self.conn.execute(
                    "UPDATE application_cases SET state = ?, updated_at = ? "
                    "WHERE case_id = ? AND state = ? "
                    "AND NOT EXISTS (SELECT 1 FROM case_documents WHERE case_id = ?)",
                    (ApplicationCaseState.DRAFT.value, datetime.now(timezone.utc).isoformat(),
                     row[0], ApplicationCaseState.EVIDENCE_UPLOADED.value, row[0]),
                )
            return deleted

    @staticmethod
    def _case_from_row(row: tuple[Any, ...]) -> ApplicationCase:
        return ApplicationCase(
            case_id=row[0], applicant_id=row[1], created_by=row[2], created_at=row[3],
            updated_at=row[4], state=row[5], active_snapshot_id=row[6], final_decision_id=row[7],
        )

    def _case_locked(self, case_id: str) -> ApplicationCase:
        row = self.conn.execute(
            "SELECT case_id, applicant_id, created_by, created_at, updated_at, state, "
            "active_snapshot_id, final_decision_id FROM application_cases WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        if row is None:
            raise ApplicationCaseNotFoundError(case_id)
        return self._case_from_row(row)

    def _case_evidence_locked(
        self, case_id: str, now: datetime, *, allow_empty: bool = False
    ) -> list[str]:
        rows = self.conn.execute(
            "SELECT d.document_id, d.expires_at, d.status FROM case_documents c "
            "JOIN document_extractions d ON d.document_id = c.document_id "
            "WHERE c.case_id = ? ORDER BY d.document_id",
            (case_id,),
        ).fetchall()
        now = max(now, datetime.now(timezone.utc))
        if (not rows and not allow_empty) or any(
            datetime.fromisoformat(row[1]) <= now
            or row[2] != DocumentExtractionStatus.PENDING_CONFIRMATION.value
            for row in rows
        ):
            raise ApplicationCaseEvidenceError("Case evidence is missing, expired, or used.")
        return [row[0] for row in rows]

    def _current_snapshot_locked(self, case: ApplicationCase, now: datetime) -> ConfirmedInputSnapshot:
        row = self.conn.execute(
            "SELECT snapshot FROM case_input_snapshots "
            "WHERE case_id = ? AND snapshot_id = ? AND expires_at > ?",
            (case.case_id, case.active_snapshot_id, now.isoformat()),
        ).fetchone()
        if row is None:
            raise ApplicationCaseEvidenceError("Confirmed input snapshot is missing or expired.")
        snapshot = ConfirmedInputSnapshot.model_validate_json(row[0])
        if snapshot.document_ids != self._case_evidence_locked(
            case.case_id, now, allow_empty=snapshot.income_override is not None
        ):
            raise ApplicationCaseEvidenceError("Confirmed source documents have changed or expired.")
        if snapshot.expires_at <= datetime.now(timezone.utc):
            raise ApplicationCaseEvidenceError("Confirmed input snapshot is missing or expired.")
        return snapshot

    def _create_application_case(self, case: ApplicationCase) -> None:
        _validate_new_case(case)
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO application_cases VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    case.case_id, case.applicant_id, case.created_by, case.created_at.isoformat(),
                    case.updated_at.isoformat(), case.state.value, case.active_snapshot_id,
                    case.final_decision_id,
                ),
            )

    def _get_application_case(self, case_id: str) -> ApplicationCase | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT case_id, applicant_id, created_by, created_at, updated_at, state, "
                "active_snapshot_id, final_decision_id FROM application_cases WHERE case_id = ?",
                (case_id,),
            ).fetchone()
            return self._case_from_row(row) if row else None

    def _link_case_document(self, case_id: str, document_id: str, allow_other_uploader: bool) -> None:
        with self._lock, self.conn:
            case = self._case_locked(case_id)
            row = self.conn.execute(
                "SELECT document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
                "expires_at, candidates, status, decision_id FROM document_extractions "
                "WHERE document_id = ?", (document_id,),
            ).fetchone()
            if row is None:
                raise DocumentExtractionNotFoundError(document_id)
            now = datetime.now(timezone.utc)
            _validate_case_document(case, self._extraction_from_row(row), now, allow_other_uploader)
            if self.conn.execute(
                "SELECT 1 FROM case_documents WHERE document_id = ?", (document_id,)
            ).fetchone():
                raise ApplicationCaseEvidenceError("Document is already linked to a case.")
            self.conn.execute(
                "INSERT INTO case_documents (case_id, document_id, linked_at) VALUES (?, ?, ?)",
                (case_id, document_id, now.isoformat()),
            )
            self.conn.execute(
                "UPDATE application_cases SET state = ?, updated_at = ? WHERE case_id = ?",
                (ApplicationCaseState.EVIDENCE_UPLOADED.value, now.isoformat(), case_id),
            )

    def _unlink_case_document(self, case_id: str, document_id: str) -> None:
        with self._lock, self.conn:
            case = self._case_locked(case_id)
            if case.state not in {ApplicationCaseState.DRAFT, ApplicationCaseState.EVIDENCE_UPLOADED}:
                raise ApplicationCaseStateError("Reopen the case before changing its documents.")
            cursor = self.conn.execute(
                "DELETE FROM case_documents WHERE case_id = ? AND document_id = ?", (case_id, document_id)
            )
            if cursor.rowcount != 1:
                raise DocumentExtractionNotFoundError(document_id)
            has_docs = self.conn.execute(
                "SELECT 1 FROM case_documents WHERE case_id = ? LIMIT 1", (case_id,)
            ).fetchone()
            self.conn.execute(
                "UPDATE application_cases SET state = ?, updated_at = ? WHERE case_id = ?",
                (
                    (ApplicationCaseState.EVIDENCE_UPLOADED if has_docs else ApplicationCaseState.DRAFT).value,
                    datetime.now(timezone.utc).isoformat(), case_id,
                ),
            )

    def _list_case_documents(self, case_id: str) -> list[CaseDocument]:
        with self._lock:
            self._case_locked(case_id)
            rows = self.conn.execute(
                "SELECT d.document_id, d.uploaded_by, d.filename, d.content_type, d.object_key, "
                "d.extracted_at, d.expires_at, d.candidates, d.status, d.decision_id, c.linked_at "
                "FROM case_documents c JOIN document_extractions d ON d.document_id = c.document_id "
                "WHERE c.case_id = ? ORDER BY d.document_id", (case_id,),
            ).fetchall()
            now = datetime.now(timezone.utc)
            return [
                CaseDocument(case_id=case_id, document=self._extraction_from_row(row), linked_at=row[10])
                for row in rows if datetime.fromisoformat(row[6]) > now
            ]

    def _confirm_application_case(
        self, case_id: str, application: UnderwriteRequest, confirmed_by: str, currency: Literal["INR"],
        income_evidence: SalaryIncomeEvidence | BusinessIncomeEvidence | None,
        income_result: IncomePolicyResult | None, income_override: IncomeOverride | None,
        expected_document_ids: list[str] | None, confirmed_by_role: Literal["ADMIN", "UNDERWRITER"] | None,
    ) -> ConfirmedInputSnapshot:
        with self._lock, self.conn:
            case = self._case_locked(case_id)
            if case.state != ApplicationCaseState.EVIDENCE_UPLOADED and not (
                case.state == ApplicationCaseState.DRAFT and income_override is not None
            ):
                raise ApplicationCaseStateError("Only a case with evidence can be confirmed.")
            if application.applicant_id != case.applicant_id:
                raise ApplicationCaseEvidenceError("Confirmed applicant does not match the case.")
            now = datetime.now(timezone.utc)
            document_ids = self._case_evidence_locked(
                case_id, now, allow_empty=income_override is not None
            )
            if expected_document_ids is not None and document_ids != sorted(expected_document_ids):
                raise ApplicationCaseEvidenceError("Case documents changed during confirmation.")
            snapshot = ConfirmedInputSnapshot(
                snapshot_id=str(uuid.uuid4()), case_id=case_id, currency=currency,
                application=application, document_ids=document_ids, confirmed_by=confirmed_by,
                confirmed_at=now, expires_at=now + timedelta(days=CASE_RETENTION_DAYS),
                income_evidence=income_evidence, income_result=income_result,
                income_override=income_override, confirmed_by_role=confirmed_by_role,
            )
            self.conn.execute(
                "INSERT INTO case_input_snapshots VALUES (?, ?, ?, ?, ?)",
                (snapshot.snapshot_id, case_id, now.isoformat(), snapshot.expires_at.isoformat(),
                 snapshot.model_dump_json()),
            )
            self.conn.execute(
                "UPDATE application_cases SET state = ?, active_snapshot_id = ?, updated_at = ? "
                "WHERE case_id = ?",
                (ApplicationCaseState.CONFIRMED.value, snapshot.snapshot_id, now.isoformat(), case_id),
            )
            return snapshot

    def _get_case_snapshot(self, case_id: str) -> ConfirmedInputSnapshot | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT s.snapshot FROM application_cases c "
                "JOIN case_input_snapshots s ON s.snapshot_id = c.active_snapshot_id AND s.case_id = c.case_id "
                "WHERE c.case_id = ? AND s.expires_at > ?",
                (case_id, datetime.now(timezone.utc).isoformat()),
            ).fetchone()
            return ConfirmedInputSnapshot.model_validate_json(row[0]) if row else None

    def _list_case_snapshots(self, case_id: str) -> list[ConfirmedInputSnapshot]:
        with self._lock:
            self._case_locked(case_id)
            rows = self.conn.execute(
                "SELECT snapshot FROM case_input_snapshots "
                "WHERE case_id = ? AND expires_at > ? ORDER BY confirmed_at, snapshot_id",
                (case_id, datetime.now(timezone.utc).isoformat()),
            ).fetchall()
            return [ConfirmedInputSnapshot.model_validate_json(row[0]) for row in rows]

    def _mark_case_evaluated(self, case_id: str) -> None:
        with self._lock, self.conn:
            case = self._case_locked(case_id)
            if case.state != ApplicationCaseState.CONFIRMED:
                raise ApplicationCaseStateError("Only a confirmed case can be marked evaluated.")
            now = datetime.now(timezone.utc)
            self._current_snapshot_locked(case, now)
            self.conn.execute(
                "UPDATE application_cases SET state = ?, updated_at = ? WHERE case_id = ?",
                (ApplicationCaseState.EVALUATED.value, now.isoformat(), case_id),
            )

    def _save_case_evaluation(self, case_id: str, evaluation: CaseEvaluation) -> None:
        with self._lock, self.conn:
            case = self._case_locked(case_id)
            if case.state != ApplicationCaseState.CONFIRMED:
                raise ApplicationCaseStateError("Only a confirmed case can be evaluated.")
            now = datetime.now(timezone.utc)
            snapshot = self._current_snapshot_locked(case, now)
            if evaluation.snapshot_id != snapshot.snapshot_id:
                raise ApplicationCaseEvidenceError("Case inputs changed during evaluation.")
            self.conn.execute(
                "INSERT INTO case_evaluations VALUES (?, ?, ?)",
                (snapshot.snapshot_id, evaluation.evaluation_id, evaluation.model_dump_json()),
            )
            if evaluation.record.memo.decision == UnderwritingDecision.REJECT_FRAUD:
                self.conn.execute(
                    "INSERT OR IGNORE INTO case_protected_rejections (case_id) VALUES (?)", (case_id,)
                )
            self.conn.execute(
                "UPDATE application_cases SET state = ?, updated_at = ? WHERE case_id = ?",
                (ApplicationCaseState.EVALUATED.value, now.isoformat(), case_id),
            )

    def _get_case_evaluation(self, case_id: str) -> CaseEvaluation | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT e.evaluation FROM application_cases c "
                "JOIN case_input_snapshots s ON s.snapshot_id = c.active_snapshot_id "
                "JOIN case_evaluations e ON e.snapshot_id = s.snapshot_id "
                "WHERE c.case_id = ? AND c.state = ? AND s.expires_at > ?",
                (case_id, ApplicationCaseState.EVALUATED.value, datetime.now(timezone.utc).isoformat()),
            ).fetchone()
            return CaseEvaluation.model_validate_json(row[0]) if row else None

    def _reopen_application_case(self, case_id: str) -> None:
        with self._lock, self.conn:
            case = self._case_locked(case_id)
            if case.state not in {ApplicationCaseState.CONFIRMED, ApplicationCaseState.EVALUATED}:
                raise ApplicationCaseStateError("Only an unfinalized confirmed case can be reopened.")
            if self.conn.execute(
                "SELECT 1 FROM case_protected_rejections WHERE case_id = ?", (case_id,)
            ).fetchone():
                raise ApplicationCaseStateError("A fraud or sanctions rejection cannot be reopened.")
            has_docs = self.conn.execute(
                "SELECT 1 FROM case_documents WHERE case_id = ? LIMIT 1", (case_id,)
            ).fetchone()
            self.conn.execute(
                "UPDATE application_cases SET state = ?, active_snapshot_id = NULL, updated_at = ? "
                "WHERE case_id = ?",
                (
                    (ApplicationCaseState.EVIDENCE_UPLOADED if has_docs else ApplicationCaseState.DRAFT).value,
                    datetime.now(timezone.utc).isoformat(), case_id,
                ),
            )

    def _finalize_application_case(
        self, case_id: str, decision: DecisionRecord, expected_evaluation_id: str | None
    ) -> None:
        with self._lock, self.conn:
            case = self._case_locked(case_id)
            if case.state != ApplicationCaseState.EVALUATED:
                raise ApplicationCaseStateError("Only an evaluated case can be finalized.")
            if decision.memo.application_id != case.applicant_id:
                raise ApplicationCaseEvidenceError("Decision applicant does not match the case.")
            now = datetime.now(timezone.utc)
            snapshot = self._current_snapshot_locked(case, now)
            if expected_evaluation_id is not None:
                row = self.conn.execute(
                    "SELECT evaluation_id FROM case_evaluations WHERE snapshot_id = ?",
                    (snapshot.snapshot_id,),
                ).fetchone()
                if row is None or row[0] != expected_evaluation_id:
                    raise ApplicationCaseEvidenceError("Case evaluation changed during finalization.")
            if decision.source_document_id and decision.source_document_id not in snapshot.document_ids:
                raise ApplicationCaseEvidenceError("Decision source document is not linked to the case.")
            self.conn.execute(
                "INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (decision.decision_id, decision.memo.application_id, decision.memo.decision.value,
                 decision.decided_at.isoformat(), decision.decided_by, decision.request_id,
                 decision.model_dump_json()),
            )
            self.conn.executemany(
                "UPDATE document_extractions SET status = ?, decision_id = ? WHERE document_id = ?",
                [(DocumentExtractionStatus.CONFIRMED.value, decision.decision_id, doc_id)
                 for doc_id in snapshot.document_ids],
            )
            self.conn.execute(
                "UPDATE application_cases SET state = ?, final_decision_id = ?, updated_at = ? "
                "WHERE case_id = ?",
                (ApplicationCaseState.FINALIZED.value, decision.decision_id, now.isoformat(), case_id),
            )

    def _delete_expired_case_snapshots(self, now: datetime) -> int:
        now = _utc_time(now)
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE application_cases SET active_snapshot_id = NULL "
                "WHERE active_snapshot_id IN "
                "(SELECT snapshot_id FROM case_input_snapshots WHERE expires_at <= ?)", (now.isoformat(),),
            )
            cursor = self.conn.execute(
                "DELETE FROM case_input_snapshots WHERE expires_at <= ?", (now.isoformat(),)
            )
            return cursor.rowcount

    def _get(self, decision_id: str) -> DecisionRecord | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT record_json FROM decisions WHERE decision_id = ?", (decision_id,)
            ).fetchone()
        return DecisionRecord.model_validate_json(row[0]) if row else None

    def _list(
        self,
        limit: int,
        offset: int,
        application_id: str | None,
        decision: UnderwritingDecision | None,
    ) -> DecisionPage:
        where, params = [], []
        if application_id:
            where.append("application_id = ?")
            params.append(application_id)
        if decision:
            where.append("decision = ?")
            params.append(decision.value)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._lock:
            total = self.conn.execute(
                f"SELECT COUNT(*) FROM decisions {clause}", params
            ).fetchone()[0]
            rows = self.conn.execute(
                f"SELECT record_json FROM decisions {clause} "
                "ORDER BY decided_at DESC, decision_id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return DecisionPage(
            items=[DecisionRecord.model_validate_json(r[0]) for r in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    def ping(self) -> bool:
        with self._lock:
            self.conn.execute("SELECT 1").fetchone()
        return True

    # -- async facade --------------------------------------------------------------------
    async def aopen(self) -> None:
        await asyncio.to_thread(self.open)

    async def aclose(self) -> None:
        await asyncio.to_thread(self.close)

    async def save(self, record: DecisionRecord) -> None:
        await asyncio.to_thread(self._save, record)

    async def save_document_extraction(self, record: StoredDocumentExtraction) -> None:
        await asyncio.to_thread(self._save_document_extraction, record)

    async def delete_document_extraction(self, document_id: str) -> bool:
        return await asyncio.to_thread(self._delete_document_extraction, document_id)

    async def get_document_extraction(self, document_id: str) -> StoredDocumentExtraction | None:
        return await asyncio.to_thread(self._get_document_extraction, document_id)

    async def save_confirmed_document_decision(
        self,
        record: DecisionRecord,
        document_id: str,
        decided_by: str,
        *,
        allow_other_uploader: bool = False,
    ) -> None:
        await asyncio.to_thread(
            self._save_confirmed_document_decision,
            record,
            document_id,
            decided_by,
            allow_other_uploader,
        )

    async def list_expired_document_extractions(
        self, now: datetime
    ) -> list[StoredDocumentExtraction]:
        return await asyncio.to_thread(self._list_expired_document_extractions, now)

    async def delete_expired_document_extraction(self, document_id: str, now: datetime) -> bool:
        return await asyncio.to_thread(self._delete_expired_document_extraction, document_id, now)

    async def create_application_case(self, case: ApplicationCase) -> None:
        await asyncio.to_thread(self._create_application_case, case)

    async def get_application_case(self, case_id: str) -> ApplicationCase | None:
        return await asyncio.to_thread(self._get_application_case, case_id)

    async def link_case_document(
        self, case_id: str, document_id: str, *, allow_other_uploader: bool = False
    ) -> None:
        await asyncio.to_thread(self._link_case_document, case_id, document_id, allow_other_uploader)

    async def unlink_case_document(self, case_id: str, document_id: str) -> None:
        await asyncio.to_thread(self._unlink_case_document, case_id, document_id)

    async def list_case_documents(self, case_id: str) -> list[CaseDocument]:
        return await asyncio.to_thread(self._list_case_documents, case_id)

    async def confirm_application_case(
        self, case_id: str, application: UnderwriteRequest, confirmed_by: str, currency: Literal["INR"],
        *, income_evidence: SalaryIncomeEvidence | BusinessIncomeEvidence | None = None,
        income_result: IncomePolicyResult | None = None, income_override: IncomeOverride | None = None,
        expected_document_ids: list[str] | None = None,
        confirmed_by_role: Literal["ADMIN", "UNDERWRITER"] | None = None,
    ) -> ConfirmedInputSnapshot:
        return await asyncio.to_thread(
            self._confirm_application_case, case_id, application, confirmed_by, currency,
            income_evidence, income_result, income_override, expected_document_ids, confirmed_by_role,
        )

    async def get_case_snapshot(self, case_id: str) -> ConfirmedInputSnapshot | None:
        return await asyncio.to_thread(self._get_case_snapshot, case_id)

    async def list_case_snapshots(self, case_id: str) -> list[ConfirmedInputSnapshot]:
        return await asyncio.to_thread(self._list_case_snapshots, case_id)

    async def mark_case_evaluated(self, case_id: str) -> None:
        await asyncio.to_thread(self._mark_case_evaluated, case_id)

    async def save_case_evaluation(self, case_id: str, evaluation: CaseEvaluation) -> None:
        await asyncio.to_thread(self._save_case_evaluation, case_id, evaluation)

    async def get_case_evaluation(self, case_id: str) -> CaseEvaluation | None:
        return await asyncio.to_thread(self._get_case_evaluation, case_id)

    async def reopen_application_case(self, case_id: str) -> None:
        await asyncio.to_thread(self._reopen_application_case, case_id)

    async def finalize_application_case(
        self, case_id: str, decision: DecisionRecord, *, expected_evaluation_id: str | None = None
    ) -> None:
        await asyncio.to_thread(self._finalize_application_case, case_id, decision, expected_evaluation_id)

    async def delete_expired_case_snapshots(self, now: datetime) -> int:
        return await asyncio.to_thread(self._delete_expired_case_snapshots, now)

    async def get(self, decision_id: str) -> DecisionRecord | None:
        return await asyncio.to_thread(self._get, decision_id)

    async def list(
        self,
        limit: int = 50,
        offset: int = 0,
        application_id: str | None = None,
        decision: UnderwritingDecision | None = None,
    ) -> DecisionPage:
        return await asyncio.to_thread(self._list, limit, offset, application_id, decision)

    async def aping(self) -> bool:
        return await asyncio.to_thread(self.ping)
