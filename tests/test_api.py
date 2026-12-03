"""
API integration tests: auth/RBAC, validation, the end-to-end decision flow, the decision ledger,
document upload and error sanitisation.
"""

import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from PIL import Image

from src.api.auth import AuthenticatedUser, get_current_user
from src.api.main import (
    app,
    get_document_storage,
    get_malware_scanner,
    get_orchestrator,
    get_store,
)
from src.api.middleware import underwriting_limiter
from src.common.config import settings
from src.common.identity_schemas import UserRole
from src.common.schemas import (
    ApplicationCase,
    DocumentFinancialCandidates,
    DocumentIdentityEvidence,
    DocumentScanStatus,
    EntityType,
    ExtractedTableArtifact,
    ExtractedTableCellProvenance,
    FinancialFigureCandidate,
    StoredDocumentExtraction,
    UnderwriteRequest,
    UnderwritingMemo,
)
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationResult,
    VerificationStatus,
    VerificationType,
)
from src.engine.income_policy import IncomePolicyResult
from src.engine.orchestrator import PipelineOrchestrator
from src.engine.outbox import OutboxEvent, OutboxStatus
from src.vision.scanner import UnavailableMalwareScanner
from tests.conftest import LEDGER_TABLES, PG_URL, requires_db

_JWT_SECRET = settings.auth_jwt_secret.get_secret_value()
_TEST_USERS = [
    ("admin-1", "oidc-admin", "admin@example.test", "Test Admin", "ADMIN", True),
    ("underwriter-a", "oidc-underwriter-a", "underwriter-a@example.test", "Underwriter A", "UNDERWRITER", True),
    ("underwriter-b", "oidc-underwriter-b", "underwriter-b@example.test", "Underwriter B", "UNDERWRITER", True),
    ("senior-1", "oidc-senior", "senior@example.test", "Senior Underwriter", "SENIOR_UNDERWRITER", True),
    ("checker-1", "oidc-checker", "checker@example.test", "Checker", "CHECKER", True),
    ("auditor-1", "oidc-auditor", "auditor@example.test", "Auditor", "AUDITOR", True),
    ("no-mfa", "oidc-no-mfa", "no-mfa@example.test", "No MFA", "UNDERWRITER", False),
]


def _token_header(
    user_id: str,
    *,
    auth_time: int | None = None,
    amr: list[str] | None = None,
    claims: dict | None = None,
) -> dict[str, str]:
    record = next(user for user in _TEST_USERS if user[0] == user_id)
    now = int(datetime.now(timezone.utc).timestamp())
    payload = {
        "iss": settings.auth_jwt_issuer,
        "aud": settings.auth_jwt_audience,
        "sub": record[1],
        "jti": f"test-{user_id}-{uuid.uuid4()}",
        "email": record[2],
        "display_name": record[3],
        "iat": now,
        "nbf": now - 1,
        "exp": now + 3600,
        "auth_time": now if auth_time is None else auth_time,
        "amr": ["pwd", "totp"] if amr is None else amr,
    }
    if claims:
        payload.update(claims)
    token = jwt.encode(payload, _JWT_SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


ADMIN = _token_header("admin-1")
ADMIN_NO_MFA = _token_header("admin-1", amr=["pwd"])
UNDERWRITER = _token_header("underwriter-a")
UNDERWRITER_B = _token_header("underwriter-b")
SENIOR = _token_header("senior-1")
CHECKER = _token_header("checker-1")
AUDITOR = _token_header("auditor-1")
NO_MFA = _token_header("underwriter-a", amr=["pwd"], claims={"auth_time": None})
STALE_MFA = _token_header(
    "underwriter-a",
    auth_time=int(datetime.now(timezone.utc).timestamp()) - settings.mfa_max_age_seconds - 60,
)


class _ReadyScanner:
    def health_check(self) -> bool:
        return True


@pytest.mark.asyncio
async def test_unverified_case_cannot_be_evaluated_or_finalized():
    store = MagicMock()
    store.aping = AsyncMock()
    store.get_application_case = AsyncMock(return_value=MagicMock(created_by="underwriter-svc"))
    snapshot = MagicMock(snapshot_id="snapshot-1", income_result=MagicMock())
    store.get_case_snapshot = AsyncMock(return_value=snapshot)
    store.get_case_evaluation = AsyncMock(return_value=MagicMock(snapshot_id="snapshot-1"))
    store.save_case_evaluation = AsyncMock()
    store.finalize_application_case = AsyncMock()
    store.append_security_audit_event = AsyncMock()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_orchestrator] = lambda: PipelineOrchestrator(store, llm_enabled=False)
    app.dependency_overrides[get_document_storage] = lambda: None
    app.dependency_overrides[get_malware_scanner] = _ReadyScanner
    users = {
        ADMIN["Authorization"]: AuthenticatedUser(
            user_id="admin-1", role="ADMIN", email="admin@example.test",
            display_name="Test Admin", mfa_enabled=True, mfa_verified=True,
            mfa_claim_present=True, auth_time=int(datetime.now(timezone.utc).timestamp()),
            jti="test-admin", token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
        UNDERWRITER["Authorization"]: AuthenticatedUser(
            user_id="underwriter-svc", role="UNDERWRITER",
            email="underwriter-a@example.test", display_name="Underwriter A",
            mfa_enabled=True, mfa_verified=True, mfa_claim_present=True,
            auth_time=int(datetime.now(timezone.utc).timestamp()), jti="test-underwriter",
            token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
    }

    async def current_user(request: Request):
        return users[request.headers["authorization"]]

    app.dependency_overrides[get_current_user] = current_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ready = await client.get("/ready")
            assert ready.json()["database"]["status"] == "HEALTHY"
            for role in (UNDERWRITER, ADMIN):
                evaluated = await client.post("/cases/case-1/evaluate", headers=role)
                finalized = await client.post(
                    "/cases/case-1/finalize",
                    json={
                        "evaluation_id": "evaluation-1",
                        "disposition": "APPROVE",
                        "reviewer_notes": "Review attempted.",
                    },
                    headers={**role, "Idempotency-Key": "finalize-unverified"},
                )
                assert evaluated.status_code == 409
                assert finalized.status_code == 409
            override = await client.post(
                "/cases/case-1/finalize",
                json={
                    "evaluation_id": "evaluation-1",
                    "disposition": "CONDITIONAL_APPROVAL",
                    "reviewer_notes": "Reviewed.",
                },
                headers={**ADMIN, "Idempotency-Key": "finalize-unverified"},
            )
            assert override.status_code == 409
    finally:
        app.dependency_overrides.pop(get_store, None)
        app.dependency_overrides.pop(get_orchestrator, None)
        app.dependency_overrides.pop(get_document_storage, None)
        app.dependency_overrides.pop(get_malware_scanner, None)
        app.dependency_overrides.pop(get_current_user, None)
    store.save_case_evaluation.assert_not_awaited()
    store.finalize_application_case.assert_not_awaited()


@pytest.fixture
def client():
    if not PG_URL:
        pytest.skip(requires_db.kwargs["reason"])
    for header, user_id, options in (
        (ADMIN, "admin-1", {}),
        (ADMIN_NO_MFA, "admin-1", {"amr": ["pwd"]}),
        (UNDERWRITER, "underwriter-a", {}),
        (UNDERWRITER_B, "underwriter-b", {}),
        (SENIOR, "senior-1", {}),
        (CHECKER, "checker-1", {}),
        (AUDITOR, "auditor-1", {}),
        (NO_MFA, "underwriter-a", {"amr": ["pwd"], "claims": {"auth_time": None}}),
        (
            STALE_MFA, "underwriter-a",
            {"auth_time": int(datetime.now(timezone.utc).timestamp()) - settings.mfa_max_age_seconds - 60},
        ),
    ):
        header.update(_token_header(user_id, **options))
    underwriting_limiter.reset()
    with TestClient(app) as c:
        async def reset_and_seed():
            await app.state.store.pool.execute(f"TRUNCATE {LEDGER_TABLES}")
            await app.state.store.pool.executemany(
                """
                INSERT INTO users
                    (user_id, external_subject, email, display_name, role, is_active, mfa_enabled)
                VALUES ($1, $2, $3, $4, $5, TRUE, $6)
                """,
                _TEST_USERS,
            )

        c.portal.call(reset_and_seed)
        try:
            yield c
        finally:
            c.portal.call(app.state.store.pool.execute, f"TRUNCATE {LEDGER_TABLES}")


class _FakeDocumentStorage:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def head_bucket(self) -> None:
        return None

    def document_object_key(self, document_id: str, filename: str) -> str:
        return f"verified/{document_id}/{filename}"

    def quarantine_object_key(self, document_id: str, filename: str) -> str:
        return f"quarantine/{document_id}/{filename}"

    def put_document(self, object_key: str, content_type: str, content: bytes) -> None:
        self.objects[object_key] = content

    def get_document(self, object_key: str) -> bytes:
        return self.objects[object_key]

    def delete_document(self, object_key: str) -> None:
        self.objects.pop(object_key, None)


class _FailingDocumentStorage(_FakeDocumentStorage):
    def __init__(self):
        super().__init__()
        self.document_id: str | None = None

    def document_object_key(self, document_id: str, filename: str) -> str:
        self.document_id = document_id
        return super().document_object_key(document_id, filename)

    def put_document(self, object_key: str, content_type: str, content: bytes) -> None:
        self.objects[object_key] = content
        raise RuntimeError("storage unavailable")


def _png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (32, 32), "white").save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_review_queue_scope_and_auditor_claim_rejection():
    store = MagicMock()
    store.list_review_queue_items = AsyncMock(return_value=[])
    store.claim_review_queue_item = AsyncMock()
    users = {
        UNDERWRITER["Authorization"]: AuthenticatedUser(
            user_id="underwriter-svc",
            role="UNDERWRITER",
            email="underwriter-a@example.test",
            display_name="Underwriter A",
            mfa_enabled=True,
            mfa_verified=True,
            mfa_claim_present=True,
            auth_time=int(datetime.now(timezone.utc).timestamp()),
            jti="review-queue-underwriter",
            token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
        AUDITOR["Authorization"]: AuthenticatedUser(
            user_id="auditor-1",
            role="AUDITOR",
            email="auditor@example.test",
            display_name="Test Auditor",
            mfa_enabled=True,
            mfa_verified=True,
            mfa_claim_present=True,
            auth_time=int(datetime.now(timezone.utc).timestamp()),
            jti="review-queue-auditor",
            token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
    }

    async def current_user(request: Request):
        return users[request.headers["authorization"]]

    previous_overrides = app.dependency_overrides.copy()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_current_user] = current_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            listed = await client.get("/review-queue", headers=UNDERWRITER)
            assert listed.status_code == 200
            store.list_review_queue_items.assert_awaited_once()
            assert store.list_review_queue_items.await_args.args[:2] == (
                "underwriter-svc", UserRole.UNDERWRITER,
            )
            claimed = await client.post(
                "/review-queue/item-1/claim", headers=AUDITOR
            )
            assert claimed.status_code == 403
            store.claim_review_queue_item.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


def test_health_and_ready_are_public(client):
    previous_storage = app.dependency_overrides.get(get_document_storage)
    previous_scanner = app.dependency_overrides.get(get_malware_scanner)
    app.dependency_overrides[get_document_storage] = _FakeDocumentStorage

    app.dependency_overrides[get_malware_scanner] = _ReadyScanner
    try:
        assert client.get("/health").json() == {"status": "alive"}
        ready = client.get("/ready")
        assert ready.status_code == 200
        assert ready.json()["database"]["status"] == "HEALTHY"
        assert "workflow_capabilities" in ready.json()
        assert "X-Request-ID" in ready.headers
        assert ready.headers["X-Content-Type-Options"] == "nosniff"
    finally:
        if previous_storage is None:
            app.dependency_overrides.pop(get_document_storage, None)
        else:
            app.dependency_overrides[get_document_storage] = previous_storage
        if previous_scanner is None:
            app.dependency_overrides.pop(get_malware_scanner, None)
        else:
            app.dependency_overrides[get_malware_scanner] = previous_scanner


def test_request_id_is_propagated(client):
    response = client.get(
        "/health",
        headers={
            "X-Request-ID": "trace-abc-123",
            "X-Correlation-ID": "correlation-abc-123",
        },
    )
    assert response.headers["X-Request-ID"] == "trace-abc-123"
    assert response.headers["X-Correlation-ID"] == "correlation-abc-123"


def test_underwrite_requires_valid_key(client, underwrite_payload):
    create_payload = {"applicant_id": "APP-111"}
    assert client.post("/cases", json=create_payload).status_code == 401
    bad = client.post("/cases", json=create_payload, headers={"X-API-Key": "nope"})
    assert bad.status_code == 401


def test_legacy_api_key_cannot_impersonate_a_human(client):
    response = client.get("/auth/me", headers={"X-API-Key": "test-master-key-0000000000"})
    assert response.status_code == 401


def test_bearer_token_is_not_written_to_request_logs(client, caplog):
    token = UNDERWRITER["Authorization"].split(" ", 1)[1]
    response = client.get("/auth/me", headers=UNDERWRITER)
    assert response.status_code == 200
    assert token not in caplog.text


@pytest.mark.asyncio
async def test_outbox_admin_routes_enforce_read_roles_mfa_and_audit_replay():
    now = datetime.now(timezone.utc)
    event = OutboxEvent(
        aggregate_type="CASE",
        aggregate_id="case-1",
        event_type="CASE_FINALIZED",
        idempotency_key="case-finalized:decision-1",
        payload_json={"case_id": "case-1", "status": "APPROVE"},
        status=OutboxStatus.DEAD_LETTER,
        next_attempt_at=now,
        created_at=now,
    )
    store = MagicMock()
    store.list_outbox_events = AsyncMock(return_value=[event])
    store.replay_outbox_event = AsyncMock(return_value=event.model_copy(update={
        "status": OutboxStatus.PENDING,
        "attempt_count": 0,
    }))
    timestamp = int(now.timestamp())
    users = {
        ADMIN["Authorization"]: AuthenticatedUser(
            user_id="admin-1", role=UserRole.ADMIN, email="admin@example.test",
            display_name="Test Admin", mfa_enabled=True, mfa_verified=True,
            mfa_claim_present=True, auth_time=timestamp, jti="admin",
            token_expires_at=now + timedelta(hours=1),
        ),
        ADMIN_NO_MFA["Authorization"]: AuthenticatedUser(
            user_id="admin-1", role=UserRole.ADMIN, email="admin@example.test",
            display_name="Test Admin", mfa_enabled=True, mfa_verified=False,
            mfa_claim_present=False, auth_time=None, jti="admin-no-mfa",
            token_expires_at=now + timedelta(hours=1),
        ),
        AUDITOR["Authorization"]: AuthenticatedUser(
            user_id="auditor-1", role=UserRole.AUDITOR, email="auditor@example.test",
            display_name="Test Auditor", mfa_enabled=True, mfa_verified=True,
            mfa_claim_present=True, auth_time=timestamp, jti="auditor",
            token_expires_at=now + timedelta(hours=1),
        ),
        UNDERWRITER["Authorization"]: AuthenticatedUser(
            user_id="underwriter-a", role=UserRole.UNDERWRITER,
            email="underwriter-a@example.test", display_name="Underwriter A",
            mfa_enabled=True, mfa_verified=True, mfa_claim_present=True,
            auth_time=timestamp, jti="underwriter",
            token_expires_at=now + timedelta(hours=1),
        ),
    }

    async def current_user(request: Request):
        return users[request.headers["authorization"]]

    previous_overrides = app.dependency_overrides.copy()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_current_user] = current_user
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            for identity in (ADMIN, AUDITOR):
                response = await client.get(
                    "/admin/outbox?status=DEAD_LETTER&aggregate_id=case-1",
                    headers=identity,
                )
                assert response.status_code == 200
                assert response.json()[0]["event_id"] == event.event_id
            denied_reader = await client.get("/admin/outbox", headers=UNDERWRITER)
            assert denied_reader.status_code == 403
            assert (
                await client.post(
                    f"/admin/outbox/{event.event_id}/replay", headers=AUDITOR
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"/admin/outbox/{event.event_id}/replay", headers=ADMIN_NO_MFA
                )
            ).status_code == 403
            replay = await client.post(
                f"/admin/outbox/{event.event_id}/replay", headers=ADMIN
            )
            assert replay.status_code == 200
            assert replay.json()["status"] == OutboxStatus.PENDING.value
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)
    store.replay_outbox_event.assert_awaited_once()
    replay_audit = store.replay_outbox_event.await_args.args[1]
    assert replay_audit.event_type == "OUTBOX_EVENT_REPLAYED"
    assert replay_audit.actor_user_id == "admin-1"


