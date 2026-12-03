"""Immutable, versioned underwriting policy metadata."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from src.common.config import settings
from src.common.schemas import ApplicationCase, EntityType
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationResult,
    VerificationStatus,
    VerificationType,
)
from src.engine.guardrails import ESCALATION_RULE
from src.engine.income_policy import (
    BUSINESS_INCOME_DECLINE_THRESHOLD,
    BUSINESS_TAX_YEAR_COUNT,
    MAX_BANK_HISTORY_MONTHS,
    MAX_MISSING_PAYSLIPS,
    MIN_BANK_HISTORY_MONTHS,
    SALARY_BANK_VARIANCE_REJECT,
    SALARY_BANK_VARIANCE_REVIEW,
    SALARY_MONTH_COUNT,
    VARIABLE_INCOME_HISTORY_MONTHS,
)
from src.engine.pipeline import Rule

POLICY_VERSION = "in-retail-credit-v1.0.0"
POLICY_EFFECTIVE_AT = datetime(2026, 12, 3, tzinfo=timezone.utc)


@dataclass(frozen=True)
class PolicyRegistry:
    """Active policy identity and its canonical deterministic rules representation."""

    policy_version: str = POLICY_VERSION
    effective_at: datetime = POLICY_EFFECTIVE_AT
    rules_json: str = field(init=False)
    rules_hash: str = field(init=False)

    def __post_init__(self) -> None:
        if self.effective_at.utcoffset() is None:
            raise ValueError("Policy effective time must be timezone-aware.")
        rules = {
            "version": self.policy_version,
            "effective_at": self.effective_at.astimezone(timezone.utc).isoformat(),
            "thresholds": {
                "max_dti": settings.max_dti_threshold,
                "min_dscr": settings.min_dscr_threshold,
                "min_liquidity_months": settings.min_liquidity_months,
                "max_fraud_probability": settings.max_fraud_probability,
                "max_ltv": settings.max_ltv_threshold,
                "severe_income_shortfall_ratio": settings.severe_income_shortfall_ratio,
                "income_mismatch_flag_ratio": settings.income_mismatch_flag_ratio,
                "tampering_flag_threshold": settings.tampering_flag_threshold,
            },
            "income_rules": {
                "salary_months": SALARY_MONTH_COUNT,
                "minimum_bank_history_months": MIN_BANK_HISTORY_MONTHS,
                "full_bank_history_months": MAX_BANK_HISTORY_MONTHS,
                "maximum_missing_payslips": MAX_MISSING_PAYSLIPS,
                "maximum_salary_bank_variance": str(SALARY_BANK_VARIANCE_REJECT),
                "review_salary_bank_variance": str(SALARY_BANK_VARIANCE_REVIEW),
                "variable_income_history_months": VARIABLE_INCOME_HISTORY_MONTHS,
                "business_tax_years": BUSINESS_TAX_YEAR_COUNT,
                "business_income_decline_threshold": str(BUSINESS_INCOME_DECLINE_THRESHOLD),
            },
            "verification": {
                "always_required": ["KYC", "SANCTIONS", "PEP", "FRAUD"],
                "required_for_ubo_entities": ["UBO"],
                "non_ubo_entity_classes": ["INDIVIDUAL", "HUF"],
            },
            "decision_rules": [
                Rule.SANCTIONS_HIT,
                Rule.FRAUD_PROBABILITY,
                Rule.INCOMPLETE_FINANCIALS,
                Rule.UBO_UNVERIFIED,
                Rule.VERIFICATION_UNAVAILABLE,
                Rule.CREDIT_DECLINE,
                Rule.CONDITIONAL,
                Rule.CLEAN,
                ESCALATION_RULE,
                "I1_INCOME_MANUAL_REVIEW",
            ],
        }
        canonical = json.dumps(rules, sort_keys=True, separators=(",", ":"), allow_nan=False)
        object.__setattr__(self, "rules_json", canonical)
        object.__setattr__(self, "rules_hash", hashlib.sha256(canonical.encode("utf-8")).hexdigest())

    def required_verification_types(
        self, case: ApplicationCase, results: list[VerificationResult]
    ) -> tuple[VerificationType, ...]:
        required = [
            VerificationType.KYC,
            VerificationType.SANCTIONS,
            VerificationType.PEP,
            VerificationType.FRAUD,
        ]
        latest_kyc = max(
            (item for item in results if item.verification_type == VerificationType.KYC),
            key=lambda item: item.checked_at,
            default=None,
        )
        kyc_confirms_non_ubo_entity = (
            latest_kyc is not None
            and latest_kyc.status == VerificationStatus.VERIFIED
            and latest_kyc.source_trust_level != SourceTrustLevel.UNTRUSTED
            and latest_kyc.match_details.get("ubo_required") is False
            and latest_kyc.match_details.get("decoded_entity_type")
            in {EntityType.INDIVIDUAL.value, EntityType.HUF.value}
            and case.decoded_entity_type == latest_kyc.match_details.get("decoded_entity_type")
        )
        if case.ubo_required or not kyc_confirms_non_ubo_entity:
            required.append(VerificationType.UBO)
        return tuple(required)


ACTIVE_POLICY = PolicyRegistry()
