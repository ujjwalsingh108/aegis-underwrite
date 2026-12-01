"""Deterministic Indian PAN and cross-document KYC checks."""

import json
import re
import unicodedata
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from src.common.logger import get_logger
from src.common.schemas import EntityType
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationResult,
    VerificationStatus,
)
from src.engine.verification_adapters import KYCAdapter

logger = get_logger("kyc")

_PAN_PATTERN = re.compile(r"^[A-Z]{3}[PCHFATBLJG][A-Z][0-9]{4}[A-Z]$")
_PIN_PATTERN = re.compile(r"^[1-9][0-9]{5}$")
_HONORIFICS = {
    "dr", "dr.", "mr", "mr.", "mrs", "mrs.", "ms", "ms.", "miss",
    "shri", "smt", "prof", "prof.",
}
_PAN_ENTITY_TYPES = {
    "P": ("INDIVIDUAL", False),
    "C": ("COMPANY", True),
    "F": ("PARTNERSHIP_OR_LLP", True),
    "H": ("HUF", False),
    "A": ("AOP", True),
    "T": ("TRUST", True),
    "B": ("BOI", True),
    "L": ("LOCAL_AUTHORITY", False),
    "J": ("ARTIFICIAL_JURIDICAL_PERSON", True),
    "G": ("GOVERNMENT", False),
}
_ENTITY_ALIASES = {"CORP": "COMPANY", "LLC": "COMPANY"}


def _normalized_name(value: str | None) -> list[str]:
    if not value:
        return []
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_name = "".join(char for char in decomposed if not unicodedata.combining(char))
    tokens = re.findall(r"[a-z0-9]+", ascii_name.casefold())
    return [token for token in tokens if token not in _HONORIFICS]


def _names_match(claim: str, evidence: str) -> bool:
    claim_tokens = set(_normalized_name(claim))
    evidence_tokens = set(_normalized_name(evidence))
    if not claim_tokens or not evidence_tokens:
        return False
    overlap = len(claim_tokens & evidence_tokens)
    return overlap / max(len(claim_tokens), len(evidence_tokens)) >= 0.5


def _parse_document_date(value: str | None) -> date | None:
    if not value:
        return None
    candidate = value.strip()
    try:
        return date.fromisoformat(candidate)
    except ValueError:
        pass
    for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(candidate, pattern).date()
        except ValueError:
            continue
    return None


def _age_on(dob: date, checked_on: date) -> int:
    return checked_on.year - dob.year - (
        (checked_on.month, checked_on.day) < (dob.month, dob.day)
    )


def _canonical_entity(value: str) -> str:
    normalized = value.strip().upper()
    return _ENTITY_ALIASES.get(normalized, normalized)


