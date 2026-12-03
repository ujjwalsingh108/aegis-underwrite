"""
Decision ledger: persists every underwriting decision for retrieval and audit.

PostgreSQL (Neon) is the only backend. ``PostgresDecisionStore`` verifies the Alembic schema
revision on startup; schema changes are applied separately before application deployment.

``DecisionRepository`` is the interface the API and engine depend on, so they never touch asyncpg
directly. ``create_decision_store()`` builds the store from ``DATABASE_URL``.
"""

import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal, Protocol

from src.common.config import AppSettings, settings
from src.common.identity_schemas import (
    AuditActorRole,
    IdentityRecord,
    MakerCheckerAction,
    MakerCheckerRequest,
    MakerCheckerStatus,
    SecurityAuditEvent,
    UserRole,
)
from src.common.logger import correlation_id_ctx, request_id_ctx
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
    DocumentFieldCorrection,
    DocumentScanStatus,
    EvidenceReconciliation,
    ExtractedTableArtifact,
    FinalizationDisposition,
    IncomeOverride,
    ReviewEvidenceRef,
    ReviewItemType,
    ReviewPriority,
    ReviewQueueItem,
    ReviewQueueStatus,
    ReviewResolutionDisposition,
    StoredDocumentExtraction,
    StoredExtractedTable,
    UnderwriteRequest,
    UnderwritingDecision,
)
from src.common.telemetry import metrics_registry
from src.common.verification_schemas import (
    VerificationHistoryEntry,
    VerificationRequest,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
    is_valid_status_transition,
)
from src.engine.fraud_assessment import FraudSignal
from src.engine.income_policy import (
    BusinessIncomeEvidence,
    IncomePolicyResult,
    SalaryIncomeEvidence,
)
from src.engine.outbox import OUTBOX_PAYLOAD_KEYS, OutboxEvent, OutboxStatus
from src.engine.policy_registry import ACTIVE_POLICY
from src.engine.review_queue import build_review_queue_item, reviewer_satisfies_four_eyes
from src.engine.verification_policy import VerificationAssessmentStatus, VerificationPolicyService

if TYPE_CHECKING:
    import asyncpg


class DecisionRepository(Protocol):
    """The contract every ledger backend implements."""

    backend: str

    async def aopen(self) -> None: ...
    async def aclose(self) -> None: ...
    async def save(self, record: DecisionRecord) -> None: ...
    async def save_document_extraction(self, record: StoredDocumentExtraction) -> None: ...
    async def update_document_extraction(self, record: StoredDocumentExtraction) -> None: ...
    async def delete_document_extraction(self, document_id: str) -> bool: ...
    async def get_document_extraction(self, document_id: str) -> StoredDocumentExtraction | None: ...
    async def save_document_extracted_tables(
        self, document_id: str, tables: list[ExtractedTableArtifact]
    ) -> None: ...
    async def list_document_extracted_tables(
        self, document_id: str
    ) -> list[StoredExtractedTable]: ...
    async def create_document_field_correction(
        self, correction: DocumentFieldCorrection, event: SecurityAuditEvent
    ) -> None: ...
    async def list_document_field_corrections(
        self, case_id: str, document_id: str
    ) -> list[DocumentFieldCorrection]: ...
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
    async def list_referenced_document_object_keys(self) -> set[str]: ...
    async def create_application_case(self, case: ApplicationCase) -> None: ...
    async def get_application_case(self, case_id: str) -> ApplicationCase | None: ...
    async def update_case_kyc_metadata(
        self, case_id: str, decoded_entity_type: str | None, ubo_required: bool
    ) -> ApplicationCase: ...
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
        confirmed_by_role: Literal["ADMIN", "UNDERWRITER", "SENIOR_UNDERWRITER"] | None = None,
        approved_override_request_id: str | None = None,
        evidence_reconciliation: list[EvidenceReconciliation] | None = None,
    ) -> ConfirmedInputSnapshot: ...
    async def get_case_snapshot(self, case_id: str) -> ConfirmedInputSnapshot | None: ...
    async def list_case_snapshots(self, case_id: str) -> list[ConfirmedInputSnapshot]: ...
    async def mark_case_evaluated(self, case_id: str) -> None: ...
    async def save_case_evaluation(
        self, case_id: str, evaluation: CaseEvaluation, event: SecurityAuditEvent
    ) -> CaseEvaluation: ...
    async def get_case_evaluation(self, case_id: str) -> CaseEvaluation | None: ...
    async def get_case_evaluation_by_idempotency_key(
        self, case_id: str, idempotency_key: str
    ) -> CaseEvaluation | None: ...
    async def get_finalized_decision_by_idempotency_key(
        self, case_id: str, idempotency_key: str
    ) -> DecisionRecord | None: ...
    async def reopen_application_case(
        self, case_id: str, *, actor_user_id: str | None = None,
        actor_role: UserRole | None = None, mfa_verified: bool = False,
    ) -> None: ...
    async def finalize_application_case(
        self,
        case_id: str,
        decision: DecisionRecord,
        *,
        expected_evaluation_id: str | None = None,
        event: SecurityAuditEvent | None = None,
    ) -> DecisionRecord: ...
    async def delete_expired_case_snapshots(self, now: datetime) -> int: ...
    async def list_expired_case_snapshot_ids(self, now: datetime) -> list[str]: ...
    async def delete_expired_case_snapshot(self, snapshot_id: str, now: datetime) -> bool: ...
    async def list_outbox_events(
        self, status: OutboxStatus | None = None, aggregate_id: str | None = None,
        limit: int = 100,
    ) -> list[OutboxEvent]: ...
    async def outbox_backlog_counts(self) -> dict[str, int]: ...
    async def claim_due_outbox_events(
        self, now: datetime, limit: int, lease_seconds: int = 60
    ) -> list[OutboxEvent]: ...
    async def mark_outbox_event_delivered(
        self, event_id: str, delivered_at: datetime
    ) -> None: ...
    async def record_outbox_event_failure(
        self, event_id: str, error_code: str, failed_at: datetime
    ) -> OutboxEvent: ...
    async def replay_outbox_event(
        self, event_id: str, event: SecurityAuditEvent
    ) -> OutboxEvent: ...
    async def create_verification_request(
        self, request: VerificationRequest
    ) -> VerificationRequest: ...
    async def get_verification_request(
        self, case_id: str, request_id: str
    ) -> VerificationRequest | None: ...
    async def list_verification_requests(self, case_id: str) -> list[VerificationRequest]: ...
    async def append_verification_result(
        self, result: VerificationResult
    ) -> VerificationResult: ...
    async def get_verification_result_for_request(
        self, case_id: str, request_id: str
    ) -> VerificationResult | None: ...
    async def get_verification_result(
        self, case_id: str, result_id: str
    ) -> VerificationResult | None: ...
    async def list_latest_verification_results(
        self, case_id: str
    ) -> list[VerificationResult]: ...
    async def list_verification_history(
        self, case_id: str
    ) -> list[VerificationHistoryEntry]: ...
    async def get_identity_by_external_subject(self, subject: str) -> IdentityRecord | None: ...
    async def create_user_identity(
        self, external_subject: str, email: str, display_name: str, role: UserRole,
        actor_user_id: str, actor_role: UserRole, reason: str,
    ) -> IdentityRecord: ...
    async def list_user_identities(self, limit: int = 100) -> list[IdentityRecord]: ...
    async def update_user_identity(
        self, user_id: str, role: UserRole | None, is_active: bool | None,
        mfa_enabled: bool | None, actor_user_id: str, actor_role: UserRole,
        changed_at: datetime, reason: str,
    ) -> IdentityRecord: ...
    async def is_token_revoked(self, jti: str) -> bool: ...
    async def case_has_protected_rejection(self, case_id: str) -> bool: ...
    async def revoke_token(self, jti: str, user_id: str, expires_at: datetime) -> None: ...
    async def create_maker_checker_request(
        self, case_id: str, action_type: MakerCheckerAction, payload: dict[str, Any],
        maker_user_id: str, maker_role: UserRole, maker_reason: str,
        created_at: datetime, expires_at: datetime, mfa_verified: bool,
    ) -> MakerCheckerRequest: ...
    async def get_maker_checker_request(self, request_id: str) -> MakerCheckerRequest | None: ...
    async def list_maker_checker_requests(self, case_id: str) -> list[MakerCheckerRequest]: ...
    async def list_pending_maker_checker_requests(self, limit: int = 100) -> list[MakerCheckerRequest]: ...
    async def decide_maker_checker_request(
        self, request_id: str, checker_user_id: str, checker_role: UserRole,
        decision: MakerCheckerStatus, checker_reason: str, decided_at: datetime,
        mfa_verified: bool,
    ) -> MakerCheckerRequest: ...
    async def append_security_audit_event(self, event: SecurityAuditEvent) -> None: ...
    def screening_transaction(
        self, case_id: str, snapshot_id: str
    ) -> AbstractAsyncContextManager[None]: ...
    async def fraud_history_signals(
        self, case_id: str, applicant_id: str, lookback_days: int, velocity_threshold: int,
    ) -> list[FraudSignal]: ...
    async def triage_screening_result(
        self, case_id: str, result_id: str, decision: str, rationale: str,
        reviewer_user_id: str, reviewer_role: UserRole, mfa_verified: bool,
        request_id: str | None,
    ) -> VerificationResult: ...
    async def enqueue_review_queue_item(self, item: ReviewQueueItem) -> ReviewQueueItem: ...
    async def list_review_queue_items(
        self, user_id: str, role: UserRole, *, status: ReviewQueueStatus | None = None,
        priority: ReviewPriority | None = None, assigned_to_me: bool = False, limit: int = 100,
    ) -> list[ReviewQueueItem]: ...
    async def claim_review_queue_item(
        self, review_item_id: str, user_id: str, role: UserRole, event: SecurityAuditEvent
    ) -> ReviewQueueItem: ...
    async def resolve_review_queue_item(
        self, review_item_id: str, user_id: str, role: UserRole,
        disposition: ReviewResolutionDisposition, notes: str, event: SecurityAuditEvent,
    ) -> ReviewQueueItem: ...
    async def save_case_beneficial_owners(
        self, case_id: str, verification_result_id: str, owners: list[dict[str, Any]],
    ) -> None: ...
    async def get(
        self, decision_id: str, *, visible_to_user_id: str | None = None
    ) -> DecisionRecord | None: ...
    async def list(
        self,
        limit: int = 50,
        offset: int = 0,
        application_id: str | None = None,
        decision: UnderwritingDecision | None = None,
        visible_to_user_id: str | None = None,
    ) -> DecisionPage: ...
    async def aping(self) -> bool: ...


class DocumentExtractionNotFoundError(Exception):
    """The requested document extraction is not in the ledger."""


class DocumentExtractionForbiddenError(Exception):
    """The caller cannot use this document extraction."""


class DocumentExtractionNotConfirmableError(Exception):
    """The document is expired or has already been confirmed."""


class DocumentNotCleanError(Exception):
    """The document has not passed the malware scan gate."""


class ApplicationCaseNotFoundError(Exception):
    """The application case does not exist."""


class ApplicationCaseStateError(Exception):
    """The requested case transition or evidence operation is not allowed."""


class ApplicationCaseEvidenceError(Exception):
    """The case does not have eligible, unexpired evidence or a current snapshot."""


class VerificationRequestNotFoundError(Exception):
    """The verification request does not exist in the requested case."""


class VerificationIdempotencyConflictError(Exception):
    """An idempotency key was reused with different request content."""


class EvaluationIdempotencyConflictError(Exception):
    """An evaluation idempotency key was reused for a different snapshot or policy."""


class FinalizationConflictError(Exception):
    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code


class FinalizationProviderUnavailableError(Exception):
    """A required verification provider is no longer available at finalization."""


class SanctionsMatchNonOverridableError(Exception):
    """A confirmed sanctions match cannot be cleared or overridden."""


class FraudMatchNonOverridableError(Exception):
    """A confirmed fraud result cannot be cleared or overridden."""


class InvalidVerificationTransitionError(Exception):
    """A normalized verification result attempted an invalid status transition."""


class MakerCheckerNotFoundError(Exception):
    """The maker-checker request does not exist."""


class MakerCheckerStateError(Exception):
    pass


class ReviewQueueItemNotFoundError(Exception):
    pass


class ReviewQueueConflictError(Exception):
    pass


class ReviewQueueForbiddenError(Exception):
    """The request is no longer pending or has expired."""


class MakerCheckerSeparationError(Exception):
    """The maker cannot review their own request."""


class IdentityConflictError(Exception):
    """An identity subject or email is already provisioned."""


class IdentityNotFoundError(Exception):
    """The requested identity does not exist."""


class IdentityLastAdminError(Exception):
    """The last active administrator cannot be disabled or demoted."""


class OutboxEventNotFoundError(Exception):
    """The outbox event does not exist."""


class OutboxEventReplayConflictError(Exception):
    """The outbox event is not eligible for administrative replay."""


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
    if document.scan_status != DocumentScanStatus.CLEAN:
        raise DocumentNotCleanError(document.document_id)


def create_decision_store(cfg: AppSettings | None = None) -> DecisionRepository:
    """Builds the PostgreSQL store from DATABASE_URL. There is no fallback backend."""
    cfg = cfg or settings
    if cfg.database_url is None:
        raise RuntimeError(
            "DATABASE_URL is not set. The decision ledger needs PostgreSQL: on Modal attach the "
            "aegis-database secret; locally set DATABASE_URL in .env to a Neon database."
        )
    return PostgresDecisionStore(
        cfg.database_url.get_secret_value(),
        min_size=cfg.db_pool_min_size,
        max_size=cfg.db_pool_max_size,
        command_timeout=cfg.db_command_timeout_seconds,
    )


# --------------------------------------------------------------------------------------
# PostgreSQL
# --------------------------------------------------------------------------------------