def test_user_role_administration_requires_mfa_and_is_audited(client):
    provisioned = client.post(
        "/admin/users",
        json={
            "external_subject": "oidc-new-checker",
            "email": "new-checker@example.test",
            "display_name": "New Checker",
            "role": "CHECKER",
            "reason": "Provision checker for independent review",
        },
        headers=ADMIN,
    )
    assert provisioned.status_code == 200, provisioned.text
    identity = provisioned.json()
    assert identity["role"] == "CHECKER"
    assert identity["mfa_enabled"] is False

    denied = client.patch(
        f"/admin/users/{identity['user_id']}",
        json={"mfa_enabled": True, "reason": "Enrollment completed"},
        headers=ADMIN_NO_MFA,
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] in {"mfa_required", "mfa_step_up_required"}

    updated = client.patch(
        f"/admin/users/{identity['user_id']}",
        json={"mfa_enabled": True, "reason": "Enrollment completed"},
        headers=ADMIN,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["mfa_enabled"] is True
    assert client.patch(
        "/admin/users/admin-1",
        json={"is_active": False, "reason": "self disable"},
        headers=ADMIN,
    ).status_code == 409
    assert app.state.store.pool is not None
    audit_count = client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT COUNT(*) FROM security_audit_events WHERE event_type LIKE 'USER_%'",
    )
    assert audit_count == 2


def test_auditor_cannot_underwrite(client, underwrite_payload):
    response = client.post("/cases", json={"applicant_id": "APP-111"}, headers=AUDITOR)
    assert response.status_code == 403


@pytest.mark.parametrize(
    "path", ["/underwrite", "/underwrite/pdf", "/underwrite/document", "/underwrite/document/confirm"]
)
def test_direct_decision_routes_are_disabled(client, underwrite_payload, path):
    assert client.post(path, json=underwrite_payload, headers=ADMIN).status_code == 410


