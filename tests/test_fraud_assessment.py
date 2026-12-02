import asyncio
import hashlib
import io
import os
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import httpx
import pytest
from PIL import Image, PngImagePlugin
from pydantic import SecretStr
from pypdf import PdfWriter
from sqlalchemy.exc import DBAPIError

from src.common.config import settings
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.fraud_assessment import (
    ForensicDocument,
    FraudSignal,
    LocalFraudForensicsAdapter,
    RestFraudAdapter,
)
from src.engine.verification_policy import VerificationAssessmentStatus, VerificationPolicyService
from tests.conftest import PG_URL, requires_db
from tests.test_verification_migrations import _schema_execute, _schema_fetchval


def _request():
    return VerificationRequest(
        case_id="case-1", applicant_id="app-1", verification_type=VerificationType.FRAUD,
        requesting_service="test", requested_at=datetime.now(timezone.utc), idempotency_key="key-1",
    )


def _document(content, content_type):
    return ForensicDocument("doc-1", content_type, hashlib.sha256(content).hexdigest(), content)


def _pdf(metadata=None):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    if metadata:
        writer.add_metadata(metadata)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _png(software=None):
    output = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    if software:
        info.add_text("Software", software)
    Image.new("RGB", (10, 10), "white").save(output, format="PNG", pnginfo=info)
    return output.getvalue()


def _revised_pdf():
    writer = PdfWriter(io.BytesIO(_pdf()), incremental=True)
    writer.add_metadata({"/Subject": "amended"})
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _jpeg(software):
    output = io.BytesIO()
    exif = Image.Exif()
    exif[0x0131] = software
    Image.new("RGB", (10, 10), "white").save(output, format="JPEG", exif=exif)
    return output.getvalue()


@pytest.mark.parametrize(
    ("content", "content_type"),
    [(_pdf(), "application/pdf"), (_png(), "image/png")],
)
async def test_clean_documents_verify(content, content_type):
    result = await LocalFraudForensicsAdapter(
        settings, [_document(content, content_type)], []
    ).verify(_request())
    assert result.status == VerificationStatus.VERIFIED
    assert result.source_trust_level == SourceTrustLevel.SYSTEM_DETERMINISTIC
    assert result.normalization_metadata["fraud_risk_score"] < 0.4
    assert result.normalization_metadata["fraud_signals"] == []


@pytest.mark.parametrize(
    ("content", "content_type", "expected"),
    [
        (_pdf({"/Producer": "Photoshop"}), "application/pdf", "SUSPICIOUS_PDF_PRODUCER"),
        (_pdf({
            "/CreationDate": "D:20240101010000+05'30'",
            "/ModDate": "D:20240102010000+05'30'",
        }), "application/pdf", "PDF_TIMESTAMP_ANOMALY"),
        (_revised_pdf(), "application/pdf", "PDF_MULTIPLE_REVISIONS"),
        (_png("GIMP"), "image/png", "SUSPICIOUS_IMAGE_EDITOR"),
        (_jpeg("Lightroom"), "image/jpeg", "SUSPICIOUS_IMAGE_EDITOR"),
    ],
)
async def test_tampering_is_reviewable(content, content_type, expected):
    result = await LocalFraudForensicsAdapter(
        settings, [_document(content, content_type)], []
    ).verify(_request())
    assert result.status == VerificationStatus.NEEDS_REVIEW
    assert expected in {item["signal_code"] for item in result.normalization_metadata["fraud_signals"]}


async def test_hash_reuse_locks_and_bad_bytes_never_pass():
    signal = FraudSignal("DUPLICATE_DOCUMENT_ACROSS_APPLICANTS", "HIGH", "doc-1", "hash reuse", 0.8)
    result = await LocalFraudForensicsAdapter(
        settings, [_document(_png(), "image/png")], [signal]
    ).verify(_request())
    assert result.status == VerificationStatus.FAILED
    assert result.review_status == VerificationReviewStatus.CONFIRMED_FRAUD
    corrupt = await LocalFraudForensicsAdapter(
        settings, [_document(b"corrupt", "image/png")], []
    ).verify(_request())
    assert corrupt.status == VerificationStatus.UNAVAILABLE


@pytest.mark.parametrize(
    ("score", "expected"),
    [(0.0, VerificationStatus.VERIFIED), (0.399, VerificationStatus.VERIFIED),
     (0.4, VerificationStatus.NEEDS_REVIEW), (0.799, VerificationStatus.NEEDS_REVIEW),
     (0.8, VerificationStatus.FAILED), (1.0, VerificationStatus.FAILED)],
)
def test_fraud_score_thresholds(score, expected):
    adapter = LocalFraudForensicsAdapter(settings, [_document(_png(), "image/png")], [])
    result = adapter.normalize_response(
        _request(), {"fraud_risk_score": score, "fraud_signals": []},
        datetime.now(timezone.utc),
    )
    assert result.status == expected


