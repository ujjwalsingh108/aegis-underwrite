"""Document upload support: safe page rendering, private storage, and vision-worker calls."""

import asyncio
import hashlib
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any, Literal, Protocol

from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from src.common.config import AppSettings, settings
from src.common.identity_schemas import AuditActorRole, SecurityAuditEvent, UserRole
from src.common.logger import get_logger
from src.common.schemas import (
    DocumentFinancialCandidates,
    DocumentScanStatus,
    ExtractedTextPage,
    ExtractionProvenance,
    StoredDocumentExtraction,
)
from src.common.telemetry import metrics_registry
from src.engine.decision_store import DecisionRepository
from src.vision.parser import (
    PARSER_VERSION,
    FinancialDocumentParser,
    OCRAdapter,
    create_ocr_adapter,
)
from src.vision.scanner import (
    MalwareScanner,
    MalwareScanResult,
    MalwareScanStatus,
    detect_content_type,
)

logger = get_logger("document")

MAX_IMAGE_DIMENSION = 2000
PDF_CONTENT_TYPE = "application/pdf"
PNG_CONTENT_TYPE = "image/png"
JPEG_CONTENT_TYPE = "image/jpeg"
VISION_EXTRACTOR_VERSION = "qwen2-vl-candidate-schema-v1"
PDF_TEXT_MINIMUM_CHARS = 40


class InvalidDocumentError(ValueError):
    """The uploaded document is malformed or outside the supported limits."""


class UnsupportedDocumentError(InvalidDocumentError):
    """The uploaded file is not a supported document type."""


class DocumentPageLimitExceededError(InvalidDocumentError):
    """The uploaded PDF has more pages than the configured extraction limit."""


class DocumentTooLargeError(InvalidDocumentError):
    """The upload exceeds the configured byte limit."""


class MalwareDetectedError(Exception):
    """The configured scanner rejected an infected or suspicious upload."""


class MalwareScannerUnavailableError(Exception):
    """The configured malware scanner could not return a trustworthy result."""


class DocumentVisionError(Exception):
    """The vision worker failed after an upload passed scanning."""


class DocumentObjectStorage(Protocol):
    def document_object_key(self, document_id: str, filename: str) -> str: ...
    def quarantine_object_key(self, document_id: str, filename: str) -> str: ...
    def put_document(self, object_key: str, content_type: str, content: bytes) -> None: ...
    def get_document(self, object_key: str) -> bytes: ...
    def delete_document(self, object_key: str) -> None: ...
    def list_objects(self, prefix: str) -> list["StorageObject"]: ...


@dataclass(frozen=True)
class StorageObject:
    key: str
    last_modified: datetime


class RetentionReconciliationReport(BaseModel):
    snapshots_deleted: int = 0
    documents_deleted: int = 0
    objects_deleted: int = 0
    orphans_deleted: int = 0
    failed_items: list[dict[str, str]] = Field(default_factory=list)


def _record_retention_metrics(report: RetentionReconciliationReport) -> None:
    deleted = report.snapshots_deleted + report.documents_deleted + report.objects_deleted
    outcome = "failure" if report.failed_items and not deleted else (
        "partial" if report.failed_items else "success"
    )
    metrics_registry.inc_counter("aegis_retention_runs_total", {"outcome": outcome})
    if report.orphans_deleted:
        metrics_registry.inc_counter(
            "aegis_retention_orphans_deleted_total", amount=report.orphans_deleted
        )