def test_document_extraction_requires_configured_storage(client):
    app.state.document_storage = None
    response = client.post(
        "/documents/extract",
        files={"file": ("statement.png", _png_bytes(), "image/png")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 503


def test_document_extraction_requires_supported_file_type_when_storage_is_ready(
    client, monkeypatch
):
    app.state.document_storage = _FakeDocumentStorage()
    response = client.post(
        "/documents/extract",
        files={"file": ("statement.txt", b"not a document", "text/plain")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 415


def test_storage_failure_does_not_leave_an_extraction_record(client, monkeypatch):
    storage = _FailingDocumentStorage()
    app.state.document_storage = storage
    monkeypatch.setattr(
        "src.api.main.extract_document_candidates",
        AsyncMock(return_value=DocumentFinancialCandidates()),
    )

    response = client.post(
        "/documents/extract",
        files={"file": ("statement.png", _png_bytes(), "image/png")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 503
    assert storage.objects == {}
    assert storage.document_id is not None
    assert client.get(
        f"/documents/{storage.document_id}", headers=UNDERWRITER
    ).status_code == 404


@pytest.mark.parametrize(
    ("filename", "content", "content_type"),
    [
        (
            "infected.png",
            _png_bytes()
            + b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*",
            "image/png",
        ),
        (
            "active.pdf",
            b"%PDF-1.4\n/JavaScript (alert) /OpenAction\n%%EOF",
            "application/pdf",
        ),
    ],
)
def test_malicious_upload_is_rejected_before_render_or_vision(
    client, monkeypatch, filename, content, content_type
):
    storage = _FakeDocumentStorage()
    app.state.document_storage = storage
    vision = AsyncMock(return_value=DocumentFinancialCandidates())
    monkeypatch.setattr("src.api.main.extract_document_candidates", vision)

    response = client.post(
        "/documents/extract",
        files={"file": (filename, content, content_type)},
        headers=UNDERWRITER,
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "malware_detected"
    vision.assert_not_awaited()
    assert not any(key.startswith("quarantine/") for key in storage.objects)
    scan_status = client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT scan_status FROM document_extractions ORDER BY extracted_at DESC LIMIT 1",
    )
    assert scan_status == "INFECTED"
    audit_count = client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT COUNT(*) FROM security_audit_events "
        "WHERE event_type = 'DOCUMENT_QUARANTINED_INFECTED'",
    )
    assert audit_count == 1


def test_scanner_unavailable_fails_closed_before_vision(client, monkeypatch):
    storage = _FakeDocumentStorage()
    app.state.document_storage = storage
    app.state.malware_scanner = UnavailableMalwareScanner()
    vision = AsyncMock(return_value=DocumentFinancialCandidates())
    monkeypatch.setattr("src.api.main.extract_document_candidates", vision)

    response = client.post(
        "/documents/extract",
        files={"file": ("statement.png", _png_bytes(), "image/png")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "malware_scanner_unavailable"
    vision.assert_not_awaited()
    record = client.portal.call(
        app.state.store.pool.fetchrow,
        "SELECT scan_status, quarantine_object_key FROM document_extractions "
        "ORDER BY extracted_at DESC LIMIT 1",
    )
    assert record["scan_status"] == "SCAN_ERROR"
    assert record["quarantine_object_key"].startswith("quarantine/")
    assert any(key.startswith("quarantine/") for key in storage.objects)


def test_scanner_exception_fails_closed_before_vision(client, monkeypatch):
    class BrokenScanner:
        def scan(self, content, *, filename, content_type):
            raise RuntimeError("scanner internals must not reach logs or response")

    storage = _FakeDocumentStorage()
    app.state.document_storage = storage
    app.state.malware_scanner = BrokenScanner()
    vision = AsyncMock(return_value=DocumentFinancialCandidates())
    monkeypatch.setattr("src.api.main.extract_document_candidates", vision)

    response = client.post(
        "/documents/extract",
        files={"file": ("statement.png", _png_bytes(), "image/png")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "malware_scanner_unavailable"
    assert "scanner internals" not in response.text
    vision.assert_not_awaited()
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT scan_status FROM document_extractions ORDER BY extracted_at DESC LIMIT 1",
    ) == "SCAN_ERROR"


def test_case_kyc_is_owned_idempotent_audited_and_keeps_evaluation_blocked(client, monkeypatch):
    async def create_confirmed_case():
        store = app.state.store
        now = datetime.now(timezone.utc)
        case_id = f"kyc-case-{uuid.uuid4().hex[:12]}"
        document_id = str(uuid.uuid4())
        await store.create_application_case(
            ApplicationCase(
                case_id=case_id,
                applicant_id="APP-KYC",
                created_by="underwriter-a",
                created_at=now,
                updated_at=now,
            )
        )
        await store.save_document_extraction(
            StoredDocumentExtraction(
                document_id=document_id,
                uploaded_by="underwriter-a",
                filename="pan.pdf",
                content_type="application/pdf",
                object_key=f"verified/{document_id}/pan.pdf",
                extracted_at=now,
                expires_at=now + timedelta(days=90),
                candidates=DocumentFinancialCandidates(
                    identity=DocumentIdentityEvidence(
                        applicant_name="Maya Singh",
                        pan="ABCPS1234X",
                        date_of_birth="1980-05-01",
                        pin_code="110001",
                        address_state="Delhi",
                    )
                ),
                sha256_checksum="a" * 64,
                byte_size=100,
                scan_status=DocumentScanStatus.CLEAN,
            )
        )
        await store.link_case_document(case_id, document_id)
        await store.confirm_application_case(
            case_id,
            UnderwriteRequest(
                applicant_id="APP-KYC",
                entity_type=EntityType.INDIVIDUAL,
                pan="ABCPS1234X",
                applicant_name="Maya Singh",
                date_of_birth=date(1980, 5, 1),
                pin_code="110001",
                address_state="Delhi",
                requested_loan_amount=100_000,
                stated_monthly_income=10_000,
                verified_monthly_income=10_000,
                total_monthly_debt=1_000,
                liquid_reserves=50_000,
            ),
            confirmed_by="underwriter-a",
            currency="INR",
            income_result=IncomePolicyResult(monthly_income=Decimal("10000")),
            expected_document_ids=[document_id],
            confirmed_by_role="UNDERWRITER",
        )
        return case_id

    case_id = client.portal.call(create_confirmed_case)
    logged = []
    monkeypatch.setattr(
        "src.api.main.logger.info",
        lambda message, *args, **kwargs: logged.append((message, kwargs)),
    )
    payload = {"idempotency_key": "case-kyc-idempotency"}
    first = client.post(
        f"/cases/{case_id}/verifications/kyc", json=payload, headers=UNDERWRITER
    )
    assert first.status_code == 200
    assert first.json()["status"] == VerificationStatus.VERIFIED.value
    assert first.json()["source_trust_level"] == "SYSTEM_DETERMINISTIC"

    replay = client.post(
        f"/cases/{case_id}/verifications/kyc", json=payload, headers=UNDERWRITER
    )
    assert replay.status_code == 200
    assert replay.json()["verification_result_id"] == first.json()["verification_result_id"]
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT COUNT(*) FROM verification_requests WHERE case_id = $1 AND verification_type = 'KYC'",
        case_id,
    ) == 1
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT COUNT(*) FROM verification_results WHERE case_id = $1 AND verification_type = 'KYC'",
        case_id,
    ) == 1
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT COUNT(*) FROM security_audit_events "
        "WHERE case_id = $1 AND event_type = 'LOCAL_KYC_VERIFICATION_COMPLETED'",
        case_id,
    ) == 1
    updated_case = client.portal.call(app.state.store.get_application_case, case_id)
    assert updated_case.decoded_entity_type == "INDIVIDUAL"
    assert updated_case.ubo_required is False
    assert any(item[1]["extra"].get("pan") == "XXXXX1234X" for item in logged)
    assert "ABCPS1234X" not in repr(logged)

    denied = client.post(
        f"/cases/{case_id}/verifications/kyc",
        json={"idempotency_key": "other-user-key"},
        headers=UNDERWRITER_B,
    )
    assert denied.status_code == 403
    evaluation = client.post(f"/cases/{case_id}/evaluate", headers=UNDERWRITER)
    assert evaluation.status_code == 409


def test_sanctions_screening_and_triage_protection(client, monkeypatch):
    async def create_case(name, suffix):
        store = app.state.store
        now = datetime.now(timezone.utc)
        case_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
        await store.create_application_case(ApplicationCase(
            case_id=case_id, applicant_id=f"APP-{suffix}", created_by="underwriter-a",
            created_at=now, updated_at=now,
        ))
        await store.save_document_extraction(StoredDocumentExtraction(
            document_id=document_id, uploaded_by="underwriter-a", filename="test.png",
            content_type="image/png", object_key=f"verified/{document_id}/test.png",
            extracted_at=now, expires_at=now + timedelta(days=90),
            candidates=DocumentFinancialCandidates(), sha256_checksum="a" * 64,
            byte_size=100, scan_status=DocumentScanStatus.CLEAN,
        ))
        await store.link_case_document(case_id, document_id)
        await store.confirm_application_case(
            case_id, UnderwriteRequest(
                applicant_id=f"APP-{suffix}", applicant_name=name,
                requested_loan_amount=100000, stated_monthly_income=10000,
                verified_monthly_income=10000, total_monthly_debt=1000, liquid_reserves=50000,
            ),
            confirmed_by="underwriter-a", currency="INR",
            income_result=IncomePolicyResult(monthly_income=Decimal("10000")),
            expected_document_ids=[document_id], confirmed_by_role="UNDERWRITER",
        )
        return case_id

    case_id = client.portal.call(create_case, "Test Sanctioned Person", "MATCH")
    url = f"/cases/{case_id}/verifications/sanctions-pep"
    from src.engine.sanctions_pep import LocalWatchlistSanctionsPEPAdapter

    executions = []
    original_execute = LocalWatchlistSanctionsPEPAdapter.execute

    async def counted_execute(self, normalized_request, idempotency_key):
        executions.append(self.verification_type)
        return await original_execute(self, normalized_request, idempotency_key)

    monkeypatch.setattr(LocalWatchlistSanctionsPEPAdapter, "execute", counted_execute)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(client.post, url, json={"idempotency_key": "screen-1"}, headers=UNDERWRITER)
            for _ in range(2)
        ]
        first, concurrent_replay = [future.result() for future in futures]
    assert first.status_code == 200
    assert concurrent_replay.json() == first.json()
    assert len(executions) == 2
    sanction = first.json()[0]
    assert sanction["status"] == "MATCH"
    replay = client.post(url, json={"idempotency_key": "screen-1"}, headers=UNDERWRITER)
    assert replay.json() == first.json()
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT protection_type FROM case_protected_rejections WHERE case_id = $1", case_id,
    ) == "SANCTIONS_MATCH"
    assert client.post(f"/cases/{case_id}/reopen", headers=ADMIN).status_code == 409
    triage = f"/cases/{case_id}/verifications/{sanction['verification_result_id']}/triage"
    denied = client.post(triage, json={
        "decision": "CLEAR_FALSE_POSITIVE", "rationale": "reviewed",
    }, headers=ADMIN)
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "sanctions_match_non_overridable"
    assert client.post(f"/cases/{case_id}/evaluate", headers=UNDERWRITER).status_code == 409

    potential_case = client.portal.call(create_case, "Test Sanctioned", "POTENTIAL")
    screened = client.post(
        f"/cases/{potential_case}/verifications/sanctions-pep",
        json={"idempotency_key": "screen-2"}, headers=UNDERWRITER,
    )
    assert screened.status_code == 200
    potential = screened.json()[0]
    assert potential["status"] == "POTENTIAL_MATCH"
    triage = f"/cases/{potential_case}/verifications/{potential['verification_result_id']}/triage"
    data = {"decision": "CLEAR_FALSE_POSITIVE", "rationale": "independent review"}
    assert client.post(triage, json=data, headers=UNDERWRITER).status_code == 403
    assert client.post(triage, json=data, headers=ADMIN_NO_MFA).status_code == 403
    assert client.post(triage, json={**data, "rationale": " "}, headers=SENIOR).status_code == 422
    cleared = client.post(triage, json=data, headers=SENIOR)
    assert cleared.status_code == 200
    assert cleared.json()["review_status"] == "CLEARED_BY_COMPLIANCE"
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT COUNT(*) FROM verification_triage_records WHERE case_id = $1", potential_case,
    ) == 1
    self_case = client.portal.call(create_case, "Test Sanctioned", "SELF")
    client.portal.call(
        app.state.store.pool.execute,
        "UPDATE application_cases SET created_by = $2 WHERE case_id = $1", self_case, "senior-1",
    )
    screened = client.post(
        f"/cases/{self_case}/verifications/sanctions-pep",
        json={"idempotency_key": "screen-self"}, headers=SENIOR,
    )
    assert screened.status_code == 200
    result_id = screened.json()[0]["verification_result_id"]
    assert client.post(
        f"/cases/{self_case}/verifications/{result_id}/triage", json=data, headers=SENIOR
    ).status_code == 403
    confirmed = client.post(
        f"/cases/{self_case}/verifications/{result_id}/triage",
        json={"decision": "CONFIRM_MATCH", "rationale": "independent confirmation"},
        headers=ADMIN,
    )
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "MATCH"
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT protection_type FROM case_protected_rejections WHERE case_id = $1", self_case,
    ) == "SANCTIONS_MATCH"


def test_fraud_screening_locks_triage_and_idempotency(client, monkeypatch):
    from PIL import PngImagePlugin

    from src.engine.decision_store import FraudMatchNonOverridableError
    from src.engine.fraud_assessment import LocalFraudForensicsAdapter

    storage = _FakeDocumentStorage()
    app.state.document_storage = storage

    async def create_case(applicant_id, content, creator="underwriter-a"):
        store = app.state.store
        now = datetime.now(timezone.utc)
        case_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
        key = f"verified/{document_id}/test.png"
        storage.objects[key] = content
        await store.create_application_case(ApplicationCase(
            case_id=case_id, applicant_id=applicant_id, created_by=creator,
            created_at=now, updated_at=now,
        ))
        await store.save_document_extraction(StoredDocumentExtraction(
            document_id=document_id, uploaded_by=creator, filename="test.png",
            content_type="image/png", object_key=key,
            extracted_at=now, expires_at=now + timedelta(days=90),
            candidates=DocumentFinancialCandidates(), sha256_checksum=hashlib.sha256(content).hexdigest(),
            byte_size=len(content), scan_status=DocumentScanStatus.CLEAN,
        ))
        await store.link_case_document(case_id, document_id)
        await store.confirm_application_case(
            case_id, UnderwriteRequest(
                applicant_id=applicant_id, applicant_name="Example Person",
                requested_loan_amount=100000, stated_monthly_income=10000,
                verified_monthly_income=10000, total_monthly_debt=1000, liquid_reserves=50000,
            ),
            confirmed_by=creator, currency="INR",
            income_result=IncomePolicyResult(monthly_income=Decimal("10000")),
            expected_document_ids=[document_id],
            confirmed_by_role="SENIOR_UNDERWRITER" if creator == "senior-1" else "UNDERWRITER",
        )
        return case_id

    executions = []
    original = LocalFraudForensicsAdapter.execute

    async def counted(self, normalized_request, idempotency_key):
        executions.append(idempotency_key)
        return await original(self, normalized_request, idempotency_key)

    monkeypatch.setattr(LocalFraudForensicsAdapter, "execute", counted)
    case = client.portal.call(create_case, "APP-FRAUD-1", _png_bytes())
    url = f"/cases/{case}/verifications/fraud"
    payload = {"idempotency_key": "fraud-first"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(
            lambda _: client.post(url, json=payload, headers=UNDERWRITER), range(2)
        ))
    assert responses[0].status_code == responses[1].status_code == 200
    assert responses[0].json() == responses[1].json()
    assert responses[0].json()["status"] == "VERIFIED"
    assert executions == ["fraud-first"]
    assert client.post(url, json=payload, headers=UNDERWRITER_B).status_code == 403
    assert client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER).status_code == 409
    assert client.post(
        f"/cases/{case}/finalize",
        json={
            "evaluation_id": "evaluation-1",
            "disposition": "REJECT",
            "reviewer_notes": "Verification is incomplete.",
        },
        headers={**UNDERWRITER, "Idempotency-Key": "finalize-incomplete-fraud"},
    ).status_code == 409
    for table in ("verification_requests", "verification_results", "verification_history"):
        assert client.portal.call(
            app.state.store.pool.fetchval,
            f"SELECT count(*) FROM {table} WHERE case_id = $1", case,
        ) == (2 if table == "verification_history" else 1)

    duplicate = client.portal.call(create_case, "APP-FRAUD-2", _png_bytes())
    response = client.post(
        f"/cases/{duplicate}/verifications/fraud",
        json={"idempotency_key": "fraud-duplicate"}, headers=UNDERWRITER,
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "FAILED"
    assert result["review_status"] == "CONFIRMED_FRAUD"
    assert "DUPLICATE_DOCUMENT_ACROSS_APPLICANTS" in {
        signal["signal_code"] for signal in result["normalization_metadata"]["fraud_signals"]
    }
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT protection_type FROM case_protected_rejections WHERE case_id = $1", duplicate,
    ) == "FRAUD"
    assert client.post(f"/cases/{duplicate}/reopen", headers=ADMIN).status_code == 409
    denied = client.post(
        f"/cases/{duplicate}/verifications/{result['verification_result_id']}/triage",
        json={"decision": "CLEAR_FALSE_POSITIVE", "rationale": "reviewed"}, headers=ADMIN,
    )
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "fraud_match_non_overridable"
    with pytest.raises(FraudMatchNonOverridableError):
        client.portal.call(
            app.state.store.triage_screening_result, duplicate, result["verification_result_id"],
            "CLEAR_FALSE_POSITIVE", "reviewed", "admin-1", "ADMIN", True, None,
        )

    third = client.portal.call(create_case, "APP-FRAUD-3", _png_bytes())
    previous = client.post(
        f"/cases/{third}/verifications/fraud",
        json={"idempotency_key": "fraud-previous"}, headers=UNDERWRITER,
    ).json()
    assert "PREVIOUSLY_REJECTED_DOCUMENT_HASH" in {
        signal["signal_code"] for signal in previous["normalization_metadata"]["fraud_signals"]
    }

    output = BytesIO()
    Image.new("RGB", (9, 9), "red").save(output, format="PNG")
    prior_fraud_case = client.portal.call(create_case, "APP-FRAUD-2", output.getvalue())
    velocity = client.post(
        f"/cases/{prior_fraud_case}/verifications/fraud",
        json={"idempotency_key": "fraud-prior"}, headers=UNDERWRITER,
    )
    assert velocity.status_code == 200 and velocity.json()["status"] == "NEEDS_REVIEW"
    assert "APPLICANT_VELOCITY_SPIKE" in {
        signal["signal_code"]
        for signal in velocity.json()["normalization_metadata"]["fraud_signals"]
    }

    output = BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text("Software", "GIMP")
    Image.new("RGB", (10, 10), "white").save(output, format="PNG", pnginfo=info)
    review_case = client.portal.call(create_case, "APP-FRAUD-REVIEW", output.getvalue())
    review = client.post(
        f"/cases/{review_case}/verifications/fraud",
        json={"idempotency_key": "fraud-review"}, headers=UNDERWRITER,
    ).json()
    assert review["status"] == "NEEDS_REVIEW"
    triage = f"/cases/{review_case}/verifications/{review['verification_result_id']}/triage"
    data = {"decision": "CLEAR_FALSE_POSITIVE", "rationale": "independent review"}
    assert client.post(triage, json=data, headers=UNDERWRITER).status_code == 403
    assert client.post(triage, json=data, headers=ADMIN_NO_MFA).status_code == 403
    assert client.post(triage, json={**data, "rationale": " "}, headers=SENIOR).status_code == 422
    assert client.post(triage, json=data, headers=SENIOR).json()["review_status"] == "CLEARED_BY_COMPLIANCE"
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT count(*) FROM verification_triage_records WHERE case_id = $1", review_case,
    ) == 1

    output = BytesIO()
    Image.new("RGB", (11, 11), "white").save(output, format="PNG", pnginfo=info)
    self_case = client.portal.call(create_case, "APP-FRAUD-SELF", output.getvalue(), "senior-1")
    self_review = client.post(
        f"/cases/{self_case}/verifications/fraud",
        json={"idempotency_key": "fraud-self"}, headers=SENIOR,
    ).json()
    assert self_review["status"] == "NEEDS_REVIEW"
    self_triage = f"/cases/{self_case}/verifications/{self_review['verification_result_id']}/triage"
    assert client.post(self_triage, json=data, headers=SENIOR).status_code == 403
    confirmed = client.post(
        self_triage, json={"decision": "CONFIRM_FRAUD", "rationale": "independent confirmation"},
        headers=ADMIN,
    )
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "FAILED"
    assert confirmed.json()["review_status"] == "CONFIRMED_FRAUD"
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT protection_type FROM case_protected_rejections WHERE case_id = $1", self_case,
    ) == "FRAUD"
    assert client.post(self_triage, json=data, headers=ADMIN).status_code == 409
    assert client.post(f"/cases/{self_case}/reopen", headers=ADMIN).status_code == 409

    corrupt_case = client.portal.call(create_case, "APP-FRAUD-CORRUPT", _png_bytes())
    key = client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT d.object_key FROM document_extractions d JOIN case_documents c "
        "ON c.document_id = d.document_id WHERE c.case_id = $1",
        corrupt_case,
    )
    storage.objects[key] = b"corrupted"
    response = client.post(
        f"/cases/{corrupt_case}/verifications/fraud",
        json={"idempotency_key": "fraud-corrupt"}, headers=UNDERWRITER,
    )
    assert response.status_code == 503
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT d.scan_status FROM document_extractions d JOIN case_documents c "
        "ON c.document_id = d.document_id WHERE c.case_id = $1", corrupt_case,
    ) == "SCAN_ERROR"
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT count(*) FROM security_audit_events WHERE case_id = $1 "
        "AND event_type = 'DOCUMENT_INTEGRITY_MISMATCH'", corrupt_case,
    ) == 1


