"""
Verification aggregation: combines reviewer-confirmed financial inputs while keeping
independently verified compliance and fraud outcomes unknown until supplied by trusted services.

Moved out of ``src/vision/parser.py`` so the JSON API does not depend on PDF libraries and so
income-variance maths lives in exactly one place.
"""

from src.common.config import settings
from src.common.schemas import ExtractedFinancialMetrics, MultimodalFraudMetrics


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
