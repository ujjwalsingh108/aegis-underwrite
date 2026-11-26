"""Document upload support: safe page rendering, private storage, and vision-worker calls."""

import asyncio
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Protocol

from PIL import Image, ImageOps

from src.common.config import AppSettings, settings
from src.common.schemas import DocumentFinancialCandidates, StoredDocumentExtraction
from src.engine.decision_store import DecisionRepository

MAX_IMAGE_DIMENSION = 2000
PDF_CONTENT_TYPE = "application/pdf"
PNG_CONTENT_TYPE = "image/png"
JPEG_CONTENT_TYPE = "image/jpeg"


class InvalidDocumentError(ValueError):
    """The uploaded document is malformed or outside the supported limits."""


class UnsupportedDocumentError(InvalidDocumentError):
    """The uploaded file is not a supported document type."""


class DocumentPageLimitExceededError(InvalidDocumentError):
    """The uploaded PDF has more pages than the configured extraction limit."""


class DocumentObjectStorage(Protocol):
    def document_object_key(self, document_id: str, filename: str) -> str: ...
    def put_document(self, object_key: str, content_type: str, content: bytes) -> None: ...
    def get_document(self, object_key: str) -> bytes: ...
    def delete_document(self, object_key: str) -> None: ...


class NeonDocumentStorage:
    """S3-compatible client for a private Neon Object Storage bucket."""

    def __init__(self, client: Any, bucket: str):
        self._client = client
        self._bucket = bucket

    @staticmethod
    def document_object_key(document_id: str, filename: str) -> str:
        return f"underwriting-documents/{document_id}/{filename}"

    def put_document(self, object_key: str, content_type: str, content: bytes) -> None:
        self._client.put_object(  # type: ignore[attr-defined]
            Bucket=self._bucket,
            Key=object_key,
            Body=content,
            ContentType=content_type,
        )

    def get_document(self, object_key: str) -> bytes:
        response = self._client.get_object(  # type: ignore[attr-defined]
            Bucket=self._bucket, Key=object_key
        )
        return response["Body"].read()

    def delete_document(self, object_key: str) -> None:
        self._client.delete_object(  # type: ignore[attr-defined]
            Bucket=self._bucket, Key=object_key
        )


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
    return NeonDocumentStorage(client, cfg.neon_storage_bucket)


def _encode_jpeg(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, format="JPEG", quality=88, optimize=True)
    return output.getvalue()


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


async def purge_expired_documents(
    store: DecisionRepository, storage: DocumentObjectStorage
) -> int:
    now = datetime.now(timezone.utc)
    expired = await store.list_expired_document_extractions(now)
    deleted = 0
    for record in expired:
        await asyncio.to_thread(storage.delete_document, record.object_key)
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
