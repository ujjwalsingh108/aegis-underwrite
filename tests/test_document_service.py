import logging
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from pypdf import PdfWriter

from src.common.identity_schemas import UserRole
from src.common.schemas import (
    DocumentFinancialCandidates,
    FinancialFigureCandidate,
    SignedFinancialFigureCandidate,
    StoredDocumentExtraction,
)
from src.vision.document_service import (
    PDF_CONTENT_TYPE,
    DocumentPageLimitExceededError,
    DocumentService,
    InvalidDocumentError,
    MalwareDetectedError,
    NeonDocumentStorage,
    purge_expired_documents,
    render_document_pages,
)
from src.vision.scanner import (
    BuiltinHeuristicScanner,
    ClamAVScanner,
    MalwareScanStatus,
)


def _pdf_bytes(page_count: int) -> bytes:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=612, height=792)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_pdf_pages_render_to_bounded_jpeg_images():
    content_type, pages = render_document_pages(_pdf_bytes(2), max_pages=2)
    assert content_type == PDF_CONTENT_TYPE
    assert len(pages) == 2
    with Image.open(BytesIO(pages[0])) as image:
        assert image.format == "JPEG"
        assert max(image.size) <= 2000


def test_pdf_page_limit_is_enforced():
    with pytest.raises(DocumentPageLimitExceededError, match="2-page"):
        render_document_pages(_pdf_bytes(3), max_pages=2)


def test_malformed_supported_image_is_rejected():
    with pytest.raises(InvalidDocumentError):
        render_document_pages(b"\x89PNG\r\n\x1a\nnot-an-image", max_pages=10)


def test_builtin_scanner_rejects_eicar_active_pdf_and_extension_mismatch():
    scanner = BuiltinHeuristicScanner()
    eicar = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    result = scanner.scan(_pdf_bytes(1) + eicar, filename="statement.pdf", content_type=PDF_CONTENT_TYPE)
    assert result.status == MalwareScanStatus.INFECTED
    assert result.threat_name == "EICAR-Test-File"

    active_pdf = _pdf_bytes(1) + b"\n/JavaScript (alert\\(1\\)) /OpenAction"
    assert scanner.scan(
        active_pdf, filename="statement.pdf", content_type=PDF_CONTENT_TYPE
    ).status == MalwareScanStatus.INFECTED

    png = BytesIO()
    Image.new("RGB", (4, 4), "white").save(png, format="PNG")
    assert scanner.scan(
        png.getvalue(), filename="statement.jpg", content_type="image/png"
    ).threat_name == "file_extension_mismatch"


