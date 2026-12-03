import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from src.common.identity_schemas import UserRole
from src.common.schemas import (
    ConfirmCaseRequest,
    DocumentFieldCorrection,
    DocumentFinancialCandidates,
    ExtractedTableArtifact,
    ExtractedTableCellProvenance,
    FinancialFigureCandidate,
    StoredDocumentExtraction,
    StoredExtractedTable,
    UnderwriteRequest,
)
from src.engine.income_policy import IncomeEvidenceReference
from src.vision.document_service import DocumentService, sha256_checksum
from src.vision.parser import FinancialDocumentParser, NoOpOCRAdapter
from src.vision.scanner import MalwareScanResult, MalwareScanStatus


def test_parser_extracts_page_text_and_table_cell_provenance(monkeypatch):
    class FakePdf:
        pages = [SimpleNamespace(extract_tables=lambda: [[
            ["Description", "Amount"],
            ["Net salary", "INR 50,000"],
        ]])]

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    monkeypatch.setattr("src.vision.parser.PdfReader", lambda _: SimpleNamespace(
        pages=[SimpleNamespace(extract_text=lambda: "Payslip page with embedded searchable text.")],
    ))
    monkeypatch.setattr("src.vision.parser.pdfplumber.open", lambda _: FakePdf())
    parser = FinancialDocumentParser()
    assert parser.extract_page_text(b"%PDF-") == [
        (1, "Payslip page with embedded searchable text.")
    ]
    tables = parser.extract_structured_tables(
        b"%PDF-", document_id="doc-1", document_sha256="a" * 64
    )
    assert len(tables) == 1
    table = tables[0]
    assert table.page_number == 1 and table.table_index == 0
    assert table.headers == ["Description", "Amount"]
    assert table.rows == [["Net salary", "INR 50,000"]]
    assert table.cell_provenance["1,1"].parsed_amount == 50000
    assert table.cell_provenance["1,1"].currency == "INR"
    assert table.cell_provenance["0,1"].raw_value == "Amount"
    assert table.cell_provenance["1,1"].document_id == "doc-1"
    assert table.document_sha256 == "a" * 64 and table.is_verified is False


@pytest.mark.asyncio
async def test_image_upload_uses_offline_ocr_and_persists_unverified_provenance(monkeypatch):
    from src.vision.document_service import PNG_CONTENT_TYPE

    image_buffer = BytesIO()
    Image.new("RGB", (4, 4), "white").save(image_buffer, format="PNG")
    content = image_buffer.getvalue()
    storage = MagicMock()
    storage.quarantine_object_key.return_value = "quarantine/doc/image.png"
    storage.document_object_key.return_value = "verified/doc/image.png"
    storage.put_document = MagicMock()
    storage.delete_document = MagicMock()
    store = MagicMock()
    store.save_document_extraction = AsyncMock()
    store.update_document_extraction = AsyncMock()
    store.append_security_audit_event = AsyncMock()
    store.save_document_extracted_tables = AsyncMock()

    vision = AsyncMock(return_value=DocumentFinancialCandidates(
        monthly_income=FinancialFigureCandidate(
            value=5000, page_number=1, evidence="Net salary INR 5,000",
        )
    ))

    class CleanScanner:
        def scan(self, scanned_content, *, filename, content_type):
            return MalwareScanResult(
                status=MalwareScanStatus.CLEAN,
                scanner_id="test",
                scanner_version="1",
                sha256_checksum=sha256_checksum(scanned_content),
                scanned_at=datetime.now(timezone.utc),
            )

    class OfflineOCR(NoOpOCRAdapter):
        extractor_version = "offline-ocr-test-v1"

        def extract_text(self, image_bytes):
            return "OCR extracted page text"

    monkeypatch.setattr(
        "src.vision.document_service.render_document_pages",
        lambda *_args, **_kwargs: (PNG_CONTENT_TYPE, [b"rendered-jpeg"]),
    )
    service = DocumentService(
        storage=storage,
        scanner=CleanScanner(),
        max_upload_bytes=100_000,
        max_pages=5,
        retention_days=90,
        vision_extractor=vision,
        ocr_adapter=OfflineOCR(),
    )
    record = await service.process_upload(
        content,
        filename="image.png",
        claimed_content_type=PNG_CONTENT_TYPE,
        uploaded_by="reviewer-1",
        actor_role=UserRole.UNDERWRITER,
        mfa_verified=True,
        store=store,
    )
    assert record.extracted_text_pages[0].extraction_method == "OCR"
    assert record.extracted_text_pages[0].text == "OCR extracted page text"
    assert record.extracted_text_pages[0].document_sha256 == sha256_checksum(content)
    assert record.extracted_text_pages[0].is_verified is False
    assert record.candidates.provenance.extractor_type == "VISION"
    assert record.candidates.monthly_income.provenance.page_number == 1
    store.save_document_extracted_tables.assert_not_awaited()