def test_ubo_verification_graph_idempotency_sanctions_lock_and_triage(client):
    storage = _FakeDocumentStorage()
    app.state.document_storage = storage

    async def create_case(suffix, ubo_required=True, entity_type=EntityType.CORP):
        store = app.state.store
        now = datetime.now(timezone.utc)
        case_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
        content = _png_bytes()
        object_key = f"verified/{document_id}/corporate.png"
        storage.objects[object_key] = content
        applicant_id = f"APP-UBO-{suffix}"
        await store.create_application_case(ApplicationCase(
            case_id=case_id, applicant_id=applicant_id, created_by="underwriter-a",
            created_at=now, updated_at=now,
        ))
        await store.save_document_extraction(StoredDocumentExtraction(
            document_id=document_id, uploaded_by="underwriter-a", filename="corporate.png",
            content_type="image/png", object_key=object_key,
            extracted_at=now, expires_at=now + timedelta(days=90),
            candidates=DocumentFinancialCandidates(),
            sha256_checksum=hashlib.sha256(content).hexdigest(),
            byte_size=len(content), scan_status=DocumentScanStatus.CLEAN,
        ))
        await store.link_case_document(case_id, document_id)
        await store.confirm_application_case(
            case_id,
            UnderwriteRequest(
                applicant_id=applicant_id, entity_type=entity_type,
                pan="ABCPS1234X" if entity_type == EntityType.INDIVIDUAL else None,
                applicant_name="Example Person" if entity_type == EntityType.INDIVIDUAL else None,
                requested_loan_amount=100000, stated_monthly_income=10000,
                verified_monthly_income=10000, total_monthly_debt=1000, liquid_reserves=50000,
            ),
            confirmed_by="underwriter-a", currency="INR",
            income_result=IncomePolicyResult(monthly_income=Decimal("10000")),
            expected_document_ids=[document_id], confirmed_by_role="UNDERWRITER",
        )
        decoded_type = "INDIVIDUAL" if entity_type == EntityType.INDIVIDUAL else "COMPANY"
        await store.update_case_kyc_metadata(case_id, decoded_type, ubo_required)
        verification_request = VerificationRequest(
            case_id=case_id, applicant_id=applicant_id, verification_type=VerificationType.KYC,
            requested_attributes={"snapshot_id": "snapshot"},
            requesting_service="test", requested_at=now, idempotency_key=f"kyc-{suffix}",
        )
        persisted = await store.create_verification_request(verification_request)
        await store.append_verification_result(VerificationResult(
            case_id=case_id, verification_request_id=persisted.verification_request_id,
            verification_type=VerificationType.KYC, provider_id="local-indian-kyc-v1",
            adapter_version="1", status=VerificationStatus.VERIFIED,
            checked_at=now, expires_at=now + timedelta(days=90),
            source_trust_level=SourceTrustLevel.SYSTEM_DETERMINISTIC,
            normalization_metadata={"classification_source": "PAN_STRUCTURAL_ONLY"},
        ))
        return case_id, document_id, applicant_id

    def graph_for(document_id, owner_name="Example Owner", owner_dob="1980-01-01",
                  owner_pan="ABCPD1234F"):
        return {
            "root_entity_id": "applicant",
            "nodes": [
                {"node_id": "applicant", "node_type": "ENTITY", "full_name": "Applicant Co", "pan": "CIN123"},
                {
                    "node_id": "ubo", "node_type": "INDIVIDUAL", "full_name": owner_name,
                    "pan": owner_pan, "date_of_birth": owner_dob, "nationality": "IN",
                },
                {
                    "node_id": "other", "node_type": "INDIVIDUAL", "full_name": "Other Person",
                    "pan": "ABCPD5678F", "date_of_birth": "1982-02-02", "nationality": "IN",
                },
            ],
            "edges": [
                {"owner_node_id": "ubo", "owned_entity_node_id": "applicant",
                 "ownership_pct": 20, "evidence_document_id": document_id},
                {"owner_node_id": "other", "owned_entity_node_id": "applicant",
                 "ownership_pct": 80, "evidence_document_id": document_id},
            ],
        }

    company_case, document_id, _ = client.portal.call(create_case, "COMPANY")
    url = f"/cases/{company_case}/verifications/ubo"
    payload = {"idempotency_key": "ubo-company-1", "ownership_graph": graph_for(document_id)}
    response = client.post(url, json=payload, headers=UNDERWRITER)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "VERIFIED"
    assert result["provider_id"] == "local-ubo-graph-v1"
    assert client.post(url, json=payload, headers=UNDERWRITER).json() == result
    assert client.post(url, json=payload, headers=UNDERWRITER_B).status_code == 403
    owner = client.portal.call(
        app.state.store.pool.fetchrow,
        "SELECT full_name, pan_masked, pan_sha256, effective_ownership_pct, ownership_type, "
        "watchlist_status FROM case_beneficial_owners WHERE case_id = $1 AND full_name = $2",
        company_case, "Example Owner",
    )
    assert owner["pan_masked"] == "XXXXX1234F"
    assert owner["pan_sha256"] == hashlib.sha256(b"ABCPD1234F").hexdigest()
    assert owner["effective_ownership_pct"] == 20
    assert owner["ownership_type"] == "DIRECT" and owner["watchlist_status"] == "CLEAR"
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT count(*) FROM verification_requests WHERE case_id = $1 AND verification_type = 'UBO'",
        company_case,
    ) == 1

    individual_case, _, _ = client.portal.call(
        create_case, "INDIVIDUAL", False, EntityType.INDIVIDUAL,
    )
    not_required = client.post(
        f"/cases/{individual_case}/verifications/ubo",
        json={"idempotency_key": "ubo-individual"}, headers=UNDERWRITER,
    )
    assert not_required.status_code == 200
    assert not_required.json()["status"] == "VERIFIED"
    assert not_required.json()["match_details"]["reason_code"] == "UBO_NOT_REQUIRED_FOR_ENTITY_CLASS"
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT count(*) FROM case_beneficial_owners WHERE case_id = $1", individual_case,
    ) == 0

    sanctions_case, sanctions_doc, _ = client.portal.call(create_case, "SANCTIONS")
    sanctions_graph = graph_for(sanctions_doc, "Test Sanctioned Person", "1970-01-02")
    hit = client.post(
        f"/cases/{sanctions_case}/verifications/ubo",
        json={"idempotency_key": "ubo-sanctions", "ownership_graph": sanctions_graph},
        headers=UNDERWRITER,
    )
    assert hit.status_code == 200
    assert hit.json()["status"] == "FAILED"
    assert hit.json()["match_details"]["reason_code"] == "UBO_SANCTIONS_MATCH"
    protection = client.portal.call(
        app.state.store.pool.fetchrow,
        "SELECT protection_type, reason_code FROM case_protected_rejections WHERE case_id = $1",
        sanctions_case,
    )
    assert protection["protection_type"] == "SANCTIONS_MATCH"
    assert protection["reason_code"] == "UBO_SANCTIONS_MATCH"
    assert client.post(f"/cases/{sanctions_case}/reopen", headers=ADMIN).status_code == 409
    triage_url = (
        f"/cases/{sanctions_case}/verifications/{hit.json()['verification_result_id']}/triage"
    )
    denied = client.post(
        triage_url,
        json={"decision": "CLEAR_FALSE_POSITIVE", "rationale": "reviewed"},
        headers=ADMIN,
    )
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "sanctions_match_non_overridable"

    pep_case, pep_doc, _ = client.portal.call(create_case, "PEP")
    pep_graph = graph_for(pep_doc, "Test Public Office Holder")
    pep = client.post(
        f"/cases/{pep_case}/verifications/ubo",
        json={"idempotency_key": "ubo-pep", "ownership_graph": pep_graph},
        headers=UNDERWRITER,
    )
    assert pep.status_code == 200 and pep.json()["status"] == "NEEDS_REVIEW"
    pep_triage = (
        f"/cases/{pep_case}/verifications/{pep.json()['verification_result_id']}/triage"
    )
    assert client.post(
        pep_triage,
        json={"decision": "CONFIRM_SMO_OR_GAP", "rationale": "compliance review"},
        headers=SENIOR,
    ).json()["review_status"] == "CLEARED_BY_COMPLIANCE"


