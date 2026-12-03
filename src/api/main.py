"""
FastAPI web gateway for the automated underwriting pipeline.

Routes are thin: authentication/authorisation, validation and HTTP concerns live here, while all
decision logic lives in ``PipelineOrchestrator`` (src/engine/orchestrator.py).
"""

import asyncio
import hashlib
import io
import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal

from fastapi import (
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from src.api.auth import AuthenticatedUser, RoleChecker, UserRole, require_mfa
from src.api.middleware import RequestContextMiddleware, enforce_rate_limit
from src.common.config import settings
from src.common.identity_schemas import (
    IdentityRecord,
    MakerCheckerAction,
    MakerCheckerCreateRequest,
    MakerCheckerDecisionRequest,
    MakerCheckerRequest,
    MakerCheckerStatus,
    PolicyExceptionPayload,
    SecurityAuditEvent,
    UserAccessUpdateRequest,
    UserProvisionRequest,
)
from src.common.logger import get_logger, request_id_ctx
from src.common.schemas import (
    ApplicationCase,
    ApplicationCaseState,
    CaseEvaluation,
    ComponentHealth,
    ConfirmCaseRequest,
    ConfirmedInputSnapshot,
    CreateCaseRequest,
    DecisionPage,
    DecisionRecord,
    DocumentExtractionResponse,
    DocumentFieldCorrection,
    DocumentFieldCorrectionRequest,
    DocumentScanStatus,
    EvidenceReconciliation,
    FinalizationRequest,
    IncomeOverride,
    OutboxReadiness,
    ReadinessReport,
    ReviewEvidenceRef,
    ReviewItemType,
    ReviewPriority,
    ReviewQueueItem,
    ReviewQueueResolutionRequest,
    ReviewQueueStatus,
    StoredDocumentExtraction,
    UnderwritingDecision,
    WorkflowCapabilities,
)
from src.common.telemetry import metrics_registry
from src.common.ubo_schemas import UBOVerificationTrigger
from src.common.verification_schemas import (
    KYCVerificationTrigger,
    ScreeningTriageRequest,
    VerificationRequest,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.decision_store import (
    ApplicationCaseEvidenceError,
    ApplicationCaseNotFoundError,
    ApplicationCaseStateError,
    DecisionRepository,
    DocumentExtractionForbiddenError,
    DocumentExtractionNotConfirmableError,
    DocumentExtractionNotFoundError,
    DocumentNotCleanError,
    EvaluationIdempotencyConflictError,
    FinalizationConflictError,
    FinalizationProviderUnavailableError,
    FraudMatchNonOverridableError,
    IdentityConflictError,
    IdentityLastAdminError,
    IdentityNotFoundError,
    MakerCheckerNotFoundError,
    MakerCheckerSeparationError,
    MakerCheckerStateError,
    OutboxEventNotFoundError,
    OutboxEventReplayConflictError,
    ReviewQueueConflictError,
    ReviewQueueForbiddenError,
    ReviewQueueItemNotFoundError,
    SanctionsMatchNonOverridableError,
    VerificationIdempotencyConflictError,
    VerificationRequestNotFoundError,
    create_decision_store,
)
from src.engine.fraud_assessment import ForensicDocument, fraud_adapter
from src.engine.kyc_local import (
    DeterministicIndianKYCAdapter,
    build_kyc_attributes,
    pan_mask,
)
from src.engine.orchestrator import (
    CaseAuthorizationError,
    PipelineOrchestrator,
    VerificationIncompleteError,
    VerificationProviderUnavailableError,
    income_evidence_claim_values,
    income_evidence_references,
)
from src.engine.outbox import OutboxEvent, OutboxStatus
from src.engine.review_queue import build_review_queue_item
from src.engine.sanctions_pep import screening_adapter
from src.engine.ubo_verification import screen_resolved_owners, ubo_adapter
from src.ui.bff import router as bff_router
from src.vision.document_service import (
    DocumentObjectStorage,
    DocumentPageLimitExceededError,
    DocumentService,
    DocumentTooLargeError,
    DocumentVisionError,
    InvalidDocumentError,
    MalwareDetectedError,
    MalwareScannerUnavailableError,
    UnsupportedDocumentError,
    create_document_storage,
    extract_document_candidates,
    extraction_response,
    render_document_pages,
    sha256_checksum,
    verify_document_integrity,
)
from src.vision.scanner import MalwareScanner, create_malware_scanner

logger = get_logger("api")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # PostgreSQL (DATABASE_URL) is required. Fails fast if it is missing or unreachable.
    store = create_decision_store()
    await store.aopen()
    app.state.store = store
    app.state.orchestrator = PipelineOrchestrator(store=store)
    app.state.document_storage = create_document_storage()
    app.state.malware_scanner = create_malware_scanner()
    logger.info(
        "startup",
        extra={
            "environment": settings.environment,
            "llm_review": settings.llm_review_enabled,
            "decision_store": store.backend,
            "document_storage": app.state.document_storage is not None,
        },
    )
    try:
        yield
    finally:
        # Graceful shutdown: uvicorn drains in-flight requests on SIGTERM, then we close the DB.
        await store.aclose()
        logger.info("shutdown")


app = FastAPI(
    title="Aegis Underwriting API",
    description=(
        "Deterministic, explainable loan underwriting with a non-binding LLM advisory review. "
        "Authenticate human workflows with an individual OIDC Bearer JWT."
    ),
    version="1.1.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.docs_enabled else None,
    redoc_url="/redoc" if settings.docs_enabled else None,
    openapi_url="/openapi.json" if settings.docs_enabled else None,
)
app.include_router(bff_router)


@app.middleware("http")
async def sanitize_unhandled_errors(request: Request, call_next: RequestResponseEndpoint) -> Response:
    """Global error boundary: logs the traceback, returns a generic body with the request id."""
    try:
        return await call_next(request)
    except Exception:
        logger.exception("unhandled_error")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error", "request_id": request_id_ctx.get()},
        )


# --- Middleware (last added is outermost): CORS -> RequestContext -> error boundary -> routes ---
app.add_middleware(RequestContextMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID",
        "X-Correlation-ID", "X-CSRF-Token",
    ],
    expose_headers=["X-Request-ID", "X-Correlation-ID"],
)


# --- RBAC Role Guards ---
allow_underwriting = RoleChecker(
    [UserRole.ADMIN, UserRole.UNDERWRITER, UserRole.SENIOR_UNDERWRITER]
)
allow_reviewing = RoleChecker(
    [UserRole.ADMIN, UserRole.SENIOR_UNDERWRITER, UserRole.CHECKER]
)
allow_compliance_triage = RoleChecker([UserRole.ADMIN, UserRole.SENIOR_UNDERWRITER])
allow_admin = RoleChecker([UserRole.ADMIN])
allow_outbox_read = RoleChecker([UserRole.ADMIN, UserRole.AUDITOR])
allow_audit_read = RoleChecker(
    [UserRole.ADMIN, UserRole.UNDERWRITER, UserRole.SENIOR_UNDERWRITER, UserRole.AUDITOR]
)
allow_any_authenticated_role = RoleChecker(list(UserRole))
allow_review_queue_claim = RoleChecker(
    [UserRole.ADMIN, UserRole.UNDERWRITER, UserRole.SENIOR_UNDERWRITER, UserRole.CHECKER]
)
allow_review_queue_read = RoleChecker(
    [
        UserRole.ADMIN, UserRole.UNDERWRITER, UserRole.SENIOR_UNDERWRITER,
        UserRole.CHECKER, UserRole.AUDITOR,
    ]
)
allow_review_queue_resolution = RoleChecker(
    [UserRole.ADMIN, UserRole.SENIOR_UNDERWRITER, UserRole.CHECKER]
)

_SAFE_PROVIDER_METRIC_IDS = {
    "local-indian-kyc-v1": "local_kyc",
    "opensanctions-yente": "opensanctions",
    "local-watchlist-screener-v1": "local_watchlist",
    "external-fraud-rest-v1": "external_fraud",
    "local-fraud-forensics-v1": "local_fraud",
    "corporate-registry-ubo-rest-v1": "external_ubo",
    "local-ubo-graph-v1": "local_ubo",
}


def _record_verification_metric(result: VerificationResult) -> None:
    check_type = (
        "sanctions_pep"
        if result.verification_type in {VerificationType.SANCTIONS, VerificationType.PEP}
        else result.verification_type.value.lower()
    )
    metrics_registry.inc_counter(
        "aegis_verification_checks_total",
        {
            "check_type": check_type,
            "provider_id": _SAFE_PROVIDER_METRIC_IDS.get(result.provider_id, "other"),
            "status": result.status.value,
        },
    )


@app.exception_handler(ApplicationCaseNotFoundError)
@app.exception_handler(DocumentExtractionNotFoundError)
async def not_found_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "Case or document not found."})


@app.exception_handler(ApplicationCaseStateError)
@app.exception_handler(ApplicationCaseEvidenceError)
@app.exception_handler(DocumentExtractionNotConfirmableError)
async def case_conflict_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(EvaluationIdempotencyConflictError)
async def evaluation_idempotency_conflict_handler(
    request: Request, exc: EvaluationIdempotencyConflictError
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": {"code": "evaluation_idempotency_conflict", "message": str(exc)}},
    )


@app.exception_handler(DocumentNotCleanError)
async def document_not_clean_handler(request: Request, exc: DocumentNotCleanError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "detail": {
                "code": "document_not_clean",
                "message": "Document must pass malware scanning before use.",
            }
        },
    )


@app.exception_handler(MakerCheckerNotFoundError)
async def maker_checker_not_found_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "Maker-checker request not found."})


@app.exception_handler(ReviewQueueItemNotFoundError)
async def review_queue_not_found_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={"detail": {"code": "review_item_not_found", "message": "Review item not found."}},
    )


