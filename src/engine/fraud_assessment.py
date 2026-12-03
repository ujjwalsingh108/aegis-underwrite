"""Local document forensics and a fail-closed external fraud adapter."""

import asyncio
import hashlib
import io
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx
from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from src.common.config import AppSettings
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.verification_adapters import FraudAdapter

_PDF_EDITORS = (
    "photoshop", "gimp", "canva", "ilovepdf", "smallpdf", "sejda",
    "foxit phantompdf", "nitro", "pdftk", "inkscape", "libreoffice draw",
)
_IMAGE_EDITORS = ("photoshop", "gimp", "canva", "snapseed", "picsart", "lightroom")


@dataclass(frozen=True)
class ForensicDocument:
    document_id: str
    content_type: str
    sha256_checksum: str
    content: bytes


@dataclass(frozen=True)
class FraudSignal:
    signal_code: str
    severity: str
    document_id: str | None
    detail: str
    weight: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "signal_code": self.signal_code,
            "severity": self.severity,
            "document_id": self.document_id,
            "detail": self.detail,
            "weight": self.weight,
        }


def inspect_document(document: ForensicDocument) -> list[FraudSignal]:
    """Inspect verified bytes without recording document contents or metadata values."""
    signals: list[FraudSignal] = []
    if hashlib.sha256(document.content).hexdigest() != document.sha256_checksum:
        raise ValueError("Document checksum mismatch.")
    if document.content_type == "application/pdf":
        reader = PdfReader(io.BytesIO(document.content), strict=True)
        if reader.is_encrypted:
            raise ValueError("Encrypted PDF cannot be inspected.")
        if not reader.pages:
            raise ValueError("PDF has no pages.")
        metadata = reader.metadata
        if metadata:
            producer = str(metadata.get("/Producer", ""))
            creator = str(metadata.get("/Creator", ""))
            if any(name in (producer + " " + creator).casefold() for name in _PDF_EDITORS):
                signals.append(FraudSignal(
                    "SUSPICIOUS_PDF_PRODUCER", "MEDIUM", document.document_id,
                    "PDF metadata names a consumer editing tool.", 0.4,
                ))
            created, modified = metadata.creation_date, metadata.modification_date
            if created and modified:
                offsets_differ = created.utcoffset() != modified.utcoffset()
                if offsets_differ or modified - created > timedelta(minutes=5):
                    signals.append(FraudSignal(
                        "PDF_TIMESTAMP_ANOMALY", "MEDIUM", document.document_id,
                        "PDF creation and modification timestamps differ.", 0.4,
                    ))
        if document.content.count(b"%%EOF") > 1:
            signals.append(FraudSignal(
                "PDF_MULTIPLE_REVISIONS", "MEDIUM", document.document_id,
                "PDF contains multiple revision markers.", 0.4,
            ))
    elif document.content_type in {"image/png", "image/jpeg"}:
        with Image.open(io.BytesIO(document.content)) as image:
            image.verify()
        with Image.open(io.BytesIO(document.content)) as image:
            expected_format = "PNG" if document.content_type == "image/png" else "JPEG"
            if image.format != expected_format:
                raise ValueError("Image format does not match content type.")
            metadata_values = [
                str(image.getexif().get(tag, "")) for tag in (0x0131, 0x000B)
            ]
            metadata_values.extend(
                value for value in image.info.values() if isinstance(value, str)
            )
            if any(
                editor in value.casefold()
                for value in metadata_values for editor in _IMAGE_EDITORS
            ):
                signals.append(FraudSignal(
                    "SUSPICIOUS_IMAGE_EDITOR", "MEDIUM", document.document_id,
                    "Image metadata names an editing tool.", 0.4,
                ))
    else:
        raise ValueError("Unsupported forensic document type.")
    return signals


