import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from src.common.logger import JsonFormatter, RedactionFilter
from src.common.schemas import ApplicationCase, EntityType
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationStatus,
    VerificationType,
)
from src.engine.kyc_local import DeterministicIndianKYCAdapter
from src.engine.verification_policy import (
    VerificationAssessmentStatus,
    VerificationPolicyService,
)

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _identity_evidence(**updates):
    evidence = {
        "document_id": "doc-1",
        "applicant_name": "Maya Singh",
        "pan": "ABCPS1234X",
        "date_of_birth": "1980-05-01",
        "pin_code": "110001",
        "address_state": "Delhi",
        "registered_entity_name": None,
    }
    evidence.update(updates)
    return [evidence]


def _attributes(
    *,
    pan="ABCPS1234X",
    declared_entity_type="INDIVIDUAL",
    applicant_name="Maya Singh",
    date_of_birth="1980-05-01",
    pin_code="110001",
    address_state="Delhi",
    registered_entity_name="",
    documents=None,
):
    return {
        "pan": pan,
        "declared_entity_type": declared_entity_type,
        "applicant_name": applicant_name,
        "date_of_birth": date_of_birth,
        "pin_code": pin_code,
        "address_state": address_state,
        "registered_entity_name": registered_entity_name,
        "clean_document_evidence": json.dumps(
            _identity_evidence() if documents is None else documents
        ),
    }


async def _verify(attributes, request_id="request-kyc-1"):
    request = VerificationRequest(
        verification_request_id=request_id,
        case_id="case-kyc-1",
        applicant_id="APP-KYC-1",
        verification_type=VerificationType.KYC,
        requested_attributes=attributes,
        requesting_service="test",
        requested_at=NOW,
        idempotency_key=request_id,
    )
    return await DeterministicIndianKYCAdapter().verify(request)


@pytest.mark.parametrize(
    ("code", "entity_type", "ubo_required", "initial", "registered_name"),
    [
        ("P", "INDIVIDUAL", False, "S", None),
        ("C", "COMPANY", True, "A", "Acme Finance"),
        ("F", "PARTNERSHIP_OR_LLP", True, "F", "Firm Partners"),
        ("H", "HUF", False, "H", "Hindu Family"),
        ("T", "TRUST", True, "T", "Trust Foundation"),
        ("A", "AOP", True, "A", "Association Group"),
    ],
)
async def test_pan_classification_and_ubo_policy(
    code, entity_type, ubo_required, initial, registered_name
):
    pan = f"ABC{code}{initial}1234X"
    evidence = _identity_evidence(
        pan=pan,
        applicant_name="Maya Singh" if code == "P" else None,
        registered_entity_name=registered_name,
        date_of_birth="1980-05-01" if code == "P" else None,
    )
    result = await _verify(
        _attributes(
            pan=pan,
            declared_entity_type=entity_type,
            applicant_name="Maya Singh" if code == "P" else "",
            date_of_birth="1980-05-01" if code == "P" else "",
            registered_entity_name=registered_name or "",
            documents=evidence,
        ),
        request_id=f"request-{code}",
    )
    assert result.status == VerificationStatus.VERIFIED
    assert result.source_trust_level == SourceTrustLevel.SYSTEM_DETERMINISTIC
    assert result.provider_id == "local-indian-kyc-v1"
    assert result.match_details["decoded_entity_type"] == entity_type
    assert result.match_details["ubo_required"] is ubo_required
    assert result.expires_at == result.checked_at + timedelta(days=90)

    case = ApplicationCase(
        case_id=f"case-{code}",
        applicant_id=f"APP-{code}",
        created_by="underwriter-1",
        created_at=NOW,
        updated_at=NOW,
        decoded_entity_type=entity_type,
        ubo_required=ubo_required,
    )
    checks = VerificationPolicyService().required_checks_for_case(
        case=case, entity_type=EntityType(entity_type)
    )
    assert (VerificationType.UBO in checks) is ubo_required


