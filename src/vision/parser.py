"""Deterministic extraction of embedded PDF text and tables from clean documents."""

import importlib.util
import re
import shutil
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Protocol

import pdfplumber
from PIL import Image
from pypdf import PdfReader

from src.common.schemas import ExtractedTableArtifact, ExtractedTableCellProvenance

PARSER_VERSION = "pdf-text-table-v1"
_AMOUNT_PATTERN = re.compile(r"(?<![A-Za-z])[-+]?\d[\d,]*(?:\.\d{1,2})?")


class OCRAdapter(Protocol):
    extractor_version: str

    def extract_text(self, image_bytes: bytes) -> str: ...


class NoOpOCRAdapter:
    """Offline fallback when Tesseract is not installed."""

    extractor_version = "noop-ocr-v1"

    def extract_text(self, image_bytes: bytes) -> str:
        return ""


class TesseractOCRAdapter:
    extractor_version = "tesseract-local-v1"

    def extract_text(self, image_bytes: bytes) -> str:
        import pytesseract

        with Image.open(BytesIO(image_bytes)) as image:
            return pytesseract.image_to_string(image)


def create_ocr_adapter() -> OCRAdapter:
    if importlib.util.find_spec("pytesseract") is None or shutil.which("tesseract") is None:
        return NoOpOCRAdapter()
    return TesseractOCRAdapter()


class FinancialDocumentParser:
    """Extract unverified text and tables while preserving per-page provenance."""

    def extract_page_text(self, content: bytes) -> list[tuple[int, str]]:
        reader = PdfReader(BytesIO(content))
        return [
            (page_number, page.extract_text() or "")
            for page_number, page in enumerate(reader.pages, start=1)
        ]

    def extract_text(self, file_path: str) -> str:
        """Retain the legacy path-based text API used by internal callers."""
        reader = PdfReader(file_path)
        return "\n".join(text for page in reader.pages if (text := page.extract_text()))

    @staticmethod
    def _parse_amount(raw_value: str | None) -> tuple[float | None, str | None]:
        if not raw_value:
            return None, None
        match = _AMOUNT_PATTERN.search(raw_value.replace("\u00a0", " "))
        if match is None:
            return None, None
        try:
            amount = float(Decimal(match.group(0).replace(",", "")))
        except (InvalidOperation, ValueError, OverflowError):
            return None, None
        upper = raw_value.upper()
        currency = "INR" if "INR" in upper or "RS" in upper or "\u20b9" in raw_value else None
        return amount, currency

    def extract_structured_tables(
        self, content: bytes, *, document_id: str, document_sha256: str,
    ) -> list[ExtractedTableArtifact]:
        artifacts: list[ExtractedTableArtifact] = []
        with pdfplumber.open(BytesIO(content)) as pdf:
            table_index = 0
            for page_number, page in enumerate(pdf.pages, start=1):
                for extracted in page.extract_tables() or []:
                    if not extracted:
                        continue
                    normalized = [
                        [None if cell is None else str(cell).strip() for cell in row]
                        for row in extracted
                    ]
                    headers = [cell or "" for cell in normalized[0]]
                    rows = normalized[1:]
                    cell_provenance: dict[str, ExtractedTableCellProvenance] = {}
                    for row_index, row in enumerate(normalized):
                        for column_index, value in enumerate(row):
                            if value is None:
                                continue
                            parsed_amount, currency = self._parse_amount(value)
                            cell_provenance[f"{row_index},{column_index}"] = (
                                ExtractedTableCellProvenance(
                                    raw_value=value,
                                    parsed_amount=parsed_amount,
                                    currency=currency,
                                    document_id=document_id,
                                    document_sha256=document_sha256,
                                    page_number=page_number,
                                    extractor_type="PDF_TABLE",
                                    extractor_version=PARSER_VERSION,
                                )
                            )
                    artifacts.append(ExtractedTableArtifact(
                        table_index=table_index,
                        page_number=page_number,
                        headers=headers,
                        rows=rows,
                        cell_provenance=cell_provenance,
                        document_id=document_id,
                        document_sha256=document_sha256,
                        extractor_type="PDF_TABLE",
                        extractor_version=PARSER_VERSION,
                    ))
                    table_index += 1
        return artifacts

    def extract_tables(self, file_path: str) -> list[list[list[str | None]]]:
        """Retain the legacy table API used by internal callers."""
        all_tables: list[list[list[str | None]]] = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables()
                if tables:
                    all_tables.extend(tables)
        return all_tables