async def test_rest_provider_normalization_and_fail_closed(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"fraud_risk_score": 0.2})

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "src.engine.fraud_assessment.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    config = settings.model_copy(update={
        "fraud_provider_base_url": "https://fraud.example.test/assess",
        "fraud_provider_api_key": SecretStr("test-key"),
    })
    document = _document(_png(), "image/png")
    result = await RestFraudAdapter(config, [document], []).verify(_request())
    assert result.status == VerificationStatus.VERIFIED
    assert result.source_trust_level == SourceTrustLevel.SERVER_NORMALIZED
    assert calls[0].headers["authorization"] == "Bearer test-key"
    assert document.sha256_checksum in calls[0].content.decode()

    def failing(request):
        raise httpx.ReadTimeout("sensitive provider message", request=request)

    transport.handler = failing
    result = await RestFraudAdapter(config, [document], []).verify(_request())
    assert result.status == VerificationStatus.UNAVAILABLE
    assert "sensitive provider message" not in result.model_dump_json()
    transport.handler = lambda request: httpx.Response(500)
    result = await RestFraudAdapter(config, [document], []).verify(_request())
    assert result.status == VerificationStatus.UNAVAILABLE
    result = await RestFraudAdapter(
        config.model_copy(update={"fraud_provider_api_key": None}), [document], []
    ).verify(_request())
    assert result.status == VerificationStatus.UNAVAILABLE
    result = await LocalFraudForensicsAdapter(
        config.model_copy(update={"environment": "staging"}), [document], []
    ).verify(_request())
    assert result.status == VerificationStatus.UNAVAILABLE


async def test_policy_requires_fresh_verified_or_cleared_review():
    result = await LocalFraudForensicsAdapter(
        settings, [_document(_png("Canva"), "image/png")], []
    ).verify(_request())
    service = VerificationPolicyService()
    assess = lambda value: service.assess(  # noqa: E731
        case_id="case-1", results=[value], required_checks=(VerificationType.FRAUD,)
    )
    assert assess(result).status == VerificationAssessmentStatus.NEEDS_REVIEW
    cleared = result.model_copy(update={"review_status": VerificationReviewStatus.CLEARED_BY_COMPLIANCE})
    assert assess(cleared).eligible
    expired = cleared.model_copy(update={"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    assert not assess(expired).eligible


@requires_db
async def test_fraud_migration_upgrade_downgrade_and_reupgrade():
    schema = f"aegis_fraud_{uuid.uuid4().hex}"
    conn = await asyncpg.connect(PG_URL, statement_cache_size=0)
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    previous_schema = os.environ.get("ALEMBIC_SCHEMA")
    os.environ["ALEMBIC_SCHEMA"] = schema

    def migrate(action, revision):
        from alembic.config import Config

        from alembic import command

        getattr(command, action)(Config("alembic.ini"), revision)

    try:
        await asyncio.to_thread(migrate, "upgrade", "0006_sanctions_pep_screening")
        await _schema_execute(
            conn, schema,
            "INSERT INTO application_cases (case_id, applicant_id, created_by, created_at, updated_at, state) "
            "VALUES ('case-before', 'APP-1', 'user-1', now(), now(), 'DRAFT')",
        )
        await asyncio.to_thread(migrate, "upgrade", "0007_fraud_assessment")
        assert await _schema_fetchval(conn, schema, "SELECT version_num FROM alembic_version") == "0007_fraud_assessment"
        assert await _schema_fetchval(
            conn, schema, "SELECT count(*) FROM pg_indexes WHERE schemaname = $1 AND indexname IN "
            "('ix_document_extractions_sha256_checksum', 'ix_application_cases_applicant_created')", schema,
        ) == 2
        await asyncio.to_thread(migrate, "downgrade", "0006_sanctions_pep_screening")
        assert await _schema_fetchval(conn, schema, "SELECT version_num FROM alembic_version") == "0006_sanctions_pep_screening"
        await asyncio.to_thread(migrate, "upgrade", "head")
        assert await _schema_fetchval(conn, schema, "SELECT count(*) FROM application_cases") == 1
        await _schema_execute(
            conn, schema,
            "INSERT INTO verification_requests "
            "(verification_request_id, case_id, applicant_id, verification_type, requesting_service, "
            "requested_at, idempotency_key, request_fingerprint) "
            "VALUES ('req-1', 'case-before', 'APP-1', 'FRAUD', 'test', now(), 'key', 'fingerprint')",
        )
        await _schema_execute(
            conn, schema,
            "INSERT INTO verification_results "
            "(verification_result_id, case_id, verification_request_id, verification_type, provider_id, "
            "adapter_version, status, checked_at, expires_at, review_status, source_trust_level) "
            "VALUES ('result-1', 'case-before', 'req-1', 'FRAUD', 'local-fraud-forensics-v1', "
            "'1', 'VERIFIED', now(), now() + interval '30 days', 'NOT_REQUIRED', 'SYSTEM_DETERMINISTIC')",
        )
        with pytest.raises(DBAPIError, match="Cannot downgrade"):
            await asyncio.to_thread(migrate, "downgrade", "0006_sanctions_pep_screening")
        assert await _schema_fetchval(conn, schema, "SELECT version_num FROM alembic_version") == "0007_fraud_assessment"
        assert await _schema_fetchval(conn, schema, "SELECT count(*) FROM verification_results") == 1
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()
