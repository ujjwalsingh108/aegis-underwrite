"""Fail-closed verification completeness, freshness, ambiguity, and trust policy."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from src.common.config import settings
from src.common.schemas import ApplicationCase, EntityType
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)


class ApplicantVerificationProfile(str, Enum):
    SALARIED = "SALARIED"
    SELF_EMPLOYED = "SELF_EMPLOYED"
    SME = "SME"


class VerificationAssessmentStatus(str, Enum):
    READY = "READY"
    INCOMPLETE = "INCOMPLETE"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    BLOCKED = "BLOCKED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"


class UnsupportedVerificationJurisdictionError(ValueError):
    """No verification policy is defined for the requested jurisdiction."""


@dataclass(frozen=True)
class VerificationAssessment:
    status: VerificationAssessmentStatus
    required_checks: tuple[VerificationType, ...]
    missing: tuple[VerificationType, ...] = ()
    stale: tuple[VerificationType, ...] = ()
    ambiguous: tuple[VerificationType, ...] = ()
    failed: tuple[VerificationType, ...] = ()
    untrusted: tuple[VerificationType, ...] = ()
    unavailable: tuple[VerificationType, ...] = ()

    @property
    def eligible(self) -> bool:
        return self.status == VerificationAssessmentStatus.READY


class VerificationPolicyService:
    """Policy is intentionally independent from provider integration and decision enablement."""

    _PASSING_STATUS = {
        VerificationType.KYC: VerificationStatus.VERIFIED,
        VerificationType.SANCTIONS: VerificationStatus.CLEAR,
        VerificationType.PEP: VerificationStatus.CLEAR,
        VerificationType.FRAUD: VerificationStatus.VERIFIED,
        VerificationType.UBO: VerificationStatus.VERIFIED,
    }

    def required_checks(
        self,
        *,
        entity_type: EntityType,
        jurisdiction: str = "IN",
        applicant_profile: ApplicantVerificationProfile = ApplicantVerificationProfile.SALARIED,
        ubo_required: bool | None = None,
    ) -> tuple[VerificationType, ...]:
        if jurisdiction != "IN":
            raise UnsupportedVerificationJurisdictionError(
                f"No verification policy is configured for jurisdiction {jurisdiction!r}."
            )
        checks = [
            VerificationType.KYC,
            VerificationType.SANCTIONS,
            VerificationType.PEP,
            VerificationType.FRAUD,
        ]
        require_ubo = ubo_required if ubo_required is not None else (
            entity_type != EntityType.INDIVIDUAL
            or applicant_profile in {
                ApplicantVerificationProfile.SELF_EMPLOYED,
                ApplicantVerificationProfile.SME,
            }
        )
        if require_ubo:
            checks.append(VerificationType.UBO)
        return tuple(checks)

    def required_checks_for_case(
        self,
        *,
        case: ApplicationCase,
        entity_type: EntityType,
        jurisdiction: str = "IN",
        applicant_profile: ApplicantVerificationProfile = ApplicantVerificationProfile.SALARIED,
    ) -> tuple[VerificationType, ...]:
        """Use PAN-decoded UBO metadata when available; otherwise preserve legacy requirements."""
        return self.required_checks(
            entity_type=entity_type,
            jurisdiction=jurisdiction,
            applicant_profile=applicant_profile,
            ubo_required=(
                case.ubo_required if case.decoded_entity_type is not None else None
            ),
        )

    def assess(
        self,
        *,
        case_id: str,
        results: list[VerificationResult],
        required_checks: tuple[VerificationType, ...],
        now: datetime | None = None,
    ) -> VerificationAssessment:
        checked_at = now or datetime.now(timezone.utc)
        if checked_at.utcoffset() is None:
            raise ValueError("Assessment time must include a timezone.")

        latest: dict[VerificationType, VerificationResult] = {}
        for candidate in results:
            if candidate.case_id != case_id:
                continue
            previous_result = latest.get(candidate.verification_type)
            if previous_result is None or candidate.checked_at > previous_result.checked_at:
                latest[candidate.verification_type] = candidate

        missing: list[VerificationType] = []
        stale: list[VerificationType] = []
        ambiguous: list[VerificationType] = []
        failed: list[VerificationType] = []
        untrusted: list[VerificationType] = []
        unavailable: list[VerificationType] = []

        for verification_type in required_checks:
            result = latest.get(verification_type)
            if result is None:
                missing.append(verification_type)
                continue
            if result.status in {VerificationStatus.UNAVAILABLE, VerificationStatus.ERROR}:
                unavailable.append(verification_type)
                continue
            trusted = result.source_trust_level == SourceTrustLevel.SERVER_NORMALIZED or (
                result.source_trust_level == SourceTrustLevel.SYSTEM_DETERMINISTIC
                and result.verification_type == VerificationType.KYC
                and result.provider_id == "local-indian-kyc-v1"
                and result.adapter_version == "1"
                and result.normalization_metadata.get("classification_source")
                == "PAN_STRUCTURAL_ONLY"
            ) or (
                result.source_trust_level == SourceTrustLevel.SYSTEM_DETERMINISTIC
                and result.verification_type in {VerificationType.SANCTIONS, VerificationType.PEP}
                and result.provider_id == "local-watchlist-screener-v1"
                and result.adapter_version == "1"
                and settings.environment in {"development", "test"}
                and result.normalization_metadata.get("watchlist_source")
                == "SYNTHETIC_TEST_FIXTURE"
            ) or (
                result.source_trust_level == SourceTrustLevel.SYSTEM_DETERMINISTIC
                and result.verification_type == VerificationType.FRAUD
                and result.provider_id == "local-fraud-forensics-v1"
                and result.adapter_version == "1"
                and settings.environment in {"development", "test"}
                and result.normalization_metadata.get("assessment_source") == "LOCAL_FORENSICS"
            ) or (
                result.source_trust_level == SourceTrustLevel.SYSTEM_DETERMINISTIC
                and result.verification_type == VerificationType.UBO
                and result.provider_id == "local-ubo-graph-v1"
                and result.adapter_version == "1"
                and settings.environment in {"development", "test"}
                and result.normalization_metadata.get("resolution_source")
                == "LOCAL_PMLA_RULE_9_3"
            )
            if not trusted:
                untrusted.append(verification_type)
            if result.checked_at > checked_at or result.expires_at <= checked_at:
                stale.append(verification_type)
            cleared_potential = (
                result.status in {
                    VerificationStatus.POTENTIAL_MATCH, VerificationStatus.NEEDS_REVIEW
                }
                and result.review_status == VerificationReviewStatus.CLEARED_BY_COMPLIANCE
            )
            if not cleared_potential and (result.status in {
                VerificationStatus.POTENTIAL_MATCH,
                VerificationStatus.NEEDS_REVIEW,
            } or result.review_status in {
                VerificationReviewStatus.PENDING, VerificationReviewStatus.NEEDS_REVIEW
            }):
                ambiguous.append(verification_type)
            if (
                (result.status != self._PASSING_STATUS[verification_type] and not cleared_potential)
                or result.review_status == VerificationReviewStatus.REJECTED
            ):
                failed.append(verification_type)

        if unavailable:
            status = VerificationAssessmentStatus.PROVIDER_UNAVAILABLE
        elif missing:
            status = VerificationAssessmentStatus.INCOMPLETE
        elif ambiguous or stale or untrusted:
            status = VerificationAssessmentStatus.NEEDS_REVIEW
        elif failed:
            status = VerificationAssessmentStatus.BLOCKED
        else:
            status = VerificationAssessmentStatus.READY
        return VerificationAssessment(
            status=status,
            required_checks=required_checks,
            missing=tuple(missing),
            stale=tuple(stale),
            ambiguous=tuple(ambiguous),
            failed=tuple(failed),
            untrusted=tuple(untrusted),
            unavailable=tuple(unavailable),
        )

    @staticmethod
    def is_protected_rejection(results: list[VerificationResult]) -> bool:
        """A normalized fraud/sanctions/PEP match is never eligible for reviewer override."""
        return any(
            result.source_trust_level != SourceTrustLevel.UNTRUSTED
            and (
                result.status == VerificationStatus.MATCH
                and result.verification_type in {
                    VerificationType.SANCTIONS, VerificationType.PEP, VerificationType.FRAUD
                }
                or result.status == VerificationStatus.FAILED
                and result.verification_type == VerificationType.FRAUD
            )
            for result in results
        )
