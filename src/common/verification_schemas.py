"""Normalized verification contracts shared by adapters, policy, and persistence."""

from enum import Enum
from typing import Any, Literal, TypeAlias
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from src.common.schemas import ID_PATTERN

JsonScalar: TypeAlias = str | int | float | bool | None


class VerificationType(str, Enum):
    KYC = "KYC"
    SANCTIONS = "SANCTIONS"
    PEP = "PEP"
    FRAUD = "FRAUD"
    UBO = "UBO"


class VerificationStatus(str, Enum):
    NOT_STARTED = "NOT_STARTED"
    PENDING = "PENDING"
    CLEAR = "CLEAR"
    MATCH = "MATCH"
    POTENTIAL_MATCH = "POTENTIAL_MATCH"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    UNAVAILABLE = "UNAVAILABLE"
    ERROR = "ERROR"
    EXPIRED = "EXPIRED"


class VerificationReviewStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    CONFIRMED = "CONFIRMED"
    CONFIRMED_FRAUD = "CONFIRMED_FRAUD"
    REJECTED = "REJECTED"
    CLEARED_BY_COMPLIANCE = "CLEARED_BY_COMPLIANCE"


class SourceTrustLevel(str, Enum):
    UNTRUSTED = "UNTRUSTED"
    SERVER_NORMALIZED = "SERVER_NORMALIZED"
    SYSTEM_DETERMINISTIC = "SYSTEM_DETERMINISTIC"


PERMITTED_STATUSES: dict[VerificationType, frozenset[VerificationStatus]] = {
    VerificationType.KYC: frozenset(
        {
            VerificationStatus.PENDING,
            VerificationStatus.VERIFIED,
            VerificationStatus.FAILED,
            VerificationStatus.NEEDS_REVIEW,
            VerificationStatus.UNAVAILABLE,
            VerificationStatus.ERROR,
            VerificationStatus.EXPIRED,
        }
    ),
    VerificationType.SANCTIONS: frozenset(
        {
            VerificationStatus.PENDING,
            VerificationStatus.CLEAR,
            VerificationStatus.MATCH,
            VerificationStatus.POTENTIAL_MATCH,
            VerificationStatus.NEEDS_REVIEW,
            VerificationStatus.UNAVAILABLE,
            VerificationStatus.ERROR,
            VerificationStatus.EXPIRED,
        }
    ),
    VerificationType.PEP: frozenset(
        {
            VerificationStatus.PENDING,
            VerificationStatus.CLEAR,
            VerificationStatus.MATCH,
            VerificationStatus.POTENTIAL_MATCH,
            VerificationStatus.NEEDS_REVIEW,
            VerificationStatus.UNAVAILABLE,
            VerificationStatus.ERROR,
            VerificationStatus.EXPIRED,
        }
    ),
    VerificationType.FRAUD: frozenset(
        {
            VerificationStatus.PENDING,
            VerificationStatus.VERIFIED,
            VerificationStatus.CLEAR,
            VerificationStatus.MATCH,
            VerificationStatus.POTENTIAL_MATCH,
            VerificationStatus.FAILED,
            VerificationStatus.NEEDS_REVIEW,
            VerificationStatus.UNAVAILABLE,
            VerificationStatus.ERROR,
            VerificationStatus.EXPIRED,
        }
    ),
    VerificationType.UBO: frozenset(
        {
            VerificationStatus.PENDING,
            VerificationStatus.VERIFIED,
            VerificationStatus.FAILED,
            VerificationStatus.NEEDS_REVIEW,
            VerificationStatus.UNAVAILABLE,
            VerificationStatus.ERROR,
            VerificationStatus.EXPIRED,
        }
    ),
}

_INITIAL = frozenset(
    {VerificationStatus.PENDING, VerificationStatus.UNAVAILABLE, VerificationStatus.ERROR}
)
_TRANSITIONS: dict[
    VerificationType, dict[VerificationStatus, frozenset[VerificationStatus]]
] = {}

for _verification_type, _permitted in PERMITTED_STATUSES.items():
    _result_statuses = _permitted - {
        VerificationStatus.PENDING,
        VerificationStatus.UNAVAILABLE,
        VerificationStatus.ERROR,
        VerificationStatus.EXPIRED,
    }
    _TRANSITIONS[_verification_type] = {
        VerificationStatus.NOT_STARTED: _INITIAL & _permitted,
        VerificationStatus.PENDING: frozenset(
            _result_statuses
            | {
                VerificationStatus.PENDING,
                VerificationStatus.UNAVAILABLE,
                VerificationStatus.ERROR,
            }
        ),
        VerificationStatus.NEEDS_REVIEW: frozenset(
            _result_statuses | {VerificationStatus.EXPIRED}
        ),
        VerificationStatus.POTENTIAL_MATCH: frozenset(
            {
                VerificationStatus.CLEAR,
                VerificationStatus.MATCH,
                VerificationStatus.NEEDS_REVIEW,
                VerificationStatus.EXPIRED,
            }
            & _permitted
        ),
        VerificationStatus.CLEAR: frozenset({VerificationStatus.EXPIRED}),
        VerificationStatus.MATCH: frozenset({VerificationStatus.EXPIRED}),
        VerificationStatus.VERIFIED: frozenset({VerificationStatus.EXPIRED}),
        VerificationStatus.FAILED: frozenset(),
        VerificationStatus.UNAVAILABLE: frozenset(),
        VerificationStatus.ERROR: frozenset(),
        VerificationStatus.EXPIRED: frozenset(),
    }