def test_clean_upload_is_promoted_and_checksum_is_enforced(client, monkeypatch):
    storage = _FakeDocumentStorage()
    app.state.document_storage = storage
    monkeypatch.setattr(
        "src.api.main.extract_document_candidates",
        AsyncMock(return_value=DocumentFinancialCandidates()),
    )
    case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER).json()
    content = _png_bytes()
    uploaded = client.post(
        f"/cases/{case['case_id']}/documents",
        files={"file": ("statement.png", content, "image/png")},
        headers=UNDERWRITER,
    )
    assert uploaded.status_code == 200, uploaded.text
    doc_id = uploaded.json()["document_id"]
    record = client.portal.call(app.state.store.get_document_extraction, doc_id)
    assert record.scan_status == DocumentScanStatus.CLEAN
    assert record.sha256_checksum == hashlib.sha256(content).hexdigest()
    assert record.byte_size == len(content)
    assert record.object_key.startswith("verified/")
    assert record.quarantine_object_key is None
    assert list(storage.objects) == [record.object_key]

    downloaded = client.get(
        f"/cases/{case['case_id']}/documents/{doc_id}/content", headers=UNDERWRITER
    )
    assert downloaded.status_code == 200
    assert downloaded.content == content

    storage.objects[record.object_key] = content + b"tampered"
    tampered = client.get(
        f"/cases/{case['case_id']}/documents/{doc_id}/content", headers=UNDERWRITER
    )
    assert tampered.status_code == 409
    assert tampered.json()["detail"]["code"] == "document_integrity_mismatch"
    assert client.get(
        f"/cases/{case['case_id']}/documents/{doc_id}/evidence", headers=UNDERWRITER
    ).status_code == 409
    assert client.post(
        f"/cases/{case['case_id']}/documents/{doc_id}/corrections",
        json={
            "field_path": "monthly_income",
            "target_page_number": 1,
            "corrected_value": 9500,
            "correction_reason": "Checksum tamper must block corrections.",
        },
        headers=UNDERWRITER,
    ).status_code == 409
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT scan_status FROM document_extractions WHERE document_id = $1",
        doc_id,
    ) == "SCAN_ERROR"
    assert client.portal.call(
        app.state.store.pool.fetchval,
        "SELECT COUNT(*) FROM security_audit_events "
        "WHERE event_type = 'DOCUMENT_INTEGRITY_MISMATCH' AND target_id = $1",
        doc_id,
    ) == 1


