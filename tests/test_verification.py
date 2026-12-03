from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from src.common.schemas import EntityType, UnderwriteRequest
from src.common.verification_schemas import (
    PERMITTED_STATUSES,
    SourceTrustLevel,
    VerificationRequest,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
    allowed_statuses,
    is_valid_status_transition,
)
from src.engine.verification_adapters import default_unconfigured_adapters
from src.engine.verification_policy import (
    ApplicantVerificationProfile,
    VerificationAssessmentStatus,
    VerificationPolicyService,
)

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _request(verification_type: VerificationType = VerificationType.KYC) -> VerificationRequest:
    return VerificationRequest(
        case_id="case-1",
        applicant_id="APP-1",
        verification_type=verification_type,
        requesting_service="underwriting-api",
        requested_at=NOW,
        idempotency_key=f"request-{verification_type.value.lower()}",
    )


def _result(
    verification_type: VerificationType,
    status: VerificationStatus,
    *,
    checked_at: datetime = NOW - timedelta(minutes=1),
    expires_at: datetime = NOW + timedelta(hours=1),
    trust: SourceTrustLevel = SourceTrustLevel.SERVER_NORMALIZED,
    review_status: VerificationReviewStatus = VerificationReviewStatus.NOT_REQUIRED,
    case_id: str = "case-1",
) -> VerificationResult:
    request = _request(verification_type)
    return VerificationResult(
        case_id=case_id,
        verification_request_id=request.verification_request_id,
        verification_type=verification_type,
        provider_id="test-adapter",
        adapter_version="test",
        status=status,
        checked_at=checked_at,
        expires_at=expires_at,
        source_trust_level=trust,
        review_status=review_status,
    )


def _passing_results(
    required: tuple[VerificationType, ...],
) -> list[VerificationResult]:
    passing = {
        VerificationType.KYC: VerificationStatus.VERIFIED,
        VerificationType.SANCTIONS: VerificationStatus.CLEAR,
        VerificationType.PEP: VerificationStatus.CLEAR,
        VerificationType.FRAUD: VerificationStatus.VERIFIED,
        VerificationType.UBO: VerificationStatus.VERIFIED,
    }
    return [_result(check, passing[check]) for check in required]


def test_status_allow_lists_and_transitions_are_type_specific():
    assert VerificationStatus.CLEAR in allowed_statuses(VerificationType.SANCTIONS)
    assert VerificationStatus.CLEAR not in allowed_statuses(VerificationType.KYC)
    assert VerificationStatus.VERIFIED in allowed_statuses(VerificationType.UBO)
    assert VerificationStatus.MATCH not in allowed_statuses(VerificationType.UBO)
    assert set(PERMITTED_STATUSES) == set(VerificationType)
    assert is_valid_status_transition(
        VerificationType.SANCTIONS, VerificationStatus.PENDING, VerificationStatus.CLEAR
    )
    assert not is_valid_status_transition(
        VerificationType.KYC, VerificationStatus.PENDING, VerificationStatus.CLEAR
    )
    assert not is_valid_status_transition(
        VerificationType.SANCTIONS, VerificationStatus.CLEAR, VerificationStatus.MATCH
    )


@pytest.mark.parametrize(
    ("verification_type", "status"),
    [
        (VerificationType.KYC, VerificationStatus.CLEAR),
        (VerificationType.SANCTIONS, VerificationStatus.VERIFIED),
        (VerificationType.UBO, VerificationStatus.MATCH),
    ],
)
def test_result_rejects_status_not_allowed_for_verification_type(verification_type, status):
    with pytest.raises(ValidationError, match="not permitted"):
        _result(verification_type, status)


def test_result_expiry_must_follow_check_time_and_be_timezone_aware():
    with pytest.raises(ValidationError, match="expire after"):
        _result(
            VerificationType.KYC,
            VerificationStatus.VERIFIED,
            checked_at=NOW,
            expires_at=NOW,
        )


def test_underwrite_request_rejects_all_caller_verification_claims():
    financial_inputs = {
        "applicant_id": "APP-1",
        "requested_loan_amount": 1000,
        "stated_monthly_income": 100,
        "verified_monthly_income": 100,
        "total_monthly_debt": 10,
        "liquid_reserves": 100,
    }
    for field, value in {
        "kyc_confidence_score": 1.0,
        "document_tampering_score": 0.0,
        "synthetic_voice_probability": 0.0,
        "pep_or_sanctions_hit": False,
        "ubo_verified": True,
    }.items():
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            UnderwriteRequest.model_validate({**financial_inputs, field: value})