@pytest.mark.asyncio
async def test_multipage_pdf_upload_persists_page_and_table_provenance(monkeypatch):
    from src.vision.document_service import PDF_CONTENT_TYPE

    content = b"%PDF- synthetic test payload"
    checksum = sha256_checksum(content)
    artifact = ExtractedTableArtifact(
        table_index=0,
        page_number=2,
        headers=["Description", "Amount"],
        rows=[["Net salary", "INR 50,000"]],
        cell_provenance={},
        document_id="document-placeholder",
        document_sha256=checksum,
        extractor_type="PDF_TABLE",
        extractor_version="pdf-text-table-v1",
    )
    storage = MagicMock()
    storage.quarantine_object_key.return_value = "quarantine/doc/file.pdf"
    storage.document_object_key.return_value = "verified/doc/file.pdf"
    storage.put_document = MagicMock()
    storage.delete_document = MagicMock()
    store = MagicMock()
    store.save_document_extraction = AsyncMock()
    store.update_document_extraction = AsyncMock()
    store.append_security_audit_event = AsyncMock()
    store.save_document_extracted_tables = AsyncMock()

    class CleanScanner:
        def scan(self, scanned_content, *, filename, content_type):
            return MalwareScanResult(
                status=MalwareScanStatus.CLEAN,
                scanner_id="test",
                scanner_version="1",
                sha256_checksum=sha256_checksum(scanned_content),
                scanned_at=datetime.now(timezone.utc),
            )

    class FakeParser:
        def extract_page_text(self, _content):
            return [(1, "A searchable page with more than forty chars of text."), (2, "")]

        def extract_structured_tables(self, _content, *, document_id, document_sha256):
            return [artifact.model_copy(update={
                "document_id": document_id,
                "document_sha256": document_sha256,
            })]

    class OCR:
        extractor_version = "ocr-test-v1"

        def extract_text(self, _image):
            return "Scanned table page"

    monkeypatch.setattr(
        "src.vision.document_service.render_document_pages",
        lambda *_args, **_kwargs: (PDF_CONTENT_TYPE, [b"page-one", b"page-two"]),
    )
    service = DocumentService(
        storage=storage,
        scanner=CleanScanner(),
        max_upload_bytes=100_000,
        max_pages=5,
        retention_days=90,
        vision_extractor=AsyncMock(return_value=DocumentFinancialCandidates()),
        ocr_adapter=OCR(),
        parser=FakeParser(),
    )
    record = await service.process_upload(
        content,
        filename="statement.pdf",
        claimed_content_type=PDF_CONTENT_TYPE,
        uploaded_by="reviewer-1",
        actor_role=UserRole.UNDERWRITER,
        mfa_verified=True,
        store=store,
    )
    assert [page.page_number for page in record.extracted_text_pages] == [1, 2]
    assert [page.extraction_method for page in record.extracted_text_pages] == [
        "PDF_TEXT", "OCR",
    ]
    store.save_document_extracted_tables.assert_awaited_once()
    saved_doc_id, saved_tables = store.save_document_extracted_tables.await_args.args
    assert saved_doc_id == record.document_id
    assert saved_tables[0].page_number == 2 and saved_tables[0].table_index == 0
    assert saved_tables[0].document_sha256 == checksum


def test_table_artifact_schema_keeps_raw_values_and_unverified_flag():
    artifact = ExtractedTableArtifact(
        table_index=0,
        page_number=2,
        headers=["Item", "Amount"],
        rows=[["Rent", "₹ 12,500"]],
        cell_provenance={},
        document_id="doc-2",
        document_sha256="b" * 64,
        extractor_type="PDF_TABLE",
        extractor_version="pdf-text-table-v1",
    )
    assert artifact.rows[0][1] == "₹ 12,500"
    assert artifact.is_verified is False