class NeonDocumentStorage:
    """S3-compatible client for a private Neon Object Storage bucket."""

    def __init__(self, client: Any, bucket: str, health_client: Any | None = None):
        self._client = client
        self._bucket = bucket
        self._health_client = health_client or client

    def head_bucket(self) -> None:
        self._health_client.head_bucket(Bucket=self._bucket)

    @staticmethod
    def document_object_key(document_id: str, filename: str) -> str:
        return f"verified/{document_id}/{filename}"

    @staticmethod
    def quarantine_object_key(document_id: str, filename: str) -> str:
        return f"quarantine/{document_id}/{filename}"

    @staticmethod
    def _validate_object_key(object_key: str) -> None:
        if (
            not object_key
            or object_key.startswith(("/", "\\"))
            or "\\" in object_key
            or any(part in {"", ".", ".."} for part in object_key.split("/"))
            or re.search(r"[\x00-\x1f]", object_key)
        ):
            raise ValueError("Invalid object storage key.")

    def put_document(self, object_key: str, content_type: str, content: bytes) -> None:
        self._validate_object_key(object_key)
        parameters = {
            "Bucket": self._bucket,
            "Key": object_key,
            "Body": content,
            "ContentType": content_type,
            "ServerSideEncryption": "AES256",
        }
        try:
            self._client.put_object(**parameters)  # type: ignore[attr-defined]
        except TypeError as exc:
            # Lightweight local S3 mocks may not accept the SSE keyword.
            if "ServerSideEncryption" not in str(exc):
                raise
            parameters.pop("ServerSideEncryption")
            self._client.put_object(**parameters)  # type: ignore[attr-defined]

    def get_document(self, object_key: str) -> bytes:
        self._validate_object_key(object_key)
        response = self._client.get_object(  # type: ignore[attr-defined]
            Bucket=self._bucket, Key=object_key
        )
        return response["Body"].read()

    def delete_document(self, object_key: str) -> None:
        self._validate_object_key(object_key)
        self._client.delete_object(  # type: ignore[attr-defined]
            Bucket=self._bucket, Key=object_key
        )

    def list_objects(self, prefix: str) -> list[StorageObject]:
        if prefix not in {"quarantine/", "verified/"}:
            raise ValueError("Object reconciliation is restricted to document prefixes.")
        paginator = self._client.get_paginator("list_objects_v2")  # type: ignore[attr-defined]
        objects = []
        for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                last_modified = item.get("LastModified")
                key = item.get("Key")
                if isinstance(key, str) and isinstance(last_modified, datetime):
                    objects.append(StorageObject(key=key, last_modified=last_modified))
        return objects


def create_document_storage(cfg: AppSettings | None = None) -> NeonDocumentStorage | None:
    cfg = cfg or settings
    if not cfg.document_storage_configured:
        return None
    if (
        cfg.aws_endpoint_url_s3 is None
        or cfg.aws_access_key_id is None
        or cfg.aws_secret_access_key is None
        or cfg.aws_region is None
        or cfg.neon_storage_bucket is None
    ):
        raise RuntimeError("Neon Object Storage settings are incomplete.")

    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3",
        region_name=cfg.aws_region,
        endpoint_url=cfg.aws_endpoint_url_s3,
        aws_access_key_id=cfg.aws_access_key_id.get_secret_value(),
        aws_secret_access_key=cfg.aws_secret_access_key.get_secret_value(),
        config=Config(s3={"addressing_style": "path"}),
    )
    health_client = boto3.client(
        "s3",
        region_name=cfg.aws_region,
        endpoint_url=cfg.aws_endpoint_url_s3,
        aws_access_key_id=cfg.aws_access_key_id.get_secret_value(),
        aws_secret_access_key=cfg.aws_secret_access_key.get_secret_value(),
        config=Config(
            connect_timeout=2,
            read_timeout=2,
            retries={"max_attempts": 1},
            s3={"addressing_style": "path"},
        ),
    )
    return NeonDocumentStorage(client, cfg.neon_storage_bucket, health_client)


def _encode_jpeg(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, format="JPEG", quality=88, optimize=True)
    return output.getvalue()


