"""
FastAPI web gateway for the automated underwriting pipeline.

Routes are thin: authentication/authorisation, validation and HTTP concerns live here, while all
decision logic lives in ``PipelineOrchestrator`` (src/engine/orchestrator.py).
"""

import asyncio
import io
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response, StreamingResponse

from src.api.auth import AuthenticatedUser, RoleChecker, UserRole
from src.api.middleware import RequestContextMiddleware, enforce_rate_limit
from src.common.config import settings
from src.common.logger import get_logger, request_id_ctx
from src.common.schemas import (
    DecisionPage,
    DecisionRecord,
    DocumentExtractionResponse,
    DocumentExtractionStatus,
    DocumentUnderwriteConfirmation,
    StoredDocumentExtraction,
    UnderwriteRequest,
    UnderwritingDecision,
)
from src.engine.decision_store import (
    DecisionRepository,
    DocumentExtractionForbiddenError,
    DocumentExtractionNotConfirmableError,
    DocumentExtractionNotFoundError,
    create_decision_store,
)
from src.engine.orchestrator import PipelineOrchestrator
from src.vision.document_service import (
    DocumentObjectStorage,
    DocumentPageLimitExceededError,
    InvalidDocumentError,
    UnsupportedDocumentError,
    create_document_storage,
    extract_document_candidates,
    extraction_response,
    render_document_pages,
)

logger = get_logger("api")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Postgres when DATABASE_URL is set, SQLite otherwise. Fails fast if the database is unreachable.
    store = create_decision_store()
    await store.aopen()
    app.state.store = store
    app.state.orchestrator = PipelineOrchestrator(store=store)
    app.state.document_storage = create_document_storage()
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
        "Authenticate with the `X-API-Key` header."
    ),
    version="1.1.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.docs_enabled else None,
    redoc_url="/redoc" if settings.docs_enabled else None,
    openapi_url="/openapi.json" if settings.docs_enabled else None,
)


@app.middleware("http")
async def sanitize_unhandled_errors(request: Request, call_next: RequestResponseEndpoint) -> Response:
    """Global error boundary: logs the traceback, returns a generic body with the request id."""
    try:
        return await call_next(request)
    except Exception:
        logger.exception("unhandled_error", extra={"path": request.url.path})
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
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["X-API-Key", "Content-Type", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)


# --- RBAC Role Guards ---
allow_underwriting = RoleChecker([UserRole.ADMIN, UserRole.UNDERWRITER])
allow_audit_read = RoleChecker([UserRole.ADMIN, UserRole.UNDERWRITER, UserRole.AUDITOR])


def get_orchestrator(request: Request) -> PipelineOrchestrator:
    return request.app.state.orchestrator


def get_store(request: Request) -> DecisionRepository:
    return request.app.state.store


def get_document_storage(request: Request) -> DocumentObjectStorage | None:
    return request.app.state.document_storage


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


# --- Probes ---
@app.get("/health", tags=["ops"])
async def health_check() -> dict:
    """Public liveness probe for Modal and uptime monitors."""
    return {"status": "ok", "environment": settings.environment}


@app.get("/ready", tags=["ops"])
async def readiness_check(store: DecisionRepository = Depends(get_store)) -> JSONResponse:
    """Readiness: the decision ledger is reachable. Does not wake the GPU worker."""
    try:
        await store.aping()
    except Exception:
        logger.exception("readiness_failed")
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    return JSONResponse(content={"status": "ready", "llm_review": settings.llm_review_enabled})


@app.get("/auth/me", response_model=AuthenticatedUser, tags=["auth"])
async def read_current_user(
    current_user: AuthenticatedUser = Depends(allow_audit_read),
) -> AuthenticatedUser:
    """Returns the authenticated caller's identity and assigned RBAC role."""
    return current_user