@pytest.mark.asyncio
async def test_confirmation_reference_reconciliation_distinguishes_extraction_correction_and_manual(
    monkeypatch,
):
    from src.api.main import _reference_errors

    now = datetime.now(timezone.utc)
    document = StoredDocumentExtraction(
        document_id="doc-3",
        uploaded_by="reviewer-1",
        filename="statement.png",
        content_type="image/png",
        object_key="verified/doc-3/statement.png",
        extracted_at=now,
        expires_at=now + timedelta(days=30),
        candidates=DocumentFinancialCandidates(),
        sha256_checksum="c" * 64,
    )
    cell = ExtractedTableCellProvenance(
        raw_value="INR 5,000",
        parsed_amount=5000,
        currency="INR",
        document_id=document.document_id,
        document_sha256=document.sha256_checksum,
        page_number=1,
        extractor_type="PDF_TABLE",
        extractor_version="test-v1",
    )
    table = StoredExtractedTable(
        table_id="table-1",
        document_id=document.document_id,
        document_sha256=document.sha256_checksum,
        page_number=1,
        table_index=0,
        headers=["Description", "Amount"],
        rows=[["Net salary", "INR 5,000"]],
        cell_provenance={"1,1": cell},
        extractor_type="PDF_TABLE",
        extractor_version="test-v1",
        created_at=now,
    )
    correction = DocumentFieldCorrection(
        correction_id="correction-1",
        case_id="case-1",
        document_id=document.document_id,
        field_path="monthly_net_salary",
        target_page_number=1,
        original_value=4000,
        corrected_value=5000,
        correction_reason="Reviewed source.",
        reviewer_user_id="reviewer-1",
        created_at=now,
    )
    references = [
        IncomeEvidenceReference(
            document_id=document.document_id, page_number=1,
            table_index=0, cell_ref="row[1].col[1]",
        ),
        IncomeEvidenceReference(
            document_id=document.document_id, page_number=1,
            correction_id=correction.correction_id,
        ),
        IncomeEvidenceReference(document_id=document.document_id, page_number=1),
    ]
    request = ConfirmCaseRequest(
        currency="INR",
        application=UnderwriteRequest(
            applicant_id="APP-3",
            requested_loan_amount=100000,
            stated_monthly_income=5000,
            verified_monthly_income=5000,
            total_monthly_debt=0,
            liquid_reserves=0,
        ),
    )
    monkeypatch.setattr(
        "src.api.main.income_evidence_references", lambda _evidence: references
    )
    monkeypatch.setattr(
        "src.api.main.income_evidence_claim_values",
        lambda _evidence: [Decimal("5000"), Decimal("5000"), None],
    )
    monkeypatch.setattr(
        "src.api.main._read_clean_document", AsyncMock(return_value=b"content")
    )
    monkeypatch.setattr(
        "src.api.main.render_document_pages",
        lambda *_args, **_kwargs: ("image/png", [b"page"]),
    )
    store = SimpleNamespace(
        list_document_extracted_tables=AsyncMock(return_value=[table]),
        list_document_field_corrections=AsyncMock(return_value=[correction]),
    )
    actor = SimpleNamespace(user_id="reviewer-1", role=UserRole.UNDERWRITER, mfa_verified=True)
    errors, reconciliation = await _reference_errors(
        request, [document], object(), store, actor, "case-1"
    )
    assert errors == []
    assert [item.reconciliation_status for item in reconciliation] == [
        "MATCHED_EXTRACTION", "MATCHED_CORRECTION", "UNCORROBORATED_MANUAL_ENTRY",
    ]
    assert reconciliation[0].cell_ref == "1,1"
    monkeypatch.setattr(
        "src.api.main.income_evidence_claim_values",
        lambda _evidence: [Decimal("4000"), Decimal("4000"), None],
    )
    _, mismatched = await _reference_errors(
        request, [document], object(), store, actor, "case-1"
    )
    assert [item.reconciliation_status for item in mismatched] == [
        "UNCORROBORATED_MANUAL_ENTRY",
        "UNCORROBORATED_MANUAL_ENTRY",
        "UNCORROBORATED_MANUAL_ENTRY",
    ]


PG_URL = os.environ.get("DATABASE_URL")
requires_db = pytest.mark.skipif(not PG_URL, reason="requires configured PostgreSQL")


@requires_db
@pytest.mark.asyncio
async def test_document_evidence_migration_upgrade_downgrade_and_reupgrade():
    import asyncpg
    from alembic.config import Config

    from alembic import command

    schema = f"aegis_evidence_{uuid.uuid4().hex}"
    conn = await asyncpg.connect(PG_URL, statement_cache_size=0)
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    previous_schema = os.environ.get("ALEMBIC_SCHEMA")

    def migrate(action, revision):
        getattr(command, action)(Config("alembic.ini"), revision)

    try:
        os.environ["ALEMBIC_SCHEMA"] = schema
        await asyncio.to_thread(migrate, "upgrade", "0008_ubo_verification")
        await asyncio.to_thread(migrate, "upgrade", "0009_document_evidence_persistence")
        assert await conn.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0009_document_evidence_persistence"
        assert await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = $1 AND table_name = 'document_extractions' "
            "AND column_name IN ('extracted_text_pages_json', 'extraction_version')",
            schema,
        ) == 2
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = $1 "
            "AND indexname IN ('ix_document_extracted_tables_document_page', "
            "'ix_document_field_corrections_case_document')",
            schema,
        ) == 2
        await asyncio.to_thread(migrate, "downgrade", "0008_ubo_verification")
        await asyncio.to_thread(migrate, "upgrade", "0009_document_evidence_persistence")
        assert await conn.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0009_document_evidence_persistence"
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()