def test_clamav_unreachable_fails_closed(monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr("src.vision.scanner.socket.create_connection", unavailable)
    result = ClamAVScanner("clamav.local").scan(
        _pdf_bytes(1), filename="statement.pdf", content_type=PDF_CONTENT_TYPE
    )
    assert result.status == MalwareScanStatus.UNAVAILABLE


class _MemoryStorage:
    def __init__(self):
        self.objects = {}
        self.operations = []

    def document_object_key(self, document_id, filename):
        return f"verified/{document_id}/{filename}"

    def quarantine_object_key(self, document_id, filename):
        return f"quarantine/{document_id}/{filename}"

    def put_document(self, key, content_type, content):
        self.operations.append(("put", key))
        self.objects[key] = content

    def get_document(self, key):
        return self.objects[key]

    def delete_document(self, key):
        self.operations.append(("delete", key))
        self.objects.pop(key, None)


@pytest.mark.asyncio
async def test_infected_upload_is_quarantined_without_render_or_vision(monkeypatch):
    storage = _MemoryStorage()
    store = MagicMock()
    store.save_document_extraction = AsyncMock()
    store.update_document_extraction = AsyncMock()
    store.append_security_audit_event = AsyncMock()
    vision = AsyncMock()
    monkeypatch.setattr(
        "src.vision.document_service.render_document_pages",
        lambda *args, **kwargs: pytest.fail("infected upload must not render"),
    )
    eicar = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    png = BytesIO()
    Image.new("RGB", (4, 4), "white").save(png, format="PNG")
    content = png.getvalue() + eicar
    service = DocumentService(
        storage=storage,
        scanner=BuiltinHeuristicScanner(),
        max_upload_bytes=100_000,
        max_pages=10,
        retention_days=90,
        vision_extractor=vision,
    )

    with pytest.raises(MalwareDetectedError):
        await service.process_upload(
            content,
            filename="infected.png",
            claimed_content_type="image/png",
            uploaded_by="reviewer-1",
            actor_role=UserRole.UNDERWRITER,
            mfa_verified=True,
            store=store,
            case_id="case-1",
        )

    record = store.update_document_extraction.await_args.args[0]
    assert record.scan_status.value == "INFECTED"
    assert record.scan_threat_name == "EICAR-Test-File"
    assert not storage.objects
    store.append_security_audit_event.assert_awaited_once()
    assert store.append_security_audit_event.await_args.args[0].event_type == (
        "DOCUMENT_QUARANTINED_INFECTED"
    )
    vision.assert_not_awaited()


def test_storage_rejects_traversal_and_requests_server_side_encryption():
    client = MagicMock()
    storage = NeonDocumentStorage(client, "private-documents")
    with pytest.raises(ValueError, match="Invalid object storage key"):
        storage.get_document("verified/../secret")

    storage.put_document("verified/id/file.pdf", PDF_CONTENT_TYPE, b"pdf")
    assert client.put_object.call_args.kwargs["ServerSideEncryption"] == "AES256"


def test_storage_falls_back_when_a_local_mock_rejects_encryption_header():
    client = MagicMock()
    client.put_object.side_effect = [
        TypeError("unexpected keyword argument 'ServerSideEncryption'"),
        None,
    ]
    NeonDocumentStorage(client, "private-documents").put_document(
        "verified/id/file.pdf", PDF_CONTENT_TYPE, b"pdf"
    )
    assert "ServerSideEncryption" in client.put_object.call_args_list[0].kwargs
    assert "ServerSideEncryption" not in client.put_object.call_args_list[1].kwargs


def test_storage_does_not_hide_unrelated_type_errors():
    client = MagicMock()
    client.put_object.side_effect = TypeError("provider serialization failed")
    with pytest.raises(TypeError, match="serialization failed"):
        NeonDocumentStorage(client, "private-documents").put_document(
            "verified/id/file.pdf", PDF_CONTENT_TYPE, b"pdf"
        )


def test_logging_redacts_credentials_presigned_urls_and_indian_identifiers():
    from src.common.logger import JsonFormatter, RedactionFilter

    record = logging.LogRecord(
        "aegis.test", logging.WARNING, __file__, 1,
        "Bearer abc.def.ghi PAN ABCDE1234F Aadhaar 1234 5678 9012 X-Amz-Signature=sig",
        (), None,
    )
    record.authorization = "Bearer access-token"
    record.signed_url = "https://bucket/key?X-Amz-Credential=credential&X-Amz-Signature=secret"
    record.raw_output = "private generated output"
    RedactionFilter().filter(record)
    output = JsonFormatter().format(record)
    for secret in ("abc.def.ghi", "ABCDE1234F", "1234 5678 9012", "credential", "secret", "private generated output"):
        assert secret not in output


def test_vllm_schema_failure_logging_excludes_generated_output(monkeypatch):
    from src.serving.vllm_engine import _log_memo_validation_failure, logger

    calls = []
    monkeypatch.setattr(logger, "warning", lambda *args, **kwargs: calls.append((args, kwargs)))
    private_output = "borrower PAN ABCDE1234F"
    _log_memo_validation_failure(ValueError, len(private_output), "request-123")
    assert calls[0][0] == ("memo_schema_validation_failed",)
    extras = calls[0][1]["extra"]
    assert extras == {
        "error_type": "ValueError",
        "output_characters": len(private_output),
        "correlation_id": "request-123",
    }


def test_operating_loss_is_a_valid_candidate_but_negative_income_is_not():
    loss = SignedFinancialFigureCandidate(
        value=-12000.0,
        page_number=1,
        evidence="Operating income (loss): -$12,000",
    )
    candidates = DocumentFinancialCandidates(annual_operating_income=loss)
    assert candidates.annual_operating_income.value == -12000.0
    with pytest.raises(ValueError):
        FinancialFigureCandidate(
            value=-12000.0,
            page_number=1,
            evidence="Monthly income: -$12,000",
        )
    with pytest.raises(ValueError):
        FinancialFigureCandidate(value=9500.0)


class _FakeStorage:
    def __init__(self):
        self.deleted: list[str] = []

    def delete_document(self, object_key: str) -> None:
        self.deleted.append(object_key)


@pytest.mark.asyncio
async def test_retention_cleanup_removes_object_and_extraction_record(pg_store):
    store = pg_store
    now = datetime.now(timezone.utc)
    record = StoredDocumentExtraction(
        document_id=str(uuid.uuid4()),
        uploaded_by="underwriter-svc",
        filename="old-statement.pdf",
        content_type=PDF_CONTENT_TYPE,
        object_key="underwriting-documents/expired/old-statement.pdf",
        extracted_at=now - timedelta(days=91),
        expires_at=now - timedelta(days=1),
        candidates=DocumentFinancialCandidates(),
        quarantine_object_key="quarantine/expired/old-statement.pdf",
    )
    await store.save_document_extraction(record)
    storage = _FakeStorage()

    assert await purge_expired_documents(store, storage) == 1
    assert set(storage.deleted) == {
        record.object_key,
        record.quarantine_object_key,
    }
    assert await store.get_document_extraction(record.document_id) is None


def test_scheduled_cleanup_isolates_expired_work_when_storage_is_unconfigured(monkeypatch):
    from src.serving.modal_app import cleanup_expired_documents

    store = MagicMock()
    store.aopen = AsyncMock()
    store.aclose = AsyncMock()
    store.list_expired_case_snapshot_ids = AsyncMock(return_value=["snapshot-1"])
    store.delete_expired_case_snapshot = AsyncMock(return_value=True)
    store.list_expired_document_extractions = AsyncMock(return_value=[])
    store.list_referenced_document_object_keys = AsyncMock(return_value=set())
    store.append_security_audit_event = AsyncMock()
    monkeypatch.setattr("src.engine.decision_store.create_decision_store", lambda: store)
    monkeypatch.setattr("src.vision.document_service.create_document_storage", lambda: None)

    cleanup_expired_documents.local()
    store.delete_expired_case_snapshot.assert_awaited_once_with(
        "snapshot-1", store.list_expired_case_snapshot_ids.await_args.args[0]
    )
    store.append_security_audit_event.assert_awaited_once()
    store.aclose.assert_awaited_once()


@pytest.mark.parametrize("missing", [False, True])
def test_vision_smoke_requires_correct_values_and_page_references(monkeypatch, missing):
    from src.serving.vision_engine import vision_smoke_test

    def candidate(value, evidence):
        if missing:
            return FinancialFigureCandidate(currency="INR", evidence=evidence)
        return FinancialFigureCandidate(
            value=value, currency="INR", page_number=1, evidence=evidence,
        )

    candidates = DocumentFinancialCandidates(
        monthly_income=candidate(9500, "Monthly income: INR 9500"),
        monthly_liabilities=candidate(3000, "Monthly liabilities: INR 3000"),
        liquid_reserves=candidate(50000, "Liquid account balance: INR 50000"),
    )
    worker = MagicMock()
    worker.extract_candidates.remote.return_value = candidates
    monkeypatch.setattr("src.serving.vision_engine.VisionDocumentExtractor", lambda: worker)
    if missing:
        with pytest.raises(RuntimeError, match="monthly_income"):
            vision_smoke_test()
    else:
        vision_smoke_test()