@pytest.mark.parametrize(
    ("pan", "reason"),
    [
        ("abcps1234x", "PAN_FORMAT_INVALID"),
        ("ABCQS1234X", "PAN_FORMAT_INVALID"),
        ("ABCXS1234X", "PAN_FORMAT_INVALID"),
        ("ABCPS0000X", "PAN_SEQUENCE_INVALID"),
    ],
)
async def test_invalid_pan_syntax_fails_closed(pan, reason):
    result = await _verify(_attributes(pan=pan))
    assert result.status == VerificationStatus.FAILED
    assert reason in result.match_details["reason_codes"]


async def test_pan_entity_mismatch_fails_and_initial_mismatch_needs_review():
    entity_mismatch = await _verify(
        _attributes(pan="ABCC A1234X".replace(" ", ""), declared_entity_type="TRUST")
    )
    assert entity_mismatch.status == VerificationStatus.FAILED
    assert "PAN_ENTITY_TYPE_MISMATCH" in entity_mismatch.match_details["reason_codes"]

    initial_mismatch = await _verify(
        _attributes(
            pan="ABCPA1234X",
            documents=_identity_evidence(pan="ABCPA1234X"),
        )
    )
    assert initial_mismatch.status == VerificationStatus.NEEDS_REVIEW
    assert "PAN_SURNAME_INITIAL_MISMATCH" in initial_mismatch.match_details["reason_codes"]


@pytest.mark.parametrize(
    ("attributes", "status", "reason"),
    [
        (
            _attributes(documents=_identity_evidence(applicant_name="Arun Kumar")),
            VerificationStatus.NEEDS_REVIEW,
            "APPLICANT_NAME_MISMATCH",
        ),
        (
            _attributes(documents=_identity_evidence(date_of_birth="2000-01-02")),
            VerificationStatus.NEEDS_REVIEW,
            "DOB_MISMATCH",
        ),
        (
            _attributes(documents=_identity_evidence(pan="ABCPX9999X")),
            VerificationStatus.FAILED,
            "PAN_CROSS_DOC_MISMATCH",
        ),
        (
            _attributes(pin_code="12345"),
            VerificationStatus.FAILED,
            "INVALID_PIN_CODE",
        ),
        (
            _attributes(documents=_identity_evidence(pin_code="560001")),
            VerificationStatus.NEEDS_REVIEW,
            "ADDRESS_PIN_MISMATCH",
        ),
        (
            _attributes(documents=[]),
            VerificationStatus.FAILED,
            "MISSING_CLEAN_KYC_EVIDENCE",
        ),
        (
            _attributes(date_of_birth="2010-01-02"),
            VerificationStatus.FAILED,
            "APPLICANT_UNDER_18",
        ),
        (
            _attributes(date_of_birth=""),
            VerificationStatus.NEEDS_REVIEW,
            "DOB_MISSING",
        ),
    ],
)
async def test_cross_document_and_demographic_checks(attributes, status, reason):
    result = await _verify(attributes, request_id=f"request-{reason}")
    assert result.status == status
    assert reason in result.match_details["reason_codes"]


async def test_policy_trusts_only_the_named_deterministic_kyc_provenance():
    result = await _verify(_attributes())
    service = VerificationPolicyService()
    trusted = service.assess(
        case_id=result.case_id,
        results=[result],
        required_checks=(VerificationType.KYC,),
        now=NOW,
    )
    assert trusted.status == VerificationAssessmentStatus.READY

    spoofed = result.model_copy(update={"provider_id": "other-local-adapter"})
    assessment = service.assess(
        case_id=result.case_id,
        results=[spoofed],
        required_checks=(VerificationType.KYC,),
        now=NOW,
    )
    assert assessment.status == VerificationAssessmentStatus.NEEDS_REVIEW
    assert assessment.untrusted == (VerificationType.KYC,)


def test_log_redaction_masks_pan_in_requested_format():
    record = logging.LogRecord(
        "aegis.test", logging.INFO, __file__, 1, "PAN %s", ("ABCPS1234X",), None
    )
    RedactionFilter().filter(record)
    formatted = JsonFormatter().format(record)
    assert "ABCPS1234X" not in formatted
    assert "XXXXX1234X" in formatted