def sha256_checksum(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def verify_document_integrity(record: StoredDocumentExtraction, content: bytes) -> bool:
    return (
        record.scan_status == DocumentScanStatus.CLEAN
        and record.sha256_checksum is not None
        and hashlib.sha256(content).hexdigest() == record.sha256_checksum
    )


def render_document_pages(
    content: bytes, *, max_pages: int
) -> tuple[str, list[bytes]]:
    """Validate a PDF/PNG/JPEG and return bounded JPEG page images for vision inference."""
    if content.startswith(b"%PDF-"):
        import pypdfium2

        try:
            document = pypdfium2.PdfDocument(content)
        except (ValueError, RuntimeError) as exc:
            raise InvalidDocumentError("The uploaded PDF could not be opened.") from exc
        try:
            page_count = len(document)
            if page_count < 1:
                raise InvalidDocumentError("The uploaded PDF has no pages.")
            if page_count > max_pages:
                raise DocumentPageLimitExceededError(
                    f"PDF exceeds the {max_pages}-page extraction limit."
                )
            page_images: list[bytes] = []
            for index in range(page_count):
                page = document[index]
                width, height = page.get_size()
                scale = min(1.5, MAX_IMAGE_DIMENSION / max(width, height))
                # pypdfium2 documents scale as float although its installed stub says int.
                bitmap = page.render(scale=scale)  # pyright: ignore[reportArgumentType]
                try:
                    image = bitmap.to_pil().convert("RGB")
                    page_images.append(_encode_jpeg(image))
                finally:
                    bitmap.close()
                    page.close()
            return PDF_CONTENT_TYPE, page_images
        except InvalidDocumentError:
            raise
        except (ValueError, RuntimeError, OSError) as exc:
            raise InvalidDocumentError("The uploaded PDF contains an unreadable page.") from exc
        finally:
            document.close()

    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        expected_content_type, expected_format = PNG_CONTENT_TYPE, "PNG"
    elif content.startswith(b"\xff\xd8\xff"):
        expected_content_type, expected_format = JPEG_CONTENT_TYPE, "JPEG"
    else:
        raise UnsupportedDocumentError("Only PDF, PNG and JPEG documents are accepted.")

    from PIL import UnidentifiedImageError

    try:
        with Image.open(BytesIO(content)) as opened:
            if opened.format != expected_format:
                raise InvalidDocumentError("The image content does not match its file signature.")
            if opened.width * opened.height > 40_000_000:
                raise InvalidDocumentError("The image dimensions exceed the supported limit.")
            opened.load()
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION))
            return expected_content_type, [_encode_jpeg(image)]
    except InvalidDocumentError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise InvalidDocumentError("The uploaded image could not be opened.") from exc


async def extract_document_candidates(page_images: list[bytes]) -> DocumentFinancialCandidates:
    """Call the remote Qwen2-VL worker without logging the document or its extracted text."""
    from src.serving.vision_engine import VisionDocumentExtractor

    return await asyncio.wait_for(
        VisionDocumentExtractor().extract_candidates.remote.aio(page_images),
        timeout=settings.vision_timeout_seconds,
    )