def test_non_clean_documents_are_rejected_on_link_download_and_confirmation(
    client, underwrite_payload
):
    storage = _FakeDocumentStorage()
    app.state.document_storage = storage
    case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER).json()
    now = datetime.now(timezone.utc)
    record = StoredDocumentExtraction(
        document_id=str(uuid.uuid4()),
        uploaded_by="underwriter-a",
        filename="pending.pdf",
        content_type="application/pdf",
        object_key="verified/pending/pending.pdf",
        extracted_at=now,
        expires_at=now + timedelta(days=30),
        candidates=DocumentFinancialCandidates(),
        scan_status=DocumentScanStatus.PENDING,
        quarantine_object_key="quarantine/pending/pending.pdf",
    )
    client.portal.call(app.state.store.save_document_extraction, record)

    linked = client.post(
        f"/cases/{case['case_id']}/documents/link",
        json={"document_id": record.document_id},
        headers=UNDERWRITER,
    )
    assert linked.status_code == 409
    assert linked.json()["detail"]["code"] == "document_not_clean"

    async def force_existing_link():
        await app.state.store.pool.execute(
            "INSERT INTO case_documents (case_id, document_id, linked_at) VALUES ($1, $2, $3)",
            case["case_id"], record.document_id, now,
        )
        await app.state.store.pool.execute(
            "UPDATE application_cases SET state = 'EVIDENCE_UPLOADED' WHERE case_id = $1",
            case["case_id"],
        )

    client.portal.call(force_existing_link)
    content = client.get(
        f"/cases/{case['case_id']}/documents/{record.document_id}/content",
        headers=UNDERWRITER,
    )
    assert content.status_code == 409
    assert content.json()["detail"]["code"] == "document_not_clean"

    confirmation = client.post(
        f"/cases/{case['case_id']}/confirm",
        json={
            "currency": "INR",
            "application": underwrite_payload,
            "income_evidence": None,
        },
        headers=UNDERWRITER,
    )
    assert confirmation.status_code == 409
    assert confirmation.json()["detail"]["code"] == "document_not_clean"


