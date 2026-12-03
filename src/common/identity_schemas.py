"""Identity, role, and maker-checker contracts."""

from enum import Enum
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class UserRole(str, Enum):
    ADMIN = "ADMIN"
    UNDERWRITER = "UNDERWRITER"
    SENIOR_UNDERWRITER = "SENIOR_UNDERWRITER"
    CHECKER = "CHECKER"
    AUDITOR = "AUDITOR"


class AuditActorRole(str, Enum):
    SYSTEM = "SYSTEM"


class MakerCheckerAction(str, Enum):
    INCOME_EVIDENCE_OVERRIDE = "INCOME_EVIDENCE_OVERRIDE"
    POLICY_EXCEPTION_OVERRIDE = "POLICY_EXCEPTION_OVERRIDE"


class MakerCheckerStatus(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class IdentityRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: str
    external_subject: str
    email: str
    display_name: str
    role: UserRole
    is_active: bool
    mfa_enabled: bool


class UserProvisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_subject: str = Field(..., min_length=1, max_length=255)
    email: str = Field(..., min_length=3, max_length=320)
    display_name: str = Field(..., min_length=1, max_length=200)
    role: UserRole
    reason: str = Field(..., min_length=1, max_length=2000)

    @model_validator(mode="after")
    def require_written_reason(self) -> "UserProvisionRequest":
        if not self.reason.strip():
            raise ValueError("User provisioning requires a written reason.")
        return self


class UserAccessUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: UserRole | None = None
    is_active: bool | None = None
    mfa_enabled: bool | None = None
    reason: str = Field(..., min_length=1, max_length=2000)

    @model_validator(mode="after")
    def require_access_change(self) -> "UserAccessUpdateRequest":
        if self.role is None and self.is_active is None and self.mfa_enabled is None:
            raise ValueError("At least one access field must be updated.")
        if not self.reason.strip():
            raise ValueError("An access update requires a written reason.")
        return self


class MakerCheckerRequest(BaseModel):
    request_id: str
    case_id: str
    action_type: MakerCheckerAction
    payload: dict[str, Any]
    status: MakerCheckerStatus
    maker_user_id: str
    maker_reason: str
    checker_user_id: str | None = None
    checker_reason: str | None = None
    created_at: AwareDatetime
    decided_at: AwareDatetime | None = None
    expires_at: AwareDatetime


class MakerCheckerCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: MakerCheckerAction
    payload: dict[str, Any]
    reason: str = Field(..., min_length=1, max_length=2000)

    @model_validator(mode="after")
    def require_written_reason(self) -> "MakerCheckerCreateRequest":
        if not self.reason.strip():
            raise ValueError("A maker-checker request requires a written reason.")
        return self


class MakerCheckerDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: MakerCheckerStatus
    reason: str = Field(..., min_length=1, max_length=2000)

    @model_validator(mode="after")
    def require_terminal_decision_and_reason(self) -> "MakerCheckerDecisionRequest":
        if self.decision not in {MakerCheckerStatus.APPROVED, MakerCheckerStatus.REJECTED}:
            raise ValueError("A checker must approve or reject the request.")
        if not self.reason.strip():
            raise ValueError("A checker decision requires a written reason.")
        return self


class PolicyExceptionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requested_outcome: Literal["CONDITIONAL_APPROVAL"]
    policy_codes: list[str] = Field(..., min_length=1, max_length=20)
    approved_loan_amount: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class SecurityAuditEvent(BaseModel):
    event_id: str
    event_type: str
    actor_user_id: str | None
    actor_role: UserRole | AuditActorRole
    case_id: str | None = None
    target_id: str | None = None
    outcome: str
    mfa_verified: bool
    request_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: AwareDatetime

    @model_validator(mode="after")
    def require_actor_identity(self) -> "SecurityAuditEvent":
        if (self.actor_role == AuditActorRole.SYSTEM) != (self.actor_user_id is None):
            raise ValueError("System audit events must not claim a human user identity.")
        return self