class DeterministicIndianKYCAdapter(KYCAdapter):
    """Local structural checks only; it does not claim registry or government verification."""

    provider_id = "local-indian-kyc-v1"
    adapter_version = "1"
    result_ttl = timedelta(days=90)
    configured = True

    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        attributes = request.requested_attributes
        evidence_raw = attributes.get("clean_document_evidence", "[]")
        try:
            evidence = json.loads(str(evidence_raw))
        except json.JSONDecodeError:
            evidence = []
        if not isinstance(evidence, list):
            evidence = []
        return {
            "pan": attributes.get("pan"),
            "declared_entity_type": attributes.get("declared_entity_type"),
            "applicant_name": attributes.get("applicant_name"),
            "date_of_birth": attributes.get("date_of_birth"),
            "pin_code": attributes.get("pin_code"),
            "address_state": attributes.get("address_state"),
            "registered_entity_name": attributes.get("registered_entity_name"),
            "clean_document_evidence": evidence,
        }

    async def authenticate(self) -> None:
        return None

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str
    ) -> Mapping[str, object]:
        return normalized_request

    def normalize_response(
        self,
        request: VerificationRequest,
        provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        attributes = provider_response
        reason_codes: list[str] = []
        hard_failures: list[str] = []
        soft_findings: list[str] = []

        def add(reason: str, *, hard: bool = False) -> None:
            target = hard_failures if hard else soft_findings
            if reason not in target:
                target.append(reason)

        raw_pan = attributes.get("pan")
        pan = raw_pan if isinstance(raw_pan, str) else ""
        decoded_entity_type: str | None = None
        ubo_required = True
        if not _PAN_PATTERN.fullmatch(pan):
            add("PAN_FORMAT_INVALID", hard=True)
        elif pan[5:9] == "0000":
            add("PAN_SEQUENCE_INVALID", hard=True)
        else:
            decoded_entity_type, ubo_required = _PAN_ENTITY_TYPES[pan[3]]
            declared_type = attributes.get("declared_entity_type")
            if (
                not isinstance(declared_type, str)
                or _canonical_entity(declared_type) != decoded_entity_type
            ):
                add("PAN_ENTITY_TYPE_MISMATCH", hard=True)

            if pan[3] == "P":
                name = attributes.get("applicant_name")
                tokens = _normalized_name(name) if isinstance(name, str) else []
                if not tokens:
                    add("APPLICANT_NAME_MISSING")
                elif pan[4] != tokens[-1][0].upper():
                    add("PAN_SURNAME_INITIAL_MISMATCH")
            elif pan[3] in {"C", "F", "H", "T", "A", "B"}:
                entity_name = attributes.get("registered_entity_name")
                tokens = _normalized_name(entity_name) if isinstance(entity_name, str) else []
                if not tokens:
                    add("REGISTERED_ENTITY_NAME_MISSING")
                elif pan[4] != tokens[0][0].upper():
                    add("PAN_ENTITY_INITIAL_MISMATCH")

        dob_value = attributes.get("date_of_birth")
        dob: date | None = None
        if isinstance(dob_value, str) and dob_value.strip():
            try:
                dob = date.fromisoformat(dob_value)
            except ValueError:
                add("DOB_INVALID", hard=True)
        if pan[3:4] == "P":
            if dob is None:
                add("DOB_MISSING")
            elif _age_on(dob, checked_at.date()) < 18:
                add("APPLICANT_UNDER_18", hard=True)

        pin_code = attributes.get("pin_code")
        if isinstance(pin_code, str) and pin_code and not _PIN_PATTERN.fullmatch(pin_code):
            add("INVALID_PIN_CODE", hard=True)

        evidence = attributes.get("clean_document_evidence")
        documents = evidence if isinstance(evidence, list) else []
        if not documents:
            add("MISSING_CLEAN_KYC_EVIDENCE", hard=True)

        applicant_name = attributes.get("applicant_name")
        expected_pan = pan.upper()
        expected_pin = pin_code if isinstance(pin_code, str) else ""
        expected_state = attributes.get("address_state")
        for document in documents:
            if not isinstance(document, dict):
                continue
            document_name = document.get("applicant_name")
            if (
                isinstance(applicant_name, str)
                and applicant_name.strip()
                and isinstance(document_name, str)
                and document_name.strip()
                and not _names_match(applicant_name, document_name)
            ):
                add("APPLICANT_NAME_MISMATCH")

            document_dob_raw = document.get("date_of_birth")
            if isinstance(document_dob_raw, str) and document_dob_raw.strip():
                document_dob = _parse_document_date(document_dob_raw)
                if dob is None or document_dob != dob:
                    add("DOB_MISMATCH")

            document_pan = document.get("pan")
            if (
                isinstance(document_pan, str)
                and document_pan.strip()
                and expected_pan
                and document_pan.strip().upper() != expected_pan
            ):
                add("PAN_CROSS_DOC_MISMATCH", hard=True)

            document_pin = document.get("pin_code")
            if isinstance(document_pin, str) and document_pin.strip():
                normalized_pin = document_pin.strip()
                if not _PIN_PATTERN.fullmatch(normalized_pin):
                    add("INVALID_PIN_CODE", hard=True)
                elif expected_pin and normalized_pin != expected_pin:
                    add("ADDRESS_PIN_MISMATCH")

            document_state = document.get("address_state")
            if (
                isinstance(expected_state, str)
                and expected_state.strip()
                and isinstance(document_state, str)
                and document_state.strip()
                and expected_state.strip().casefold() != document_state.strip().casefold()
            ):
                add("ADDRESS_PIN_MISMATCH")

            registered_name = attributes.get("registered_entity_name")
            document_entity_name = document.get("registered_entity_name")
            if (
                isinstance(registered_name, str)
                and registered_name.strip()
                and isinstance(document_entity_name, str)
                and document_entity_name.strip()
                and not _names_match(registered_name, document_entity_name)
            ):
                add("APPLICANT_NAME_MISMATCH")

        reason_codes = hard_failures + soft_findings
        status = (
            VerificationStatus.FAILED
            if hard_failures
            else VerificationStatus.NEEDS_REVIEW
            if soft_findings
            else VerificationStatus.VERIFIED
        )
        document_ids: list[str] = []
        for item in documents:
            if not isinstance(item, dict):
                continue
            document_id = item.get("document_id")
            if isinstance(document_id, str):
                document_ids.append(document_id)
        return VerificationResult(
            verification_result_id=f"kyc-{uuid5(NAMESPACE_URL, request.verification_request_id)}",
            case_id=request.case_id,
            verification_request_id=request.verification_request_id,
            verification_type=request.verification_type,
            provider_id=self.provider_id,
            adapter_version=self.adapter_version,
            status=status,
            evidence_refs=document_ids,
            match_details={
                "reason_codes": reason_codes,
                "decoded_entity_type": decoded_entity_type,
                "ubo_required": ubo_required,
            },
            checked_at=checked_at,
            expires_at=checked_at + self.result_ttl,
            normalization_metadata={
                "classification_source": "PAN_STRUCTURAL_ONLY",
                "reason_codes": reason_codes,
                "normalization_version": self.adapter_version,
            },
            error_code=reason_codes[0] if reason_codes else None,
            source_trust_level=SourceTrustLevel.SYSTEM_DETERMINISTIC,
        )

    async def verify(self, request: VerificationRequest) -> VerificationResult:
        result = await super().verify(request)
        checked_at = request.requested_at.astimezone(timezone.utc)
        return result.model_copy(
            update={
                "verification_result_id": (
                    f"kyc-{uuid5(NAMESPACE_URL, request.verification_request_id)}"
                ),
                "source_trust_level": SourceTrustLevel.SYSTEM_DETERMINISTIC,
                "checked_at": checked_at,
                "expires_at": checked_at + self.result_ttl,
            }
        )


def pan_mask(pan: str | None) -> str | None:
    if pan is None or not _PAN_PATTERN.fullmatch(pan):
        return None
    return f"XXXXX{pan[5:9]}X"


def build_kyc_attributes(
    *,
    pan: str | None,
    declared_entity_type: EntityType,
    applicant_name: str | None,
    date_of_birth: date | None,
    pin_code: str | None,
    address_state: str | None,
    registered_entity_name: str | None,
    clean_documents: list[dict[str, Any]],
) -> dict[str, str]:
    """Build ephemeral adapter input; persisted request attributes contain only its digest."""
    return {
        "pan": pan or "",
        "declared_entity_type": declared_entity_type.value,
        "applicant_name": applicant_name or "",
        "date_of_birth": date_of_birth.isoformat() if date_of_birth else "",
        "pin_code": pin_code or "",
        "address_state": address_state or "",
        "registered_entity_name": registered_entity_name or "",
        "clean_document_evidence": json.dumps(clean_documents, sort_keys=True),
    }