@app.exception_handler(ReviewQueueForbiddenError)
async def review_queue_forbidden_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"detail": {"code": "review_queue_forbidden", "message": str(exc)}},
    )


@app.exception_handler(ReviewQueueConflictError)
async def review_queue_conflict_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": {"code": "review_queue_conflict", "message": str(exc)}},
    )


@app.exception_handler(MakerCheckerSeparationError)
async def maker_checker_separation_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"detail": {"code": "maker_checker_separation", "message": str(exc)}},
    )


@app.exception_handler(MakerCheckerStateError)
async def maker_checker_state_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(IdentityConflictError)
@app.exception_handler(IdentityLastAdminError)
async def identity_conflict_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(VerificationIdempotencyConflictError)
async def verification_idempotency_conflict_handler(
    request: Request, exc: VerificationIdempotencyConflictError
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "detail": {
                "code": "idempotency_key_conflict",
                "message": str(exc),
            }
        },
    )


@app.exception_handler(SanctionsMatchNonOverridableError)
async def sanctions_non_overridable_handler(
    request: Request, exc: SanctionsMatchNonOverridableError
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": {"code": "sanctions_match_non_overridable", "message": str(exc)}},
    )


@app.exception_handler(FraudMatchNonOverridableError)
async def fraud_non_overridable_handler(
    request: Request, exc: FraudMatchNonOverridableError
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": {"code": "fraud_match_non_overridable", "message": str(exc)}},
    )


@app.exception_handler(VerificationRequestNotFoundError)
async def verification_not_found_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "Verification result not found."})


@app.exception_handler(IdentityNotFoundError)
async def identity_not_found_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "User identity not found."})


@app.exception_handler(CaseAuthorizationError)
@app.exception_handler(DocumentExtractionForbiddenError)
async def case_forbidden_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=403, content={"detail": "Not authorized for this operation."})


@app.exception_handler(FinalizationConflictError)
async def finalization_conflict_handler(
    request: Request, exc: FinalizationConflictError
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": {"code": exc.error_code, "message": str(exc)}},
    )


@app.exception_handler(FinalizationProviderUnavailableError)
async def finalization_provider_unavailable_handler(
    request: Request, exc: FinalizationProviderUnavailableError
) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "detail": {
                "code": "finalization_provider_unavailable",
                "message": str(exc),
            }
        },
    )


@app.exception_handler(VerificationProviderUnavailableError)
async def verification_provider_unavailable_handler(
    request: Request, exc: VerificationProviderUnavailableError
) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "detail": {
                "code": "verification_provider_unavailable",
                "message": str(exc),
                "reason_codes": exc.reason_codes,
            }
        },
    )


@app.exception_handler(VerificationIncompleteError)
async def verification_incomplete_handler(
    request: Request, exc: VerificationIncompleteError
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "detail": {
                "code": "verification_incomplete",
                "message": str(exc),
                "reason_codes": exc.reason_codes,
            }
        },
    )


def get_orchestrator(request: Request) -> PipelineOrchestrator:
    return request.app.state.orchestrator


def get_store(request: Request) -> DecisionRepository:
    return request.app.state.store


def get_document_storage(request: Request) -> DocumentObjectStorage | None:
    return request.app.state.document_storage


def get_malware_scanner(request: Request) -> MalwareScanner:
    return request.app.state.malware_scanner


async def _enqueue_verification_review(
    store: DecisionRepository,
    result: VerificationResult,
    initiator_user_id: str | None,
    snapshot_id: str | None = None,
) -> None:
    if result.status not in {
        VerificationStatus.NEEDS_REVIEW,
        VerificationStatus.POTENTIAL_MATCH,
        VerificationStatus.UNAVAILABLE,
        VerificationStatus.ERROR,
    }:
        return
    outage = result.status in {VerificationStatus.UNAVAILABLE, VerificationStatus.ERROR}
    item = build_review_queue_item(
        case_id=result.case_id,
        snapshot_id=(
            str(result.normalization_metadata["snapshot_id"])
            if result.normalization_metadata.get("snapshot_id") else snapshot_id
        ),
        item_type=ReviewItemType.PROVIDER_OUTAGE if outage else ReviewItemType.VERIFICATION_NEEDS_REVIEW,
        priority=ReviewPriority.HIGH if outage or result.status == VerificationStatus.POTENTIAL_MATCH
        else ReviewPriority.MEDIUM,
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
        initiated_by_user_id=initiator_user_id,
        now=result.checked_at,
    )
    await store.enqueue_review_queue_item(item)


async def _enqueue_confirmation_reviews(
    store: DecisionRepository,
    snapshot: ConfirmedInputSnapshot,
    documents: list[StoredDocumentExtraction],
    initiator_user_id: str,
) -> None:
    for index, reference in enumerate(snapshot.evidence_reconciliation):
        if reference.reconciliation_status != "UNCORROBORATED_MANUAL_ENTRY":
            continue
        item = build_review_queue_item(
            case_id=snapshot.case_id,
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
            initiated_by_user_id=initiator_user_id,
            now=snapshot.confirmed_at,
        )
        await store.enqueue_review_queue_item(item)

    referenced_documents = {item.document_id for item in snapshot.evidence_reconciliation}
    for document in documents:
        if document.document_id not in referenced_documents:
            continue
        low_confidence = [
            getattr(document.candidates, field)
            for field in (
                "monthly_income", "monthly_liabilities", "liquid_reserves",
                "collateral_value", "annual_operating_income", "annual_debt_service",
            )
            if getattr(document.candidates, field).value is not None
            and getattr(document.candidates, field).confidence is not None
            and getattr(document.candidates, field).confidence < 0.5
        ]
        if not low_confidence:
            continue
        item = build_review_queue_item(
            case_id=snapshot.case_id,
            snapshot_id=snapshot.snapshot_id,
            item_type=ReviewItemType.LOW_CONFIDENCE_EXTRACTION,
            priority=ReviewPriority.MEDIUM,
            source_key=f"confirmation:{snapshot.snapshot_id}:low-confidence:{document.document_id}",
            reason_codes=["VISION_CONFIDENCE_BELOW_0_5"],
            evidence_refs=[
                ReviewEvidenceRef(
                    document_id=document.document_id,
                    page_number=candidate.page_number,
                )
                for candidate in low_confidence
            ],
            initiated_by_user_id=initiator_user_id,
            now=snapshot.confirmed_at,
        )
        await store.enqueue_review_queue_item(item)


def _safe_filename(filename: str | None) -> str:
    basename = (filename or "document").replace("\\", "/").rsplit("/", 1)[-1]
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", basename).strip("._")[:128]
    return sanitized or "document"


def _document_response(record: StoredDocumentExtraction) -> DocumentExtractionResponse:
    return DocumentExtractionResponse.model_validate(extraction_response(record))


def _can_read_document(user: AuthenticatedUser, record: StoredDocumentExtraction) -> bool:
    return (
        user.role in {UserRole.ADMIN, UserRole.AUDITOR}
        or user.user_id == record.uploaded_by
    )


async def _stream_document(
    extraction: StoredDocumentExtraction,
    storage: DocumentObjectStorage | None,
    store: DecisionRepository,
    actor: AuthenticatedUser,
    *,
    case_id: str | None = None,
    inline: bool = False,
) -> StreamingResponse:
    if extraction.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Document retention period has expired.")
    content = await _read_clean_document(
        extraction, storage, store, actor, case_id=case_id
    )
    return StreamingResponse(
        io.BytesIO(content),
        media_type=extraction.content_type,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": (
                f'{"inline" if inline else "attachment"}; filename="{extraction.filename}"'
            ),
        },
    )