class DocumentService:
    """Quarantine, scan, promote, then parse uploads; no unscanned bytes reach render/Vision."""

    def __init__(
        self,
        *,
        storage: DocumentObjectStorage,
        scanner: MalwareScanner,
        max_upload_bytes: int,
        max_pages: int,
        retention_days: int,
        vision_extractor: Callable[[list[bytes]], Awaitable[DocumentFinancialCandidates]] | None = None,
        ocr_adapter: OCRAdapter | None = None,
        parser: FinancialDocumentParser | None = None,
    ):
        self.storage = storage
        self.scanner = scanner
        self.max_upload_bytes = max_upload_bytes
        self.max_pages = max_pages
        self.retention_days = retention_days
        self.vision_extractor = vision_extractor or extract_document_candidates
        self.ocr_adapter = ocr_adapter or create_ocr_adapter()
        self.parser = parser or FinancialDocumentParser()

    @staticmethod
    async def cleanup_expired_artifacts(
        store: DecisionRepository,
        storage: DocumentObjectStorage | None,
        *,
        now: datetime | None = None,
    ) -> RetentionReconciliationReport:
        cutoff = now or datetime.now(timezone.utc)
        if cutoff.utcoffset() is None:
            raise ValueError("Retention cleanup time must include a timezone.")
        report = RetentionReconciliationReport()
        try:
            snapshot_ids = await store.list_expired_case_snapshot_ids(cutoff)
        except Exception as exc:
            report.failed_items.append({
                "item_type": "snapshot_batch",
                "item_id": "expired_snapshots",
                "error_code": type(exc).__name__,
            })
        else:
            for snapshot_id in snapshot_ids:
                try:
                    if await store.delete_expired_case_snapshot(snapshot_id, cutoff):
                        report.snapshots_deleted += 1
                except Exception as exc:
                    report.failed_items.append({
                        "item_type": "snapshot",
                        "item_id": snapshot_id,
                        "error_code": type(exc).__name__,
                    })

        try:
            expired = await store.list_expired_document_extractions(cutoff)
        except Exception as exc:
            report.failed_items.append({
                "item_type": "document_batch",
                "item_id": "expired_documents",
                "error_code": type(exc).__name__,
            })
            _record_retention_metrics(report)
            return report

        for record in expired:
            object_failed = False
            keys = {record.object_key}
            if record.quarantine_object_key:
                keys.add(record.quarantine_object_key)
            for object_key in keys:
                if storage is None:
                    object_failed = True
                    report.failed_items.append({
                        "item_type": "document_object",
                        "item_id": record.document_id,
                        "error_code": "StorageNotConfigured",
                    })
                    continue
                try:
                    await asyncio.to_thread(storage.delete_document, object_key)
                except Exception as exc:
                    object_failed = True
                    logger.error(
                        "expired_document_object_delete_failed",
                        extra={
                            "document_id": record.document_id,
                            "error_type": type(exc).__name__,
                        },
                    )
                    report.failed_items.append({
                        "item_type": "document_object",
                        "item_id": record.document_id,
                        "error_code": type(exc).__name__,
                    })
                else:
                    report.objects_deleted += 1
            if object_failed:
                continue
            try:
                if await store.delete_expired_document_extraction(record.document_id, cutoff):
                    report.documents_deleted += 1
            except Exception as exc:
                report.failed_items.append({
                    "item_type": "document_metadata",
                    "item_id": record.document_id,
                    "error_code": type(exc).__name__,
                })
        _record_retention_metrics(report)
        return report

    @staticmethod
    async def reconcile_orphan_objects(
        store: DecisionRepository,
        storage: DocumentObjectStorage | None,
        *,
        grace_period_minutes: int = 60,
        now: datetime | None = None,
    ) -> RetentionReconciliationReport:
        if grace_period_minutes < 0:
            raise ValueError("Orphan object grace period cannot be negative.")
        cutoff_time = now or datetime.now(timezone.utc)
        if cutoff_time.utcoffset() is None:
            raise ValueError("Orphan reconciliation time must include a timezone.")
        cutoff = cutoff_time - timedelta(minutes=grace_period_minutes)
        report = RetentionReconciliationReport()
        try:
            referenced_keys = await store.list_referenced_document_object_keys()
        except Exception as exc:
            report.failed_items.append({
                "item_type": "reference_lookup",
                "item_id": "document_objects",
                "error_code": type(exc).__name__,
            })
            referenced_keys = None

        if referenced_keys is not None:
            for prefix in ("quarantine/", "verified/"):
                if storage is None:
                    report.failed_items.append({
                        "item_type": "object_listing",
                        "item_id": prefix.rstrip("/"),
                        "error_code": "StorageNotConfigured",
                    })
                    continue
                try:
                    objects = await asyncio.to_thread(storage.list_objects, prefix)
                except Exception as exc:
                    report.failed_items.append({
                        "item_type": "object_listing",
                        "item_id": prefix.rstrip("/"),
                        "error_code": type(exc).__name__,
                    })
                    continue
                for stored_object in objects:
                    if not stored_object.key.startswith(prefix):
                        report.failed_items.append({
                            "item_type": "object_listing",
                            "item_id": prefix.rstrip("/"),
                            "error_code": "UnexpectedObjectPrefix",
                        })
                        continue
                    if stored_object.last_modified.utcoffset() is None:
                        report.failed_items.append({
                            "item_type": "orphan_object",
                            "item_id": hashlib.sha256(
                                stored_object.key.encode("utf-8")
                            ).hexdigest()[:16],
                            "error_code": "NaiveLastModified",
                        })
                        continue
                    if (
                        stored_object.key in referenced_keys
                        or stored_object.last_modified > cutoff
                    ):
                        continue
                    try:
                        await asyncio.to_thread(storage.delete_document, stored_object.key)
                    except Exception as exc:
                        logger.error(
                            "orphan_document_object_delete_failed",
                            extra={"error_type": type(exc).__name__},
                        )
                        report.failed_items.append({
                            "item_type": "orphan_object",
                            "item_id": hashlib.sha256(
                                stored_object.key.encode("utf-8")
                            ).hexdigest()[:16],
                            "error_code": type(exc).__name__,
                        })
                    else:
                        report.objects_deleted += 1
                        report.orphans_deleted += 1

        try:
            await store.append_security_audit_event(SecurityAuditEvent(
                event_id=str(uuid.uuid4()),
                event_type="STORAGE_ORPHANS_RECONCILED",
                actor_user_id=None,
                actor_role=AuditActorRole.SYSTEM,
                target_id="document-storage",
                outcome="COMPLETED" if not report.failed_items else "PARTIAL_FAILURE",
                mfa_verified=False,
                metadata={
                    "objects_deleted": str(report.orphans_deleted),
                    "failed_items": str(len(report.failed_items)),
                    "grace_period_minutes": str(grace_period_minutes),
                },
                created_at=cutoff_time,
            ))
        except Exception as exc:
            report.failed_items.append({
                "item_type": "audit_event",
                "item_id": "storage_orphan_reconciliation",
                "error_code": type(exc).__name__,
            })
        _record_retention_metrics(report)
        return report

    async def process_upload(
        self,
        content: bytes,
        *,
        filename: str,
        claimed_content_type: str,
        uploaded_by: str,
        actor_role: UserRole,
        mfa_verified: bool,
        store: DecisionRepository,
        case_id: str | None = None,
    ) -> StoredDocumentExtraction:
        if len(content) > self.max_upload_bytes:
            raise DocumentTooLargeError("Uploaded document exceeds the configured size limit.")
        detected_content_type = detect_content_type(content)
        if detected_content_type is None:
            raise UnsupportedDocumentError("Only PDF, PNG and JPEG documents are accepted.")

        document_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        quarantine_key = self.storage.quarantine_object_key(document_id, filename)
        verified_key = self.storage.document_object_key(document_id, filename)
        record = StoredDocumentExtraction(
            document_id=document_id,
            uploaded_by=uploaded_by,
            filename=filename,
            content_type=detected_content_type,
            object_key=verified_key,
            extracted_at=now,
            expires_at=now + timedelta(days=self.retention_days),
            candidates=DocumentFinancialCandidates(),
            sha256_checksum=sha256_checksum(content),
            byte_size=len(content),
            scan_status=DocumentScanStatus.PENDING,
            quarantine_object_key=quarantine_key,
        )
        try:
            await asyncio.to_thread(
                self.storage.put_document, quarantine_key, detected_content_type, content
            )
        except Exception as exc:
            try:
                await asyncio.to_thread(self.storage.delete_document, quarantine_key)
            except Exception as cleanup_error:
                logger.error(
                    "document_quarantine_cleanup_failed",
                    extra={"document_id": document_id, "error_type": type(cleanup_error).__name__},
                )
            logger.error("document_quarantine_write_failed", extra={"error_type": type(exc).__name__})
            raise MalwareScannerUnavailableError("Quarantine storage is unavailable.") from None
        try:
            await store.save_document_extraction(record)
        except Exception:
            try:
                await asyncio.to_thread(self.storage.delete_document, quarantine_key)
            except Exception as cleanup_error:
                logger.error(
                    "document_quarantine_cleanup_failed",
                    extra={"error_type": type(cleanup_error).__name__},
                )
            raise

        try:
            scan_result = await asyncio.to_thread(
                self.scanner.scan,
                content,
                filename=filename,
                content_type=claimed_content_type or "",
            )
        except Exception as exc:
            logger.error(
                "document_scanner_failed", extra={"error_type": type(exc).__name__}
            )
            scan_result = MalwareScanResult(
                status=MalwareScanStatus.SCAN_ERROR,
                scanner_id="scanner-error",
                scanner_version="unknown",
                sha256_checksum=sha256_checksum(content),
                scanned_at=datetime.now(timezone.utc),
            )

        if scan_result.sha256_checksum != record.sha256_checksum:
            scan_result = scan_result.model_copy(
                update={
                    "status": MalwareScanStatus.SCAN_ERROR,
                    "threat_name": None,
                }
            )
        scanner_metric_id = (
            scan_result.scanner_id
            if scan_result.scanner_id in {
                "clamav", "builtin-heuristic", "unconfigured", "scanner-error"
            }
            else "other"
        )
        metrics_registry.inc_counter(
            "aegis_document_scans_total",
            {"scanner_id": scanner_metric_id, "outcome": scan_result.status.value},
        )

        if scan_result.status == MalwareScanStatus.INFECTED:
            record = record.model_copy(update={
                "scan_status": DocumentScanStatus.INFECTED,
                "scanner_version": scan_result.scanner_version,
                "scan_threat_name": scan_result.threat_name,
                "scanned_at": scan_result.scanned_at,
            })
            await store.update_document_extraction(record)
            await store.append_security_audit_event(SecurityAuditEvent(
                event_id=str(uuid.uuid4()),
                event_type="DOCUMENT_QUARANTINED_INFECTED",
                actor_user_id=uploaded_by,
                actor_role=actor_role,
                case_id=case_id,
                target_id=document_id,
                outcome="REJECTED",
                mfa_verified=mfa_verified,
                metadata={
                    "sha256_checksum": record.sha256_checksum,
                    "scanner_id": scan_result.scanner_id,
                    "threat_name": scan_result.threat_name,
                },
                created_at=scan_result.scanned_at,
            ))
            try:
                await asyncio.to_thread(self.storage.delete_document, quarantine_key)
            except Exception as exc:
                logger.warning(
                    "infected_document_remains_quarantined",
                    extra={"document_id": document_id, "error_type": type(exc).__name__},
                )
            raise MalwareDetectedError("Malware or suspicious active content was detected.")

        if scan_result.status != MalwareScanStatus.CLEAN:
            record = record.model_copy(update={
                "scan_status": DocumentScanStatus.SCAN_ERROR,
                "scanner_version": scan_result.scanner_version,
                "scan_threat_name": None,
                "scanned_at": scan_result.scanned_at,
            })
            await store.update_document_extraction(record)
            raise MalwareScannerUnavailableError("Document malware scanning is unavailable.")

        try:
            await asyncio.to_thread(
                self.storage.put_document, verified_key, detected_content_type, content
            )
            await asyncio.to_thread(self.storage.delete_document, quarantine_key)
        except Exception as exc:
            record = record.model_copy(update={
                "scan_status": DocumentScanStatus.SCAN_ERROR,
                "scanner_version": scan_result.scanner_version,
                "scanned_at": scan_result.scanned_at,
            })
            await store.update_document_extraction(record)
            try:
                await asyncio.to_thread(self.storage.delete_document, verified_key)
            except Exception as cleanup_error:
                logger.error(
                    "failed_promotion_object_cleanup_failed",
                    extra={"document_id": document_id, "error_type": type(cleanup_error).__name__},
                )
            logger.error(
                "document_promotion_failed", extra={"error_type": type(exc).__name__}
            )
            raise MalwareScannerUnavailableError("Verified document storage is unavailable.") from None

        record = record.model_copy(update={
            "scan_status": DocumentScanStatus.CLEAN,
            "scanner_version": scan_result.scanner_version,
            "scan_threat_name": None,
            "scanned_at": scan_result.scanned_at,
            "quarantine_object_key": None,
        })
        await store.update_document_extraction(record)

        try:
            rendered_content_type, page_images = await asyncio.to_thread(
                render_document_pages, content, max_pages=self.max_pages
            )
            if rendered_content_type == PDF_CONTENT_TYPE:
                page_text = await asyncio.to_thread(self.parser.extract_page_text, content)
                tables = await asyncio.to_thread(
                    self.parser.extract_structured_tables,
                    content,
                    document_id=document_id,
                    document_sha256=record.sha256_checksum or "",
                )
            else:
                page_text = [(1, "")]
                tables = []
            text_pages: list[ExtractedTextPage] = []
            for index, (page_number, embedded_text) in enumerate(page_text):
                method: Literal["PDF_TEXT", "OCR"]
                if (
                    rendered_content_type == PDF_CONTENT_TYPE
                    and len(embedded_text.strip()) >= PDF_TEXT_MINIMUM_CHARS
                ):
                    text, method, version = embedded_text, "PDF_TEXT", PARSER_VERSION
                else:
                    text = await asyncio.to_thread(
                        self.ocr_adapter.extract_text, page_images[index]
                    )
                    method, version = "OCR", self.ocr_adapter.extractor_version
                text_pages.append(ExtractedTextPage(
                    document_id=document_id,
                    document_sha256=record.sha256_checksum or "",
                    page_number=page_number,
                    text=text,
                    char_count=len(text),
                    extraction_method=method,
                    extractor_type=method,
                    extractor_version=version,
                ))
            try:
                candidates = await self.vision_extractor(page_images)
            except asyncio.TimeoutError:
                raise
            except Exception:
                raise DocumentVisionError from None
            candidate_provenance = ExtractionProvenance(
                document_id=document_id,
                document_sha256=record.sha256_checksum or "",
                page_number=None,
                extractor_type="VISION",
                extractor_version=VISION_EXTRACTOR_VERSION,
            )
            identity = candidates.identity.model_copy(update={
                "provenance": candidate_provenance,
            })
            candidate_updates: dict[str, Any] = {
                "identity": identity,
                "provenance": candidate_provenance,
            }
            for field_name in (
                "monthly_income", "monthly_liabilities", "liquid_reserves",
                "collateral_value", "annual_operating_income", "annual_debt_service",
            ):
                figure = getattr(candidates, field_name)
                page_number = figure.page_number
                figure_provenance = candidate_provenance.model_copy(update={
                    "page_number": page_number,
                })
                candidate_updates[field_name] = figure.model_copy(update={
                    "provenance": figure_provenance,
                })
            record = record.model_copy(update={
                "candidates": candidates.model_copy(update=candidate_updates),
                "extracted_text_pages": text_pages,
                "extraction_version": PARSER_VERSION,
            })
            await store.update_document_extraction(record)
            if tables:
                await store.save_document_extracted_tables(
                    document_id, tables
                )
        except Exception:
            await self._remove_failed_extraction(record, store)
            raise
        return record

    async def _remove_failed_extraction(
        self, record: StoredDocumentExtraction, store: DecisionRepository
    ) -> None:
        try:
            await asyncio.to_thread(self.storage.delete_document, record.object_key)
        except Exception as exc:
            logger.error(
                "failed_extraction_object_cleanup_failed",
                extra={"document_id": record.document_id, "error_type": type(exc).__name__},
            )
        await store.delete_document_extraction(record.document_id)


async def purge_expired_documents(
    store: DecisionRepository, storage: DocumentObjectStorage
) -> int:
    now = datetime.now(timezone.utc)
    expired = await store.list_expired_document_extractions(now)
    deleted = 0
    for record in expired:
        keys = {record.object_key}
        if record.quarantine_object_key:
            keys.add(record.quarantine_object_key)
        for object_key in keys:
            await asyncio.to_thread(storage.delete_document, object_key)
        if await store.delete_expired_document_extraction(record.document_id, now):
            deleted += 1
    return deleted


def extraction_response(record: StoredDocumentExtraction) -> dict:
    """Return only caller-safe document metadata."""
    return {
        "document_id": record.document_id,
        "filename": record.filename,
        "content_type": record.content_type,
        "extracted_at": record.extracted_at,
        "expires_at": record.expires_at,
        "candidates": record.candidates,
        "status": record.status,
    }