# --- Underwriting ---
@app.post(
    "/underwrite",
    response_model=DecisionRecord,
    tags=["underwriting"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def process_underwriting(
    request: UnderwriteRequest,
    current_user: AuthenticatedUser = Depends(allow_underwriting),
    orchestrator: PipelineOrchestrator = Depends(get_orchestrator),
) -> DecisionRecord:
    """Underwrites an application and returns the persisted, explainable decision."""
    return await orchestrator.underwrite(
        request, decided_by=current_user.user_id, decided_by_role=current_user.role.value
    )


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
) -> DocumentExtractionResponse:
    """Extract evidence-backed candidates only; this endpoint never creates a decision."""
    if storage is None:
        raise HTTPException(status_code=503, detail="Private document storage is not configured.")

    received_at = datetime.now(timezone.utc)
    max_bytes = int(settings.max_upload_mb * 1024 * 1024)
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail=f"File exceeds {settings.max_upload_mb} MB.")
    try:
        content_type, page_images = await asyncio.to_thread(
            render_document_pages, content, max_pages=settings.max_document_pages
        )
    except UnsupportedDocumentError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from None
    except DocumentPageLimitExceededError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except InvalidDocumentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    try:
        candidates = await extract_document_candidates(page_images)
    except asyncio.TimeoutError:
        logger.warning("document_vision_timeout")
        raise HTTPException(status_code=504, detail="Vision extraction timed out.") from None
    except Exception as exc:
        logger.error(
            "document_vision_extraction_failed",
            extra={"error_type": type(exc).__name__},
        )
        raise HTTPException(status_code=502, detail="Vision extraction failed.") from None

    filename = _safe_filename(file.filename)
    document_id = str(uuid.uuid4())
    extracted_at = datetime.now(timezone.utc)
    object_key = storage.document_object_key(document_id, filename)
    extraction = StoredDocumentExtraction(
        document_id=document_id,
        uploaded_by=current_user.user_id,
        filename=filename,
        content_type=content_type,
        object_key=object_key,
        extracted_at=extracted_at,
        expires_at=received_at + timedelta(days=settings.document_retention_days),
        candidates=candidates,
    )
    await store.save_document_extraction(extraction)
    try:
        await asyncio.to_thread(storage.put_document, object_key, content_type, content)
    except Exception as exc:
        logger.error("document_storage_upload_failed", extra={"error_type": type(exc).__name__})
        try:
            await asyncio.to_thread(storage.delete_document, object_key)
        except Exception as cleanup_exc:
            logger.error(
                "document_storage_rollback_failed",
                extra={"error_type": type(cleanup_exc).__name__},
            )
        else:
            try:
                await store.delete_document_extraction(document_id)
            except Exception as cleanup_exc:
                logger.error(
                    "document_metadata_rollback_failed",
                    extra={"error_type": type(cleanup_exc).__name__},
                )
        raise HTTPException(
            status_code=503, detail="Private document storage is unavailable."
        ) from None

    return _document_response(extraction)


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
    return _document_response(record)


@app.post(
    "/underwrite/document/confirm",
    response_model=DecisionRecord,
    tags=["underwriting"],
    dependencies=[Depends(enforce_rate_limit)],
)
async def confirm_document_underwriting(
    request: DocumentUnderwriteConfirmation,
    current_user: AuthenticatedUser = Depends(allow_underwriting),
    orchestrator: PipelineOrchestrator = Depends(get_orchestrator),
    store: DecisionRepository = Depends(get_store),
) -> DecisionRecord:
    """Underwrite only the figures explicitly supplied and confirmed by the underwriter."""
    extraction = await store.get_document_extraction(request.document_id)
    if extraction is None:
        raise HTTPException(status_code=404, detail="Document extraction not found.")
    if (
        current_user.role != UserRole.ADMIN
        and extraction.uploaded_by != current_user.user_id
    ):
        raise HTTPException(status_code=403, detail="Not authorized to confirm this document.")
    if extraction.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Document retention period has expired.")
    if extraction.status != DocumentExtractionStatus.PENDING_CONFIRMATION:
        raise HTTPException(status_code=409, detail="Document extraction is already confirmed.")

    try:
        return await orchestrator.underwrite(
            request.application,
            decided_by=current_user.user_id,
            decided_by_role=current_user.role.value,
            source_document=extraction.filename,
            source_document_id=extraction.document_id,
            allow_other_uploader=current_user.role == UserRole.ADMIN,
        )
    except DocumentExtractionNotFoundError:
        raise HTTPException(status_code=404, detail="Document extraction not found.") from None
    except DocumentExtractionForbiddenError:
        raise HTTPException(status_code=403, detail="Not authorized to confirm this document.") from None
    except DocumentExtractionNotConfirmableError:
        raise HTTPException(status_code=409, detail="Document extraction is no longer pending.") from None