async def _read_clean_document(
    extraction: StoredDocumentExtraction,
    storage: DocumentObjectStorage | None,
    store: DecisionRepository,
    actor: AuthenticatedUser,
    *,
    case_id: str | None = None,
) -> bytes:
    if extraction.scan_status != DocumentScanStatus.CLEAN:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "document_not_clean",
                "message": "Document must pass malware scanning before use.",
            },
        )
    if storage is None:
        raise HTTPException(status_code=503, detail="Private document storage is not configured.")
    try:
        content = await asyncio.to_thread(storage.get_document, extraction.object_key)
    except Exception as exc:
        logger.error("document_storage_download_failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(status_code=503, detail="Private document storage is unavailable.") from None
    if not verify_document_integrity(extraction, content):
        observed_checksum = sha256_checksum(content)
        logger.error(
            "document_integrity_mismatch",
            extra={"document_id": extraction.document_id, "case_id": case_id},
        )
        await store.append_security_audit_event(SecurityAuditEvent(
            event_id=str(uuid.uuid4()),
            event_type="DOCUMENT_INTEGRITY_MISMATCH",
            actor_user_id=actor.user_id,
            actor_role=actor.role,
            case_id=case_id,
            target_id=extraction.document_id,
            outcome="BLOCKED",
            mfa_verified=actor.mfa_verified,
            metadata={
                "stored_sha256": extraction.sha256_checksum,
                "observed_sha256": observed_checksum,
            },
            created_at=datetime.now(timezone.utc),
        ))
        await store.update_document_extraction(extraction.model_copy(update={
            "scan_status": DocumentScanStatus.SCAN_ERROR,
            "scan_threat_name": "integrity_mismatch",
        }))
        raise HTTPException(
            status_code=409,
            detail={
                "code": "document_integrity_mismatch",
                "message": "Stored document integrity verification failed.",
            },
        )
    return content


# --- Probes ---
@app.get("/health", tags=["ops"])
async def health_check() -> dict:
    """Public liveness probe for Modal and uptime monitors."""
    return {"status": "alive"}


async def _build_readiness_report(
    store: DecisionRepository,
    storage: DocumentObjectStorage | None,
    scanner: MalwareScanner,
) -> ReadinessReport:
    is_dev = settings.environment in {"development", "test"}
    started = asyncio.get_running_loop().time()
    try:
        database_healthy = bool(await store.aping())
    except Exception as exc:
        database_healthy = False
        logger.warning(
            "readiness_component_unavailable",
            extra={"component": "database", "error_type": type(exc).__name__},
        )
    database = ComponentHealth(
        status="HEALTHY" if database_healthy else "UNAVAILABLE",
        latency_ms=round((asyncio.get_running_loop().time() - started) * 1000, 1),
    )

    if not settings.document_storage_configured:
        object_storage = ComponentHealth(status="NOT_CONFIGURED")
    elif storage is None:
        object_storage = ComponentHealth(status="UNAVAILABLE")
    else:
        head_bucket = getattr(storage, "head_bucket", None)
        if not callable(head_bucket):
            object_storage = ComponentHealth(status="UNAVAILABLE")
        else:
            storage_started = asyncio.get_running_loop().time()
            try:
                await asyncio.wait_for(asyncio.to_thread(head_bucket), timeout=2.5)
            except Exception as exc:
                object_storage = ComponentHealth(
                    status="UNAVAILABLE",
                    latency_ms=round(
                        (asyncio.get_running_loop().time() - storage_started) * 1000, 1
                    ),
                )
                logger.warning(
                    "readiness_component_unavailable",
                    extra={"component": "object_storage", "error_type": type(exc).__name__},
                )
            else:
                object_storage = ComponentHealth(
                    status="HEALTHY",
                    latency_ms=round(
                        (asyncio.get_running_loop().time() - storage_started) * 1000, 1
                    ),
                )

    if settings.clamav_host is None:
        scanner_health = ComponentHealth(
            status="LOCAL_HEURISTIC_DEV_ONLY" if is_dev else "UNAVAILABLE"
        )
    else:
        health_check = getattr(scanner, "health_check", None)
        scanner_started = asyncio.get_running_loop().time()
        try:
            scanner_reachable = bool(
                callable(health_check)
                and await asyncio.wait_for(asyncio.to_thread(health_check), timeout=2.5)
            )
        except Exception as exc:
            scanner_reachable = False
            logger.warning(
                "readiness_component_unavailable",
                extra={"component": "malware_scanner", "error_type": type(exc).__name__},
            )
        scanner_health = ComponentHealth(
            status="CLAMAV_CONFIGURED" if scanner_reachable else "UNAVAILABLE",
            latency_ms=round(
                (asyncio.get_running_loop().time() - scanner_started) * 1000, 1
            ),
        )

    if settings.sanctions_provider_mode == "opensanctions" and (
        settings.opensanctions_base_url and settings.opensanctions_api_key
    ):
        sanctions_status = "LIVE_CONFIGURED"
    elif is_dev and settings.sanctions_provider_mode == "local_watchlist":
        sanctions_status = "LOCAL_DETERMINISTIC_DEV_ONLY"
    else:
        sanctions_status = "UNCONFIGURED"

    if settings.fraud_provider_mode == "rest" and (
        settings.fraud_provider_base_url and settings.fraud_provider_api_key
    ):
        fraud_status = "LIVE_CONFIGURED"
    elif is_dev and settings.fraud_provider_mode == "local_forensics":
        fraud_status = "LOCAL_DETERMINISTIC_DEV_ONLY"
    else:
        fraud_status = "UNCONFIGURED"

    if settings.ubo_provider_mode == "rest" and (
        settings.ubo_provider_base_url and settings.ubo_provider_api_key
    ):
        ubo_status = "LIVE_CONFIGURED"
    elif is_dev and settings.ubo_provider_mode == "local_graph":
        ubo_status = "LOCAL_DETERMINISTIC_DEV_ONLY"
    else:
        ubo_status = "UNCONFIGURED"

    verification_providers = {
        "kyc": ComponentHealth(
            status="LOCAL_DETERMINISTIC_DEV_ONLY" if is_dev else "UNCONFIGURED"
        ),
        "sanctions_pep": ComponentHealth(status=sanctions_status),
        "fraud": ComponentHealth(status=fraud_status),
        "ubo": ComponentHealth(status=ubo_status),
    }

    if database_healthy:
        try:
            backlog = await store.outbox_backlog_counts()
            outbox = OutboxReadiness(status="HEALTHY", **backlog)
            metrics_registry.set_gauge(
                "aegis_outbox_pending_events", float(backlog["pending_count"])
            )
            metrics_registry.set_gauge(
                "aegis_outbox_dead_letter_backlog",
                float(backlog["dead_letter_count"]),
            )
        except Exception as exc:
            outbox = OutboxReadiness(status="UNAVAILABLE")
            logger.warning(
                "readiness_component_unavailable",
                extra={"component": "outbox", "error_type": type(exc).__name__},
            )
    else:
        outbox = OutboxReadiness(status="UNAVAILABLE")

    storage_available = object_storage.status == "HEALTHY"
    scanner_available = scanner_health.status in {
        "CLAMAV_CONFIGURED", "LOCAL_HEURISTIC_DEV_ONLY"
    }
    providers_available = all(
        component.status == "LIVE_CONFIGURED"
        or (is_dev and component.status == "LOCAL_DETERMINISTIC_DEV_ONLY")
        for component in verification_providers.values()
    )
    can_evaluate = (
        database_healthy
        and storage_available
        and scanner_available
        and providers_available
        and outbox.status == "HEALTHY"
    )
    capabilities = WorkflowCapabilities(
        can_upload_documents=database_healthy and storage_available and scanner_available,
        can_evaluate_cases=can_evaluate,
        can_finalize_cases=can_evaluate,
    )
    required_dependencies_unavailable = (
        not database_healthy
        or (
            not is_dev
            and (
                object_storage.status != "HEALTHY"
                or scanner_health.status != "CLAMAV_CONFIGURED"
            )
        )
    )
    status_value: Literal["ready", "degraded", "not_ready"] = (
        "not_ready"
        if required_dependencies_unavailable
        else (
            "ready"
            if all((
                capabilities.can_upload_documents,
                capabilities.can_evaluate_cases,
                capabilities.can_finalize_cases,
            ))
            else "degraded"
        )
    )
    return ReadinessReport(
        status=status_value,
        database=database,
        object_storage=object_storage,
        malware_scanner=scanner_health,
        verification_providers=verification_providers,
        outbox=outbox,
        workflow_capabilities=capabilities,
    )


@app.get("/ready", response_model=ReadinessReport, tags=["ops"])
async def readiness_check(
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
    scanner: MalwareScanner = Depends(get_malware_scanner),
) -> JSONResponse:
    report = await _build_readiness_report(store, storage, scanner)
    return JSONResponse(
        status_code=503 if report.status == "not_ready" else 200,
        content=report.model_dump(mode="json"),
    )


@app.get("/metrics", tags=["ops"], dependencies=[Depends(allow_outbox_read)])
async def metrics_endpoint() -> PlainTextResponse:
    return PlainTextResponse(
        metrics_registry.prometheus_text(),
        media_type="text/plain; version=0.0.4",
    )


@app.get("/admin/ops/summary", tags=["ops"])
async def operations_summary(
    _: AuthenticatedUser = Depends(allow_outbox_read),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
    scanner: MalwareScanner = Depends(get_malware_scanner),
) -> dict:
    report = await _build_readiness_report(store, storage, scanner)
    return {
        "readiness": report.model_dump(mode="json"),
        "metrics": metrics_registry.snapshot(),
    }


@app.get("/auth/me", response_model=AuthenticatedUser, tags=["auth"])
async def read_current_user(
    current_user: AuthenticatedUser = Depends(allow_any_authenticated_role),
) -> AuthenticatedUser:
    """Returns the authenticated caller's identity and assigned RBAC role."""
    return current_user


@app.get(
    "/admin/users",
    response_model=list[IdentityRecord],
    tags=["identity administration"],
    dependencies=[Depends(require_mfa)],
)
async def list_user_identities(
    limit: int = Query(100, ge=1, le=500),
    _: AuthenticatedUser = Depends(allow_admin),
    store: DecisionRepository = Depends(get_store),
) -> list[IdentityRecord]:
    return await store.list_user_identities(limit)


@app.post(
    "/admin/users",
    response_model=IdentityRecord,
    tags=["identity administration"],
    dependencies=[Depends(enforce_rate_limit), Depends(require_mfa)],
)
async def provision_user_identity(
    request: UserProvisionRequest,
    actor: AuthenticatedUser = Depends(allow_admin),
    store: DecisionRepository = Depends(get_store),
) -> IdentityRecord:
    return await store.create_user_identity(
        request.external_subject,
        request.email,
        request.display_name,
        request.role,
        actor.user_id,
        actor.role,
        request.reason,
    )


@app.patch(
    "/admin/users/{user_id}",
    response_model=IdentityRecord,
    tags=["identity administration"],
    dependencies=[Depends(enforce_rate_limit), Depends(require_mfa)],
)
async def update_user_identity(
    user_id: str,
    request: UserAccessUpdateRequest,
    actor: AuthenticatedUser = Depends(allow_admin),
    store: DecisionRepository = Depends(get_store),
) -> IdentityRecord:
    if user_id == actor.user_id:
        raise HTTPException(
            status_code=409,
            detail={"code": "self_access_change_denied", "message": "Use a different administrator to change your own access."},
        )
    return await store.update_user_identity(
        user_id,
        request.role,
        request.is_active,
        request.mfa_enabled,
        actor.user_id,
        actor.role,
        datetime.now(timezone.utc),
        request.reason,
    )


@app.get(
    "/admin/outbox",
    response_model=list[OutboxEvent],
    tags=["outbox administration"],
)
async def list_outbox_events(
    status_filter: OutboxStatus | None = Query(default=None, alias="status"),
    aggregate_id: str | None = Query(default=None, min_length=1, max_length=128),
    limit: int = Query(default=100, ge=1, le=500),
    _: AuthenticatedUser = Depends(allow_outbox_read),
    store: DecisionRepository = Depends(get_store),
) -> list[OutboxEvent]:
    return await store.list_outbox_events(status_filter, aggregate_id, limit)


@app.post(
    "/admin/outbox/{event_id}/replay",
    response_model=OutboxEvent,
    tags=["outbox administration"],
    dependencies=[Depends(require_mfa)],
)
async def replay_outbox_event(
    event_id: str,
    actor: AuthenticatedUser = Depends(allow_admin),
    store: DecisionRepository = Depends(get_store),
) -> OutboxEvent:
    now = datetime.now(timezone.utc)
    audit_event = SecurityAuditEvent(
        event_id=str(uuid.uuid4()),
        event_type="OUTBOX_EVENT_REPLAYED",
        actor_user_id=actor.user_id,
        actor_role=actor.role,
        target_id=event_id,
        outcome="REPLAYED",
        mfa_verified=actor.mfa_verified,
        request_id=request_id_ctx.get(),
        created_at=now,
    )
    try:
        return await store.replay_outbox_event(event_id, audit_event)
    except OutboxEventNotFoundError:
        raise HTTPException(status_code=404, detail="Outbox event not found.") from None
    except OutboxEventReplayConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "outbox_replay_conflict", "message": str(exc)},
        ) from None