def test_document_candidates_require_confirmation_before_underwriting(
    client, underwrite_payload, monkeypatch
):
    storage = _FakeDocumentStorage()
    app.state.document_storage = storage
    candidates = DocumentFinancialCandidates(
        monthly_income=FinancialFigureCandidate(
            value=999999.0,
            currency="USD",
            period="monthly",
            confidence=0.99,
            page_number=1,
            evidence="Monthly income: $999,999",
        )
    )
    extractor = AsyncMock(return_value=candidates)
    monkeypatch.setattr("src.api.main.extract_document_candidates", extractor)

    uploaded = _png_bytes()
    response = client.post(
        "/documents/extract",
        files={"file": ("folder\\statement.png", uploaded, "image/png")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 200, response.text
    extraction = response.json()
    document_id = extraction["document_id"]
    assert extraction["filename"] == "statement.png"
    assert extraction["candidates"]["monthly_income"]["value"] == 999999.0
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0

    fetched = client.get(f"/documents/{document_id}", headers=UNDERWRITER)
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "PENDING_CONFIRMATION"

    confirmed = client.post(
        "/underwrite/document/confirm",
        json={"document_id": document_id, "application": underwrite_payload},
        headers=UNDERWRITER,
    )
    assert confirmed.status_code == 410, confirmed.text
    assert client.get(f"/documents/{document_id}", headers=UNDERWRITER).json()["status"] == (
        "PENDING_CONFIRMATION"
    )


def test_unknown_decision_is_404(client):
    assert client.get("/decisions/does-not-exist", headers=AUDITOR).status_code == 404


def test_unhandled_errors_are_sanitized(client, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(app.state.store, "create_application_case", boom)
    response = client.post(
        "/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER
    )
    assert response.status_code == 500
    assert "secret internal detail" not in response.text
    assert response.json()["request_id"]


def test_rate_limit(client, monkeypatch):
    monkeypatch.setattr(underwriting_limiter, "limit", 1)
    first = client.post(
        "/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER
    )
    limited = client.post(
        "/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER
    )
    other_person = client.post(
        "/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER_B
    )
    assert [first.status_code, limited.status_code, other_person.status_code] == [200, 429, 200]


def _months(count):
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().replace(day=1)
    result = []
    for _ in range(count):
        today = (today - timedelta(days=1)).replace(day=1)
        result.append(today.isoformat())
    return result


def _salary_evidence(payslip_id, bank_id):
    source = lambda document_id: {"document_id": document_id, "page_number": 1}  # noqa: E731
    months = _months(6)
    return {
        "months": [
            {
                "month": month,
                "payslip_net": "9500",
                "payslip_variable_net": "0",
                "payslip_source": source(payslip_id),
                "bank_salary_credit": "9500",
                "bank_variable_net": "0",
                "bank_source": source(bank_id),
                "is_employer_transfer": True,
                "unexplained_gap_over_30_days": False,
            }
            for month in months[:3]
        ],
        "bank_statement_months": [
            {"month": month, "source": source(bank_id)} for month in months
        ],
    }


def _case_with_documents(client, monkeypatch):
    app.state.document_storage = _FakeDocumentStorage()
    monkeypatch.setattr(
        "src.api.main.extract_document_candidates",
        AsyncMock(return_value=DocumentFinancialCandidates(
            monthly_income=FinancialFigureCandidate(
                value=999999, currency="USD", page_number=1, evidence="unverified amount"
            )
        )),
    )
    response = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER)
    assert response.status_code == 200, response.text
    case_id = response.json()["case_id"]
    documents = []
    for filename in ("payslip.png", "bank.png"):
        response = client.post(
            f"/cases/{case_id}/documents",
            files={"file": (filename, _png_bytes(), "image/png")},
            headers=UNDERWRITER,
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "PENDING_CONFIRMATION"
        documents.append(response.json()["document_id"])
    return case_id, documents


def _confirm(
    client, case_id, application, evidence, *, headers=UNDERWRITER,
    approved_override_request_id=None,
):
    payload = {
        "currency": "INR",
        "application": application,
        "income_evidence": evidence,
    }
    if approved_override_request_id is not None:
        payload["approved_override_request_id"] = approved_override_request_id
    return client.post(
        f"/cases/{case_id}/confirm",
        json=payload,
        headers=headers,
    )


def test_case_confirmation_uses_reviewed_income_and_evaluation_remains_blocked(
    client, monkeypatch, underwrite_payload
):
    case_id, documents = _case_with_documents(client, monkeypatch)
    original = client.get(f"/cases/{case_id}/documents/{documents[0]}/content", headers=UNDERWRITER)
    assert original.status_code == 200 and original.content == _png_bytes()
    assert original.headers["cache-control"] == "no-store"
    inline_original = client.get(
        f"/cases/{case_id}/documents/{documents[0]}/content?inline=true",
        headers=UNDERWRITER,
    )
    assert inline_original.status_code == 200
    assert inline_original.headers["content-disposition"].startswith("inline;")
    assert "object_key" not in client.get(f"/cases/{case_id}/documents", headers=AUDITOR).text
    before_evidence = client.get(
        f"/cases/{case_id}/documents/{documents[0]}/evidence", headers=UNDERWRITER
    )
    assert before_evidence.status_code == 200
    before_payload = before_evidence.json()
    assert before_payload["extracted_text_pages"][0]["extraction_method"] == "OCR"
    assert before_payload["extracted_text_pages"][0]["is_verified"] is False
    assert before_payload["candidates"]["monthly_income"]["provenance"]["extractor_type"] == "VISION"
    correction = client.post(
        f"/cases/{case_id}/documents/{documents[0]}/corrections",
        json={
            "field_path": "monthly_net_salary",
            "target_page_number": 1,
            "original_value": 999999,
            "corrected_value": 9500,
            "correction_reason": "Checked against the source payslip.",
        },
        headers=UNDERWRITER,
    )
    assert correction.status_code == 200, correction.text
    correction_id = correction.json()["correction_id"]
    assert client.post(
        f"/cases/{case_id}/documents/{documents[0]}/corrections",
        json={
            "field_path": "monthly_net_salary",
            "target_page_number": 1,
            "corrected_value": 9500,
            "correction_reason": "MFA is required.",
        },
        headers=NO_MFA,
    ).status_code == 403
    assert client.post(
        f"/cases/{case_id}/documents/{documents[0]}/corrections",
        json={
            "field_path": "monthly_net_salary",
            "target_page_number": 2,
            "corrected_value": 9500,
            "correction_reason": "Page must exist.",
        },
        headers=UNDERWRITER,
    ).status_code == 422
    bank_document = client.portal.call(
        app.state.store.get_document_extraction, documents[1]
    )
    table = ExtractedTableArtifact(
        table_index=0,
        page_number=1,
        headers=["Description", "Amount"],
        rows=[["Net salary", "INR 9,500"]],
        cell_provenance={
            "1,1": ExtractedTableCellProvenance(
                raw_value="INR 9,500",
                parsed_amount=9500,
                currency="INR",
                document_id=documents[1],
                document_sha256=bank_document.sha256_checksum,
                page_number=1,
                extractor_type="PDF_TABLE",
                extractor_version="test-table-parser-v1",
            )
        },
        document_id=documents[1],
        document_sha256=bank_document.sha256_checksum,
        extractor_type="PDF_TABLE",
        extractor_version="test-table-parser-v1",
    )
    client.portal.call(
        app.state.store.save_document_extracted_tables, documents[1], [table]
    )
    bank_evidence_before = client.get(
        f"/cases/{case_id}/documents/{documents[1]}/evidence", headers=UNDERWRITER
    ).json()
    table_correction = client.post(
        f"/cases/{case_id}/documents/{documents[1]}/corrections",
        json={
            "field_path": "table[0].row[1].col[1]",
            "target_page_number": 1,
            "target_cell_ref": "1,1",
            "original_value": "INR 9,500",
            "corrected_value": "INR 9,500",
            "correction_reason": "Confirmed the source cell.",
        },
        headers=UNDERWRITER,
    )
    assert table_correction.status_code == 200, table_correction.text
    bank_evidence_after = client.get(
        f"/cases/{case_id}/documents/{documents[1]}/evidence", headers=UNDERWRITER
    ).json()
    assert bank_evidence_after["tables"] == bank_evidence_before["tables"]
    assert len(bank_evidence_after["corrections"]) == 1
    after_payload = client.get(
        f"/cases/{case_id}/documents/{documents[0]}/evidence", headers=UNDERWRITER
    ).json()
    assert after_payload["candidates"] == before_payload["candidates"]
    assert after_payload["tables"] == before_payload["tables"]
    assert [item["correction_id"] for item in after_payload["corrections"]] == [correction_id]

    evidence = _salary_evidence(*documents)
    evidence["months"][0]["payslip_source"]["correction_id"] = correction_id
    evidence["months"][0]["bank_source"].update({"table_index": 0, "cell_ref": "1,1"})
    confirmed = _confirm(client, case_id, {**underwrite_payload, "verified_monthly_income": 1}, evidence)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["application"]["verified_monthly_income"] == 9500
    assert set(confirmed.json()["document_ids"]) == set(documents)
    reconciliations = confirmed.json()["evidence_reconciliation"]
    assert any(item["reconciliation_status"] == "MATCHED_CORRECTION" for item in reconciliations)
    assert any(item["reconciliation_status"] == "MATCHED_EXTRACTION" for item in reconciliations)
    assert any(
        item["reconciliation_status"] == "UNCORROBORATED_MANUAL_ENTRY"
        for item in reconciliations
    )
    review_items = client.get("/review-queue", headers=UNDERWRITER)
    assert review_items.status_code == 200
    assert any(
        item["case_id"] == case_id
        and item["item_type"] == "INCOME_EVIDENCE_DISCREPANCY"
        and "UNCORROBORATED_MANUAL_ENTRY" in item["reason_codes"]
        for item in review_items.json()
    )
    assert client.get(f"/cases/{case_id}/snapshot", headers=AUDITOR).status_code == 200
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0

    evaluated = client.post(f"/cases/{case_id}/evaluate", headers=UNDERWRITER)
    assert evaluated.status_code == 409, evaluated.text
    assert evaluated.json()["detail"]["code"] == "verification_incomplete"
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0
    assert client.get(f"/cases/{case_id}/evaluation", headers=AUDITOR).status_code == 404
    assert client.post(
        f"/cases/{case_id}/finalize",
        json={
            "evaluation_id": "evaluation-1",
            "disposition": "REJECT",
            "reviewer_notes": "Verification is incomplete.",
        },
        headers={**UNDERWRITER, "Idempotency-Key": "finalize-incomplete-confirm"},
    ).status_code == 409
    assert client.get(f"/cases/{case_id}", headers=UNDERWRITER).json()["state"] == "CONFIRMED"
    assert all(
        client.get(f"/documents/{doc}", headers=UNDERWRITER).json()["status"] == "PENDING_CONFIRMATION"
        for doc in documents
    )


def test_income_missing_conflicts_and_invalid_sources_block_confirmation(
    client, monkeypatch, underwrite_payload
):
    case_id, docs = _case_with_documents(client, monkeypatch)
    assert _confirm(client, case_id, underwrite_payload, None).status_code == 409
    evidence = _salary_evidence(*docs)
    for month in evidence["months"]:
        month["bank_salary_credit"] = "7000"
    blocked = _confirm(client, case_id, underwrite_payload, evidence)
    assert blocked.status_code == 409
    assert "25%" in blocked.json()["detail"]
    evidence = _salary_evidence(*docs)
    evidence["months"][0]["payslip_source"]["page_number"] = 2
    assert "does not exist" in _confirm(client, case_id, underwrite_payload, evidence).json()["detail"]
    evidence["months"][0]["payslip_source"]["document_id"] = "unlinked"
    assert "not linked" in _confirm(client, case_id, underwrite_payload, evidence).json()["detail"]
    assert client.post(f"/cases/{case_id}/evaluate", headers=UNDERWRITER).status_code == 409
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0


def test_income_override_requires_distinct_mfa_checker_approval(client, underwrite_payload):
    case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER).json()["case_id"]
    direct = client.post(
        f"/cases/{case}/confirm",
        json={
            "currency": "INR", "application": underwrite_payload, "income_evidence": None,
            "income_override": {"monthly_income": "9500", "reason": "caller claim"},
        },
        headers=ADMIN,
    )
    assert direct.status_code == 422

    pending = client.post(
        f"/cases/{case}/maker-checker-requests",
        json={
            "action_type": "INCOME_EVIDENCE_OVERRIDE",
            "payload": {"monthly_income": "9500"},
            "reason": "Reviewed alternative evidence",
        },
        headers=UNDERWRITER,
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "PENDING"
    request_id = pending.json()["request_id"]

    self_review = client.post(
        f"/maker-checker-requests/{request_id}/decision",
        json={"decision": "APPROVED", "reason": "self review"},
        headers=UNDERWRITER,
    )
    assert self_review.status_code == 403

    reviewed = client.post(
        f"/maker-checker-requests/{request_id}/decision",
        json={"decision": "APPROVED", "reason": "Independent review complete"},
        headers=CHECKER,
    )
    assert reviewed.status_code == 200, reviewed.text
    confirmed = _confirm(
        client, case, underwrite_payload, None,
        approved_override_request_id=request_id,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["document_ids"] == []
    snapshot = client.get(f"/cases/{case}/snapshot", headers=ADMIN)
    assert snapshot.status_code == 200
    assert snapshot.json()["income_override"]["reason"] == "Reviewed alternative evidence"
    assert client.post(f"/cases/{case}/evaluate", headers=ADMIN).status_code == 409

    admin_case = client.post(
        "/cases", json={"applicant_id": "APP-ADMIN"}, headers=ADMIN
    ).json()["case_id"]
    admin_request = client.post(
        f"/cases/{admin_case}/maker-checker-requests",
        json={
            "action_type": "INCOME_EVIDENCE_OVERRIDE",
            "payload": {"monthly_income": "10000"},
            "reason": "Admin maker request",
        },
        headers=ADMIN,
    ).json()["request_id"]
    admin_self_review = client.post(
        f"/maker-checker-requests/{admin_request}/decision",
        json={"decision": "APPROVED", "reason": "admin self review"},
        headers=ADMIN,
    )
    assert admin_self_review.status_code == 403


def test_policy_exception_requests_cannot_create_clean_approval_or_override_protected_results(client):
    case = client.post(
        "/cases", json={"applicant_id": "APP-POLICY"}, headers=UNDERWRITER
    ).json()["case_id"]
    base = {
        "action_type": "POLICY_EXCEPTION_OVERRIDE",
        "reason": "Written policy review",
    }
    clean_approval = client.post(
        f"/cases/{case}/maker-checker-requests",
        json={
            **base,
            "payload": {"requested_outcome": "APPROVE", "policy_codes": ["DSCR"]},
        },
        headers=UNDERWRITER,
    )
    assert clean_approval.status_code == 422
    protected = client.post(
        f"/cases/{case}/maker-checker-requests",
        json={
            **base,
            "payload": {"requested_outcome": "CONDITIONAL_APPROVAL", "policy_codes": ["FRAUD"]},
        },
        headers=UNDERWRITER,
    )
    assert protected.status_code == 403


@pytest.mark.parametrize("role", [UNDERWRITER, ADMIN])
@pytest.mark.parametrize(
    ("claim", "value"),
    [
        ("kyc_confidence_score", 1.0),
        ("document_tampering_score", 0.0),
        ("synthetic_voice_probability", 0.0),
        ("pep_or_sanctions_hit", False),
        ("ubo_verified", True),
        ("sanctions_status", "CLEAR"),
        ("pep_status", "CLEAR"),
        ("verification_results", []),
    ],
)
def test_callers_cannot_submit_trusted_verification_claims(
    client, underwrite_payload, role, claim, value
):
    case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER).json()["case_id"]
    response = _confirm(
        client, case, {**underwrite_payload, claim: value}, None, headers=role,
    )
    assert response.status_code == 422, response.text


def test_case_reopen_requires_new_confirmation_and_evaluation(client, monkeypatch, underwrite_payload):
    case, docs = _case_with_documents(client, monkeypatch)
    evidence = _salary_evidence(*docs)
    assert _confirm(client, case, underwrite_payload, evidence).status_code == 200
    assert client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER).status_code == 409
    assert client.post(f"/cases/{case}/reopen", headers=UNDERWRITER).status_code == 200
    assert client.get(f"/cases/{case}/evaluation", headers=UNDERWRITER).status_code == 404
    assert client.post(
        f"/cases/{case}/finalize",
        json={
            "evaluation_id": "evaluation-1",
            "disposition": "REJECT",
            "reviewer_notes": "No evaluation exists.",
        },
        headers={**ADMIN, "Idempotency-Key": "finalize-after-reopen"},
    ).status_code == 409
    assert _confirm(client, case, underwrite_payload, evidence).status_code == 200
    assert client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER).status_code == 409


def test_underwriters_cannot_read_or_mutate_another_persons_case(client, monkeypatch):
    created = client.post(
        "/cases", json={"applicant_id": "APP-B"}, headers=UNDERWRITER_B
    )
    assert created.status_code == 200, created.text
    case_id = created.json()["case_id"]
    assert client.get(f"/cases/{case_id}", headers=UNDERWRITER).status_code == 403
    assert client.get(f"/cases/{case_id}/documents", headers=UNDERWRITER).status_code == 403
    assert client.post(
        f"/cases/{case_id}/documents/link",
        json={"document_id": "not-owned"},
        headers=UNDERWRITER,
    ).status_code == 403
    monkeypatch.setattr(
        app.state.store,
        "get",
        AsyncMock(return_value=MagicMock(decided_by="underwriter-b")),
    )
    assert client.get("/decisions/other-reviewer-decision", headers=UNDERWRITER).status_code == 403


def test_auditor_is_read_only_on_case_workflow(client):
    created = client.post(
        "/cases", json={"applicant_id": "APP-AUDIT"}, headers=UNDERWRITER
    )
    case_id = created.json()["case_id"]
    assert client.get(f"/cases/{case_id}", headers=AUDITOR).status_code == 200
    assert client.post(
        "/cases", json={"applicant_id": "APP-AUDIT-2"}, headers=AUDITOR
    ).status_code == 403
    assert client.post(f"/cases/{case_id}/reopen", headers=AUDITOR).status_code == 403


def test_sensitive_routes_reject_missing_or_stale_mfa(client, monkeypatch, underwrite_payload):
    case, docs = _case_with_documents(client, monkeypatch)
    evidence = _salary_evidence(*docs)
    assert _confirm(client, case, underwrite_payload, evidence).status_code == 200
    for headers in (NO_MFA, STALE_MFA):
        response = client.post(
            f"/cases/{case}/finalize",
            json={
                "evaluation_id": "evaluation-1",
                "disposition": "REJECT",
                "reviewer_notes": "MFA policy check.",
            },
            headers=headers,
        )
        assert response.status_code == 403
        assert response.json()["detail"]["code"] in {"mfa_required", "mfa_step_up_required"}
        assert client.post(f"/cases/{case}/reopen", headers=headers).status_code == 403


def test_business_income_and_short_bank_history_route_to_manual_review(
    client, monkeypatch, underwrite_payload
):
    case, docs = _case_with_documents(client, monkeypatch)
    months = _months(3)
    current = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    latest = current.year if (current.month, current.day) > (3, 31) else current.year - 1
    source = {"document_id": docs[0], "page_number": 1}
    evidence = {
        "years": [
            {"period_end": f"{year}-03-31", "profit_after_tax": "114000", "depreciation": "0",
             "itr_source": source, "computation_source": source}
            for year in (latest - 1, latest)
        ],
        "bank_statement_months": [
            {"month": month, "source": {"document_id": docs[1], "page_number": 1}}
            for month in months
        ],
        "bank_reconciliation_confirmed": True,
        "latest_returns_confirmed": True,
    }
    confirmed = _confirm(client, case, underwrite_payload, evidence)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["application"]["verified_monthly_income"] == 9500
    evaluated = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER)
    assert evaluated.status_code == 409, evaluated.text