@pytest.mark.asyncio
async def test_default_adapters_return_explicit_unavailable_without_provider_claims():
    adapters = default_unconfigured_adapters()
    assert set(adapters) == set(VerificationType)
    for verification_type, adapter in adapters.items():
        result = await adapter.verify(_request(verification_type))
        assert result.status == VerificationStatus.UNAVAILABLE
        assert result.error_code == "PROVIDER_NOT_CONFIGURED"
        assert result.source_trust_level == SourceTrustLevel.SERVER_NORMALIZED


def test_india_requirements_differ_for_salaried_and_sme_profiles():
    service = VerificationPolicyService()
    salaried = service.required_checks(entity_type=EntityType.INDIVIDUAL)
    sme = service.required_checks(
        entity_type=EntityType.CORP,
        applicant_profile=ApplicantVerificationProfile.SME,
    )
    assert VerificationType.UBO not in salaried
    assert VerificationType.UBO in sme


def test_policy_is_ready_only_for_complete_fresh_trusted_unambiguous_results():
    service = VerificationPolicyService()
    required = service.required_checks(entity_type=EntityType.INDIVIDUAL)
    assessment = service.assess(
        case_id="case-1", results=_passing_results(required), required_checks=required, now=NOW
    )
    assert assessment.status == VerificationAssessmentStatus.READY
    assert assessment.eligible


@pytest.mark.parametrize(
    ("result", "expected_status", "attribute"),
    [
        (None, VerificationAssessmentStatus.INCOMPLETE, "missing"),
        (
            _result(
                VerificationType.KYC,
                VerificationStatus.VERIFIED,
                expires_at=NOW - timedelta(seconds=1),
            ),
            VerificationAssessmentStatus.NEEDS_REVIEW,
            "stale",
        ),
        (
            _result(VerificationType.SANCTIONS, VerificationStatus.POTENTIAL_MATCH),
            VerificationAssessmentStatus.NEEDS_REVIEW,
            "ambiguous",
        ),
        (
            _result(
                VerificationType.KYC,
                VerificationStatus.VERIFIED,
                trust=SourceTrustLevel.UNTRUSTED,
            ),
            VerificationAssessmentStatus.NEEDS_REVIEW,
            "untrusted",
        ),
        (
            _result(VerificationType.SANCTIONS, VerificationStatus.MATCH),
            VerificationAssessmentStatus.BLOCKED,
            "failed",
        ),
        (
            _result(VerificationType.FRAUD, VerificationStatus.UNAVAILABLE),
            VerificationAssessmentStatus.PROVIDER_UNAVAILABLE,
            "unavailable",
        ),
    ],
)
def test_policy_fails_closed_for_missing_stale_ambiguous_untrusted_and_failed(
    result, expected_status, attribute
):
    service = VerificationPolicyService()
    required = service.required_checks(entity_type=EntityType.INDIVIDUAL)
    results = _passing_results(required)
    if result is None:
        results.pop()
    else:
        results = [item for item in results if item.verification_type != result.verification_type]
        results.append(result)
    assessment = service.assess(
        case_id="case-1", results=results, required_checks=required, now=NOW
    )
    assert assessment.status == expected_status
    assert not assessment.eligible
    assert getattr(assessment, attribute)


def test_policy_ignores_results_for_another_case_and_flags_pending_review():
    service = VerificationPolicyService()
    required = service.required_checks(entity_type=EntityType.INDIVIDUAL)
    results = _passing_results(required)
    results[0] = results[0].model_copy(update={"case_id": "other-case"})
    assessment = service.assess(
        case_id="case-1", results=results, required_checks=required, now=NOW
    )
    assert assessment.status == VerificationAssessmentStatus.INCOMPLETE
    assert not assessment.eligible

    results = _passing_results(required)
    results[0] = results[0].model_copy(update={"review_status": VerificationReviewStatus.PENDING})
    assessment = service.assess(
        case_id="case-1", results=results, required_checks=required, now=NOW
    )
    assert VerificationType.KYC in assessment.ambiguous
