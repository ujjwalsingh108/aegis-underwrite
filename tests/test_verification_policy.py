from datetime import datetime, timedelta, timezone

from src.common.schemas import ApplicationCase, EntityType
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.policy_registry import PolicyRegistry
from src.engine.verification_policy import (
    VerificationAssessmentStatus,
    VerificationPolicyService,
)

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def _case(*, ubo_required: bool = False) -> ApplicationCase:
    return ApplicationCase(
        case_id="case-1",
        applicant_id="APP-1",
        created_by="reviewer-1",
        created_at=NOW,
        updated_at=NOW,
        decoded_entity_type=EntityType.INDIVIDUAL.value,
        ubo_required=ubo_required,
    )


def _result(
    verification_type: VerificationType,
    status: VerificationStatus,
    *,
    checked_at: datetime = NOW - timedelta(minutes=5),
    expires_at: datetime = NOW + timedelta(hours=1),
    review_status: VerificationReviewStatus = VerificationReviewStatus.NOT_REQUIRED,
    details: dict | None = None,
) -> VerificationResult:
    return VerificationResult(
        case_id="case-1",
        verification_request_id=f"request-{verification_type.value}",
        verification_type=verification_type,
        provider_id="test-provider",
        adapter_version="1",
        status=status,
        checked_at=checked_at,
        expires_at=expires_at,
        review_status=review_status,
        source_trust_level=SourceTrustLevel.SERVER_NORMALIZED,
        match_details=details or {},
    )


def test_policy_hash_is_stable_and_ubo_requires_verified_entity_classification():
    first = PolicyRegistry()
    second = PolicyRegistry()
    assert first.policy_version == second.policy_version
    assert first.rules_json == second.rules_json
    assert first.rules_hash == second.rules_hash

    kyc = _result(
        VerificationType.KYC,
        VerificationStatus.VERIFIED,
        details={"decoded_entity_type": "INDIVIDUAL", "ubo_required": False},
    )
    required = first.required_verification_types(_case(), [kyc])
    assert VerificationType.UBO not in required

    missing_kyc = first.required_verification_types(_case(), [])
    assert VerificationType.UBO in missing_kyc
    forced_ubo = first.required_verification_types(_case(ubo_required=True), [kyc])
    assert VerificationType.UBO in forced_ubo


def test_non_ubo_entity_is_not_exempt_without_verified_kyc_match_details():
    registry = PolicyRegistry()
    kyc = _result(
        VerificationType.KYC,
        VerificationStatus.VERIFIED,
        details={"decoded_entity_type": "INDIVIDUAL", "ubo_required": False},
    )
    case = _case()
    case.decoded_entity_type = EntityType.HUF.value
    assert VerificationType.UBO in registry.required_verification_types(case, [kyc])


def test_assessment_classifies_provider_outage_before_other_missing_checks():
    service = VerificationPolicyService()
    required = (
        VerificationType.KYC,
        VerificationType.SANCTIONS,
        VerificationType.PEP,
    )
    results = [
        _result(VerificationType.KYC, VerificationStatus.UNAVAILABLE),
        _result(VerificationType.SANCTIONS, VerificationStatus.CLEAR),
    ]
    assessment = service.assess(
        case_id="case-1", results=results, required_checks=required, now=NOW
    )
    assert assessment.status == VerificationAssessmentStatus.PROVIDER_UNAVAILABLE
    assert assessment.unavailable == (VerificationType.KYC,)
    assert assessment.missing == (VerificationType.PEP,)


def test_expired_untrusted_and_unreviewed_results_do_not_pass():
    service = VerificationPolicyService()
    required = (VerificationType.KYC, VerificationType.SANCTIONS)
    results = [
        _result(
            VerificationType.KYC,
            VerificationStatus.VERIFIED,
            expires_at=NOW - timedelta(seconds=1),
        ),
        _result(
            VerificationType.SANCTIONS,
            VerificationStatus.POTENTIAL_MATCH,
            review_status=VerificationReviewStatus.NEEDS_REVIEW,
        ),
    ]
    assessment = service.assess(
        case_id="case-1", results=results, required_checks=required, now=NOW
    )
    assert assessment.status == VerificationAssessmentStatus.NEEDS_REVIEW
    assert assessment.stale == (VerificationType.KYC,)
    assert assessment.ambiguous == (VerificationType.SANCTIONS,)

    cleared = results[1].model_copy(
        update={"review_status": VerificationReviewStatus.CLEARED_BY_COMPLIANCE}
    )
    assessment = service.assess(
        case_id="case-1",
        results=[results[0], cleared],
        required_checks=required,
        now=NOW,
    )
    assert assessment.status == VerificationAssessmentStatus.NEEDS_REVIEW
    assert assessment.ambiguous == ()