def allowed_statuses(verification_type: VerificationType) -> frozenset[VerificationStatus]:
    return PERMITTED_STATUSES[verification_type]


def is_valid_status_transition(
    verification_type: VerificationType,
    previous: VerificationStatus,
    following: VerificationStatus,
) -> bool:
    """Return whether a normalized result can move between these distinct statuses."""
    return following in _TRANSITIONS[verification_type].get(previous, frozenset())


class VerificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verification_request_id: str = Field(default_factory=lambda: str(uuid4()), pattern=ID_PATTERN)
    case_id: str = Field(..., pattern=ID_PATTERN)
    applicant_id: str | None = Field(default=None, min_length=1, max_length=128)
    entity_ref: str | None = Field(default=None, min_length=1, max_length=128)
    verification_type: VerificationType
    jurisdiction: str = Field(default="IN", min_length=2, max_length=3, pattern=r"^[A-Z]{2,3}$")
    requested_attributes: dict[str, JsonScalar] = Field(default_factory=dict)
    requesting_service: str = Field(..., min_length=1, max_length=128)
    requested_at: AwareDatetime
    idempotency_key: str = Field(..., min_length=1, max_length=128)
    provider_routing_metadata: dict[str, str] = Field(default_factory=dict)
    consent_reference: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def require_single_subject_reference(self) -> "VerificationRequest":
        if (self.applicant_id is None) == (self.entity_ref is None):
            raise ValueError("Provide exactly one of applicant_id or entity_ref.")
        return self


class KYCVerificationTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(..., min_length=1, max_length=128)


class ScreeningTriageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal[
        "CLEAR_FALSE_POSITIVE", "CONFIRM_PEP_EDD", "CONFIRM_MATCH", "CONFIRM_FRAUD",
        "CONFIRM_SMO_OR_GAP", "REJECT_UBO",
    ]
    rationale: str = Field(..., min_length=1, max_length=2000)

    @model_validator(mode="after")
    def require_written_rationale(self) -> "ScreeningTriageRequest":
        if not self.rationale.strip():
            raise ValueError("A written rationale is required.")
        return self


class VerificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verification_result_id: str = Field(default_factory=lambda: str(uuid4()), pattern=ID_PATTERN)
    case_id: str = Field(..., pattern=ID_PATTERN)
    verification_request_id: str = Field(..., pattern=ID_PATTERN)
    verification_type: VerificationType
    provider_id: str = Field(..., min_length=1, max_length=128)
    adapter_version: str = Field(..., min_length=1, max_length=64)
    status: VerificationStatus
    provider_correlation_id: str | None = Field(default=None, max_length=256)
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)
    match_details: dict[str, Any] = Field(default_factory=dict)
    checked_at: AwareDatetime
    expires_at: AwareDatetime
    review_status: VerificationReviewStatus = VerificationReviewStatus.NOT_REQUIRED
    normalization_metadata: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = Field(default=None, max_length=128)
    source_trust_level: SourceTrustLevel = Field(
        default=SourceTrustLevel.UNTRUSTED,
        json_schema_extra={"readOnly": True},
    )

    @model_validator(mode="after")
    def validate_status_and_expiry(self) -> "VerificationResult":
        if self.status not in allowed_statuses(self.verification_type):
            raise ValueError(
                f"Status {self.status.value} is not permitted for {self.verification_type.value}."
            )
        if self.expires_at <= self.checked_at:
            raise ValueError("Verification results must expire after their check time.")
        if self.checked_at.utcoffset() is None or self.expires_at.utcoffset() is None:
            raise ValueError("Verification timestamps must include a timezone.")
        return self


class VerificationHistoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    history_id: str = Field(default_factory=lambda: str(uuid4()), pattern=ID_PATTERN)
    case_id: str = Field(..., pattern=ID_PATTERN)
    verification_request_id: str = Field(..., pattern=ID_PATTERN)
    verification_result_id: str | None = Field(default=None, pattern=ID_PATTERN)
    verification_type: VerificationType
    from_status: VerificationStatus
    to_status: VerificationStatus
    changed_at: AwareDatetime
    changed_by: str = Field(..., min_length=1, max_length=128)
    error_code: str | None = Field(default=None, max_length=128)
