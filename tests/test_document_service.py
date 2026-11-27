import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from pypdf import PdfWriter

from src.common.schemas import (
    DocumentFinancialCandidates,
    FinancialFigureCandidate,
    SignedFinancialFigureCandidate,
    StoredDocumentExtraction,
)
from src.engine.decision_store import SQLiteDecisionStore
from src.vision.document_service import (
    PDF_CONTENT_TYPE,
    DocumentPageLimitExceededError,
    InvalidDocumentError,
    purge_expired_documents,
    render_document_pages,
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
async def test_retention_cleanup_removes_object_and_extraction_record():
    store = SQLiteDecisionStore(":memory:")
    await store.aopen()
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
    )
    await store.save_document_extraction(record)
    storage = _FakeStorage()

    assert await purge_expired_documents(store, storage) == 1
    assert storage.deleted == [record.object_key]
    assert await store.get_document_extraction(record.document_id) is None
    await store.aclose()


def test_scheduled_cleanup_purges_snapshots_even_if_storage_is_unconfigured(monkeypatch):
    from src.serving.modal_app import cleanup_expired_documents

    store = MagicMock()
    store.aopen = AsyncMock()
    store.aclose = AsyncMock()
    store.delete_expired_case_snapshots = AsyncMock(return_value=1)
    monkeypatch.setattr("src.engine.decision_store.create_decision_store", lambda: store)
    monkeypatch.setattr("src.vision.document_service.create_document_storage", lambda: None)

    with pytest.raises(RuntimeError, match="Object Storage is not configured"):
        cleanup_expired_documents.local()
    store.delete_expired_case_snapshots.assert_awaited_once()
    store.aclose.assert_awaited_once()