class FraudAssessmentAdapter(FraudAdapter):
    configured = True
    result_ttl = timedelta(days=30)

    def __init__(
        self, config: AppSettings, documents: list[ForensicDocument],
        history_signals: list[FraudSignal],
    ) -> None:
        super().__init__()
        self.config = config
        self.documents = documents
        self.history_signals = history_signals
        self.timeout_seconds = config.fraud_timeout_seconds

    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        if not self.documents:
            raise ValueError("At least one clean document is required.")
        return {
            "case_id": request.case_id,
            "applicant_id": request.applicant_id,
            "documents": [
                {"document_id": doc.document_id, "sha256": doc.sha256_checksum,
                 "content_type": doc.content_type}
                for doc in self.documents
            ],
        }

    def normalize_response(
        self, request: VerificationRequest, provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        score = provider_response.get("fraud_risk_score")
        if isinstance(score, bool) or not isinstance(score, (float, int)) or not math.isfinite(score):
            raise ValueError("Invalid fraud score.")
        if not 0 <= score <= 1:
            raise ValueError("Invalid fraud score.")
        signals = provider_response.get("fraud_signals", [])
        if not isinstance(signals, list):
            raise ValueError("Invalid fraud signals.")
        status = (
            VerificationStatus.FAILED if score >= self.config.fraud_confirmed_threshold
            else VerificationStatus.NEEDS_REVIEW if score >= self.config.fraud_review_threshold
            else VerificationStatus.VERIFIED
        )
        review = (
            VerificationReviewStatus.CONFIRMED_FRAUD if status == VerificationStatus.FAILED
            else VerificationReviewStatus.NEEDS_REVIEW if status == VerificationStatus.NEEDS_REVIEW
            else VerificationReviewStatus.NOT_REQUIRED
        )
        return VerificationResult(
            verification_result_id=f"fraud-{uuid5(NAMESPACE_URL, request.verification_request_id)}",
            case_id=request.case_id,
            verification_request_id=request.verification_request_id,
            verification_type=VerificationType.FRAUD,
            provider_id=self.provider_id,
            adapter_version=self.adapter_version,
            status=status,
            checked_at=checked_at,
            expires_at=checked_at + self.result_ttl,
            review_status=review,
            evidence_refs=[doc.document_id for doc in self.documents],
            normalization_metadata={
                "assessment_source": (
                    "LOCAL_FORENSICS" if self.provider_id == "local-fraud-forensics-v1"
                    else "EXTERNAL_FRAUD_PROVIDER"
                ),
                "fraud_risk_score": score,
                "fraud_signals": signals,
            },
            source_trust_level=(
                SourceTrustLevel.SYSTEM_DETERMINISTIC
                if self.provider_id == "local-fraud-forensics-v1"
                else SourceTrustLevel.SERVER_NORMALIZED
            ),
        )

    async def verify(self, request: VerificationRequest) -> VerificationResult:
        if request.verification_type != VerificationType.FRAUD:
            raise ValueError("Fraud adapter requires a fraud request.")
        checked_at = datetime.now(timezone.utc)
        try:
            normalized = self.normalize_request(request)
            await self.authenticate()
            response = await asyncio.wait_for(
                self.execute(normalized, request.idempotency_key),
                timeout=self.timeout_seconds * 3 + 1,
            )
            return self.normalize_response(request, response, checked_at)
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, RuntimeError,
                OSError, PdfReadError, UnidentifiedImageError):
            return VerificationResult(
                verification_result_id=f"fraud-{uuid5(NAMESPACE_URL, request.verification_request_id)}",
                case_id=request.case_id,
                verification_request_id=request.verification_request_id,
                verification_type=VerificationType.FRAUD,
                provider_id=self.provider_id,
                adapter_version=self.adapter_version,
                status=VerificationStatus.UNAVAILABLE,
                checked_at=checked_at,
                expires_at=checked_at + timedelta(minutes=5),
                error_code="FRAUD_ASSESSMENT_UNAVAILABLE",
                source_trust_level=(
                    SourceTrustLevel.SYSTEM_DETERMINISTIC
                    if self.provider_id == "local-fraud-forensics-v1"
                    else SourceTrustLevel.SERVER_NORMALIZED
                ),
            )


class LocalFraudForensicsAdapter(FraudAssessmentAdapter):
    provider_id = "local-fraud-forensics-v1"

    async def authenticate(self) -> None:
        if self.config.environment not in {"development", "test"}:
            raise RuntimeError("Local forensics is restricted to development and test.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str,
    ) -> Mapping[str, object]:
        signals = list(self.history_signals)
        for document in self.documents:
            signals.extend(inspect_document(document))
        return {
            "fraud_risk_score": max((signal.weight for signal in signals), default=0.0),
            "fraud_signals": [signal.as_dict() for signal in signals],
        }


class RestFraudAdapter(FraudAssessmentAdapter):
    provider_id = "external-fraud-rest-v1"

    async def authenticate(self) -> None:
        if not self.config.fraud_provider_base_url or not self.config.fraud_provider_api_key:
            raise RuntimeError("The external fraud provider is not configured.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str,
    ) -> Mapping[str, object]:
        url, key = self.config.fraud_provider_base_url, self.config.fraud_provider_api_key
        if not url or not key or not url.startswith("https://"):
            raise RuntimeError("The external fraud provider is not configured.")
        for document in self.documents:
            inspect_document(document)
        headers = {
            "Authorization": f"Bearer {key.get_secret_value()}",
            "X-Request-ID": hashlib.sha256(idempotency_key.encode()).hexdigest(),
        }
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            for attempt in range(3):
                response = await client.post(url, json=dict(normalized_request), headers=headers)
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        await asyncio.sleep(0.1 * (attempt + 1))
                        continue
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError("Invalid provider response.")
                # Provider text may contain PII; persist only the bounded score.
                return {"fraud_risk_score": data.get("fraud_risk_score"), "fraud_signals": []}
        raise RuntimeError("Fraud provider retries exhausted.")


def fraud_adapter(
    config: AppSettings, documents: list[ForensicDocument], history_signals: list[FraudSignal],
) -> FraudAssessmentAdapter:
    if config.fraud_provider_mode == "local_forensics":
        return LocalFraudForensicsAdapter(config, documents, history_signals)
    return RestFraudAdapter(config, documents, history_signals)
