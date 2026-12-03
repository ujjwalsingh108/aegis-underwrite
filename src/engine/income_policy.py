"""Income policy calculations for reviewed evidence.

Callers must authenticate reviewers and validate document references before use. This module
does not verify documents, apply overrides, or persist an underwriting decision.
"""

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

SALARY_MONTH_COUNT = 3
MIN_BANK_HISTORY_MONTHS = 3
MAX_BANK_HISTORY_MONTHS = 6
MAX_MISSING_PAYSLIPS = 1
VARIABLE_INCOME_HISTORY_MONTHS = 24
BUSINESS_TAX_YEAR_COUNT = 2
SALARY_BANK_VARIANCE_REJECT = Decimal("0.25")
SALARY_BANK_VARIANCE_REVIEW = Decimal("0.10")
BUSINESS_INCOME_DECLINE_THRESHOLD = Decimal("0.8")


class IncomeEvidenceReference(BaseModel):
    document_id: str = Field(..., min_length=1)
    page_number: int = Field(..., ge=1)
    table_index: int | None = Field(default=None, ge=0)
    cell_ref: str | None = Field(default=None, max_length=64)
    correction_id: str | None = Field(default=None, max_length=64)


class SalaryMonthEvidence(BaseModel):
    month: date
    payslip_net: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    payslip_variable_net: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    payslip_source: IncomeEvidenceReference | None = None
    bank_salary_credit: Decimal = Field(..., ge=0, allow_inf_nan=False)
    bank_variable_net: Decimal = Field(..., ge=0, allow_inf_nan=False)
    bank_source: IncomeEvidenceReference
    is_employer_transfer: bool
    unexplained_gap_over_30_days: bool


class BankStatementMonth(BaseModel):
    month: date
    source: IncomeEvidenceReference


class VariableIncentiveMonth(BaseModel):
    month: date
    net_amount: Decimal = Field(..., ge=0, allow_inf_nan=False)
    source: IncomeEvidenceReference


class SalaryIncomeEvidence(BaseModel):
    months: list[SalaryMonthEvidence] = Field(
        ..., min_length=SALARY_MONTH_COUNT, max_length=SALARY_MONTH_COUNT
    )
    bank_statement_months: list[BankStatementMonth] = Field(
        ..., min_length=1, max_length=MAX_BANK_HISTORY_MONTHS
    )
    variable_incentives_monthly: list[VariableIncentiveMonth] = Field(
        default_factory=list, max_length=VARIABLE_INCOME_HISTORY_MONTHS
    )
    variable_consistency_confirmed: bool = False


class BusinessTaxYearEvidence(BaseModel):
    period_end: date
    profit_after_tax: Decimal = Field(..., allow_inf_nan=False)
    depreciation: Decimal = Field(..., ge=0, allow_inf_nan=False)
    itr_source: IncomeEvidenceReference
    computation_source: IncomeEvidenceReference


class BusinessIncomeEvidence(BaseModel):
    years: list[BusinessTaxYearEvidence] = Field(
        ..., min_length=BUSINESS_TAX_YEAR_COUNT, max_length=BUSINESS_TAX_YEAR_COUNT
    )
    bank_statement_months: list[BankStatementMonth] = Field(
        ..., min_length=1, max_length=MAX_BANK_HISTORY_MONTHS
    )
    bank_reconciliation_confirmed: bool
    latest_returns_confirmed: bool


class IncomePolicyResult(BaseModel):
    monthly_income: Decimal | None
    blocked_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    requires_manual_review: bool = False


def _month_start(day: date) -> date:
    return day.replace(day=1)


def _previous_month(day: date) -> date:
    if day.month == 1:
        return date(day.year - 1, 12, 1)
    return date(day.year, day.month - 1, 1)


def _latest_months(as_of: date, count: int) -> set[date]:
    result: set[date] = set()
    month = _month_start(as_of)
    for _ in range(count):
        month = _previous_month(month)
        result.add(month)
    return result


def _statement_checks(
    months: list[BankStatementMonth], as_of: date
) -> tuple[list[str], list[str]]:
    blocked: list[str] = []
    warnings: list[str] = []
    normalized = {_month_start(item.month) for item in months}
    if (
        len(normalized) != len(months)
        or not normalized <= _latest_months(as_of, MAX_BANK_HISTORY_MONTHS)
    ):
        blocked.append("Bank statements must identify distinct months within the latest six months.")
    if len(normalized) < MIN_BANK_HISTORY_MONTHS:
        blocked.append("At least three months of bank statements are required.")
    elif len(normalized) < MAX_BANK_HISTORY_MONTHS:
        warnings.append("Only three to five months of bank statements were provided.")
    return blocked, warnings