class PostgresDecisionStore:
    backend = "postgres"

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 5,
        command_timeout: float = 10.0,
    ):
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._command_timeout = command_timeout
        self._pool: asyncpg.Pool | None = None
        self._screening_connection: ContextVar[asyncpg.Connection | None] = ContextVar(
            "screening_connection", default=None
        )

    @property
    def pool(self) -> "asyncpg.Pool":
        if self._pool is None:
            raise RuntimeError("PostgresDecisionStore is not open; call aopen() first.")
        return self._pool

    @asynccontextmanager
    async def _verification_transaction(self) -> AsyncIterator["asyncpg.Connection"]:
        conn = self._screening_connection.get()
        if conn is not None:
            yield conn
        else:
            async with self.pool.acquire() as conn, conn.transaction():
                yield conn

    @asynccontextmanager
    async def screening_transaction(
        self, case_id: str, snapshot_id: str
    ) -> AsyncIterator[None]:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if (
                case.state != ApplicationCaseState.CONFIRMED
                or case.active_snapshot_id != snapshot_id
            ):
                raise ApplicationCaseStateError("The confirmed snapshot changed during screening.")
            if not await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM case_input_snapshots "
                "WHERE case_id = $1 AND snapshot_id = $2 AND expires_at > now())",
                case_id, snapshot_id,
            ):
                raise ApplicationCaseStateError("The confirmed snapshot expired before screening.")
            token = self._screening_connection.set(conn)
            try:
                yield
            finally:
                self._screening_connection.reset(token)

    @staticmethod
    def _verification_request_from_row(row: Any) -> VerificationRequest:
        return VerificationRequest(
            verification_request_id=row["verification_request_id"],
            case_id=row["case_id"],
            applicant_id=row["applicant_id"],
            entity_ref=row["entity_ref"],
            verification_type=row["verification_type"],
            jurisdiction=row["jurisdiction"],
            requested_attributes=json.loads(row["requested_attributes_json"]),
            requesting_service=row["requesting_service"],
            requested_at=row["requested_at"],
            idempotency_key=row["idempotency_key"],
            provider_routing_metadata=json.loads(row["provider_routing_metadata_json"]),
            consent_reference=row["consent_reference"],
        )

    @staticmethod
    def _verification_result_from_row(row: Any) -> VerificationResult:
        return VerificationResult(
            verification_result_id=row["verification_result_id"],
            case_id=row["case_id"],
            verification_request_id=row["verification_request_id"],
            verification_type=row["verification_type"],
            provider_id=row["provider_id"],
            adapter_version=row["adapter_version"],
            status=row["status"],
            provider_correlation_id=row["provider_correlation_id"],
            evidence_refs=json.loads(row["evidence_refs_json"]),
            match_details=json.loads(row["match_details_json"]),
            checked_at=row["checked_at"],
            expires_at=row["expires_at"],
            review_status=row["review_status"],
            normalization_metadata=json.loads(row["normalization_metadata_json"]),
            error_code=row["error_code"],
            source_trust_level=row["source_trust_level"],
        )

    @classmethod
    async def _latest_verification_results(
        cls, conn: Any, case_id: str
    ) -> list[VerificationResult]:
        rows = await conn.fetch(
            """
            SELECT DISTINCT ON (verification_type)
                   verification_result_id, case_id, verification_request_id,
                   verification_type, provider_id, adapter_version, status,
                   provider_correlation_id, evidence_refs::text AS evidence_refs_json,
                   match_details::text AS match_details_json, checked_at, expires_at,
                   review_status,
                   normalization_metadata::text AS normalization_metadata_json,
                   error_code, source_trust_level
            FROM verification_results
            WHERE case_id = $1
            ORDER BY verification_type, checked_at DESC, result_sequence DESC
            """,
            case_id,
        )
        return [cls._verification_result_from_row(row) for row in rows]

    @staticmethod
    def _maker_checker_from_row(row: Any) -> MakerCheckerRequest:
        return MakerCheckerRequest(
            request_id=row["request_id"],
            case_id=row["case_id"],
            action_type=row["action_type"],
            payload=json.loads(row["payload_json_text"]),
            status=row["status"],
            maker_user_id=row["maker_user_id"],
            maker_reason=row["maker_reason"],
            checker_user_id=row["checker_user_id"],
            checker_reason=row["checker_reason"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            expires_at=row["expires_at"],
        )

    @staticmethod
    def _review_queue_item_from_row(row: Any) -> ReviewQueueItem:
        return ReviewQueueItem(
            review_item_id=row["review_item_id"],
            case_id=row["case_id"],
            snapshot_id=row["snapshot_id"],
            item_type=row["item_type"],
            priority=row["priority"],
            status=row["status"],
            reason_codes=json.loads(row["reason_codes_text"]),
            evidence_refs=json.loads(row["evidence_refs_text"]),
            assigned_to_user_id=row["assigned_to_user_id"],
            sla_due_at=row["sla_due_at"],
            resolution_disposition=row["resolution_disposition"],
            resolution_notes=row["resolution_notes"],
            resolved_by_user_id=row["resolved_by_user_id"],
            resolved_at=row["resolved_at"],
            created_at=row["created_at"],
            source_key=row["source_key"],
            initiated_by_user_id=row["initiated_by_user_id"],
        )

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
        try:
            version = await self._pool.fetchval(
                "SELECT version_num FROM alembic_version"
            )
        except asyncpg.UndefinedTableError as exc:
            await self.aclose()
            raise RuntimeError(
                "PostgreSQL schema is not migrated; run `alembic upgrade head` before startup."
            ) from exc
        except Exception:
            await self.aclose()
            raise
        if version != "0013_outbox_queue_reconciliation":
            await self.aclose()
            raise RuntimeError(
                "PostgreSQL schema revision is not current; run `alembic upgrade head` "
                "before startup."
            )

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
            sha256_checksum=row["sha256_checksum"],
            byte_size=row["byte_size"],
            scan_status=row["scan_status"],
            scanner_version=row["scanner_version"],
            scan_threat_name=row["scan_threat_name"],
            scanned_at=row["scanned_at"],
            quarantine_object_key=row["quarantine_object_key"],
            extracted_text_pages=json.loads(row["extracted_text_pages_json"])
            if row["extracted_text_pages_json"] is not None else [],
            extraction_version=row["extraction_version"],
        )

    async def save_document_extraction(self, record: StoredDocumentExtraction) -> None:
        _validate_document_retention(record)
        await self.pool.execute(
            "INSERT INTO document_extractions "
            "(document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
            "expires_at, candidates, status, decision_id, sha256_checksum, byte_size, scan_status, "
            "scanner_version, scan_threat_name, scanned_at, quarantine_object_key, "
            "extracted_text_pages_json, extraction_version) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18::jsonb, $19)",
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
            record.sha256_checksum,
            record.byte_size,
            record.scan_status.value,
            record.scanner_version,
            record.scan_threat_name,
            record.scanned_at,
            record.quarantine_object_key,
            json.dumps([page.model_dump(mode="json") for page in record.extracted_text_pages])
            if record.extracted_text_pages else None,
            record.extraction_version,
        )

    async def update_document_extraction(self, record: StoredDocumentExtraction) -> None:
        executor = self._screening_connection.get() or self.pool
        result = await executor.execute(
            "UPDATE document_extractions SET filename = $2, content_type = $3, object_key = $4, "
            "extracted_at = $5, expires_at = $6, status = $8, "
            "decision_id = $9, sha256_checksum = $10, byte_size = $11, scan_status = $12, "
            "scanner_version = $13, scan_threat_name = $14, scanned_at = $15, "
            "quarantine_object_key = $16, "
            "candidates = CASE WHEN extraction_version IS NULL THEN $7::jsonb ELSE candidates END, "
            "extracted_text_pages_json = CASE WHEN extraction_version IS NULL "
            "THEN $17::jsonb ELSE extracted_text_pages_json END, "
            "extraction_version = COALESCE(extraction_version, $18) WHERE document_id = $1",
            record.document_id,
            record.filename,
            record.content_type,
            record.object_key,
            record.extracted_at,
            record.expires_at,
            record.candidates.model_dump_json(),
            record.status.value,
            record.decision_id,
            record.sha256_checksum,
            record.byte_size,
            record.scan_status.value,
            record.scanner_version,
            record.scan_threat_name,
            record.scanned_at,
            record.quarantine_object_key,
            json.dumps([page.model_dump(mode="json") for page in record.extracted_text_pages])
            if record.extracted_text_pages else None,
            record.extraction_version,
        )
        if not result.endswith(" 1"):
            raise DocumentExtractionNotFoundError(record.document_id)

    async def delete_document_extraction(self, document_id: str) -> bool:
        result = await self.pool.execute(
            "DELETE FROM document_extractions WHERE document_id = $1", document_id
        )
        return result.endswith(" 1")

    async def get_document_extraction(self, document_id: str) -> StoredDocumentExtraction | None:
        row = await self.pool.fetchrow(
            "SELECT document_id, uploaded_by, filename, content_type, object_key, extracted_at, "
            "expires_at, candidates::text AS candidates_json, status, decision_id, sha256_checksum, "
            "byte_size, scan_status, scanner_version, scan_threat_name, scanned_at, quarantine_object_key, "
            "extracted_text_pages_json::text AS extracted_text_pages_json, extraction_version "
            "FROM document_extractions WHERE document_id = $1",
            document_id,
        )
        return self._extraction_from_row(row) if row is not None else None

    async def save_document_extracted_tables(
        self, document_id: str, tables: list[ExtractedTableArtifact]
    ) -> None:
        if not tables:
            return
        async with self.pool.acquire() as conn, conn.transaction():
            document = await conn.fetchrow(
                "SELECT scan_status, sha256_checksum FROM document_extractions "
                "WHERE document_id = $1 FOR UPDATE",
                document_id,
            )
            if (
                document is None
                or document["scan_status"] != DocumentScanStatus.CLEAN.value
                or any(
                    table.document_id != document_id
                    or table.document_sha256 != document["sha256_checksum"]
                    for table in tables
                )
            ):
                raise ApplicationCaseEvidenceError(
                    "Extracted tables must match a clean document checksum."
                )
            for table in tables:
                await conn.execute(
                    """
                    INSERT INTO document_extracted_tables (
                        table_id, document_id, document_sha256, page_number, table_index,
                        headers_json, rows_json, cell_provenance_json, extractor_version, created_at
                    ) VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7::jsonb,$8::jsonb,$9,$10)
                    """,
                    str(uuid.uuid4()), document_id, table.document_sha256,
                    table.page_number, table.table_index, json.dumps(table.headers),
                    json.dumps(table.rows), json.dumps({
                        key: value.model_dump(mode="json")
                        for key, value in table.cell_provenance.items()
                    }), table.extractor_version, datetime.now(timezone.utc),
                )

    async def list_document_extracted_tables(
        self, document_id: str
    ) -> list[StoredExtractedTable]:
        rows = await self.pool.fetch(
            """
            SELECT table_id, document_id, document_sha256, page_number, table_index,
                   headers_json::text AS headers_json, rows_json::text AS rows_json,
                   cell_provenance_json::text AS cell_provenance_json,
                   extractor_version, created_at
            FROM document_extracted_tables
            WHERE document_id = $1 ORDER BY page_number, table_index, created_at
            """,
            document_id,
        )
        return [
            StoredExtractedTable(
                table_id=row["table_id"],
                document_id=row["document_id"],
                document_sha256=row["document_sha256"],
                page_number=row["page_number"],
                table_index=row["table_index"],
                headers=json.loads(row["headers_json"]),
                rows=json.loads(row["rows_json"]),
                cell_provenance=json.loads(row["cell_provenance_json"]),
                extractor_type="PDF_TABLE",
                extractor_version=row["extractor_version"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    async def create_document_field_correction(
        self, correction: DocumentFieldCorrection, event: SecurityAuditEvent
    ) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            linked_document = await conn.fetchrow(
                """
                SELECT de.scan_status, de.sha256_checksum
                FROM case_documents cd
                    JOIN document_extractions de USING (document_id)
                WHERE cd.case_id = $1 AND cd.document_id = $2
                FOR UPDATE OF de
                """,
                correction.case_id, correction.document_id,
            )
            if (
                linked_document is None
                or linked_document["scan_status"] != DocumentScanStatus.CLEAN.value
                or linked_document["sha256_checksum"] is None
                or event.case_id != correction.case_id
                or event.target_id != correction.correction_id
                or event.actor_user_id != correction.reviewer_user_id
            ):
                raise ApplicationCaseEvidenceError(
                    "Corrections require a linked, clean document."
                )
            await conn.execute(
                """
                INSERT INTO document_field_corrections (
                    correction_id, case_id, document_id, field_path, target_page_number,
                    target_cell_ref, bbox_json, original_value_json, corrected_value_json,
                    correction_reason, reviewer_user_id, created_at
                ) VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9::jsonb,$10,$11,$12)
                """,
                correction.correction_id, correction.case_id, correction.document_id,
                correction.field_path, correction.target_page_number, correction.target_cell_ref,
                json.dumps(correction.bbox) if correction.bbox is not None else None,
                json.dumps(correction.original_value),
                json.dumps(correction.corrected_value), correction.correction_reason,
                correction.reviewer_user_id, correction.created_at,
            )
            await self._insert_audit_event(conn, event)

    async def list_document_field_corrections(
        self, case_id: str, document_id: str
    ) -> list[DocumentFieldCorrection]:
        rows = await self.pool.fetch(
            """
            SELECT correction_id, case_id, document_id, field_path, target_page_number,
                   target_cell_ref, bbox_json::text AS bbox_json,
                   original_value_json::text AS original_value_json,
                   corrected_value_json::text AS corrected_value_json,
                   correction_reason, reviewer_user_id, created_at
            FROM document_field_corrections
            WHERE case_id = $1 AND document_id = $2
            ORDER BY created_at, correction_id
            """,
            case_id, document_id,
        )
        return [
            DocumentFieldCorrection(
                correction_id=row["correction_id"], case_id=row["case_id"],
                document_id=row["document_id"], field_path=row["field_path"],
                target_page_number=row["target_page_number"],
                target_cell_ref=row["target_cell_ref"],
                bbox=json.loads(row["bbox_json"]) if row["bbox_json"] is not None else None,
                original_value=json.loads(row["original_value_json"])
                if row["original_value_json"] is not None else None,
                corrected_value=json.loads(row["corrected_value_json"]),
                correction_reason=row["correction_reason"],
                reviewer_user_id=row["reviewer_user_id"], created_at=row["created_at"],
            )
            for row in rows
        ]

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
                "SELECT uploaded_by, expires_at, status, scan_status FROM document_extractions "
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
            if row["scan_status"] != DocumentScanStatus.CLEAN.value:
                raise DocumentNotCleanError(document_id)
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
            "expires_at, candidates::text AS candidates_json, status, decision_id, sha256_checksum, "
            "byte_size, scan_status, scanner_version, scan_threat_name, scanned_at, quarantine_object_key, "
            "extracted_text_pages_json::text AS extracted_text_pages_json, extraction_version "
            "FROM document_extractions WHERE expires_at <= $1",
            now,
        )
        return [self._extraction_from_row(row) for row in rows]

    async def list_referenced_document_object_keys(self) -> set[str]:
        rows = await self.pool.fetch(
            "SELECT object_key AS object_key FROM document_extractions "
            "WHERE object_key IS NOT NULL "
            "UNION SELECT quarantine_object_key AS object_key "
            "FROM document_extractions WHERE quarantine_object_key IS NOT NULL"
        )
        return {row["object_key"] for row in rows}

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
            "INSERT INTO application_cases "
            "(case_id, applicant_id, created_by, created_at, updated_at, state, "
            "active_snapshot_id, final_decision_id, decoded_entity_type, ubo_required) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
            case.case_id, case.applicant_id, case.created_by, case.created_at, case.updated_at,
            case.state.value, case.active_snapshot_id, case.final_decision_id,
            case.decoded_entity_type, case.ubo_required,
        )

    async def get_application_case(self, case_id: str) -> ApplicationCase | None:
        row = await self.pool.fetchrow("SELECT * FROM application_cases WHERE case_id = $1", case_id)
        return self._case_from_row(row) if row else None

    async def update_case_kyc_metadata(
        self, case_id: str, decoded_entity_type: str | None, ubo_required: bool
    ) -> ApplicationCase:
        row = await self.pool.fetchrow(
            """
            UPDATE application_cases
            SET decoded_entity_type = $2, ubo_required = $3, updated_at = $4
            WHERE case_id = $1
            RETURNING *
            """,
            case_id,
            decoded_entity_type,
            ubo_required,
            datetime.now(timezone.utc),
        )
        if row is None:
            raise ApplicationCaseNotFoundError(case_id)
        return self._case_from_row(row)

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
            "SELECT d.document_id, d.expires_at, d.status, d.scan_status FROM case_documents c "
            "JOIN document_extractions d ON d.document_id = c.document_id "
            "WHERE c.case_id = $1 ORDER BY d.document_id FOR UPDATE OF d",
            case_id,
        )
        now = max(now, datetime.now(timezone.utc))
        if any(row["scan_status"] != DocumentScanStatus.CLEAN.value for row in rows):
            raise DocumentNotCleanError(next(
                row["document_id"] for row in rows
                if row["scan_status"] != DocumentScanStatus.CLEAN.value
            ))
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
                "expires_at, candidates::text AS candidates_json, status, decision_id, sha256_checksum, "
                "byte_size, scan_status, scanner_version, scan_threat_name, scanned_at, quarantine_object_key, "
                "extracted_text_pages_json::text AS extracted_text_pages_json, extraction_version "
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
        conn = self._screening_connection.get()
        if conn is None and await self.get_application_case(case_id) is None:
            raise ApplicationCaseNotFoundError(case_id)
        executor = conn or self.pool
        rows = await executor.fetch(
            "SELECT d.document_id, d.uploaded_by, d.filename, d.content_type, d.object_key, "
            "d.extracted_at, d.expires_at, d.candidates::text AS candidates_json, d.status, "
            "d.decision_id, d.sha256_checksum, d.byte_size, d.scan_status, d.scanner_version, "
            "d.scan_threat_name, d.scanned_at, d.quarantine_object_key, "
            "d.extracted_text_pages_json::text AS extracted_text_pages_json, d.extraction_version, "
            "c.linked_at FROM case_documents c "
            "JOIN document_extractions d ON d.document_id = c.document_id "
            "WHERE c.case_id = $1 AND d.expires_at > $2 ORDER BY d.document_id"
            + (" FOR UPDATE OF d" if conn is not None else ""),
            case_id, datetime.now(timezone.utc),
        )
        return [
            CaseDocument(case_id=case_id, document=self._extraction_from_row(row), linked_at=row["linked_at"])
            for row in rows
        ]

    async def fraud_history_signals(
        self, case_id: str, applicant_id: str, lookback_days: int, velocity_threshold: int,
    ) -> list[FraudSignal]:
        conn = self._screening_connection.get()
        if conn is None:
            raise RuntimeError("Fraud history must be queried in a case-locked transaction.")
        rows = await conn.fetch(
            """
            SELECT d.document_id,
                bool_or(other.applicant_id <> $2 AND other.case_id <> $1) AS different_applicant,
                bool_or(rejection.case_id IS NOT NULL AND other.case_id <> $1) AS protected_hash
            FROM case_documents linked
            JOIN document_extractions d ON d.document_id = linked.document_id
            JOIN document_extractions matches ON matches.sha256_checksum = d.sha256_checksum
            JOIN case_documents other_link ON other_link.document_id = matches.document_id
            JOIN application_cases other ON other.case_id = other_link.case_id
            LEFT JOIN case_protected_rejections rejection ON rejection.case_id = other.case_id
            WHERE linked.case_id = $1 AND d.sha256_checksum IS NOT NULL
            GROUP BY d.document_id
            """,
            case_id, applicant_id,
        )
        signals: list[FraudSignal] = []
        for row in rows:
            if row["different_applicant"]:
                signals.append(FraudSignal(
                    "DUPLICATE_DOCUMENT_ACROSS_APPLICANTS", "HIGH", row["document_id"],
                    "Document hash is linked to another applicant.", 0.8,
                ))
            if row["protected_hash"]:
                signals.append(FraudSignal(
                    "PREVIOUSLY_REJECTED_DOCUMENT_HASH", "CRITICAL", row["document_id"],
                    "Document hash is linked to a protected case.", 1.0,
                ))
        velocity = await conn.fetchrow(
            """
            SELECT count(*) AS recent_count,
                   count(*) FILTER (WHERE p.protection_type = 'FRAUD' OR EXISTS (
                       SELECT 1 FROM verification_results r WHERE r.case_id = c.case_id
                       AND r.verification_type = 'FRAUD' AND r.status = 'FAILED'
                       AND r.source_trust_level <> 'UNTRUSTED'
                   )) AS prior_fraud
            FROM application_cases c
            LEFT JOIN case_protected_rejections p ON p.case_id = c.case_id
            WHERE c.applicant_id = $1 AND c.case_id <> $2 AND c.created_at >= $3
            """,
            applicant_id, case_id, datetime.now(timezone.utc) - timedelta(days=lookback_days),
        )
        if velocity is None:
            raise RuntimeError("Fraud velocity query returned no result.")
        if velocity["recent_count"] >= velocity_threshold or velocity["prior_fraud"]:
            signals.append(FraudSignal(
                "APPLICANT_VELOCITY_SPIKE", "MEDIUM", None,
                "Recent case volume or a prior fraud rejection requires review.", 0.4,
            ))
        return signals

    async def confirm_application_case(
        self, case_id: str, application: UnderwriteRequest, confirmed_by: str, currency: Literal["INR"],
        *, income_evidence: SalaryIncomeEvidence | BusinessIncomeEvidence | None = None,
        income_result: IncomePolicyResult | None = None, income_override: IncomeOverride | None = None,
        expected_document_ids: list[str] | None = None,
        confirmed_by_role: Literal["ADMIN", "UNDERWRITER", "SENIOR_UNDERWRITER"] | None = None,
        approved_override_request_id: str | None = None,
        evidence_reconciliation: list[EvidenceReconciliation] | None = None,
    ) -> ConfirmedInputSnapshot:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if income_override is not None:
                if approved_override_request_id is None:
                    raise ApplicationCaseStateError(
                        "Income overrides require an approved maker-checker request."
                    )
                approval_row = await conn.fetchrow(
                    """
                    SELECT action_type, status, maker_user_id, checker_user_id, maker_reason,
                           payload_json::text AS payload_json_text, expires_at
                    FROM maker_checker_requests
                    WHERE request_id = $1 AND case_id = $2
                    FOR UPDATE
                    """,
                    approved_override_request_id,
                    case_id,
                )
                if approval_row is None:
                    raise ApplicationCaseStateError("Approved income override request was not found.")
                try:
                    approval_payload = json.loads(approval_row["payload_json_text"])
                    approved_income = Decimal(str(approval_payload.get("monthly_income")))
                except (InvalidOperation, ValueError, AttributeError):
                    raise ApplicationCaseStateError(
                        "Income override approval amount is invalid."
                    ) from None
                if (
                    approval_row["action_type"] != MakerCheckerAction.INCOME_EVIDENCE_OVERRIDE.value
                    or approval_row["status"] != MakerCheckerStatus.APPROVED.value
                    or approval_row["maker_user_id"] != confirmed_by
                    or approval_row["checker_user_id"] is None
                    or approval_row["checker_user_id"] == approval_row["maker_user_id"]
                    or approval_row["expires_at"] <= datetime.now(timezone.utc)
                    or approved_income != income_override.monthly_income
                    or approval_row["maker_reason"] != income_override.reason
                ):
                    raise ApplicationCaseStateError(
                        "Income override approval, amount, maker, or expiry is invalid."
                    )
            elif approved_override_request_id is not None:
                raise ApplicationCaseStateError(
                    "An approved override reference requires an income override."
                )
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
            for reference in evidence_reconciliation or []:
                if reference.document_id not in document_ids:
                    raise ApplicationCaseEvidenceError(
                        "Evidence reconciliation references a document not linked to the case."
                    )
                if reference.table_index is not None:
                    table_exists = await conn.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM document_extracted_tables t
                            JOIN document_extractions d USING (document_id)
                            WHERE t.document_id = $1 AND t.page_number = $2
                              AND t.table_index = $3 AND t.document_sha256 = d.sha256_checksum
                              AND ($4::text IS NULL OR t.cell_provenance_json ? $4)
                        )
                        """,
                        reference.document_id, reference.page_number,
                        reference.table_index, reference.cell_ref,
                    )
                    if not table_exists:
                        raise ApplicationCaseEvidenceError(
                            "Referenced table/cell provenance changed before confirmation."
                        )
                elif reference.reconciliation_status == "MATCHED_EXTRACTION":
                    raise ApplicationCaseEvidenceError(
                        "Matched extraction provenance requires a table reference."
                    )
                if reference.correction_id is not None:
                    correction_exists = await conn.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM document_field_corrections
                            WHERE correction_id = $1 AND case_id = $2 AND document_id = $3
                              AND target_page_number = $4
                        )
                        """,
                        reference.correction_id, case_id,
                        reference.document_id, reference.page_number,
                    )
                    if not correction_exists:
                        raise ApplicationCaseEvidenceError(
                            "Referenced correction provenance changed before confirmation."
                        )
                elif reference.reconciliation_status == "MATCHED_CORRECTION":
                    raise ApplicationCaseEvidenceError(
                        "Matched correction provenance requires a correction reference."
                    )
            snapshot = ConfirmedInputSnapshot(
                snapshot_id=str(uuid.uuid4()), case_id=case_id, currency=currency,
                application=application, document_ids=document_ids, confirmed_by=confirmed_by,
                confirmed_at=now, expires_at=now + timedelta(days=CASE_RETENTION_DAYS),
                income_evidence=income_evidence, income_result=income_result,
                income_override=income_override, confirmed_by_role=confirmed_by_role,
                evidence_reconciliation=evidence_reconciliation or [],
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
            for index, reference in enumerate(snapshot.evidence_reconciliation):
                if reference.reconciliation_status != "UNCORROBORATED_MANUAL_ENTRY":
                    continue
                await self._insert_review_queue_item(conn, build_review_queue_item(
                    case_id=case_id,
                    snapshot_id=snapshot.snapshot_id,
                    item_type=ReviewItemType.INCOME_EVIDENCE_DISCREPANCY,
                    priority=ReviewPriority.HIGH,
                    source_key=f"confirmation:{snapshot.snapshot_id}:manual:{index}",
                    reason_codes=["UNCORROBORATED_MANUAL_ENTRY"],
                    evidence_refs=[ReviewEvidenceRef(
                        document_id=reference.document_id,
                        page_number=reference.page_number,
                        table_index=reference.table_index,
                        cell_ref=reference.cell_ref,
                    )],
                    initiated_by_user_id=confirmed_by,
                    now=now,
                ))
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

    async def save_case_evaluation(
        self, case_id: str, evaluation: CaseEvaluation, event: SecurityAuditEvent
    ) -> CaseEvaluation:
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            now = datetime.now(timezone.utc)
            snapshot = await self._current_snapshot(conn, case, now)
            if evaluation.snapshot_id != snapshot.snapshot_id:
                raise ApplicationCaseEvidenceError("Case inputs changed during evaluation.")
            if evaluation.idempotency_key is not None:
                existing = await conn.fetchrow(
                    "SELECT evaluation::text AS evaluation FROM case_evaluations "
                    "WHERE case_id = $1 AND idempotency_key = $2",
                    case_id,
                    evaluation.idempotency_key,
                )
                if existing is not None:
                    saved = CaseEvaluation.model_validate_json(existing["evaluation"])
                    if (
                        saved.snapshot_id == evaluation.snapshot_id
                        and saved.provenance is not None
                        and evaluation.provenance is not None
                        and saved.provenance.policy_version == evaluation.provenance.policy_version
                        and saved.provenance.rules_hash == evaluation.provenance.rules_hash
                    ):
                        return saved
                    raise EvaluationIdempotencyConflictError(
                        "Idempotency key is already associated with a different case evaluation."
                    )
            if case.state == ApplicationCaseState.EVALUATED:
                existing = await conn.fetchrow(
                    "SELECT evaluation::text AS evaluation FROM case_evaluations "
                    "WHERE snapshot_id = $1",
                    snapshot.snapshot_id,
                )
                if existing is not None:
                    saved = CaseEvaluation.model_validate_json(existing["evaluation"])
                    if (
                        saved.idempotency_key == evaluation.idempotency_key
                        and saved.provenance is not None
                        and evaluation.provenance is not None
                        and saved.provenance.policy_version == evaluation.provenance.policy_version
                        and saved.provenance.rules_hash == evaluation.provenance.rules_hash
                    ):
                        return saved
                raise ApplicationCaseStateError(
                    "The active snapshot already has an evaluation with a different request key."
                )
            if case.state != ApplicationCaseState.CONFIRMED:
                raise ApplicationCaseStateError("Only a confirmed case can be evaluated.")
            if not event.mfa_verified:
                raise ApplicationCaseStateError("Fresh MFA is required to persist an evaluation.")
            if evaluation.provenance is None:
                raise ApplicationCaseEvidenceError("Evaluation provenance is required.")
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM case_protected_rejections WHERE case_id = $1)",
                case_id,
            ):
                raise ApplicationCaseEvidenceError("A protected rejection blocks case evaluation.")

            for verification_type, reference in evaluation.provenance.verification_results.items():
                latest_result = await conn.fetchrow(
                    """
                    SELECT verification_result_id, status, review_status, expires_at
                    FROM verification_results
                    WHERE case_id = $1 AND verification_type = $2
                    ORDER BY checked_at DESC, result_sequence DESC
                    LIMIT 1 FOR SHARE
                    """,
                    case_id,
                    verification_type,
                )
                if (
                    latest_result is None
                    or latest_result["verification_result_id"] != reference.verification_result_id
                    or latest_result["status"] != reference.status
                    or latest_result["review_status"] != reference.review_status
                    or latest_result["expires_at"] <= now
                ):
                    raise ApplicationCaseEvidenceError(
                        f"The latest {verification_type} result changed during evaluation."
                    )

            document_rows = await conn.fetch(
                """
                SELECT d.document_id, d.sha256_checksum
                FROM case_documents c
                JOIN document_extractions d ON d.document_id = c.document_id
                WHERE c.case_id = $1
                ORDER BY d.document_id
                FOR SHARE OF d
                """,
                case_id,
            )
            current_checksums = {
                row["document_id"]: row["sha256_checksum"] for row in document_rows
            }
            if current_checksums != evaluation.provenance.document_checksums:
                raise ApplicationCaseEvidenceError(
                    "Linked document checksums changed during evaluation."
                )
            await conn.execute(
                """
                INSERT INTO case_evaluations (
                    snapshot_id, evaluation_id, evaluation, case_id, policy_version,
                    rules_hash, idempotency_key
                ) VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7)
                """,
                snapshot.snapshot_id,
                evaluation.evaluation_id,
                evaluation.model_dump_json(),
                case_id,
                evaluation.provenance.policy_version if evaluation.provenance else "legacy-unversioned",
                evaluation.provenance.rules_hash if evaluation.provenance else "",
                evaluation.idempotency_key,
            )
            await self._enqueue_outbox_event(
                conn,
                aggregate_type="CASE",
                aggregate_id=case_id,
                event_type="CASE_EVALUATED",
                idempotency_key=f"case-evaluated:{evaluation.evaluation_id}",
                payload={
                    "case_id": case_id,
                    "snapshot_id": snapshot.snapshot_id,
                    "evaluation_id": evaluation.evaluation_id,
                    "status": evaluation.record.memo.decision.value,
                    "policy_version": evaluation.provenance.policy_version,
                    "occurred_at": now.isoformat(),
                },
                created_at=now,
            )
            if evaluation.record.memo.decision == UnderwritingDecision.REJECT_FRAUD:
                await conn.execute(
                    "INSERT INTO case_protected_rejections (case_id) VALUES ($1) "
                    "ON CONFLICT (case_id) DO NOTHING", case_id,
                )
                await self._enqueue_outbox_event(
                    conn,
                    aggregate_type="CASE",
                    aggregate_id=case_id,
                    event_type="FRAUD_LOCK_TRIGGERED",
                    idempotency_key=f"fraud-lock:{case_id}:{evaluation.evaluation_id}",
                    payload={
                        "case_id": case_id,
                        "evaluation_id": evaluation.evaluation_id,
                        "status": "REJECT_FRAUD",
                        "occurred_at": now.isoformat(),
                    },
                    created_at=now,
                )
            if evaluation.record.memo.decision == UnderwritingDecision.MANUAL_REVIEW:
                await self._insert_review_queue_item(conn, build_review_queue_item(
                    case_id=case_id,
                    snapshot_id=snapshot.snapshot_id,
                    item_type=ReviewItemType.POLICY_EXCEPTION,
                    priority=ReviewPriority.HIGH,
                    source_key=f"evaluation:{evaluation.evaluation_id}:policy-exception",
                    reason_codes=[
                        "POLICY_REQUIRES_MANUAL_REVIEW",
                        evaluation.record.decision_rule,
                    ],
                    initiated_by_user_id=evaluation.record.decided_by,
                    now=now,
                ))
            await self._insert_audit_event(conn, event)
            await conn.execute(
                "UPDATE application_cases SET state = $2, updated_at = $3 WHERE case_id = $1",
                case_id, ApplicationCaseState.EVALUATED.value, now,
            )
            return evaluation

    async def get_case_evaluation(self, case_id: str) -> CaseEvaluation | None:
        raw = await self.pool.fetchval(
            "SELECT e.evaluation::text FROM application_cases c "
            "JOIN case_input_snapshots s ON s.snapshot_id = c.active_snapshot_id "
            "JOIN case_evaluations e ON e.snapshot_id = s.snapshot_id "
            "WHERE c.case_id = $1 AND c.state IN ($2, $3) AND s.expires_at > $4",
            case_id, ApplicationCaseState.EVALUATED.value, ApplicationCaseState.FINALIZED.value,
            datetime.now(timezone.utc),
        )
        return CaseEvaluation.model_validate_json(raw) if raw else None

    async def get_finalized_decision_by_idempotency_key(
        self, case_id: str, idempotency_key: str
    ) -> DecisionRecord | None:
        raw = await self.pool.fetchval(
            "SELECT record::text FROM decisions WHERE case_id = $1 AND idempotency_key = $2",
            case_id,
            idempotency_key,
        )
        return DecisionRecord.model_validate_json(raw) if raw else None

    async def get_case_evaluation_by_idempotency_key(
        self, case_id: str, idempotency_key: str
    ) -> CaseEvaluation | None:
        raw = await self.pool.fetchval(
            "SELECT evaluation::text FROM case_evaluations "
            "WHERE case_id = $1 AND idempotency_key = $2",
            case_id,
            idempotency_key,
        )
        return CaseEvaluation.model_validate_json(raw) if raw else None

    async def reopen_application_case(
        self,
        case_id: str,
        *,
        actor_user_id: str | None = None,
        actor_role: UserRole | None = None,
        mfa_verified: bool = False,
    ) -> None:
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
            if actor_user_id is not None:
                if actor_role is None:
                    raise ValueError("An audited reopen requires the actor's role.")
                await self._insert_audit_event(
                    conn,
                    SecurityAuditEvent(
                        event_id=str(uuid.uuid4()),
                        event_type="CASE_REOPENED",
                        actor_user_id=actor_user_id,
                        actor_role=actor_role,
                        case_id=case_id,
                        target_id=case_id,
                        outcome="SUCCEEDED",
                        mfa_verified=mfa_verified,
                        created_at=datetime.now(timezone.utc),
                    ),
                )

    async def finalize_application_case(
        self,
        case_id: str,
        decision: DecisionRecord,
        *,
        expected_evaluation_id: str | None = None,
        event: SecurityAuditEvent | None = None,
    ) -> DecisionRecord:
        if (
            event is None
            or not event.mfa_verified
            or event.event_type != "CASE_FINALIZED"
            or event.case_id != case_id
            or event.actor_user_id != decision.finalized_by_user_id
            or event.actor_user_id != decision.decided_by
            or event.actor_role.value != decision.decided_by_role
            or event.target_id != decision.decision_id
            or decision.finalization_disposition is None
            or event.outcome != decision.finalization_disposition.value
        ):
            raise FinalizationConflictError(
                "finalization_actor_required",
                "A fresh-MFA reviewer audit event is required for finalization.",
            )
        if (
            expected_evaluation_id is None
            or decision.case_id != case_id
            or decision.evaluation_id != expected_evaluation_id
            or decision.snapshot_id is None
            or decision.finalization_disposition is None
            or decision.finalized_by_user_id is None
            or decision.policy_version is None
            or decision.rules_hash is None
            or not decision.idempotency_key
            or not decision.reviewer_notes
            or not decision.reviewer_notes.strip()
        ):
            raise FinalizationConflictError(
                "finalization_provenance_required",
                "A bound evaluation and complete finalization provenance are required.",
            )
        if (
            event.metadata.get("snapshot_id") != decision.snapshot_id
            or event.metadata.get("evaluation_id") != expected_evaluation_id
            or event.metadata.get("policy_version") != decision.policy_version
            or event.metadata.get("rules_hash") != decision.rules_hash
            or event.metadata.get("disposition") != decision.finalization_disposition.value
            or event.metadata.get("idempotency_key") != decision.idempotency_key
            or event.metadata.get("reviewer_notes") != decision.reviewer_notes
            or event.metadata.get("conditions") != decision.conditions
            or event.created_at != decision.decided_at
            or event.request_id != decision.request_id
        ):
            raise FinalizationConflictError(
                "finalization_audit_mismatch",
                "The finalization audit event does not match the persisted decision.",
            )

        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            if decision.idempotency_key is not None:
                existing_row = await conn.fetchrow(
                    "SELECT record::text AS record FROM decisions "
                    "WHERE case_id = $1 AND idempotency_key = $2 FOR UPDATE",
                    case_id,
                    decision.idempotency_key,
                )
                if existing_row is not None:
                    existing = DecisionRecord.model_validate_json(existing_row["record"])
                    if (
                        existing.evaluation_id == expected_evaluation_id
                        and existing.finalization_disposition == decision.finalization_disposition
                    ):
                        return existing
                    raise FinalizationConflictError(
                        "idempotency_key_conflict",
                        "The idempotency key is already bound to another finalization.",
                    )

            if (
                case.state != ApplicationCaseState.EVALUATED
                or case.final_decision_id is not None
                or case.active_snapshot_id != decision.snapshot_id
            ):
                raise FinalizationConflictError(
                    "case_state_conflict",
                    "Only the active evaluated snapshot can be finalized.",
                )
            if decision.memo.application_id != case.applicant_id:
                raise ApplicationCaseEvidenceError("Decision applicant does not match the case.")

            now = datetime.now(timezone.utc)
            snapshot = await self._current_snapshot(conn, case, now)
            if snapshot.snapshot_id != decision.snapshot_id:
                raise FinalizationConflictError(
                    "snapshot_conflict", "The active confirmed snapshot changed."
                )
            evaluation_raw = await conn.fetchval(
                "SELECT evaluation::text FROM case_evaluations "
                "WHERE case_id = $1 AND snapshot_id = $2 FOR SHARE",
                case_id,
                snapshot.snapshot_id,
            )
            if evaluation_raw is None:
                raise ApplicationCaseEvidenceError("A persisted evaluation is required to finalize.")
            evaluation = CaseEvaluation.model_validate_json(evaluation_raw)
            provenance = evaluation.provenance
            if (
                evaluation.evaluation_id != expected_evaluation_id
                or evaluation.snapshot_id != snapshot.snapshot_id
                or provenance is None
                or provenance.policy_version != decision.policy_version
                or provenance.rules_hash != decision.rules_hash
                or provenance.policy_version != ACTIVE_POLICY.policy_version
                or provenance.rules_hash != ACTIVE_POLICY.rules_hash
            ):
                raise FinalizationConflictError(
                    "evaluation_conflict",
                    "The finalization is not bound to the active versioned evaluation.",
                )

            results = await self._latest_verification_results(conn, case_id)
            required_types = ACTIVE_POLICY.required_verification_types(case, results)
            required_names = {item.value for item in required_types}
            if set(provenance.verification_results) != required_names:
                raise FinalizationConflictError(
                    "verification_provenance_conflict",
                    "The evaluation does not contain every currently required verification result.",
                )
            expected_verification_ids = {
                name: reference.verification_result_id
                for name, reference in provenance.verification_results.items()
            }
            if decision.verification_result_ids != expected_verification_ids:
                raise FinalizationConflictError(
                    "verification_provenance_conflict",
                    "Finalization verification provenance differs from the evaluation.",
                )
            assessment = VerificationPolicyService().assess(
                case_id=case_id, results=results, required_checks=required_types, now=now
            )
            if assessment.status == VerificationAssessmentStatus.PROVIDER_UNAVAILABLE:
                raise FinalizationProviderUnavailableError(
                    "A required verification provider is unavailable."
                )
            if not assessment.eligible:
                raise FinalizationConflictError(
                    "verification_not_ready",
                    "Required verification results are missing, stale, untrusted, or uncleared.",
                )
            latest_results = {
                result.verification_type.value: result
                for result in results if result.verification_type in required_types
            }
            for verification_type, reference in provenance.verification_results.items():
                latest = latest_results.get(verification_type)
                if (
                    latest is None
                    or latest.verification_result_id != reference.verification_result_id
                    or latest.status.value != reference.status
                    or latest.review_status.value != reference.review_status
                    or latest.source_trust_level.value != reference.source_trust_level
                    or latest.checked_at != reference.checked_at
                    or latest.expires_at != reference.expires_at
                ):
                    raise FinalizationConflictError(
                        "verification_results_changed",
                        "Required verification results changed after evaluation.",
                    )

            disposition = decision.finalization_disposition
            original = evaluation.record.memo.decision
            if original in {
                UnderwritingDecision.REJECT_CREDIT,
                UnderwritingDecision.REJECT_FRAUD,
            }:
                expected_disposition = (
                    FinalizationDisposition.FRAUD_REJECT
                    if original == UnderwritingDecision.REJECT_FRAUD
                    else FinalizationDisposition.REJECT
                )
                if disposition != expected_disposition:
                    raise FinalizationConflictError(
                        "cannot_override_deterministic_reject",
                        "A deterministic rejection cannot be changed during finalization.",
                    )
            if (
                original == UnderwritingDecision.CONDITIONAL_APPROVAL
                and decision.finalization_disposition == FinalizationDisposition.APPROVE
            ):
                raise FinalizationConflictError(
                    "cannot_upgrade_conditional_approval",
                    "A conditional evaluation cannot be upgraded to unconditional approval.",
                )
            if (
                disposition == FinalizationDisposition.APPROVE
                and decision.memo.decision != UnderwritingDecision.APPROVE
                or disposition == FinalizationDisposition.CONDITIONAL_APPROVAL
                and decision.memo.decision != UnderwritingDecision.CONDITIONAL_APPROVAL
                or disposition == FinalizationDisposition.REJECT
                and decision.memo.decision != UnderwritingDecision.REJECT_CREDIT
                or disposition == FinalizationDisposition.FRAUD_REJECT
                and decision.memo.decision != UnderwritingDecision.REJECT_FRAUD
            ):
                raise FinalizationConflictError(
                    "finalization_disposition_conflict",
                    "The saved decision does not match the requested final disposition.",
                )
            if disposition == FinalizationDisposition.FRAUD_REJECT and (
                original != UnderwritingDecision.REJECT_FRAUD
            ):
                raise FinalizationConflictError(
                    "fraud_rejection_not_supported",
                    "A fraud rejection must be supported by the deterministic evaluation.",
                )

            identity = await conn.fetchrow(
                "SELECT role, is_active, mfa_enabled FROM users WHERE user_id = $1 FOR SHARE",
                decision.finalized_by_user_id,
            )
            if (
                identity is None
                or not identity["is_active"]
                or not identity["mfa_enabled"]
                or identity["role"] not in {
                    UserRole.UNDERWRITER.value,
                    UserRole.SENIOR_UNDERWRITER.value,
                    UserRole.ADMIN.value,
                }
                or identity["role"] != decision.decided_by_role
            ):
                raise FinalizationConflictError(
                    "finalizer_identity_invalid",
                    "An active MFA-enabled underwriting reviewer is required.",
                )

            if disposition in {
                FinalizationDisposition.APPROVE,
                FinalizationDisposition.CONDITIONAL_APPROVAL,
            }:
                if await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM case_protected_rejections WHERE case_id = $1)",
                    case_id,
                ):
                    raise FinalizationConflictError(
                        "protected_rejection_active",
                        "An active fraud, sanctions, or PEP protection blocks approval.",
                    )
                if await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM review_queue_items "
                    "WHERE case_id = $1 AND status IN ('OPEN', 'IN_REVIEW'))",
                    case_id,
                ):
                    raise FinalizationConflictError(
                        "open_review_items_pending",
                        "Open or in-review items must be resolved before approval.",
                    )
                if original == UnderwritingDecision.MANUAL_REVIEW:
                    if decision.decided_by_role not in {
                        UserRole.SENIOR_UNDERWRITER.value, UserRole.ADMIN.value
                    }:
                        raise FinalizationConflictError(
                            "senior_reviewer_required",
                            "A senior underwriter or ADMIN must approve a manual-review case.",
                        )
                    if decision.finalized_by_user_id in {
                        case.created_by, snapshot.confirmed_by
                    }:
                        raise FinalizationConflictError(
                            "four_eyes_required",
                            "The case creator and snapshot confirmer cannot approve their own case.",
                        )

            if decision.source_document_id and decision.source_document_id not in snapshot.document_ids:
                raise ApplicationCaseEvidenceError("Decision source document is not linked to the case.")
            document_rows = await conn.fetch(
                """
                SELECT d.document_id, d.sha256_checksum, d.scan_status, d.expires_at, d.status
                FROM case_documents c
                JOIN document_extractions d ON d.document_id = c.document_id
                WHERE c.case_id = $1
                ORDER BY d.document_id
                FOR SHARE OF d
                """,
                case_id,
            )
            current_checksums = {
                row["document_id"]: row["sha256_checksum"] for row in document_rows
            }
            if (
                current_checksums != provenance.document_checksums
                or any(
                    row["scan_status"] != DocumentScanStatus.CLEAN.value
                    or row["expires_at"] <= now
                    or row["status"] != DocumentExtractionStatus.CONFIRMED.value
                    for row in document_rows
                )
                or any(
                    checksum is None
                    or len(checksum) != 64
                    or any(character not in "0123456789abcdef" for character in checksum)
                    for checksum in current_checksums.values()
                )
            ):
                raise ApplicationCaseEvidenceError(
                    "Linked document checksums changed after evaluation."
                )

            await conn.execute(
                """
                INSERT INTO decisions (
                    decision_id, application_id, decision, decided_at, decided_by, request_id,
                    record, case_id, snapshot_id, evaluation_id, policy_version, rules_hash,
                    verification_result_ids_json, finalized_by_user_id, idempotency_key
                ) VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10,$11,$12,$13::jsonb,$14,$15)
                """,
                decision.decision_id, decision.memo.application_id, decision.memo.decision.value,
                decision.decided_at, decision.decided_by, decision.request_id, decision.model_dump_json(),
                case_id, snapshot.snapshot_id, evaluation.evaluation_id,
                decision.policy_version, decision.rules_hash,
                json.dumps(decision.verification_result_ids), decision.finalized_by_user_id,
                decision.idempotency_key,
            )
            if disposition == FinalizationDisposition.FRAUD_REJECT:
                await conn.execute(
                    """
                    INSERT INTO case_protected_rejections (case_id, protection_type, reason_code)
                    VALUES ($1, 'FRAUD', 'HUMAN_FRAUD_REJECTION')
                    ON CONFLICT (case_id) DO NOTHING
                    """,
                    case_id,
                )
            await conn.execute(
                "UPDATE document_extractions SET status = $2, decision_id = $3 "
                "WHERE document_id = ANY($1::text[])",
                snapshot.document_ids, DocumentExtractionStatus.FINALIZED.value, decision.decision_id,
            )
            updated_case = await conn.execute(
                "UPDATE application_cases SET state = $2, final_decision_id = $3, updated_at = $4 "
                "WHERE case_id = $1 AND state = $5 AND final_decision_id IS NULL "
                "AND active_snapshot_id = $6",
                case_id, ApplicationCaseState.FINALIZED.value, decision.decision_id, now,
                ApplicationCaseState.EVALUATED.value, snapshot.snapshot_id,
            )
            if not updated_case.endswith(" 1"):
                raise FinalizationConflictError(
                    "case_state_conflict", "The case changed during finalization."
                )
            await self._enqueue_outbox_event(
                conn,
                aggregate_type="CASE",
                aggregate_id=case_id,
                event_type="CASE_FINALIZED",
                idempotency_key=f"case-finalized:{decision.decision_id}",
                payload={
                    "case_id": case_id,
                    "snapshot_id": snapshot.snapshot_id,
                    "evaluation_id": evaluation.evaluation_id,
                    "decision_id": decision.decision_id,
                    "status": decision.memo.decision.value,
                    "disposition": disposition.value,
                    "policy_version": decision.policy_version,
                    "occurred_at": now.isoformat(),
                },
                created_at=now,
            )
            if disposition == FinalizationDisposition.FRAUD_REJECT:
                await self._enqueue_outbox_event(
                    conn,
                    aggregate_type="CASE",
                    aggregate_id=case_id,
                    event_type="FRAUD_LOCK_TRIGGERED",
                    idempotency_key=f"fraud-lock:{case_id}:{evaluation.evaluation_id}",
                    payload={
                        "case_id": case_id,
                        "evaluation_id": evaluation.evaluation_id,
                        "status": "REJECT_FRAUD",
                        "occurred_at": now.isoformat(),
                    },
                    created_at=now,
                )
            await self._insert_audit_event(conn, event)
            return decision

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

    async def list_expired_case_snapshot_ids(self, now: datetime) -> list[str]:
        rows = await self.pool.fetch(
            "SELECT snapshot_id FROM case_input_snapshots WHERE expires_at <= $1 "
            "ORDER BY expires_at, snapshot_id",
            _utc_time(now),
        )
        return [row["snapshot_id"] for row in rows]

    async def delete_expired_case_snapshot(self, snapshot_id: str, now: datetime) -> bool:
        now = _utc_time(now)
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT case_id FROM case_input_snapshots "
                "WHERE snapshot_id = $1 AND expires_at <= $2 FOR UPDATE",
                snapshot_id,
                now,
            )
            if row is None:
                return False
            await conn.execute(
                "UPDATE application_cases SET active_snapshot_id = NULL "
                "WHERE case_id = $1 AND active_snapshot_id = $2",
                row["case_id"],
                snapshot_id,
            )
            result = await conn.execute(
                "DELETE FROM case_input_snapshots WHERE snapshot_id = $1 AND expires_at <= $2",
                snapshot_id,
                now,
            )
            return result.endswith(" 1")

    async def list_outbox_events(
        self,
        status: OutboxStatus | None = None,
        aggregate_id: str | None = None,
        limit: int = 100,
    ) -> list[OutboxEvent]:
        if limit < 1 or limit > 500:
            raise ValueError("Outbox inspection limit must be between 1 and 500.")
        clauses = []
        parameters: list[Any] = []
        if status is not None:
            parameters.append(status.value)
            clauses.append(f"status = ${len(parameters)}")
        if aggregate_id is not None:
            parameters.append(aggregate_id)
            clauses.append(f"aggregate_id = ${len(parameters)}")
        parameters.append(limit)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self.pool.fetch(
            f"""
            SELECT event_id, aggregate_type, aggregate_id, event_type, idempotency_key,
                   payload_json::text AS payload_json_text, status, attempt_count, max_attempts,
                   next_attempt_at, last_error_code, created_at, delivered_at
            FROM outbox_events {where}
            ORDER BY created_at DESC, event_id
            LIMIT ${len(parameters)}
            """,
            *parameters,
        )
        return [self._outbox_event_from_row(row) for row in rows]

    async def outbox_backlog_counts(self) -> dict[str, int]:
        row = await self.pool.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE status IN ('PENDING', 'PROCESSING', 'FAILED_RETRYABLE')
                ) AS pending_count,
                COUNT(*) FILTER (WHERE status = 'DEAD_LETTER') AS dead_letter_count
            FROM outbox_events
            """
        )
        if row is None:
            raise RuntimeError("Outbox backlog query returned no result.")
        return {
            "pending_count": int(row["pending_count"]),
            "dead_letter_count": int(row["dead_letter_count"]),
        }

    async def claim_due_outbox_events(
        self, now: datetime, limit: int, lease_seconds: int = 60
    ) -> list[OutboxEvent]:
        now = _utc_time(now)
        if limit < 1 or limit > 1000 or lease_seconds < 1 or lease_seconds > 300:
            raise ValueError("Outbox claim limits are outside the permitted range.")
        async with self.pool.acquire() as conn, conn.transaction():
            exhausted = await conn.fetch(
                """
                UPDATE outbox_events
                SET status = 'DEAD_LETTER', last_error_code = COALESCE(last_error_code, 'MAX_ATTEMPTS')
                WHERE status IN ('PENDING', 'FAILED_RETRYABLE', 'PROCESSING')
                  AND next_attempt_at <= $1 AND attempt_count >= max_attempts
                RETURNING event_id, event_type
                """,
                now,
            )
            for row in exhausted:
                await self._insert_audit_event(
                    conn,
                    self._system_audit_event(
                        "OUTBOX_EVENT_DEAD_LETTERED",
                        row["event_id"],
                        now,
                        {"error_code": "MAX_ATTEMPTS"},
                    ),
                )
                event_type = (
                    row["event_type"]
                    if row["event_type"] in {
                        "CASE_EVALUATED", "CASE_FINALIZED", "FRAUD_LOCK_TRIGGERED",
                        "SANCTIONS_LOCK_TRIGGERED",
                    }
                    else "other"
                )
                metrics_registry.inc_counter(
                    "aegis_outbox_events_total",
                    {"event_type": event_type, "status": OutboxStatus.DEAD_LETTER.value},
                )
                metrics_registry.inc_counter(
                    "aegis_outbox_dead_letter_total", {"event_type": event_type}
                )
            rows = await conn.fetch(
                """
                WITH due AS (
                    SELECT event_id FROM outbox_events
                    WHERE status IN ('PENDING', 'FAILED_RETRYABLE', 'PROCESSING')
                      AND next_attempt_at <= $1 AND attempt_count < max_attempts
                    ORDER BY next_attempt_at, created_at, event_id
                    LIMIT $2
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE outbox_events AS event
                SET status = 'PROCESSING',
                    attempt_count = event.attempt_count + 1,
                    next_attempt_at = $1 + ($3 * INTERVAL '1 second')
                FROM due
                WHERE event.event_id = due.event_id
                RETURNING event.event_id, event.aggregate_type, event.aggregate_id,
                          event.event_type, event.idempotency_key,
                          event.payload_json::text AS payload_json_text, event.status,
                          event.attempt_count, event.max_attempts, event.next_attempt_at,
                          event.last_error_code, event.created_at, event.delivered_at
                """,
                now,
                limit,
                lease_seconds,
            )
            return [self._outbox_event_from_row(row) for row in rows]

    async def mark_outbox_event_delivered(
        self, event_id: str, delivered_at: datetime
    ) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            result = await conn.execute(
                "UPDATE outbox_events SET status = 'DELIVERED', delivered_at = $2 "
                "WHERE event_id = $1 AND status = 'PROCESSING'",
                event_id,
                _utc_time(delivered_at),
            )
            if not result.endswith(" 1"):
                status_value = await conn.fetchval(
                    "SELECT status FROM outbox_events WHERE event_id = $1", event_id
                )
                if status_value is None:
                    raise OutboxEventNotFoundError(event_id)
                if status_value != OutboxStatus.DELIVERED.value:
                    raise OutboxEventReplayConflictError(
                        "Only a processing outbox event can be marked delivered."
                    )

    async def record_outbox_event_failure(
        self, event_id: str, error_code: str, failed_at: datetime
    ) -> OutboxEvent:
        failed_at = _utc_time(failed_at)
        safe_error_code = "".join(
            character for character in error_code if character.isalnum() or character in "_-"
        )[:128] or "SINK_ERROR"
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM outbox_events WHERE event_id = $1 FOR UPDATE", event_id
            )
            if row is None:
                raise OutboxEventNotFoundError(event_id)
            if row["status"] != OutboxStatus.PROCESSING.value:
                raise OutboxEventReplayConflictError("Only a claimed outbox event can fail delivery.")
            dead_letter = row["attempt_count"] >= row["max_attempts"]
            status_value = (
                OutboxStatus.DEAD_LETTER.value
                if dead_letter
                else OutboxStatus.FAILED_RETRYABLE.value
            )
            next_attempt_at = (
                failed_at
                if dead_letter
                else failed_at + timedelta(seconds=min(3600, 2 ** row["attempt_count"] * 15))
            )
            await conn.execute(
                "UPDATE outbox_events SET status = $2, last_error_code = $3, "
                "next_attempt_at = $4 WHERE event_id = $1",
                event_id,
                status_value,
                safe_error_code,
                next_attempt_at,
            )
            if dead_letter:
                await self._insert_audit_event(
                    conn,
                    self._system_audit_event(
                        "OUTBOX_EVENT_DEAD_LETTERED",
                        event_id,
                        failed_at,
                        {"error_code": safe_error_code},
                    ),
                )
            updated = await conn.fetchrow(
                """
                SELECT event_id, aggregate_type, aggregate_id, event_type, idempotency_key,
                       payload_json::text AS payload_json_text, status, attempt_count,
                       max_attempts, next_attempt_at, last_error_code, created_at, delivered_at
                FROM outbox_events WHERE event_id = $1
                """,
                event_id,
            )
            if updated is None:
                raise RuntimeError("Failed outbox event disappeared.")
            return self._outbox_event_from_row(updated)

    async def replay_outbox_event(
        self, event_id: str, event: SecurityAuditEvent
    ) -> OutboxEvent:
        if (
            event.actor_role != UserRole.ADMIN
            or event.actor_user_id is None
            or not event.mfa_verified
            or event.event_type != "OUTBOX_EVENT_REPLAYED"
        ):
            raise OutboxEventReplayConflictError(
                "Fresh MFA-authenticated ADMIN authorization is required for replay."
            )
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                UPDATE outbox_events
                SET status = 'PENDING', next_attempt_at = $2, attempt_count = 0,
                    last_error_code = NULL
                WHERE event_id = $1 AND status IN ('DEAD_LETTER', 'FAILED_RETRYABLE')
                RETURNING event_id, aggregate_type, aggregate_id, event_type, idempotency_key,
                          payload_json::text AS payload_json_text, status, attempt_count,
                          max_attempts, next_attempt_at, last_error_code, created_at, delivered_at
                """,
                event_id,
                event.created_at,
            )
            if row is None:
                status_value = await conn.fetchval(
                    "SELECT status FROM outbox_events WHERE event_id = $1", event_id
                )
                if status_value is None:
                    raise OutboxEventNotFoundError(event_id)
                raise OutboxEventReplayConflictError(
                    "Only failed-retryable or dead-letter events can be replayed."
                )
            await self._insert_audit_event(
                conn,
                event.model_copy(update={
                    "target_id": event_id,
                    "outcome": "REPLAYED",
                    "metadata": {"previous_status": "FAILED_OR_DEAD_LETTER"},
                }),
            )
            return self._outbox_event_from_row(row)

    async def create_verification_request(
        self, request: VerificationRequest
    ) -> VerificationRequest:
        canonical = json.dumps(
            request.model_dump(
                mode="json",
                exclude={"verification_request_id", "requested_at"},
            ),
            sort_keys=True,
            separators=(",", ":"),
        )
        fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        async with self._verification_transaction() as conn:
            case_applicant_id = await conn.fetchval(
                "SELECT applicant_id FROM application_cases WHERE case_id = $1",
                request.case_id,
            )
            if case_applicant_id is None:
                raise ApplicationCaseNotFoundError(request.case_id)
            if (request.applicant_id or request.entity_ref) != case_applicant_id:
                raise ValueError("Verification subject reference does not match the case applicant.")
            row = await conn.fetchrow(
                """
                INSERT INTO verification_requests (
                    verification_request_id, case_id, applicant_id, entity_ref,
                    verification_type, jurisdiction, requested_attributes,
                    requesting_service, requested_at, idempotency_key, request_fingerprint,
                    provider_routing_metadata, consent_reference
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12::jsonb, $13
                )
                ON CONFLICT (case_id, verification_type, idempotency_key) DO NOTHING
                RETURNING verification_request_id
                """,
                request.verification_request_id,
                request.case_id,
                request.applicant_id,
                request.entity_ref,
                request.verification_type.value,
                request.jurisdiction,
                json.dumps(request.requested_attributes),
                request.requesting_service,
                request.requested_at,
                request.idempotency_key,
                fingerprint,
                json.dumps(request.provider_routing_metadata),
                request.consent_reference,
            )
            if row is None:
                existing = await conn.fetchrow(
                    """
                    SELECT *, requested_attributes::text AS requested_attributes_json,
                           provider_routing_metadata::text AS provider_routing_metadata_json
                    FROM verification_requests
                    WHERE case_id = $1 AND verification_type = $2 AND idempotency_key = $3
                    """,
                    request.case_id,
                    request.verification_type.value,
                    request.idempotency_key,
                )
                if existing is None:
                    raise RuntimeError("Idempotent verification request could not be retrieved.")
                if existing["request_fingerprint"] != fingerprint:
                    raise VerificationIdempotencyConflictError(
                        "Idempotency key was reused with different verification request content."
                    )
                return self._verification_request_from_row(existing)

            await conn.execute(
                """
                INSERT INTO verification_history (
                    history_id, case_id, verification_request_id, verification_result_id,
                    verification_type, from_status, to_status, changed_at, changed_by, error_code
                ) VALUES ($1, $2, $3, NULL, $4, $5, $6, $7, $8, NULL)
                """,
                str(uuid.uuid4()),
                request.case_id,
                request.verification_request_id,
                request.verification_type.value,
                VerificationStatus.NOT_STARTED.value,
                VerificationStatus.PENDING.value,
                datetime.now(timezone.utc),
                request.requesting_service,
            )
            stored = await conn.fetchrow(
                """
                SELECT *, requested_attributes::text AS requested_attributes_json,
                       provider_routing_metadata::text AS provider_routing_metadata_json
                FROM verification_requests WHERE verification_request_id = $1
                """,
                request.verification_request_id,
            )
            if stored is None:
                raise RuntimeError("Created verification request could not be retrieved.")
            return self._verification_request_from_row(stored)

    async def get_verification_request(
        self, case_id: str, request_id: str
    ) -> VerificationRequest | None:
        row = await self.pool.fetchrow(
            """
            SELECT *, requested_attributes::text AS requested_attributes_json,
                   provider_routing_metadata::text AS provider_routing_metadata_json
            FROM verification_requests
            WHERE case_id = $1 AND verification_request_id = $2
            """,
            case_id,
            request_id,
        )
        return self._verification_request_from_row(row) if row is not None else None

    async def list_verification_requests(self, case_id: str) -> list[VerificationRequest]:
        if await self.get_application_case(case_id) is None:
            raise ApplicationCaseNotFoundError(case_id)
        rows = await self.pool.fetch(
            """
            SELECT *, requested_attributes::text AS requested_attributes_json,
                   provider_routing_metadata::text AS provider_routing_metadata_json
            FROM verification_requests WHERE case_id = $1
            ORDER BY requested_at, verification_request_id
            """,
            case_id,
        )
        return [self._verification_request_from_row(row) for row in rows]

    async def append_verification_result(
        self, result: VerificationResult
    ) -> VerificationResult:
        async with self._verification_transaction() as conn:
            # Evaluation locks the case row while consuming the latest results. Serialize every
            # result type against that gate so a new provider result cannot race persistence.
            await self._lock_case(conn, result.case_id)
            request = await conn.fetchrow(
                """
                SELECT verification_type,
                       requested_attributes::text AS requested_attributes_json,
                       provider_routing_metadata::text AS provider_routing_metadata_json
                FROM verification_requests
                WHERE case_id = $1 AND verification_request_id = $2
                FOR UPDATE
                """,
                result.case_id,
                result.verification_request_id,
            )
            if request is None:
                raise VerificationRequestNotFoundError(result.verification_request_id)
            if request["verification_type"] != result.verification_type.value:
                raise ValueError("Verification result type does not match its request.")

            existing = await conn.fetchrow(
                """
                SELECT verification_result_id, case_id, verification_request_id,
                       verification_type, provider_id, adapter_version, status,
                       provider_correlation_id, evidence_refs::text AS evidence_refs_json,
                       match_details::text AS match_details_json, checked_at, expires_at,
                       review_status,
                       normalization_metadata::text AS normalization_metadata_json,
                       error_code, source_trust_level
                FROM verification_results
                WHERE case_id = $1 AND verification_result_id = $2
                """,
                result.case_id,
                result.verification_result_id,
            )
            if existing is not None:
                stored_result = self._verification_result_from_row(existing)
                if stored_result != result:
                    raise VerificationIdempotencyConflictError(
                        "Verification result ID was reused with different content."
                    )
                return stored_result

            previous = await conn.fetchrow(
                """
                SELECT status FROM verification_results
                WHERE case_id = $1 AND verification_request_id = $2
                ORDER BY result_sequence DESC LIMIT 1
                """,
                result.case_id,
                result.verification_request_id,
            )
            previous_status = (
                VerificationStatus(previous["status"])
                if previous is not None
                else VerificationStatus.PENDING
            )
            if not is_valid_status_transition(
                result.verification_type, previous_status, result.status
            ):
                raise InvalidVerificationTransitionError(
                    f"Invalid {result.verification_type.value} verification transition "
                    f"{previous_status.value} -> {result.status.value}."
                )

            await conn.execute(
                """
                INSERT INTO verification_results (
                    verification_result_id, case_id, verification_request_id,
                    verification_type, provider_id, adapter_version, status,
                    provider_correlation_id, evidence_refs, match_details, checked_at,
                    expires_at, review_status, normalization_metadata, error_code,
                    source_trust_level
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10::jsonb, $11,
                    $12, $13, $14::jsonb, $15, $16
                )
                """,
                result.verification_result_id,
                result.case_id,
                result.verification_request_id,
                result.verification_type.value,
                result.provider_id,
                result.adapter_version,
                result.status.value,
                result.provider_correlation_id,
                json.dumps(result.evidence_refs),
                json.dumps(result.match_details),
                result.checked_at,
                result.expires_at,
                result.review_status.value,
                json.dumps(result.normalization_metadata),
                result.error_code,
                result.source_trust_level.value,
            )
            await conn.execute(
                """
                INSERT INTO verification_history (
                    history_id, case_id, verification_request_id, verification_result_id,
                    verification_type, from_status, to_status, changed_at, changed_by, error_code
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                """,
                str(uuid.uuid4()),
                result.case_id,
                result.verification_request_id,
                result.verification_result_id,
                result.verification_type.value,
                previous_status.value,
                result.status.value,
                datetime.now(timezone.utc),
                "verification-adapter",
                result.error_code,
            )
            if (
                result.verification_type == VerificationType.SANCTIONS
                and result.status == VerificationStatus.MATCH
                and result.source_trust_level != "UNTRUSTED"
            ):
                await conn.execute(
                    """
                    INSERT INTO case_protected_rejections (case_id, protection_type, reason_code)
                    VALUES ($1, 'SANCTIONS_MATCH', 'SANCTIONS_MATCH')
                    ON CONFLICT (case_id) DO UPDATE
                    SET protection_type = 'SANCTIONS_MATCH', reason_code = 'SANCTIONS_MATCH'
                    """,
                    result.case_id,
                )
                await self._enqueue_outbox_event(
                    conn,
                    aggregate_type="CASE",
                    aggregate_id=result.case_id,
                    event_type="SANCTIONS_LOCK_TRIGGERED",
                    idempotency_key=f"sanctions-lock:{result.case_id}:{result.verification_result_id}",
                    payload={
                        "case_id": result.case_id,
                        "result_id": result.verification_result_id,
                        "verification_type": result.verification_type.value,
                        "status": result.status.value,
                        "occurred_at": result.checked_at.isoformat(),
                    },
                    created_at=result.checked_at,
                )
            if (
                result.verification_type == VerificationType.FRAUD
                and result.status == VerificationStatus.FAILED
                and result.source_trust_level != "UNTRUSTED"
            ):
                await conn.execute(
                    "INSERT INTO case_protected_rejections (case_id, protection_type, reason_code) "
                    "VALUES ($1, 'FRAUD', 'CONFIRMED_FRAUD') ON CONFLICT (case_id) DO NOTHING",
                    result.case_id,
                )
                await self._enqueue_outbox_event(
                    conn,
                    aggregate_type="CASE",
                    aggregate_id=result.case_id,
                    event_type="FRAUD_LOCK_TRIGGERED",
                    idempotency_key=f"fraud-lock:{result.case_id}:{result.verification_result_id}",
                    payload={
                        "case_id": result.case_id,
                        "result_id": result.verification_result_id,
                        "verification_type": result.verification_type.value,
                        "status": result.status.value,
                        "occurred_at": result.checked_at.isoformat(),
                    },
                    created_at=result.checked_at,
                )
            reason_code = result.match_details.get("reason_code")
            if (
                result.verification_type == VerificationType.UBO
                and reason_code == "UBO_SANCTIONS_MATCH"
                and result.source_trust_level != "UNTRUSTED"
            ):
                await conn.execute(
                    """
                    INSERT INTO case_protected_rejections (case_id, protection_type, reason_code)
                    VALUES ($1, 'SANCTIONS_MATCH', 'UBO_SANCTIONS_MATCH')
                    ON CONFLICT (case_id) DO UPDATE
                    SET protection_type = 'SANCTIONS_MATCH', reason_code = 'UBO_SANCTIONS_MATCH'
                    """,
                    result.case_id,
                )
                await self._enqueue_outbox_event(
                    conn,
                    aggregate_type="CASE",
                    aggregate_id=result.case_id,
                    event_type="SANCTIONS_LOCK_TRIGGERED",
                    idempotency_key=f"sanctions-lock:{result.case_id}:{result.verification_result_id}",
                    payload={
                        "case_id": result.case_id,
                        "result_id": result.verification_result_id,
                        "verification_type": result.verification_type.value,
                        "status": result.status.value,
                        "occurred_at": result.checked_at.isoformat(),
                    },
                    created_at=result.checked_at,
                )
            if result.status in {
                VerificationStatus.NEEDS_REVIEW,
                VerificationStatus.POTENTIAL_MATCH,
                VerificationStatus.UNAVAILABLE,
                VerificationStatus.ERROR,
            }:
                request_attributes = json.loads(request["requested_attributes_json"])
                request_metadata = json.loads(request["provider_routing_metadata_json"])
                provider_outage = result.status in {
                    VerificationStatus.UNAVAILABLE, VerificationStatus.ERROR,
                }
                review_item = build_review_queue_item(
                    case_id=result.case_id,
                    snapshot_id=(
                        str(request_attributes["snapshot_id"])
                        if request_attributes.get("snapshot_id") else None
                    ),
                    item_type=(
                        ReviewItemType.PROVIDER_OUTAGE if provider_outage
                        else ReviewItemType.VERIFICATION_NEEDS_REVIEW
                    ),
                    priority=(
                        ReviewPriority.HIGH
                        if provider_outage or result.status == VerificationStatus.POTENTIAL_MATCH
                        else ReviewPriority.MEDIUM
                    ),
                    source_key=f"verification:{result.verification_result_id}",
                    reason_codes=[
                        result.status.value,
                        *([result.error_code] if result.error_code else []),
                    ],
                    evidence_refs=[
                        ReviewEvidenceRef(
                            verification_result_id=result.verification_result_id,
                            reference=reference,
                        )
                        for reference in result.evidence_refs
                    ],
                    initiated_by_user_id=request_metadata.get("initiator_user_id"),
                    now=result.checked_at,
                )
                await self._insert_review_queue_item(conn, review_item)
            return result

    async def get_verification_result_for_request(
        self, case_id: str, request_id: str
    ) -> VerificationResult | None:
        executor = self._screening_connection.get() or self.pool
        row = await executor.fetchrow(
            """
            SELECT verification_result_id, case_id, verification_request_id,
                   verification_type, provider_id, adapter_version, status,
                   provider_correlation_id, evidence_refs::text AS evidence_refs_json,
                   match_details::text AS match_details_json, checked_at, expires_at,
                   review_status,
                   normalization_metadata::text AS normalization_metadata_json,
                   error_code, source_trust_level
            FROM verification_results
            WHERE case_id = $1 AND verification_request_id = $2
            ORDER BY result_sequence DESC LIMIT 1
            """,
            case_id,
            request_id,
        )
        return self._verification_result_from_row(row) if row is not None else None

    async def get_verification_result(
        self, case_id: str, result_id: str
    ) -> VerificationResult | None:
        row = await self.pool.fetchrow(
            """
            SELECT verification_result_id, case_id, verification_request_id,
                   verification_type, provider_id, adapter_version, status,
                   provider_correlation_id, evidence_refs::text AS evidence_refs_json,
                   match_details::text AS match_details_json, checked_at, expires_at,
                   review_status, normalization_metadata::text AS normalization_metadata_json,
                   error_code, source_trust_level
            FROM verification_results WHERE case_id = $1 AND verification_result_id = $2
            """,
            case_id, result_id,
        )
        return self._verification_result_from_row(row) if row is not None else None

    async def triage_screening_result(
        self, case_id: str, result_id: str, decision: str, rationale: str,
        reviewer_user_id: str, reviewer_role: UserRole, mfa_verified: bool,
        request_id: str | None,
    ) -> VerificationResult:
        if reviewer_role not in {UserRole.ADMIN, UserRole.SENIOR_UNDERWRITER} or not mfa_verified:
            raise MakerCheckerSeparationError("An MFA-authenticated senior reviewer is required.")
        if not rationale.strip():
            raise MakerCheckerStateError("A written rationale is required.")
        async with self.pool.acquire() as conn, conn.transaction():
            case = await self._lock_case(conn, case_id)
            row = await conn.fetchrow(
                """
                SELECT r.*, r.evidence_refs::text AS evidence_refs_json,
                    r.match_details::text AS match_details_json,
                    r.normalization_metadata::text AS normalization_metadata_json,
                    q.provider_routing_metadata->>'initiator_user_id' AS initiator
                FROM verification_results r
                JOIN verification_requests q ON q.verification_request_id = r.verification_request_id
                WHERE r.case_id = $1 AND r.verification_result_id = $2 FOR UPDATE OF r
                """,
                case_id, result_id,
            )
            if row is None:
                raise VerificationRequestNotFoundError(result_id)
            result = self._verification_result_from_row(row)
            if result.verification_type == VerificationType.SANCTIONS and result.status == VerificationStatus.MATCH:
                raise SanctionsMatchNonOverridableError("A sanctions match cannot be overridden.")
            if (
                result.verification_type == VerificationType.UBO
                and result.match_details.get("reason_code") == "UBO_SANCTIONS_MATCH"
            ):
                raise SanctionsMatchNonOverridableError("A UBO sanctions match cannot be cleared.")
            if result.verification_type == VerificationType.FRAUD and result.status == VerificationStatus.FAILED:
                raise FraudMatchNonOverridableError("Confirmed fraud cannot be overridden.")
            if reviewer_user_id in {case.created_by, row["initiator"]}:
                raise MakerCheckerSeparationError("Case creator and screening initiator cannot triage.")
            if result.verification_type not in {
                VerificationType.SANCTIONS, VerificationType.PEP,
                VerificationType.FRAUD, VerificationType.UBO,
            }:
                raise MakerCheckerStateError("Only screening results can be triaged.")
            expected_status = (
                VerificationStatus.NEEDS_REVIEW if result.verification_type == VerificationType.FRAUD
                or result.verification_type == VerificationType.UBO
                else VerificationStatus.POTENTIAL_MATCH
            )
            if result.status != expected_status or result.review_status not in {
                VerificationReviewStatus.PENDING, VerificationReviewStatus.NEEDS_REVIEW
            }:
                raise MakerCheckerStateError("Only an unresolved screening result can be triaged.")
            if decision == "CONFIRM_PEP_EDD" and result.verification_type != VerificationType.PEP:
                raise MakerCheckerStateError("PEP due diligence requires a PEP result.")
            if result.verification_type == VerificationType.FRAUD:
                valid_decisions = {"CLEAR_FALSE_POSITIVE", "CONFIRM_FRAUD"}
            elif result.verification_type == VerificationType.UBO:
                valid_decisions = {"CLEAR_FALSE_POSITIVE", "CONFIRM_SMO_OR_GAP", "REJECT_UBO"}
            else:
                valid_decisions = {"CLEAR_FALSE_POSITIVE", "CONFIRM_PEP_EDD", "CONFIRM_MATCH"}
            if decision not in valid_decisions:
                raise MakerCheckerStateError("Invalid triage decision.")
            new_status = (
                VerificationStatus.FAILED if decision == "CONFIRM_FRAUD"
                or decision == "REJECT_UBO"
                else VerificationStatus.MATCH if decision == "CONFIRM_MATCH"
                else result.status
            )
            review_status = (
                VerificationReviewStatus.CLEARED_BY_COMPLIANCE
                if decision in {"CLEAR_FALSE_POSITIVE", "CONFIRM_SMO_OR_GAP"}
                else VerificationReviewStatus.CONFIRMED_FRAUD
                if decision == "CONFIRM_FRAUD"
                else VerificationReviewStatus.REJECTED
                if decision == "REJECT_UBO"
                else VerificationReviewStatus.CONFIRMED
            )
            now = datetime.now(timezone.utc)
            await conn.execute(
                "UPDATE verification_results SET status = $2, review_status = $3 WHERE verification_result_id = $1",
                result_id, new_status.value, review_status.value,
            )
            if new_status != result.status:
                await conn.execute(
                    """
                    INSERT INTO verification_history (
                        history_id, case_id, verification_request_id, verification_result_id,
                        verification_type, from_status, to_status, changed_at, changed_by, error_code
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,NULL)
                    """,
                    str(uuid.uuid4()), case_id, result.verification_request_id, result_id,
                    result.verification_type.value, result.status.value, new_status.value, now,
                    reviewer_user_id,
                )
            await conn.execute(
                """
                INSERT INTO verification_triage_records
                (triage_id, case_id, verification_result_id, decision, rationale,
                 reviewer_user_id, reviewer_role, mfa_verified, created_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                """,
                str(uuid.uuid4()), case_id, result_id, decision, rationale.strip(),
                reviewer_user_id, reviewer_role.value, mfa_verified, now,
            )
            if result.verification_type == VerificationType.SANCTIONS and new_status == VerificationStatus.MATCH:
                await conn.execute(
                    """
                    INSERT INTO case_protected_rejections (case_id, protection_type, reason_code)
                    VALUES ($1, 'SANCTIONS_MATCH', 'SANCTIONS_MATCH')
                    ON CONFLICT (case_id) DO UPDATE
                    SET protection_type = 'SANCTIONS_MATCH', reason_code = 'SANCTIONS_MATCH'
                    """, case_id,
                )
                await self._enqueue_outbox_event(
                    conn,
                    aggregate_type="CASE",
                    aggregate_id=case_id,
                    event_type="SANCTIONS_LOCK_TRIGGERED",
                    idempotency_key=f"sanctions-lock:{case_id}:{result_id}",
                    payload={
                        "case_id": case_id,
                        "result_id": result_id,
                        "verification_type": result.verification_type.value,
                        "status": new_status.value,
                        "occurred_at": now.isoformat(),
                    },
                    created_at=now,
                )
            if result.verification_type == VerificationType.FRAUD and new_status == VerificationStatus.FAILED:
                await conn.execute(
                    "INSERT INTO case_protected_rejections (case_id, protection_type, reason_code) "
                    "VALUES ($1, 'FRAUD', 'CONFIRMED_FRAUD') ON CONFLICT (case_id) DO NOTHING",
                    case_id,
                )
                await self._enqueue_outbox_event(
                    conn,
                    aggregate_type="CASE",
                    aggregate_id=case_id,
                    event_type="FRAUD_LOCK_TRIGGERED",
                    idempotency_key=f"fraud-lock:{case_id}:{result_id}",
                    payload={
                        "case_id": case_id,
                        "result_id": result_id,
                        "verification_type": result.verification_type.value,
                        "status": new_status.value,
                        "occurred_at": now.isoformat(),
                    },
                    created_at=now,
                )
            await self._insert_audit_event(
                conn, SecurityAuditEvent(
                    event_id=str(uuid.uuid4()), event_type="SCREENING_TRIAGED",
                    actor_user_id=reviewer_user_id, actor_role=reviewer_role, case_id=case_id,
                    target_id=result_id, outcome=decision, mfa_verified=True,
                    request_id=request_id, created_at=now,
                )
            )
            return result.model_copy(update={"status": new_status, "review_status": review_status})

    async def save_case_beneficial_owners(
        self, case_id: str, verification_result_id: str, owners: list[dict[str, Any]],
    ) -> None:
        async with self._verification_transaction() as conn:
            for owner in owners:
                await conn.execute(
                    """
                    INSERT INTO case_beneficial_owners (
                        owner_id, case_id, verification_result_id, full_name, pan_masked,
                        pan_sha256, dob, nationality, ownership_type, effective_ownership_pct,
                        chain_depth, watchlist_status, created_at
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
                    """,
                    owner["owner_id"], case_id, verification_result_id, owner["full_name"],
                    owner["pan_masked"], owner["pan_sha256"], owner["dob"],
                    owner["nationality"], owner["ownership_type"],
                    owner["effective_ownership_pct"], owner["chain_depth"],
                    owner["watchlist_status"], datetime.now(timezone.utc),
                )

    async def list_latest_verification_results(
        self, case_id: str
    ) -> list[VerificationResult]:
        if await self.get_application_case(case_id) is None:
            raise ApplicationCaseNotFoundError(case_id)
        async with self.pool.acquire() as conn:
            return await self._latest_verification_results(conn, case_id)

    async def list_verification_history(
        self, case_id: str
    ) -> list[VerificationHistoryEntry]:
        if await self.get_application_case(case_id) is None:
            raise ApplicationCaseNotFoundError(case_id)
        rows = await self.pool.fetch(
            """
            SELECT history_id, case_id, verification_request_id, verification_result_id,
                   verification_type, from_status, to_status, changed_at, changed_by, error_code
            FROM verification_history WHERE case_id = $1
            ORDER BY changed_at, history_id
            """,
            case_id,
        )
        return [
            VerificationHistoryEntry(
                history_id=row["history_id"],
                case_id=row["case_id"],
                verification_request_id=row["verification_request_id"],
                verification_result_id=row["verification_result_id"],
                verification_type=row["verification_type"],
                from_status=row["from_status"],
                to_status=row["to_status"],
                changed_at=row["changed_at"],
                changed_by=row["changed_by"],
                error_code=row["error_code"],
            )
            for row in rows
        ]

    @staticmethod
    async def _insert_review_queue_item(conn: Any, item: ReviewQueueItem) -> None:
        await conn.execute(
            """
            INSERT INTO review_queue_items (
                review_item_id, case_id, snapshot_id, item_type, priority, status,
                reason_codes_json, evidence_refs_json, assigned_to_user_id, sla_due_at,
                resolution_disposition, resolution_notes, resolved_by_user_id, resolved_at,
                created_at, source_key, initiated_by_user_id
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb, $9, $10,
                $11, $12, $13, $14, $15, $16, $17
            )
            ON CONFLICT (case_id, source_key) DO NOTHING
            """,
            item.review_item_id, item.case_id, item.snapshot_id, item.item_type.value,
            item.priority.value, item.status.value, json.dumps(item.reason_codes),
            json.dumps([reference.model_dump(mode="json") for reference in item.evidence_refs]),
            item.assigned_to_user_id, item.sla_due_at,
            item.resolution_disposition.value if item.resolution_disposition else None,
            item.resolution_notes, item.resolved_by_user_id, item.resolved_at,
            item.created_at, item.source_key, item.initiated_by_user_id,
        )

    @staticmethod
    def _review_queue_select() -> str:
        return (
            "SELECT review_item_id, case_id, snapshot_id, item_type, priority, status, "
            "reason_codes_json::text AS reason_codes_text, "
            "evidence_refs_json::text AS evidence_refs_text, assigned_to_user_id, sla_due_at, "
            "resolution_disposition, resolution_notes, resolved_by_user_id, resolved_at, "
            "created_at, source_key, initiated_by_user_id FROM review_queue_items"
        )

    async def enqueue_review_queue_item(self, item: ReviewQueueItem) -> ReviewQueueItem:
        if not item.source_key.strip():
            raise ValueError("Review queue source keys cannot be blank.")
        async with self.pool.acquire() as conn, conn.transaction():
            inserted = await conn.fetchval(
                """
                INSERT INTO review_queue_items (
                    review_item_id, case_id, snapshot_id, item_type, priority, status,
                    reason_codes_json, evidence_refs_json, assigned_to_user_id, sla_due_at,
                    resolution_disposition, resolution_notes, resolved_by_user_id, resolved_at,
                    created_at, source_key, initiated_by_user_id
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb, $9, $10,
                    $11, $12, $13, $14, $15, $16, $17
                )
                ON CONFLICT (case_id, source_key) DO NOTHING
                RETURNING review_item_id
                """,
                item.review_item_id, item.case_id, item.snapshot_id, item.item_type.value,
                item.priority.value, item.status.value, json.dumps(item.reason_codes),
                json.dumps([reference.model_dump(mode="json") for reference in item.evidence_refs]),
                item.assigned_to_user_id, item.sla_due_at,
                item.resolution_disposition.value if item.resolution_disposition else None,
                item.resolution_notes, item.resolved_by_user_id, item.resolved_at,
                item.created_at, item.source_key, item.initiated_by_user_id,
            )
            row = await conn.fetchrow(
                f"{self._review_queue_select()} WHERE case_id = $1 AND source_key = $2",
                item.case_id, item.source_key,
            )
            if row is None:
                raise RuntimeError("Review queue enqueue did not persist an item.")
            if inserted is None and row["item_type"] != item.item_type.value:
                raise ReviewQueueConflictError("Review source key already belongs to another item type.")
            return self._review_queue_item_from_row(row)

    async def list_review_queue_items(
        self,
        user_id: str,
        role: UserRole,
        *,
        status: ReviewQueueStatus | None = None,
        priority: ReviewPriority | None = None,
        assigned_to_me: bool = False,
        limit: int = 100,
    ) -> list[ReviewQueueItem]:
        rows = await self.pool.fetch(
            """
            SELECT q.review_item_id, q.case_id, q.snapshot_id, q.item_type, q.priority,
                   q.status, q.reason_codes_json::text AS reason_codes_text,
                   q.evidence_refs_json::text AS evidence_refs_text, q.assigned_to_user_id,
                   q.sla_due_at, q.resolution_disposition, q.resolution_notes,
                   q.resolved_by_user_id, q.resolved_at, q.created_at, q.source_key,
                   q.initiated_by_user_id
            FROM review_queue_items q
            JOIN application_cases c ON c.case_id = q.case_id
            WHERE ($1::text IS NULL OR q.status = $1)
              AND ($2::text IS NULL OR q.priority = $2)
              AND (NOT $3 OR q.assigned_to_user_id = $4)
              AND ($5::text <> 'UNDERWRITER'
                   OR c.created_by = $4 OR q.assigned_to_user_id = $4)
            ORDER BY CASE q.priority WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END,
                     q.sla_due_at, q.created_at
            LIMIT $6
            """,
            status.value if status else None, priority.value if priority else None,
            assigned_to_me, user_id, role.value, limit,
        )
        return [self._review_queue_item_from_row(row) for row in rows]

    async def claim_review_queue_item(
        self,
        review_item_id: str,
        user_id: str,
        role: UserRole,
        event: SecurityAuditEvent,
    ) -> ReviewQueueItem:
        if role == UserRole.AUDITOR:
            raise ReviewQueueForbiddenError("Auditors cannot claim review items.")
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT q.review_item_id, q.case_id, q.snapshot_id, q.item_type, q.priority,
                       q.status, q.reason_codes_json::text AS reason_codes_text,
                       q.evidence_refs_json::text AS evidence_refs_text, q.assigned_to_user_id,
                       q.sla_due_at, q.resolution_disposition, q.resolution_notes,
                       q.resolved_by_user_id, q.resolved_at, q.created_at, q.source_key,
                       q.initiated_by_user_id, c.created_by
                FROM review_queue_items q
                JOIN application_cases c ON c.case_id = q.case_id
                WHERE q.review_item_id = $1
                FOR UPDATE OF q
                """,
                review_item_id,
            )
            if row is None:
                raise ReviewQueueItemNotFoundError(review_item_id)
            if role == UserRole.UNDERWRITER and (
                row["created_by"] != user_id and row["assigned_to_user_id"] != user_id
            ):
                raise ReviewQueueForbiddenError("Review item is outside the underwriter's case scope.")
            claimable = row["status"] in {
                ReviewQueueStatus.OPEN.value, ReviewQueueStatus.IN_REVIEW.value,
            } or (
                row["status"] == ReviewQueueStatus.ESCALATED.value
                and role in {UserRole.ADMIN, UserRole.SENIOR_UNDERWRITER}
            )
            if not claimable:
                raise ReviewQueueConflictError(
                    "Only open items or senior-accessible escalations can be claimed."
                )
            if row["assigned_to_user_id"] not in {None, user_id}:
                raise ReviewQueueConflictError("Review item is already assigned to another reviewer.")
            if row["status"] == ReviewQueueStatus.IN_REVIEW.value:
                return self._review_queue_item_from_row(row)
            await conn.execute(
                "UPDATE review_queue_items SET status = 'IN_REVIEW', assigned_to_user_id = $2 "
                "WHERE review_item_id = $1",
                review_item_id, user_id,
            )
            await self._insert_audit_event(
                conn,
                event.model_copy(update={
                    "case_id": row["case_id"], "target_id": review_item_id, "outcome": "CLAIMED",
                }),
            )
            updated = await conn.fetchrow(
                f"{self._review_queue_select()} WHERE review_item_id = $1", review_item_id
            )
            if updated is None:
                raise RuntimeError("Claimed review queue item disappeared.")
            return self._review_queue_item_from_row(updated)

    async def resolve_review_queue_item(
        self,
        review_item_id: str,
        user_id: str,
        role: UserRole,
        disposition: ReviewResolutionDisposition,
        notes: str,
        event: SecurityAuditEvent,
    ) -> ReviewQueueItem:
        if role not in {UserRole.ADMIN, UserRole.SENIOR_UNDERWRITER, UserRole.CHECKER}:
            raise ReviewQueueForbiddenError("The reviewer role cannot resolve queue items.")
        if not event.mfa_verified:
            raise ReviewQueueForbiddenError("Fresh MFA is required to resolve queue items.")
        if not notes.strip():
            raise ValueError("Review resolution notes cannot be blank.")
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT q.review_item_id, q.case_id, q.snapshot_id, q.item_type, q.priority,
                       q.status, q.reason_codes_json::text AS reason_codes_text,
                       q.evidence_refs_json::text AS evidence_refs_text, q.assigned_to_user_id,
                       q.sla_due_at, q.resolution_disposition, q.resolution_notes,
                       q.resolved_by_user_id, q.resolved_at, q.created_at, q.source_key,
                       q.initiated_by_user_id, c.created_by
                FROM review_queue_items q
                JOIN application_cases c ON c.case_id = q.case_id
                WHERE q.review_item_id = $1
                FOR UPDATE OF q, c
                """,
                review_item_id,
            )
            if row is None:
                raise ReviewQueueItemNotFoundError(review_item_id)
            if row["status"] != ReviewQueueStatus.IN_REVIEW.value:
                raise ReviewQueueConflictError("Claim the review item before resolving it.")
            if row["assigned_to_user_id"] != user_id:
                raise ReviewQueueForbiddenError("Only the assigned reviewer can resolve this item.")
            if not reviewer_satisfies_four_eyes(
                ReviewItemType(row["item_type"]),
                user_id,
                row["created_by"],
                row["initiated_by_user_id"],
            ):
                raise ReviewQueueForbiddenError(
                    "The case creator or initiating reviewer cannot resolve this item."
                )
            resolved_at = event.created_at
            new_status = (
                ReviewQueueStatus.ESCALATED
                if disposition == ReviewResolutionDisposition.ESCALATED_TO_SENIOR
                else ReviewQueueStatus.RESOLVED
            )
            await conn.execute(
                """
                UPDATE review_queue_items
                SET status = $2,
                    assigned_to_user_id = CASE WHEN $2 = 'ESCALATED' THEN NULL ELSE assigned_to_user_id END,
                    resolution_disposition = $3, resolution_notes = $4,
                    resolved_by_user_id = $5, resolved_at = $6
                WHERE review_item_id = $1
                """,
                review_item_id, new_status.value, disposition.value, notes.strip(),
                user_id, resolved_at,
            )
            await self._insert_audit_event(
                conn,
                event.model_copy(update={
                    "case_id": row["case_id"], "target_id": review_item_id,
                    "outcome": new_status.value,
                    "metadata": {
                        "resolution_disposition": disposition.value,
                        "reason_codes": json.loads(row["reason_codes_text"]),
                    },
                }),
            )
            updated = await conn.fetchrow(
                f"{self._review_queue_select()} WHERE review_item_id = $1", review_item_id
            )
            if updated is None:
                raise RuntimeError("Resolved review queue item disappeared.")
            return self._review_queue_item_from_row(updated)

    @staticmethod
    def _maker_checker_select() -> str:
        return (
            "SELECT request_id, case_id, action_type, payload_json::text AS payload_json_text, "
            "status, maker_user_id, maker_reason, checker_user_id, checker_reason, created_at, "
            "decided_at, expires_at FROM maker_checker_requests"
        )

    @staticmethod
    async def _enqueue_outbox_event(
        conn: Any,
        *,
        aggregate_type: str,
        aggregate_id: str,
        event_type: str,
        idempotency_key: str,
        payload: dict[str, str],
        created_at: datetime,
    ) -> None:
        safe_payload = dict(payload)
        request_id = request_id_ctx.get()
        correlation_id = correlation_id_ctx.get()
        if request_id:
            safe_payload.setdefault("request_id", request_id)
        if correlation_id:
            safe_payload.setdefault("correlation_id", correlation_id)
        if set(safe_payload) - OUTBOX_PAYLOAD_KEYS:
            raise ValueError("Outbox payload contains a field outside the PII-safe allowlist.")
        if not all(isinstance(value, str) for value in safe_payload.values()):
            raise ValueError("Outbox payload values must be string correlation data.")
        event = OutboxEvent(
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            event_type=event_type,
            idempotency_key=idempotency_key,
            payload_json=safe_payload,
            next_attempt_at=created_at,
            created_at=created_at,
        )
        result = await conn.execute(
            """
            INSERT INTO outbox_events (
                event_id, aggregate_type, aggregate_id, event_type, idempotency_key,
                payload_json, status, attempt_count, max_attempts, next_attempt_at,
                last_error_code, created_at, delivered_at
            ) VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7,$8,$9,$10,$11,$12,$13)
            ON CONFLICT (idempotency_key) DO NOTHING
            """,
            event.event_id,
            event.aggregate_type,
            event.aggregate_id,
            event.event_type,
            event.idempotency_key,
            json.dumps(event.payload_json),
            event.status.value,
            event.attempt_count,
            event.max_attempts,
            event.next_attempt_at,
            event.last_error_code,
            event.created_at,
            event.delivered_at,
        )
        if isinstance(result, str) and result.endswith(" 1"):
            metric_event_type = (
                event_type
                if event_type in {
                    "CASE_EVALUATED", "CASE_FINALIZED", "FRAUD_LOCK_TRIGGERED",
                    "SANCTIONS_LOCK_TRIGGERED",
                }
                else "other"
            )
            metrics_registry.inc_counter(
                "aegis_outbox_events_total",
                {"event_type": metric_event_type, "status": event.status.value},
            )

    @staticmethod
    def _outbox_event_from_row(row: Any) -> OutboxEvent:
        values = dict(row)
        values["payload_json"] = json.loads(values.pop("payload_json_text"))
        return OutboxEvent(**values)

    @staticmethod
    def _system_audit_event(
        event_type: str,
        target_id: str,
        created_at: datetime,
        metadata: dict[str, Any],
    ) -> SecurityAuditEvent:
        return SecurityAuditEvent(
            event_id=str(uuid.uuid4()),
            event_type=event_type,
            actor_user_id=None,
            actor_role=AuditActorRole.SYSTEM,
            target_id=target_id,
            outcome="DEAD_LETTERED",
            mfa_verified=False,
            metadata=metadata,
            created_at=created_at,
        )

    @staticmethod
    async def _insert_audit_event(conn: Any, event: SecurityAuditEvent) -> None:
        await conn.execute(
            """
            INSERT INTO security_audit_events (
                event_id, event_type, actor_user_id, actor_role, case_id, target_id,
                outcome, mfa_verified, request_id, metadata_json, created_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11)
            """,
            event.event_id,
            event.event_type,
            event.actor_user_id,
            event.actor_role.value,
            event.case_id,
            event.target_id,
            event.outcome,
            event.mfa_verified,
            event.request_id,
            json.dumps(event.metadata),
            event.created_at,
        )

    async def get_identity_by_external_subject(self, subject: str) -> IdentityRecord | None:
        row = await self.pool.fetchrow(
            """
            SELECT user_id, external_subject, email, display_name, role, is_active, mfa_enabled
            FROM users WHERE external_subject = $1
            """,
            subject,
        )
        return IdentityRecord.model_validate(dict(row)) if row is not None else None

    async def create_user_identity(
        self,
        external_subject: str,
        email: str,
        display_name: str,
        role: UserRole,
        actor_user_id: str,
        actor_role: UserRole,
        reason: str,
    ) -> IdentityRecord:
        import asyncpg

        now = datetime.now(timezone.utc)
        identity = IdentityRecord(
            user_id=str(uuid.uuid4()),
            external_subject=external_subject,
            email=email,
            display_name=display_name,
            role=role,
            is_active=True,
            mfa_enabled=False,
        )
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO users (
                        user_id, external_subject, email, display_name, role, is_active,
                        mfa_enabled, created_at, updated_at
                    ) VALUES ($1, $2, $3, $4, $5, TRUE, FALSE, $6, $6)
                    """,
                    identity.user_id,
                    external_subject,
                    email,
                    display_name,
                    role.value,
                    now,
                )
                await self._insert_audit_event(
                    conn,
                    SecurityAuditEvent(
                        event_id=str(uuid.uuid4()),
                        event_type="USER_PROVISIONED",
                        actor_user_id=actor_user_id,
                        actor_role=actor_role,
                        target_id=identity.user_id,
                        outcome="SUCCEEDED",
                        mfa_verified=True,
                        metadata={"assigned_role": role.value, "reason": reason},
                        created_at=now,
                    ),
                )
        except asyncpg.UniqueViolationError as exc:
            raise IdentityConflictError("Identity subject or email is already provisioned.") from exc
        return identity

    async def list_user_identities(self, limit: int = 100) -> list[IdentityRecord]:
        rows = await self.pool.fetch(
            """
            SELECT user_id, external_subject, email, display_name, role, is_active, mfa_enabled
            FROM users ORDER BY created_at, user_id LIMIT $1
            """,
            limit,
        )
        return [IdentityRecord.model_validate(dict(row)) for row in rows]

    async def update_user_identity(
        self,
        user_id: str,
        role: UserRole | None,
        is_active: bool | None,
        mfa_enabled: bool | None,
        actor_user_id: str,
        actor_role: UserRole,
        changed_at: datetime,
        reason: str,
    ) -> IdentityRecord:
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('aegis-active-admins'))")
            current = await conn.fetchrow(
                "SELECT role, is_active FROM users WHERE user_id = $1 FOR UPDATE", user_id
            )
            if current is None:
                raise IdentityNotFoundError(user_id)
            admin_removed = (
                current["role"] == UserRole.ADMIN.value
                and current["is_active"]
                and (
                    role is not None and role != UserRole.ADMIN
                    or is_active is False
                )
            )
            if admin_removed:
                active_admins = await conn.fetchval(
                    "SELECT COUNT(*) FROM users WHERE role = 'ADMIN' AND is_active"
                )
                if active_admins <= 1:
                    raise IdentityLastAdminError(
                        "The last active ADMIN cannot be disabled or demoted."
                    )
            row = await conn.fetchrow(
                """
                UPDATE users
                SET role = COALESCE($2, role),
                    is_active = COALESCE($3, is_active),
                    mfa_enabled = COALESCE($4, mfa_enabled),
                    updated_at = $5
                WHERE user_id = $1
                RETURNING user_id, external_subject, email, display_name, role, is_active, mfa_enabled
                """,
                user_id,
                role.value if role is not None else None,
                is_active,
                mfa_enabled,
                changed_at,
            )
            if row is None:
                raise IdentityNotFoundError(user_id)
            changed_fields = [
                name
                for name, value in (
                    ("role", role),
                    ("is_active", is_active),
                    ("mfa_enabled", mfa_enabled),
                )
                if value is not None
            ]
            await self._insert_audit_event(
                conn,
                SecurityAuditEvent(
                    event_id=str(uuid.uuid4()),
                    event_type="USER_ACCESS_UPDATED",
                    actor_user_id=actor_user_id,
                    actor_role=actor_role,
                    target_id=user_id,
                    outcome="SUCCEEDED",
                    mfa_verified=True,
                    metadata={"changed_fields": changed_fields, "reason": reason},
                    created_at=changed_at,
                ),
            )
            return IdentityRecord.model_validate(dict(row))

    async def is_token_revoked(self, jti: str) -> bool:
        return bool(await self.pool.fetchval("SELECT EXISTS(SELECT 1 FROM revoked_tokens WHERE jti = $1)", jti))

    async def case_has_protected_rejection(self, case_id: str) -> bool:
        return bool(
            await self.pool.fetchval(
                "SELECT EXISTS(SELECT 1 FROM case_protected_rejections WHERE case_id = $1)",
                case_id,
            )
        )

    async def revoke_token(self, jti: str, user_id: str, expires_at: datetime) -> None:
        await self.pool.execute(
            "INSERT INTO revoked_tokens (jti, user_id, expires_at) VALUES ($1, $2, $3) "
            "ON CONFLICT (jti) DO NOTHING",
            jti,
            user_id,
            expires_at,
        )

    async def create_maker_checker_request(
        self,
        case_id: str,
        action_type: MakerCheckerAction,
        payload: dict[str, Any],
        maker_user_id: str,
        maker_role: UserRole,
        maker_reason: str,
        created_at: datetime,
        expires_at: datetime,
        mfa_verified: bool,
    ) -> MakerCheckerRequest:
        if not maker_reason.strip() or expires_at <= created_at:
            raise ValueError("A maker request needs a reason and a future expiry.")
        record = MakerCheckerRequest(
            request_id=str(uuid.uuid4()),
            case_id=case_id,
            action_type=action_type,
            payload=payload,
            status=MakerCheckerStatus.PENDING,
            maker_user_id=maker_user_id,
            maker_reason=maker_reason,
            created_at=created_at,
            expires_at=expires_at,
        )
        async with self.pool.acquire() as conn, conn.transaction():
            case_state = await conn.fetchval(
                "SELECT state FROM application_cases WHERE case_id = $1 FOR UPDATE", case_id
            )
            if case_state is None:
                raise ApplicationCaseNotFoundError(case_id)
            if (
                action_type == MakerCheckerAction.INCOME_EVIDENCE_OVERRIDE
                and case_state not in {
                    ApplicationCaseState.DRAFT.value,
                    ApplicationCaseState.EVIDENCE_UPLOADED.value,
                }
            ):
                raise ApplicationCaseStateError(
                    "Income overrides can only be requested before case confirmation."
                )
            if (
                action_type == MakerCheckerAction.POLICY_EXCEPTION_OVERRIDE
                and await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM case_protected_rejections WHERE case_id = $1)",
                    case_id,
                )
            ):
                raise ApplicationCaseStateError(
                    "Fraud, sanctions, and PEP rejections cannot be overridden."
                )
            await conn.execute(
                """
                INSERT INTO maker_checker_requests (
                    request_id, case_id, action_type, payload_json, status, maker_user_id,
                    maker_reason, created_at, expires_at
                ) VALUES ($1, $2, $3, $4::jsonb, 'PENDING', $5, $6, $7, $8)
                """,
                record.request_id,
                case_id,
                action_type.value,
                json.dumps(payload),
                maker_user_id,
                maker_reason,
                created_at,
                expires_at,
            )
            item_type = (
                ReviewItemType.POLICY_EXCEPTION
                if action_type == MakerCheckerAction.POLICY_EXCEPTION_OVERRIDE
                else ReviewItemType.MAKER_CHECKER_APPROVAL
            )
            await self._insert_review_queue_item(conn, build_review_queue_item(
                case_id=case_id,
                item_type=item_type,
                priority=ReviewPriority.MEDIUM,
                source_key=f"maker-checker:{record.request_id}",
                reason_codes=[action_type.value],
                initiated_by_user_id=maker_user_id,
                now=created_at,
            ))
            await self._insert_audit_event(
                conn,
                SecurityAuditEvent(
                    event_id=str(uuid.uuid4()),
                    event_type="MAKER_CHECKER_REQUESTED",
                    actor_user_id=maker_user_id,
                    actor_role=maker_role,
                    case_id=case_id,
                    target_id=record.request_id,
                    outcome="PENDING",
                    mfa_verified=mfa_verified,
                    metadata={"action_type": action_type.value},
                    created_at=created_at,
                ),
            )
        return record

    async def get_maker_checker_request(self, request_id: str) -> MakerCheckerRequest | None:
        row = await self.pool.fetchrow(
            f"{self._maker_checker_select()} WHERE request_id = $1", request_id
        )
        return self._maker_checker_from_row(row) if row is not None else None

    async def list_maker_checker_requests(self, case_id: str) -> list[MakerCheckerRequest]:
        rows = await self.pool.fetch(
            f"{self._maker_checker_select()} WHERE case_id = $1 ORDER BY created_at, request_id",
            case_id,
        )
        return [self._maker_checker_from_row(row) for row in rows]

    async def list_pending_maker_checker_requests(
        self, limit: int = 100
    ) -> list[MakerCheckerRequest]:
        rows = await self.pool.fetch(
            f"{self._maker_checker_select()} WHERE status = 'PENDING' "
            "AND expires_at > NOW() ORDER BY created_at, request_id LIMIT $1",
            limit,
        )
        return [self._maker_checker_from_row(row) for row in rows]

    async def decide_maker_checker_request(
        self,
        request_id: str,
        checker_user_id: str,
        checker_role: UserRole,
        decision: MakerCheckerStatus,
        checker_reason: str,
        decided_at: datetime,
        mfa_verified: bool,
    ) -> MakerCheckerRequest:
        if decision not in {MakerCheckerStatus.APPROVED, MakerCheckerStatus.REJECTED}:
            raise ValueError("A checker must approve or reject a pending request.")
        if not checker_reason.strip():
            raise ValueError("A checker decision requires a written reason.")
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                f"{self._maker_checker_select()} WHERE request_id = $1 FOR UPDATE",
                request_id,
            )
            if row is None:
                raise MakerCheckerNotFoundError(request_id)
            record = self._maker_checker_from_row(row)
            if record.maker_user_id == checker_user_id:
                raise MakerCheckerSeparationError("Maker and checker must be different users.")
            if record.status != MakerCheckerStatus.PENDING:
                raise MakerCheckerStateError("Maker-checker request is no longer pending.")
            await conn.fetchrow(
                "SELECT case_id FROM application_cases WHERE case_id = $1 FOR UPDATE",
                record.case_id,
            )
            if (
                decision == MakerCheckerStatus.APPROVED
                and record.action_type == MakerCheckerAction.POLICY_EXCEPTION_OVERRIDE
                and await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM case_protected_rejections WHERE case_id = $1)",
                    record.case_id,
                )
            ):
                raise MakerCheckerStateError(
                    "Fraud, sanctions, and PEP rejections cannot be overridden."
                )
            if record.expires_at <= decided_at:
                status_value = MakerCheckerStatus.EXPIRED
                await conn.execute(
                    "UPDATE maker_checker_requests SET status = 'EXPIRED', decided_at = $2 "
                    "WHERE request_id = $1",
                    request_id,
                    decided_at,
                )
            else:
                status_value = decision
                await conn.execute(
                    "UPDATE maker_checker_requests SET status = $2, checker_user_id = $3, "
                    "checker_reason = $4, decided_at = $5 WHERE request_id = $1",
                    request_id,
                    decision.value,
                    checker_user_id,
                    checker_reason,
                    decided_at,
                )
            await self._insert_audit_event(
                conn,
                SecurityAuditEvent(
                    event_id=str(uuid.uuid4()),
                    event_type="MAKER_CHECKER_DECIDED",
                    actor_user_id=checker_user_id,
                    actor_role=checker_role,
                    case_id=record.case_id,
                    target_id=request_id,
                    outcome=status_value.value,
                    mfa_verified=mfa_verified,
                    metadata={"action_type": record.action_type.value},
                    created_at=decided_at,
                ),
            )
            refreshed = await conn.fetchrow(
                f"{self._maker_checker_select()} WHERE request_id = $1", request_id
            )
            assert refreshed is not None
            return self._maker_checker_from_row(refreshed)

    async def append_security_audit_event(self, event: SecurityAuditEvent) -> None:
        async with self._verification_transaction() as conn:
            await self._insert_audit_event(conn, event)

    async def get(
        self, decision_id: str, *, visible_to_user_id: str | None = None
    ) -> DecisionRecord | None:
        if visible_to_user_id is None:
            raw = await self.pool.fetchval(
                "SELECT record::text FROM decisions WHERE decision_id = $1", decision_id
            )
        else:
            raw = await self.pool.fetchval(
                "SELECT record::text FROM decisions WHERE decision_id = $1 AND decided_by = $2",
                decision_id,
                visible_to_user_id,
            )
        return DecisionRecord.model_validate_json(raw) if raw is not None else None

    async def list(
        self,
        limit: int = 50,
        offset: int = 0,
        application_id: str | None = None,
        decision: UnderwritingDecision | None = None,
        visible_to_user_id: str | None = None,
    ) -> DecisionPage:
        where: list[str] = []
        params: list[Any] = []
        if application_id:
            params.append(application_id)
            where.append(f"application_id = ${len(params)}")
        if decision:
            params.append(decision.value)
            where.append(f"decision = ${len(params)}")
        if visible_to_user_id is not None:
            params.append(visible_to_user_id)
            where.append(f"decided_by = ${len(params)}")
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