def test_llm_escalation_is_not_finalized_without_reviewer(
    client, monkeypatch, underwrite_payload
):
    case, docs = _case_with_documents(client, monkeypatch)
    assert _confirm(client, case, underwrite_payload, _salary_evidence(*docs)).status_code == 200
    llm = MagicMock()
    llm.generate_memo.remote.aio = AsyncMock(return_value=UnderwritingMemo(
        application_id="APP-111", decision="REJECT_CREDIT", liquidity_runway_months=12,
    ))
    app.state.orchestrator.llm_enabled, app.state.orchestrator._llm = True, llm
    response = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER)
    assert response.status_code == 409
    llm.generate_memo.remote.aio.assert_not_awaited()
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0


def test_llm_failure_is_visible_and_does_not_change_deterministic_result(
    client, monkeypatch, underwrite_payload
):
    case, docs = _case_with_documents(client, monkeypatch)
    assert _confirm(client, case, underwrite_payload, _salary_evidence(*docs)).status_code == 200
    llm = MagicMock()
    llm.generate_memo.remote.aio = AsyncMock(side_effect=RuntimeError("private worker detail"))
    app.state.orchestrator.llm_enabled, app.state.orchestrator._llm = True, llm
    response = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER)
    assert response.status_code == 409, response.text
    llm.generate_memo.remote.aio.assert_not_awaited()
    assert "private worker detail" not in response.text


def test_client_cannot_inject_nonfinite_values_or_income_results(client, monkeypatch, underwrite_payload):
    case, docs = _case_with_documents(client, monkeypatch)
    bad = {**underwrite_payload, "requested_loan_amount": "Infinity"}
    assert _confirm(client, case, bad, _salary_evidence(*docs)).status_code == 422
    evidence = _salary_evidence(*docs)
    for month in evidence["months"]:
        month["bank_salary_credit"] = "7000"
    response = client.post(
        f"/cases/{case}/confirm",
        json={"currency": "INR", "application": underwrite_payload, "income_evidence": evidence,
              "income_result": {"monthly_income": "9500", "blocked_reasons": []}},
        headers=UNDERWRITER,
    )
    assert response.status_code == 422


def test_link_existing_document_and_case_ownership(client, monkeypatch):
    app.state.document_storage = _FakeDocumentStorage()
    monkeypatch.setattr(
        "src.api.main.extract_document_candidates",
        AsyncMock(return_value=DocumentFinancialCandidates()),
    )
    document = client.post(
        "/documents/extract", files={"file": ("file.png", _png_bytes(), "image/png")},
        headers=UNDERWRITER,
    ).json()["document_id"]
    case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER).json()["case_id"]
    link = {"document_id": document}
    assert client.post(f"/cases/{case}/documents/link", json=link, headers=AUDITOR).status_code == 403
    assert client.post(f"/cases/{case}/documents/link", json=link, headers=UNDERWRITER).status_code == 200
    assert client.post(f"/cases/{case}/documents/link", json=link, headers=UNDERWRITER).status_code == 409
    assert client.delete(f"/cases/{case}/documents/{document}", headers=UNDERWRITER).json()["state"] == "DRAFT"
    admin_case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=ADMIN).json()["case_id"]
    assert client.get(f"/cases/{admin_case}", headers=UNDERWRITER).status_code == 403
    assert client.get(f"/cases/{admin_case}", headers=AUDITOR).status_code == 200


def test_case_cannot_finalize_before_successful_evaluation(client, monkeypatch, underwrite_payload):
    case, docs = _case_with_documents(client, monkeypatch)
    application = {**underwrite_payload, "total_monthly_debt": 6000, "liquid_reserves": 1000}
    assert _confirm(client, case, application, _salary_evidence(*docs)).status_code == 200
    evaluated = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER)
    assert evaluated.status_code == 409
    review = {
        "evaluation_id": "evaluation-1",
        "disposition": "CONDITIONAL_APPROVAL",
        "reviewer_notes": "Mitigants reviewed.",
    }
    assert client.post(
        f"/cases/{case}/finalize", json=review,
        headers={**UNDERWRITER, "Idempotency-Key": "finalize-before-evaluation"},
    ).status_code == 409
    assert client.post(
        f"/cases/{case}/finalize", json=review,
        headers={**ADMIN, "Idempotency-Key": "finalize-before-evaluation-admin"},
    ).status_code == 409