def evaluate_salary_income(evidence: SalaryIncomeEvidence, as_of: date) -> IncomePolicyResult:
    """Evaluate the latest three completed calendar months of reviewed salary evidence."""
    blocked, warnings = _statement_checks(evidence.bank_statement_months, as_of)
    expected = _latest_months(as_of, SALARY_MONTH_COUNT)
    months = {_month_start(item.month) for item in evidence.months}
    if len(months) != 3 or months != expected:
        blocked.append("Salary evidence must cover the latest three completed calendar months.")
    if not expected <= {_month_start(item.month) for item in evidence.bank_statement_months}:
        blocked.append("Bank statements must cover each salary comparison month.")

    missing = sum(item.payslip_net is None for item in evidence.months)
    if missing > MAX_MISSING_PAYSLIPS:
        blocked.append("At least two of the three monthly payslips are required.")
    elif missing == 1:
        warnings.append("One missing payslip was replaced by the corresponding bank salary credit.")
    for item in evidence.months:
        if item.payslip_net is not None:
            if item.payslip_source is None or item.payslip_variable_net is None:
                blocked.append("Each payslip requires a source and its net variable-pay amount.")
            elif item.payslip_variable_net > item.payslip_net:
                blocked.append("Variable pay cannot exceed the payslip net amount.")
        elif item.payslip_source is not None or item.payslip_variable_net is not None:
            blocked.append("Missing payslips cannot have a payslip source or variable amount.")
        if item.bank_variable_net > item.bank_salary_credit:
            blocked.append("Variable pay cannot exceed the bank salary credit.")
        if not item.is_employer_transfer:
            blocked.append("Salary credits must be verified employer transfers, not cash.")
        if item.unexplained_gap_over_30_days:
            blocked.append("An unexplained salary gap over 30 days requires resolution.")

    include_variable = bool(evidence.variable_incentives_monthly)
    if include_variable and (
        len(evidence.variable_incentives_monthly) != VARIABLE_INCOME_HISTORY_MONTHS
        or not evidence.variable_consistency_confirmed
        or {_month_start(item.month) for item in evidence.variable_incentives_monthly}
        != _latest_months(as_of, VARIABLE_INCOME_HISTORY_MONTHS)
    ):
        blocked.append("Included variable incentives require the latest 24 reviewed months.")

    if blocked:
        return IncomePolicyResult(monthly_income=None, blocked_reasons=blocked, warnings=warnings)

    payslip_amounts = [
        item.payslip_net if item.payslip_net is not None else item.bank_salary_credit
        for item in evidence.months
    ]
    variable_amounts = [
        item.payslip_variable_net if item.payslip_net is not None else item.bank_variable_net
        for item in evidence.months
    ]
    payslip_average = sum(payslip_amounts, Decimal(0)) / Decimal(SALARY_MONTH_COUNT)
    bank_average = (
        sum((item.bank_salary_credit for item in evidence.months), Decimal(0))
        / Decimal(SALARY_MONTH_COUNT)
    )
    if payslip_average <= 0 or bank_average <= 0:
        return IncomePolicyResult(
            monthly_income=None,
            blocked_reasons=["Verified monthly income must be greater than zero."],
            warnings=warnings,
        )
    variance = abs(payslip_average - bank_average) / payslip_average
    if variance > SALARY_BANK_VARIANCE_REJECT:
        return IncomePolicyResult(
            monthly_income=None,
            blocked_reasons=["Salary and bank-credit averages differ by more than 25%."],
            warnings=warnings,
        )
    if variance > SALARY_BANK_VARIANCE_REVIEW:
        warnings.append("Salary and bank-credit averages differ by more than 10%.")

    variable_total = sum((value for value in variable_amounts if value is not None), Decimal(0))
    eligible_salary = payslip_average - variable_total / Decimal(SALARY_MONTH_COUNT)
    if include_variable:
        eligible_salary += sum(
            (item.net_amount for item in evidence.variable_incentives_monthly), Decimal(0)
        ) / Decimal(VARIABLE_INCOME_HISTORY_MONTHS * 2)
    monthly = min(eligible_salary, bank_average).quantize(Decimal("0.01"))
    if monthly <= 0:
        return IncomePolicyResult(
            monthly_income=None,
            blocked_reasons=["Verified monthly income must be greater than zero."],
            warnings=warnings,
        )
    return IncomePolicyResult(
        monthly_income=monthly,
        warnings=warnings,
        requires_manual_review=(
            variance > SALARY_BANK_VARIANCE_REVIEW
            or len(evidence.bank_statement_months) < MAX_BANK_HISTORY_MONTHS
        ),
    )


def evaluate_business_income(evidence: BusinessIncomeEvidence, as_of: date) -> IncomePolicyResult:
    """Evaluate reviewed PAT and depreciation and a separately confirmed bank reconciliation."""
    blocked, warnings = _statement_checks(evidence.bank_statement_months, as_of)
    years = sorted(evidence.years, key=lambda item: item.period_end)
    earlier_end, latest_end = years[0].period_end, years[1].period_end
    if (
        latest_end.year != earlier_end.year + 1
        or (latest_end.month, latest_end.day) != (earlier_end.month, earlier_end.day)
        or latest_end >= as_of
    ):
        blocked.append("Two consecutive completed ITR years are required.")
    if not evidence.latest_returns_confirmed:
        blocked.append("An underwriter must confirm that these are the latest filed returns.")
    if not evidence.bank_reconciliation_confirmed:
        blocked.append("An underwriter must confirm reconciliation with business bank statements.")
    if blocked:
        return IncomePolicyResult(monthly_income=None, blocked_reasons=blocked, warnings=warnings)

    earlier = years[0].profit_after_tax + years[0].depreciation
    latest = years[1].profit_after_tax + years[1].depreciation
    annual = latest if earlier > 0 and latest < earlier * BUSINESS_INCOME_DECLINE_THRESHOLD else (
        earlier + latest
    ) / Decimal(2)
    monthly = (annual / Decimal(12)).quantize(Decimal("0.01"))
    if monthly <= 0:
        return IncomePolicyResult(
            monthly_income=None,
            blocked_reasons=["Verified monthly income must be greater than zero."],
            warnings=warnings,
        )
    return IncomePolicyResult(
        monthly_income=monthly,
        warnings=warnings,
        requires_manual_review=len(evidence.bank_statement_months) < MAX_BANK_HISTORY_MONTHS,
    )