@app.post(
    "/underwrite/document",
    response_model=DecisionRecord,
    tags=["underwriting"],
    deprecated=True,
    dependencies=[Depends(enforce_rate_limit)],
)
async def process_underwriting_document(
    application: str = Form(..., description="UnderwriteRequest as a JSON string"),
    file: UploadFile = File(..., description="Supporting financial PDF"),
    current_user: AuthenticatedUser = Depends(allow_underwriting),
    orchestrator: PipelineOrchestrator = Depends(get_orchestrator),
) -> DecisionRecord:
    """Underwrites an application with a supporting PDF (bank statement, financials)."""
    try:
        request = UnderwriteRequest.model_validate_json(application)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_url=False, include_context=False, include_input=False),
        ) from None

    max_bytes = int(settings.max_upload_mb * 1024 * 1024)
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail=f"File exceeds {settings.max_upload_mb} MB.")
    if not content.startswith(b"%PDF-"):
        raise HTTPException(status_code=415, detail="Only PDF documents are accepted.")

    filename = (file.filename or "document.pdf")[:255]
    return await orchestrator.process_application(
        request,
        content,
        filename,
        decided_by=current_user.user_id,
        decided_by_role=current_user.role.value,
    )


# --- Decision ledger (audit) ---
@app.get("/decisions", response_model=DecisionPage, tags=["decisions"])
async def list_decisions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    application_id: str | None = Query(None, max_length=64),
    decision: UnderwritingDecision | None = None,
    _: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> DecisionPage:
    """Paginated decision history, newest first. Readable by auditors."""
    return await store.list(
        limit=limit, offset=offset, application_id=application_id, decision=decision
    )


@app.get("/decisions/{decision_id}", response_model=DecisionRecord, tags=["decisions"])
async def get_decision(
    decision_id: str,
    _: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
) -> DecisionRecord:
    record = await store.get(decision_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    return record


@app.get("/decisions/{decision_id}/document", tags=["decisions"])
async def get_decision_document(
    decision_id: str,
    _: AuthenticatedUser = Depends(allow_audit_read),
    store: DecisionRepository = Depends(get_store),
    storage: DocumentObjectStorage | None = Depends(get_document_storage),
) -> StreamingResponse:
    """Download the private original document linked to a decision."""
    decision = await store.get(decision_id)
    if decision is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    if decision.source_document_id is None:
        raise HTTPException(status_code=404, detail="Decision has no retained source document.")

    extraction = await store.get_document_extraction(decision.source_document_id)
    if extraction is None or extraction.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Document retention period has expired.")
    if storage is None:
        raise HTTPException(status_code=503, detail="Private document storage is not configured.")
    try:
        content = await asyncio.to_thread(storage.get_document, extraction.object_key)
    except Exception as exc:
        logger.error(
            "document_storage_download_failed",
            extra={"error_type": type(exc).__name__},
        )
        raise HTTPException(status_code=503, detail="Private document storage is unavailable.") from None

    return StreamingResponse(
        io.BytesIO(content),
        media_type=extraction.content_type,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{extraction.filename}"',
        },
    )
