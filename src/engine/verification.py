"""
Verification aggregation: combines reviewer-confirmed financial inputs while keeping
independently verified compliance and fraud outcomes unknown until supplied by trusted services.

Moved out of ``src/vision/parser.py`` so the JSON API does not depend on PDF libraries and so
income-variance maths lives in exactly one place.
"""

import math

from src.common.config import settings
from src.common.schemas import (
    ConfirmedInputSnapshot,
    ExtractedFinancialMetrics,
    MultimodalFraudMetrics,
)
from src.common.verification_schemas import VerificationResult, VerificationType


def income_variance_pct(stated_monthly_income: float, verified_monthly_income: float) -> float:
    """Signed % variance of verified vs stated income (0.0 when nothing was stated)."""
    if stated_monthly_income <= 0:
        return 0.0
    return round(
        ((verified_monthly_income - stated_monthly_income) / stated_monthly_income) * 100, 2
    )


def build_verified_metrics(
    *,
    stated_monthly_income: float,
    verified_income: float,
    detected_liabilities: float,
    verified_reserves: float,
    verified_collateral_value: float | None = None,
    supplied_flags: list[str] | None = None,
) -> ExtractedFinancialMetrics:
    """Build financial metrics without turning caller claims into verification results."""
    variance_pct = income_variance_pct(stated_monthly_income, verified_income)
    anomaly_flags: list[str] = list(dict.fromkeys(supplied_flags or []))

    # Credit Anomalies
    if verified_income < stated_monthly_income * settings.income_mismatch_flag_ratio:
        anomaly_flags.append(
            f"Income mismatch: verified income is {abs(variance_pct):.1f}% lower than stated"
        )
    if detected_liabilities <= 0:
        anomaly_flags.append("Warning: zero recurring liabilities detected in document records")

    return ExtractedFinancialMetrics(
        verified_monthly_income=verified_income,
        detected_monthly_liabilities=detected_liabilities,
        verified_liquid_reserves=verified_reserves,
        verified_collateral_value=verified_collateral_value,
        pep_or_sanctions_hit=None,
        ubo_verified=None,
        fraud_metrics=MultimodalFraudMetrics(),
        income_variance_pct=variance_pct,
        anomaly_flags=anomaly_flags,
    )


def build_case_verified_metrics(
    snapshot: ConfirmedInputSnapshot,
    results: list[VerificationResult],
    required_types: tuple[VerificationType, ...],
) -> ExtractedFinancialMetrics:
    """Combine confirmed financial inputs with only the persisted, policy-cleared results."""
    by_type = {result.verification_type: result for result in results}
    kyc_result = by_type[VerificationType.KYC]
    fraud_result = by_type[VerificationType.FRAUD]
    non_ubo_entity = (
        VerificationType.UBO not in required_types
        and kyc_result.match_details.get("ubo_required") is False
    )
    fraud_score_value = fraud_result.normalization_metadata.get(
        "fraud_risk_score", fraud_result.match_details.get("fraud_risk_score")
    )
    fraud_score = (
        float(fraud_score_value)
        if isinstance(fraud_score_value, (int, float))
        and not isinstance(fraud_score_value, bool)
        and math.isfinite(float(fraud_score_value))
        and 0.0 <= float(fraud_score_value) <= 1.0
        else None
    )
    metrics = build_verified_metrics(
        stated_monthly_income=snapshot.application.stated_monthly_income,
        verified_income=snapshot.application.verified_monthly_income,
        detected_liabilities=(
            snapshot.application.detected_monthly_liabilities
            if snapshot.application.detected_monthly_liabilities is not None
            else snapshot.application.total_monthly_debt
        ),
        verified_reserves=(
            snapshot.application.verified_liquid_reserves
            if snapshot.application.verified_liquid_reserves is not None
            else snapshot.application.liquid_reserves
        ),
        verified_collateral_value=snapshot.application.verified_collateral_value,
        supplied_flags=snapshot.application.anomaly_flags,
    )
    return metrics.model_copy(
        update={
            "pep_or_sanctions_hit": False,
            "ubo_verified": non_ubo_entity or VerificationType.UBO in by_type,
            "fraud_metrics": MultimodalFraudMetrics(fraud_risk_score=fraud_score),
            "verification_complete": True,
        }
    )