# --- Underwriting ---
@app.post("/underwrite", tags=["underwriting"], deprecated=True)
@app.post("/underwrite/pdf", tags=["underwriting"], deprecated=True)
@app.post("/underwrite/document", tags=["underwriting"], deprecated=True)
@app.post("/underwrite/document/confirm", tags=["underwriting"], deprecated=True)
async def disabled_direct_underwriting(
    _: AuthenticatedUser = Depends(allow_underwriting),
) -> None:
    raise HTTPException(status_code=410, detail="Direct underwriting is disabled; use the case workflow.")


async def _process_document_upload(
    file: UploadFile,
    current_user: AuthenticatedUser,
    store: DecisionRepository,
    storage: DocumentObjectStorage | None,
    scanner: MalwareScanner,
    *,
    case_id: str | None = None,
) -> DocumentExtractionResponse:
    """Extract evidence-backed candidates only; this endpoint never creates a decision."""
    if storage is None:
        raise HTTPException(status_code=503, detail="Private document storage is not configured.")

    max_bytes = int(settings.max_upload_mb * 1024 * 1024)
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail=f"File exceeds {settings.max_upload_mb} MB.")
    try:
        record = await DocumentService(
            storage=storage,
            scanner=scanner,
            max_upload_bytes=max_bytes,
            max_pages=settings.max_document_pages,
            retention_days=settings.document_retention_days,
            vision_extractor=extract_document_candidates,
        ).process_upload(
            content,
            filename=_safe_filename(file.filename),
            claimed_content_type=file.content_type or "",
            uploaded_by=current_user.user_id,
            actor_role=current_user.role,
            mfa_verified=current_user.mfa_verified,
            store=store,
            case_id=case_id,
        )
    except MalwareDetectedError:
        raise HTTPException(
            status_code=422,
            detail={"code": "malware_detected", "message": "Malware or suspicious content was detected."},
        ) from None
    except MalwareScannerUnavailableError:
        raise HTTPException(
            status_code=503,
            detail={"code": "malware_scanner_unavailable", "message": "Document scanning is unavailable."},
        ) from None
    except UnsupportedDocumentError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from None
    except DocumentPageLimitExceededError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except DocumentTooLargeError:
        raise HTTPException(status_code=413, detail=f"File exceeds {settings.max_upload_mb} MB.") from None
    except InvalidDocumentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except asyncio.TimeoutError:
        logger.warning("document_vision_timeout")
        raise HTTPException(status_code=504, detail="Vision extraction timed out.") from None
    except DocumentVisionError as exc:
        logger.error("document_vision_extraction_failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(status_code=502, detail="Vision extraction failed.") from None

    return _document_response(record)


@app.post(
    "/documents/extract",
    response_model=DocumentExtractionResponse,
    tags=["documents"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def extract_document(
    file: UploadFile = File(..., description="PDF, PNG or JPEG financial document"),
    current_user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
    scanner: MalwareScanner = Depends(get_malware_scanner),
) -> DocumentExtractionResponse:
    """Extract evidence-backed candidates only; this endpoint never creates a decision."""
    return await _process_document_upload(file, current_user, store, storage, scanner)


@app.get(
    "/documents/{document_id}",
    response_model=DocumentExtractionResponse,
    tags=["documents"],
)
async def get_document_extraction(
    document_id: str,
    current_user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> DocumentExtractionResponse:
    """Read candidate figures and evidence for an authorized uploaded document."""
    record = await store.get_document_extraction(document_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Document extraction not found.")
    if not _can_read_document(current_user, record):
        raise HTTPException(status_code=403, detail="Not authorized to access this document.")
    if record.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Document retention period has expired.")
    if record.scan_status != DocumentScanStatus.CLEAN:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "document_not_clean",
                "message": "Document must pass malware scanning before use.",
            },
        )
    return _document_response(record)


class LinkCaseDocumentRequest(BaseModel):
    document_id: str = Field(..., min_length=1, max_length=64)


async def _authorized_case(
    case_id: str, user: AuthenticatedUser, store: DecisionRepository, *, write: bool = True,
) -> ApplicationCase:
    case = await store.get_application_case(case_id)
    if case is None:
        raise ApplicationCaseNotFoundError(case_id)
    if user.role != UserRole.ADMIN and not (not write and user.role == UserRole.AUDITOR):
        if case.created_by != user.user_id:
            raise CaseAuthorizationError()
    return case


@app.post("/cases", response_model=ApplicationCase, tags=["cases"],
          dependencies=[Depends(enforce_rate_limit)])
async def create_case(
    request: CreateCaseRequest,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
) -> ApplicationCase:
    now = datetime.now(timezone.utc)
    case = ApplicationCase(
        case_id=str(uuid.uuid4()), applicant_id=request.applicant_id,
        created_by=user.user_id, created_at=now, updated_at=now,
    )
    await store.create_application_case(case)
    return case


@app.get("/cases/{case_id}", response_model=ApplicationCase, tags=["cases"])
async def get_case(
    case_id: str, user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> ApplicationCase:
    return await _authorized_case(case_id, user, store, write=False)


@app.post(
    "/cases/{case_id}/verifications/kyc",
    response_model=VerificationResult,
    tags=["verifications"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def verify_case_kyc(
    case_id: str,
    request: KYCVerificationTrigger,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    _mfa_user: AuthenticatedUser = Depends(require_mfa),
) -> VerificationResult:
    case = await _authorized_case(case_id, user, store)
    if case.state != ApplicationCaseState.CONFIRMED:
        raise ApplicationCaseStateError("KYC requires a confirmed case snapshot.")
    snapshot = await store.get_case_snapshot(case_id)
    if snapshot is None:
        raise ApplicationCaseStateError("KYC requires an active, unexpired confirmed snapshot.")

    now = datetime.now(timezone.utc)
    clean_documents = [
        item.document
        for item in await store.list_case_documents(case_id)
        if item.document.scan_status == DocumentScanStatus.CLEAN
        and item.document.expires_at > now
    ]
    identity_evidence = [
        {
            "document_id": document.document_id,
            **document.candidates.identity.model_dump(mode="json"),
        }
        for document in clean_documents
    ]
    attributes = build_kyc_attributes(
        pan=snapshot.application.pan,
        declared_entity_type=snapshot.application.entity_type,
        applicant_name=snapshot.application.applicant_name,
        date_of_birth=snapshot.application.date_of_birth,
        pin_code=snapshot.application.pin_code,
        address_state=snapshot.application.address_state,
        registered_entity_name=snapshot.application.registered_entity_name,
        clean_documents=identity_evidence,
    )
    context_fingerprint = hashlib.sha256(
        json.dumps(attributes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    verification_request = VerificationRequest(
        case_id=case_id,
        applicant_id=case.applicant_id,
        verification_type=VerificationType.KYC,
        requested_attributes={
            "snapshot_id": snapshot.snapshot_id,
            "context_sha256": context_fingerprint,
        },
        requesting_service="underwriting-api",
        requested_at=now,
        idempotency_key=request.idempotency_key,
        provider_routing_metadata={"initiator_user_id": user.user_id},
    )
    persisted_request = await store.create_verification_request(verification_request)
    existing_result = await store.get_verification_result_for_request(
        case_id, persisted_request.verification_request_id
    )
    if existing_result is not None:
        await _enqueue_verification_review(
            store, existing_result, user.user_id, snapshot.snapshot_id
        )
        return existing_result

    execution_request = persisted_request.model_copy(update={"requested_attributes": attributes})
    result = await DeterministicIndianKYCAdapter().verify(execution_request)
    result = await store.append_verification_result(result)
    _record_verification_metric(result)
    decoded_entity_type = result.match_details.get("decoded_entity_type")
    if not isinstance(decoded_entity_type, str):
        decoded_entity_type = None
    ubo_required = result.match_details.get("ubo_required") is not False
    await store.update_case_kyc_metadata(case_id, decoded_entity_type, ubo_required)
    await store.append_security_audit_event(
        SecurityAuditEvent(
            event_id=str(uuid.uuid4()),
            event_type="LOCAL_KYC_VERIFICATION_COMPLETED",
            actor_user_id=user.user_id,
            actor_role=user.role,
            case_id=case_id,
            target_id=result.verification_result_id,
            outcome=result.status.value,
            mfa_verified=user.mfa_verified,
            request_id=request_id_ctx.get(),
            metadata={
                "provider_id": result.provider_id,
                "reason_codes": result.match_details.get("reason_codes", []),
                "decoded_entity_type": decoded_entity_type,
                "ubo_required": ubo_required,
            },
            created_at=result.checked_at,
        )
    )
    await _enqueue_verification_review(store, result, user.user_id, snapshot.snapshot_id)
    logger.info(
        "local_kyc_verification_completed",
        extra={
            "case_id": case_id,
            "verification_result_id": result.verification_result_id,
            "status": result.status.value,
            "pan": pan_mask(snapshot.application.pan),
        },
    )
    return result


@app.post(
    "/cases/{case_id}/verifications/sanctions-pep",
    response_model=list[VerificationResult],
    tags=["verifications"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def verify_case_sanctions_pep(
    case_id: str,
    request: KYCVerificationTrigger,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
) -> list[VerificationResult]:
    case = await _authorized_case(case_id, user, store)
    if case.state != ApplicationCaseState.CONFIRMED:
        raise ApplicationCaseStateError("Screening requires a confirmed case snapshot.")
    snapshot = await store.get_case_snapshot(case_id)
    if snapshot is None:
        raise ApplicationCaseStateError("Screening requires an active confirmed snapshot.")
    application = snapshot.application
    attrs = {
        "name": (
            application.applicant_name if application.entity_type.value == "INDIVIDUAL"
            else application.registered_entity_name
        ) or "",
        "entity_type": application.entity_type.value,
        "aliases": json.dumps(application.aliases),
        "date_of_birth": application.date_of_birth.isoformat() if application.date_of_birth else "",
        "id_number": application.pan or application.registration_id or "",
        "nationality": application.nationality or "",
    }
    digest = hashlib.sha256(
        json.dumps(attrs, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    results: list[VerificationResult] = []
    async with store.screening_transaction(case_id, snapshot.snapshot_id):
        for screening_type in (VerificationType.SANCTIONS, VerificationType.PEP):
            verification_request = VerificationRequest(
                case_id=case_id, applicant_id=case.applicant_id,
                verification_type=screening_type,
                requested_attributes={"snapshot_id": snapshot.snapshot_id, "context_sha256": digest},
                requesting_service="underwriting-api",
                requested_at=datetime.now(timezone.utc), idempotency_key=request.idempotency_key,
                provider_routing_metadata={"initiator_user_id": user.user_id},
            )
            persisted = await store.create_verification_request(verification_request)
            result = await store.get_verification_result_for_request(
                case_id, persisted.verification_request_id
            )
            if result is None:
                execution_request = persisted.model_copy(update={"requested_attributes": attrs})
                result = await screening_adapter(screening_type, settings).verify(execution_request)
                result = await store.append_verification_result(result)
                _record_verification_metric(result)
                await store.append_security_audit_event(SecurityAuditEvent(
                    event_id=str(uuid.uuid4()), event_type="SCREENING_COMPLETED",
                    actor_user_id=user.user_id, actor_role=user.role, case_id=case_id,
                    target_id=result.verification_result_id, outcome=result.status.value,
                    mfa_verified=user.mfa_verified, request_id=request_id_ctx.get(),
                    metadata={"verification_type": screening_type.value, "provider_id": result.provider_id},
                    created_at=result.checked_at,
                ))
            results.append(result)
    for result in results:
        await _enqueue_verification_review(store, result, user.user_id, snapshot.snapshot_id)
    if any(item.status in {VerificationStatus.ERROR, VerificationStatus.UNAVAILABLE} for item in results):
        raise HTTPException(
            status_code=503,
            detail={"code": "screening_unavailable", "message": "Screening is unavailable."},
        )
    return results


@app.post(
    "/cases/{case_id}/verifications/fraud",
    response_model=VerificationResult,
    tags=["verifications"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def verify_case_fraud(
    case_id: str,
    request: KYCVerificationTrigger,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
) -> VerificationResult:
    case = await _authorized_case(case_id, user, store)
    if case.state != ApplicationCaseState.CONFIRMED:
        raise ApplicationCaseStateError("Fraud assessment requires a confirmed case.")
    snapshot = await store.get_case_snapshot(case_id)
    if snapshot is None:
        raise ApplicationCaseStateError("Fraud assessment requires an active snapshot.")

    async with store.screening_transaction(case_id, snapshot.snapshot_id):
        verification_request = VerificationRequest(
            case_id=case_id, applicant_id=case.applicant_id,
            verification_type=VerificationType.FRAUD,
            requested_attributes={"snapshot_id": snapshot.snapshot_id},
            requesting_service="underwriting-api", requested_at=datetime.now(timezone.utc),
            idempotency_key=request.idempotency_key,
            provider_routing_metadata={"initiator_user_id": user.user_id},
        )
        persisted = await store.create_verification_request(verification_request)
        result = await store.get_verification_result_for_request(
            case_id, persisted.verification_request_id
        )
        if result is None:
            linked = await store.list_case_documents(case_id)
            documents: list[ForensicDocument] = []
            if linked and {item.document.document_id for item in linked} == set(snapshot.document_ids):
                try:
                    for item in linked:
                        document = item.document
                        content = await _read_clean_document(
                            document, storage, store, user, case_id=case_id
                        )
                        if document.sha256_checksum is None:
                            raise HTTPException(status_code=409, detail="Document checksum is missing.")
                        documents.append(ForensicDocument(
                            document.document_id, document.content_type,
                            document.sha256_checksum, content,
                        ))
                except HTTPException:
                    documents = []
            history = (
                await store.fraud_history_signals(
                    case_id, case.applicant_id, settings.fraud_velocity_lookback_days,
                    settings.fraud_velocity_case_threshold,
                )
                if documents else []
            )
            result = await fraud_adapter(settings, documents, history).verify(persisted)
            result = await store.append_verification_result(result)
            _record_verification_metric(result)
            await store.append_security_audit_event(SecurityAuditEvent(
                event_id=str(uuid.uuid4()), event_type="FRAUD_ASSESSMENT_COMPLETED",
                actor_user_id=user.user_id, actor_role=user.role, case_id=case_id,
                target_id=result.verification_result_id, outcome=result.status.value,
                mfa_verified=user.mfa_verified, request_id=request_id_ctx.get(),
                metadata={"provider_id": result.provider_id},
                created_at=result.checked_at,
            ))
    await _enqueue_verification_review(store, result, user.user_id, snapshot.snapshot_id)
    if result.status in {VerificationStatus.ERROR, VerificationStatus.UNAVAILABLE}:
        raise HTTPException(
            status_code=503,
            detail={"code": "fraud_assessment_unavailable", "message": "Fraud assessment is unavailable."},
        )
    return result


@app.post(
    "/cases/{case_id}/verifications/ubo",
    response_model=VerificationResult,
    tags=["verifications"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def verify_case_ubo(
    case_id: str,
    request: UBOVerificationTrigger,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    _mfa_user: AuthenticatedUser = Depends(require_mfa),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
) -> VerificationResult:
    case = await _authorized_case(case_id, user, store)
    if case.state != ApplicationCaseState.CONFIRMED:
        raise ApplicationCaseStateError("UBO verification requires a confirmed case.")
    snapshot = await store.get_case_snapshot(case_id)
    if snapshot is None:
        raise ApplicationCaseStateError("UBO verification requires an active snapshot.")
    if case.decoded_entity_type is None:
        raise ApplicationCaseStateError("KYC entity classification must be completed first.")
    now = datetime.now(timezone.utc)
    latest = await store.list_latest_verification_results(case_id)
    kyc_result = next(
        (item for item in latest if item.verification_type == VerificationType.KYC), None
    )
    if (
        kyc_result is None
        or kyc_result.status != VerificationStatus.VERIFIED
        or kyc_result.expires_at <= now
        or kyc_result.source_trust_level.value == "UNTRUSTED"
    ):
        raise ApplicationCaseStateError("A fresh, verified KYC result is required before UBO checks.")

    graph_json = (
        request.ownership_graph.model_dump(mode="json")
        if request.ownership_graph is not None else None
    )
    context_sha = hashlib.sha256(
        json.dumps(graph_json, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    verification_request = VerificationRequest(
        case_id=case_id,
        applicant_id=case.applicant_id,
        verification_type=VerificationType.UBO,
        requested_attributes={
            "snapshot_id": snapshot.snapshot_id,
            "context_sha256": context_sha,
        },
        requesting_service="underwriting-api",
        requested_at=now,
        idempotency_key=request.idempotency_key,
        provider_routing_metadata={"initiator_user_id": user.user_id},
    )
    result: VerificationResult
    async with store.screening_transaction(case_id, snapshot.snapshot_id):
        persisted = await store.create_verification_request(verification_request)
        existing_result = await store.get_verification_result_for_request(
            case_id, persisted.verification_request_id
        )
        if existing_result is None:
            owner_records: tuple[dict, ...] = ()
            evidence_ids: set[str] = set()
            if case.ubo_required:
                linked = await store.list_case_documents(case_id)
                clean_by_id = {
                    item.document.document_id: item.document
                    for item in linked
                    if item.document.scan_status == DocumentScanStatus.CLEAN
                    and item.document.expires_at > now
                }
                if (
                    not clean_by_id
                    or set(clean_by_id) != set(snapshot.document_ids)
                    or request.ownership_graph is None
                    or any(
                        edge.evidence_document_id not in clean_by_id
                        for edge in request.ownership_graph.edges
                    )
                ):
                    assessment = ubo_adapter(settings).failed_assessment(
                        persisted, "MISSING_CLEAN_UBO_EVIDENCE"
                        if not clean_by_id or set(clean_by_id) != set(snapshot.document_ids)
                        else "MISSING_OWNERSHIP_GRAPH",
                    )
                else:
                    try:
                        for extraction in clean_by_id.values():
                            await _read_clean_document(
                                extraction, storage, store, user, case_id=case_id
                            )
                        evidence_ids = set(clean_by_id)
                        assessment = await ubo_adapter(settings).assess_graph(
                            persisted, request.ownership_graph,
                            case.decoded_entity_type, required=True,
                        )
                    except HTTPException as exc:
                        if exc.status_code == 503:
                            assessment = ubo_adapter(settings).failed_assessment(
                                persisted, "UBO_DOCUMENT_STORAGE_UNAVAILABLE"
                            )
                        else:
                            raise
                result, owner_records = assessment.result, assessment.owners
                if owner_records and result.status != VerificationStatus.FAILED:
                    watchlist_status, watchlist_reason, owner_records = await screen_resolved_owners(
                        persisted, owner_records, settings
                    )
                    if watchlist_reason:
                        reason_codes = set(result.match_details.get("reason_codes", []))
                        reason_codes.add(watchlist_reason)
                        status = (
                            VerificationStatus.FAILED
                            if watchlist_status == VerificationStatus.FAILED
                            else watchlist_status
                        )
                        result = result.model_copy(update={
                            "status": status,
                            "review_status": (
                                VerificationReviewStatus.CONFIRMED
                                if watchlist_reason == "UBO_SANCTIONS_MATCH"
                                else VerificationReviewStatus.NEEDS_REVIEW
                                if status == VerificationStatus.NEEDS_REVIEW
                                else VerificationReviewStatus.NOT_REQUIRED
                            ),
                            "expires_at": (
                                result.checked_at + timedelta(minutes=5)
                                if status == VerificationStatus.UNAVAILABLE
                                else result.expires_at
                            ),
                            "match_details": {
                                **result.match_details,
                                "reason_codes": sorted(reason_codes),
                                "reason_code": watchlist_reason,
                            },
                        })
            else:
                assessment = await ubo_adapter(settings).assess_graph(
                    persisted, request.ownership_graph,
                    case.decoded_entity_type, required=False,
                )
                result, owner_records = assessment.result, assessment.owners

            if evidence_ids:
                result = result.model_copy(update={"evidence_refs": sorted(evidence_ids)})
            result = await store.append_verification_result(result)
            _record_verification_metric(result)
            if owner_records:
                persistent_owners = []
                for owner in owner_records:
                    persistent_owners.append({
                        "owner_id": str(uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"{result.verification_result_id}:{owner['node_id']}",
                        )),
                        **{
                            key: value for key, value in owner.items()
                            if key in {
                            "full_name", "pan_masked", "pan_sha256", "dob",
                            "nationality", "ownership_type", "effective_ownership_pct",
                            "chain_depth", "watchlist_status",
                            }
                        },
                    })
                await store.save_case_beneficial_owners(
                    case_id, result.verification_result_id, persistent_owners
                )
            await store.append_security_audit_event(SecurityAuditEvent(
                event_id=str(uuid.uuid4()),
                event_type="UBO_VERIFICATION_COMPLETED",
                actor_user_id=user.user_id,
                actor_role=user.role,
                case_id=case_id,
                target_id=result.verification_result_id,
                outcome=result.status.value,
                mfa_verified=user.mfa_verified,
                request_id=request_id_ctx.get(),
                metadata={
                    "provider_id": result.provider_id,
                    "reason_codes": result.match_details.get("reason_codes", []),
                    "resolved_ubo_count": len(owner_records),
                    "ubo_required": case.ubo_required,
                },
                created_at=result.checked_at,
            ))
        else:
            result = existing_result
    if result.status in {VerificationStatus.ERROR, VerificationStatus.UNAVAILABLE}:
        raise HTTPException(
            status_code=503,
            detail={"code": "ubo_verification_unavailable", "message": "UBO verification is unavailable."},
        )
    return result


@app.post(
    "/cases/{case_id}/verifications/{result_id}/triage",
    response_model=VerificationResult,
    tags=["verifications"],
)
async def triage_screening_result(
    case_id: str,
    result_id: str,
    request: ScreeningTriageRequest,
    user: AuthenticatedUser = Depends(allow_compliance_triage),
    _mfa_user: AuthenticatedUser = Depends(require_mfa),
    orchestrator: PipelineOrchestrator = Depends(get_orchestrator),
) -> VerificationResult:
    return await orchestrator.triage_screening(
        case_id, result_id, request.decision, request.rationale, user.user_id,
        user.role, user.mfa_verified, request_id_ctx.get(),
    )


@app.get("/cases/{case_id}/documents", response_model=list[DocumentExtractionResponse], tags=["cases"])
async def list_case_documents(
    case_id: str, user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> list[DocumentExtractionResponse]:
    await _authorized_case(case_id, user, store, write=False)
    return [_document_response(item.document) for item in await store.list_case_documents(case_id)]


@app.get("/cases/{case_id}/documents/{document_id}/content", tags=["cases"])
async def get_case_document_content(
    case_id: str, document_id: str, inline: bool = False,
    user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
) -> StreamingResponse:
    await _authorized_case(case_id, user, store, write=False)
    documents = await store.list_case_documents(case_id)
    for item in documents:
        if item.document.document_id == document_id:
            return await _stream_document(
                item.document, storage, store, user, case_id=case_id, inline=inline
            )
    raise DocumentExtractionNotFoundError(document_id)


@app.get(
    "/cases/{case_id}/documents/{document_id}/evidence",
    tags=["cases"],
)
async def get_case_document_evidence(
    case_id: str,
    document_id: str,
    user: AuthenticatedUser = Depends(allow_review_queue_read),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
) -> dict:
    await _authorized_case(case_id, user, store, write=False)
    linked = next(
        (
            item.document for item in await store.list_case_documents(case_id)
            if item.document.document_id == document_id
        ),
        None,
    )
    if linked is None:
        raise DocumentExtractionNotFoundError(document_id)
    await _read_clean_document(linked, storage, store, user, case_id=case_id)
    tables = await store.list_document_extracted_tables(document_id)
    corrections = await store.list_document_field_corrections(case_id, document_id)
    return {
        "document_id": document_id,
        "document_sha256": linked.sha256_checksum,
        "scan_status": linked.scan_status.value,
        "extracted_text_pages": linked.extracted_text_pages,
        "extraction_version": linked.extraction_version,
        "tables": tables,
        "candidates": linked.candidates,
        "corrections": corrections,
    }


@app.post(
    "/cases/{case_id}/documents/{document_id}/corrections",
    response_model=DocumentFieldCorrection,
    tags=["cases"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def create_case_document_correction(
    case_id: str,
    document_id: str,
    request: DocumentFieldCorrectionRequest,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
    _mfa_user: AuthenticatedUser = Depends(require_mfa),
) -> DocumentFieldCorrection:
    await _authorized_case(case_id, user, store)
    linked = next(
        (
            item.document for item in await store.list_case_documents(case_id)
            if item.document.document_id == document_id
        ),
        None,
    )
    if linked is None:
        raise DocumentExtractionNotFoundError(document_id)
    content = await _read_clean_document(linked, storage, store, user, case_id=case_id)
    try:
        _, pages = await asyncio.to_thread(
            render_document_pages, content, max_pages=settings.max_document_pages
        )
    except InvalidDocumentError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "document_page_count_unavailable", "message": str(exc)},
        ) from exc
    if request.target_page_number > len(pages):
        raise HTTPException(
            status_code=422,
            detail={"code": "correction_page_out_of_range", "message": "Correction page does not exist."},
        )
    now = datetime.now(timezone.utc)
    correction = DocumentFieldCorrection(
        correction_id=str(uuid.uuid4()),
        case_id=case_id,
        document_id=document_id,
        field_path=request.field_path,
        target_page_number=request.target_page_number,
        target_cell_ref=request.target_cell_ref,
        bbox=request.bbox,
        original_value=request.original_value,
        corrected_value=request.corrected_value,
        correction_reason=request.correction_reason,
        reviewer_user_id=user.user_id,
        created_at=now,
    )
    event = SecurityAuditEvent(
        event_id=str(uuid.uuid4()),
        event_type="DOCUMENT_EVIDENCE_CORRECTED",
        actor_user_id=user.user_id,
        actor_role=user.role,
        case_id=case_id,
        target_id=correction.correction_id,
        outcome="APPENDED",
        mfa_verified=user.mfa_verified,
        request_id=request_id_ctx.get(),
        metadata={
            "document_id": document_id,
            "field_path": request.field_path,
            "target_page_number": request.target_page_number,
            "target_cell_ref": request.target_cell_ref,
        },
        created_at=now,
    )
    await store.create_document_field_correction(correction, event)
    return correction


@app.post("/cases/{case_id}/documents/link", response_model=ApplicationCase, tags=["cases"])
async def link_case_document(
    case_id: str, request: LinkCaseDocumentRequest,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
) -> ApplicationCase:
    await _authorized_case(case_id, user, store)
    await store.link_case_document(
        case_id, request.document_id, allow_other_uploader=user.role == UserRole.ADMIN
    )
    return await _authorized_case(case_id, user, store)


@app.delete("/cases/{case_id}/documents/{document_id}", response_model=ApplicationCase, tags=["cases"])
async def unlink_case_document(
    case_id: str, document_id: str, user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
) -> ApplicationCase:
    await _authorized_case(case_id, user, store)
    await store.unlink_case_document(case_id, document_id)
    return await _authorized_case(case_id, user, store)


@app.post("/cases/{case_id}/documents", response_model=DocumentExtractionResponse, tags=["cases"],
          dependencies=[Depends(enforce_rate_limit)])
async def upload_case_document(
    case_id: str, file: UploadFile = File(...),
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
    scanner: MalwareScanner = Depends(get_malware_scanner),
) -> DocumentExtractionResponse:
    case = await _authorized_case(case_id, user, store)
    if case.state not in {ApplicationCaseState.DRAFT, ApplicationCaseState.EVIDENCE_UPLOADED}:
        raise ApplicationCaseStateError("Reopen the case before uploading evidence.")
    extraction = await _process_document_upload(
        file, user, store, storage, scanner, case_id=case_id
    )
    await store.link_case_document(
        case_id, extraction.document_id, allow_other_uploader=user.role == UserRole.ADMIN
    )
    return extraction


def _value_matches_claim(value: object, claim: Decimal) -> bool:
    if isinstance(value, bool):
        return False
    raw = re.sub(r"(?i)\bINR\b|Rs\.?|[₹,\s]", "", str(value))
    try:
        return Decimal(raw) == claim
    except InvalidOperation:
        return False


async def _reference_errors(
    request: ConfirmCaseRequest, documents: list[StoredDocumentExtraction],
    storage: DocumentObjectStorage | None,
    store: DecisionRepository,
    actor: AuthenticatedUser,
    case_id: str,
) -> tuple[list[str], list[EvidenceReconciliation]]:
    references = income_evidence_references(request.income_evidence)
    claim_values = income_evidence_claim_values(request.income_evidence)
    if len(claim_values) != len(references):
        claim_values = [None] * len(references)
    by_id = {document.document_id: document for document in documents}
    contents: dict[str, bytes] = {}
    for document in documents:
        contents[document.document_id] = await _read_clean_document(
            document, storage, store, actor, case_id=case_id
        )
    errors = []
    counts: dict[str, int] = {}
    reconciliations: list[EvidenceReconciliation] = []
    for reference_index, reference in enumerate(references):
        claim_value = claim_values[reference_index]
        referenced_document = by_id.get(reference.document_id)
        if referenced_document is None:
            errors.append(f"Income source {reference.document_id} is not linked to this case.")
            continue
        if reference.document_id not in counts:
            try:
                _, pages = await asyncio.to_thread(
                    render_document_pages,
                    contents[reference.document_id],
                    max_pages=settings.max_document_pages,
                )
            except InvalidDocumentError:
                errors.append(f"Income source {reference.document_id} could not be validated.")
                continue
            except Exception as exc:
                logger.error("document_source_validation_failed", extra={"error_type": type(exc).__name__})
                raise HTTPException(status_code=503, detail="Document source could not be verified.") from None
            counts[reference.document_id] = len(pages)
        if reference.page_number > counts[reference.document_id]:
            errors.append(f"Income source {reference.document_id} page {reference.page_number} does not exist.")
            continue

        table_record = None
        table_cell = None
        normalized_cell_ref = reference.cell_ref
        if reference.table_index is not None or reference.cell_ref is not None:
            tables = await store.list_document_extracted_tables(reference.document_id)
            table_record = next(
                (
                    table for table in tables
                    if table.table_index == reference.table_index
                    and table.page_number == reference.page_number
                ),
                None,
            )
            if table_record is None:
                errors.append(
                    f"Income source {reference.document_id} table {reference.table_index} "
                    f"does not exist on page {reference.page_number}."
                )
                continue
        if reference.cell_ref is not None:
            if table_record is None:
                errors.append("A cell reference requires a table reference.")
                continue
            match = re.fullmatch(
                r"(?:row\[(\d+)\]\.col\[(\d+)\]|r(\d+)c(\d+)|(\d+)\s*[,;:]\s*(\d+))",
                reference.cell_ref.strip(),
            )
            if match is None:
                errors.append(f"Income source cell reference {reference.cell_ref} is invalid.")
                continue
            row_index, column_index = next(
                (int(match.group(index)), int(match.group(index + 1)))
                for index in (1, 3, 5)
                if match.group(index) is not None
            )
            if f"{row_index},{column_index}" not in table_record.cell_provenance:
                errors.append(f"Income source cell {reference.cell_ref} does not exist.")
                continue
            normalized_cell_ref = f"{row_index},{column_index}"
            table_cell = table_record.cell_provenance[normalized_cell_ref]

        reconciliation_status: Literal[
            "MATCHED_EXTRACTION", "MATCHED_CORRECTION", "UNCORROBORATED_MANUAL_ENTRY"
        ] = "UNCORROBORATED_MANUAL_ENTRY"
        if reference.correction_id is not None:
            corrections = await store.list_document_field_corrections(
                case_id, reference.document_id
            )
            matching_correction = next(
                (
                    correction for correction in corrections
                    if correction.correction_id == reference.correction_id
                    and correction.target_page_number == reference.page_number
                ),
                None,
            )
            if matching_correction is None:
                errors.append(
                    f"Income correction {reference.correction_id} does not exist on this document page."
                )
                continue
            if claim_value is None or _value_matches_claim(
                matching_correction.corrected_value, claim_value
            ):
                reconciliation_status = "MATCHED_CORRECTION"
        elif table_record is not None and (
            table_cell is None
            or claim_value is None
            or (
                table_cell.parsed_amount is not None
                and _value_matches_claim(table_cell.parsed_amount, claim_value)
            )
        ):
            reconciliation_status = "MATCHED_EXTRACTION"
        reconciliations.append(EvidenceReconciliation(
            document_id=reference.document_id,
            page_number=reference.page_number,
            table_index=reference.table_index,
            cell_ref=normalized_cell_ref,
            correction_id=reference.correction_id,
            reconciliation_status=reconciliation_status,
        ))
    return list(dict.fromkeys(errors)), reconciliations


@app.post("/cases/{case_id}/confirm", response_model=ConfirmedInputSnapshot, tags=["cases"],
          dependencies=[Depends(enforce_rate_limit)])
async def confirm_case(
    case_id: str, request: ConfirmCaseRequest,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
    orchestrator: PipelineOrchestrator = Depends(get_orchestrator),
    _mfa_user: AuthenticatedUser = Depends(require_mfa),
) -> ConfirmedInputSnapshot:
    await _authorized_case(case_id, user, store)
    income_override: IncomeOverride | None = None
    if request.approved_override_request_id is not None:
        approved = await store.get_maker_checker_request(request.approved_override_request_id)
        if (
            approved is None
            or approved.case_id != case_id
            or approved.maker_user_id != user.user_id
            or approved.action_type != MakerCheckerAction.INCOME_EVIDENCE_OVERRIDE
            or approved.status != MakerCheckerStatus.APPROVED
            or approved.checker_user_id == approved.maker_user_id
        ):
            raise HTTPException(
                status_code=409,
                detail={"code": "approved_override_required", "message": "A distinct checker-approved override is required."},
            )
        income_override = IncomeOverride(
            monthly_income=approved.payload["monthly_income"],
            reason=approved.maker_reason,
        )
    documents = [item.document for item in await store.list_case_documents(case_id)]
    errors, reconciliations = await _reference_errors(
        request, documents, storage, store, user, case_id
    )
    if errors:
        raise HTTPException(
            status_code=409,
            detail="; ".join(errors),
        )
    snapshot = await orchestrator.confirm_case(
        case_id, request, confirmed_by=user.user_id, role=user.role.value,
        document_ids=[document.document_id for document in documents], reference_errors=errors,
        evidence_reconciliation=reconciliations,
        income_override=income_override,
        approved_override_request_id=request.approved_override_request_id,
    )
    await _enqueue_confirmation_reviews(store, snapshot, documents, user.user_id)
    return snapshot


@app.post(
    "/cases/{case_id}/maker-checker-requests",
    response_model=MakerCheckerRequest,
    tags=["maker-checker"],
    dependencies=[Depends(enforce_rate_limit), Depends(require_mfa)],
)
async def create_maker_checker_request(
    case_id: str,
    request: MakerCheckerCreateRequest,
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
) -> MakerCheckerRequest:
    await _authorized_case(case_id, user, store)
    if request.action_type == MakerCheckerAction.INCOME_EVIDENCE_OVERRIDE:
        if set(request.payload) != {"monthly_income"}:
            raise HTTPException(status_code=422, detail="Income override payload must contain monthly_income only.")
        try:
            override = IncomeOverride.model_validate(
                {"monthly_income": request.payload["monthly_income"], "reason": request.reason}
            )
        except ValueError:
            raise HTTPException(status_code=422, detail="Income override payload is invalid.") from None
        payload = {"monthly_income": str(override.monthly_income)}
    else:
        try:
            policy_payload = PolicyExceptionPayload.model_validate(request.payload)
        except ValueError:
            raise HTTPException(status_code=422, detail="Policy exception payload is invalid.") from None
        if any(
            code.upper().startswith(("SANCTIONS", "PEP", "FRAUD"))
            for code in policy_payload.policy_codes
        ):
            raise HTTPException(
                status_code=403,
                detail={"code": "protected_rejection_non_overridable", "message": "Protected rejection results cannot be overridden."},
            )
        payload = policy_payload.model_dump(mode="json")

    now = datetime.now(timezone.utc)
    maker_request = await store.create_maker_checker_request(
        case_id,
        request.action_type,
        payload,
        user.user_id,
        user.role,
        request.reason,
        now,
        now + timedelta(days=7),
        user.mfa_verified,
    )
    item_type = (
        ReviewItemType.POLICY_EXCEPTION
        if request.action_type == MakerCheckerAction.POLICY_EXCEPTION_OVERRIDE
        else ReviewItemType.MAKER_CHECKER_APPROVAL
    )
    await store.enqueue_review_queue_item(build_review_queue_item(
        case_id=case_id,
        item_type=item_type,
        priority=ReviewPriority.MEDIUM,
        source_key=f"maker-checker:{maker_request.request_id}",
        reason_codes=[request.action_type.value],
        initiated_by_user_id=user.user_id,
        now=now,
    ))
    return maker_request


@app.get(
    "/maker-checker-requests",
    response_model=list[MakerCheckerRequest],
    tags=["maker-checker"],
)
async def list_pending_maker_checker_requests(
    limit: int = Query(100, ge=1, le=500),
    _: AuthenticatedUser = Depends(allow_reviewing),
    store: DecisionRepository = Depends(get_store),
) -> list[MakerCheckerRequest]:
    return await store.list_pending_maker_checker_requests(limit)


@app.get(
    "/maker-checker-requests/{request_id}",
    response_model=MakerCheckerRequest,
    tags=["maker-checker"],
)
async def get_maker_checker_request(
    request_id: str,
    user: AuthenticatedUser = Depends(allow_any_authenticated_role),
    store: DecisionRepository = Depends(get_store),
) -> MakerCheckerRequest:
    item = await store.get_maker_checker_request(request_id)
    if item is None:
        raise MakerCheckerNotFoundError(request_id)
    if user.role not in {
        UserRole.ADMIN,
        UserRole.SENIOR_UNDERWRITER,
        UserRole.CHECKER,
        UserRole.AUDITOR,
    } and item.maker_user_id != user.user_id:
        raise CaseAuthorizationError()
    return item


@app.post(
    "/maker-checker-requests/{request_id}/decision",
    response_model=MakerCheckerRequest,
    tags=["maker-checker"],
    dependencies=[Depends(enforce_rate_limit), Depends(require_mfa)],
)
async def decide_maker_checker_request(
    request_id: str,
    request: MakerCheckerDecisionRequest,
    user: AuthenticatedUser = Depends(allow_reviewing),
    orchestrator: PipelineOrchestrator = Depends(get_orchestrator),
) -> MakerCheckerRequest:
    item = await orchestrator.decide_maker_checker_request(
        request_id,
        user.user_id,
        user.role,
        request.decision,
        request.reason,
        datetime.now(timezone.utc),
        user.mfa_verified,
    )
    if item.status == MakerCheckerStatus.EXPIRED:
        raise HTTPException(
            status_code=409,
            detail={"code": "maker_checker_expired", "message": "Maker-checker request expired before review."},
        )
    return item


@app.get(
    "/review-queue",
    response_model=list[ReviewQueueItem],
    tags=["review"],
)
async def list_review_queue(
    status_filter: ReviewQueueStatus | None = Query(default=None, alias="status"),
    priority: ReviewPriority | None = None,
    assigned_to_me: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
    user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> list[ReviewQueueItem]:
    return await store.list_review_queue_items(
        user.user_id,
        user.role,
        status=status_filter,
        priority=priority,
        assigned_to_me=assigned_to_me,
        limit=limit,
    )


@app.post(
    "/review-queue/{review_item_id}/claim",
    response_model=ReviewQueueItem,
    tags=["review"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def claim_review_queue_item(
    review_item_id: str,
    user: AuthenticatedUser = Depends(allow_review_queue_claim),
    store: DecisionRepository = Depends(get_store),
) -> ReviewQueueItem:
    event = SecurityAuditEvent(
        event_id=str(uuid.uuid4()),
        event_type="REVIEW_QUEUE_ITEM_CLAIMED",
        actor_user_id=user.user_id,
        actor_role=user.role,
        outcome="CLAIMED",
        mfa_verified=user.mfa_verified,
        request_id=request_id_ctx.get(),
        metadata={},
        created_at=datetime.now(timezone.utc),
    )
    return await store.claim_review_queue_item(review_item_id, user.user_id, user.role, event)


@app.post(
    "/review-queue/{review_item_id}/resolve",
    response_model=ReviewQueueItem,
    tags=["review"],
    dependencies=[Depends(enforce_rate_limit), Depends(require_mfa)],
)
async def resolve_review_queue_item(
    review_item_id: str,
    request: ReviewQueueResolutionRequest,
    user: AuthenticatedUser = Depends(allow_review_queue_resolution),
    store: DecisionRepository = Depends(get_store),
) -> ReviewQueueItem:
    event = SecurityAuditEvent(
        event_id=str(uuid.uuid4()),
        event_type="REVIEW_QUEUE_ITEM_RESOLVED",
        actor_user_id=user.user_id,
        actor_role=user.role,
        outcome="RESOLVED",
        mfa_verified=user.mfa_verified,
        request_id=request_id_ctx.get(),
        metadata={},
        created_at=datetime.now(timezone.utc),
    )
    return await store.resolve_review_queue_item(
        review_item_id,
        user.user_id,
        user.role,
        request.resolution_disposition,
        request.resolution_notes,
        event,
    )


@app.get("/cases/{case_id}/snapshot", response_model=ConfirmedInputSnapshot, tags=["cases"])
async def get_case_snapshot(
    case_id: str, user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> ConfirmedInputSnapshot:
    await _authorized_case(case_id, user, store, write=False)
    snapshot = await store.get_case_snapshot(case_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Current confirmed snapshot not found.")
    return snapshot


@app.post("/cases/{case_id}/evaluate", response_model=CaseEvaluation, tags=["cases"],
          dependencies=[Depends(enforce_rate_limit)])
async def evaluate_case(
    http_request: Request,
    case_id: str,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", min_length=1, max_length=128),
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    orchestrator: PipelineOrchestrator = Depends(get_orchestrator),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
    _mfa_user: AuthenticatedUser = Depends(require_mfa),
) -> CaseEvaluation:
    await _authorized_case(case_id, user, store)

    async def verify_document_integrity(document: StoredDocumentExtraction) -> None:
        await _read_clean_document(document, storage, store, user, case_id=case_id)

    try:
        return await orchestrator.evaluate_case(
            case_id,
            evaluated_by=user.user_id,
            role=user.role.value,
            mfa_verified=user.mfa_verified,
            idempotency_key=idempotency_key,
            document_integrity_validator=verify_document_integrity,
        )
    except (VerificationIncompleteError, VerificationProviderUnavailableError) as exc:
        await store.append_security_audit_event(
            SecurityAuditEvent(
                event_id=str(uuid.uuid4()),
                event_type="CASE_EVALUATION_BLOCKED",
                actor_user_id=user.user_id,
                actor_role=user.role,
                case_id=case_id,
                target_id=case_id,
                outcome=(
                    "PROVIDER_UNAVAILABLE"
                    if isinstance(exc, VerificationProviderUnavailableError)
                    else "INCOMPLETE"
                ),
                mfa_verified=user.mfa_verified,
                request_id=http_request.headers.get("X-Request-ID"),
                metadata={"reason_codes": exc.reason_codes},
                created_at=datetime.now(timezone.utc),
            )
        )
        raise


@app.get("/cases/{case_id}/evaluation", response_model=CaseEvaluation, tags=["cases"])
async def get_case_evaluation(
    case_id: str, user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> CaseEvaluation:
    await _authorized_case(case_id, user, store, write=False)
    evaluation = await store.get_case_evaluation(case_id)
    if evaluation is None:
        raise HTTPException(status_code=404, detail="Current case evaluation not found.")
    return evaluation


@app.post("/cases/{case_id}/finalize", response_model=DecisionRecord, tags=["cases"])
async def finalize_case(
    case_id: str,
    request: FinalizationRequest,
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key", min_length=1, max_length=128
    ),
    user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    orchestrator: PipelineOrchestrator = Depends(get_orchestrator),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
    _mfa_user: AuthenticatedUser = Depends(require_mfa),
) -> DecisionRecord:
    await _authorized_case(case_id, user, store)
    if (
        idempotency_key is not None
        and request.idempotency_key is not None
        and idempotency_key != request.idempotency_key
    ):
        raise FinalizationConflictError(
            "idempotency_key_conflict",
            "The idempotency key header and request body do not match.",
        )
    request = request.model_copy(update={
        "idempotency_key": idempotency_key or request.idempotency_key
    })

    async def verify_document_integrity(document: StoredDocumentExtraction) -> None:
        await _read_clean_document(document, storage, store, user, case_id=case_id)

    return await orchestrator.finalize_case(
        case_id,
        request,
        reviewed_by=user.user_id,
        role=user.role.value,
        mfa_verified=_mfa_user.mfa_verified,
        mfa_auth_time=_mfa_user.auth_time,
        document_integrity_validator=verify_document_integrity,
    )


@app.post("/cases/{case_id}/reopen", response_model=ApplicationCase, tags=["cases"])
async def reopen_case(
    case_id: str, user: AuthenticatedUser = Depends(allow_underwriting),
    store: DecisionRepository = Depends(get_store),
    _mfa_user: AuthenticatedUser = Depends(require_mfa),
) -> ApplicationCase:
    await _authorized_case(case_id, user, store)
    await store.reopen_application_case(
        case_id,
        actor_user_id=user.user_id,
        actor_role=user.role,
        mfa_verified=user.mfa_verified,
    )
    return await _authorized_case(case_id, user, store)


# --- Decision ledger (audit) ---
@app.get("/decisions", response_model=DecisionPage, tags=["decisions"])
async def list_decisions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    application_id: str | None = Query(None, max_length=64),
    decision: UnderwritingDecision | None = None,
    user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> DecisionPage:
    """Paginated decision history, newest first. Readable by auditors."""
    return await store.list(
        limit=limit,
        offset=offset,
        application_id=application_id,
        decision=decision,
        visible_to_user_id=(
            user.user_id
            if user.role in {UserRole.UNDERWRITER, UserRole.SENIOR_UNDERWRITER}
            else None
        )
    )


@app.get("/decisions/{decision_id}", response_model=DecisionRecord, tags=["decisions"])
async def get_decision(
    decision_id: str,
    user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> DecisionRecord:
    record = await store.get(decision_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    if (
        user.role in {UserRole.UNDERWRITER, UserRole.SENIOR_UNDERWRITER}
        and record.decided_by != user.user_id
    ):
        raise CaseAuthorizationError()
    return record


@app.get("/decisions/{decision_id}/document", tags=["decisions"])
async def get_decision_document(
    decision_id: str,
    user: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
) -> StreamingResponse:
    """Download the private original document linked to a decision."""
    decision = await store.get(decision_id)
    if decision is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    if (
        user.role in {UserRole.UNDERWRITER, UserRole.SENIOR_UNDERWRITER}
        and decision.decided_by != user.user_id
    ):
        raise CaseAuthorizationError()
    if decision.source_document_id is None:
        raise HTTPException(status_code=404, detail="Decision has no retained source document.")

    extraction = await store.get_document_extraction(decision.source_document_id)
    if extraction is None or extraction.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Document retention period has expired.")
    return await _stream_document(extraction, storage, store, user)
