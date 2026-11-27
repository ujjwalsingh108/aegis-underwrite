from datetime import date
from decimal import Decimal

from src.engine.income_policy import (
    BankStatementMonth,
    BusinessIncomeEvidence,
    BusinessTaxYearEvidence,
    IncomeEvidenceReference,
    SalaryIncomeEvidence,
    SalaryMonthEvidence,
    VariableIncentiveMonth,
    evaluate_business_income,
    evaluate_salary_income,
)

AS_OF = date(2026, 11, 27)
SOURCE = IncomeEvidenceReference(document_id="document-1", page_number=1)
STATEMENTS = [
    BankStatementMonth(month=date(2026, month, 1), source=SOURCE) for month in range(5, 11)
]


def salary() -> SalaryIncomeEvidence:
    return SalaryIncomeEvidence(
        months=[
            SalaryMonthEvidence(
                month=date(2026, month, 1),
                payslip_net=Decimal("100000"),
                payslip_variable_net=Decimal("0"),
                payslip_source=SOURCE,
                bank_salary_credit=Decimal("100000"),
                bank_variable_net=Decimal("0"),
                bank_source=SOURCE,
                is_employer_transfer=True,
                unexplained_gap_over_30_days=False,
            )
            for month in (8, 9, 10)
        ],
        bank_statement_months=STATEMENTS,
    )


def business(earlier: str, latest: str) -> BusinessIncomeEvidence:
    return BusinessIncomeEvidence(
        years=[
            BusinessTaxYearEvidence(
                period_end=date(year, 3, 31),
                profit_after_tax=Decimal(amount),
                depreciation=Decimal("0"),
                itr_source=SOURCE,
                computation_source=SOURCE,
            )
            for year, amount in ((2025, earlier), (2026, latest))
        ],
        bank_statement_months=STATEMENTS,
        bank_reconciliation_confirmed=True,
        latest_returns_confirmed=True,
    )


def test_salary_variance_thresholds_use_payslip_average():
    evidence = salary()
    for month in evidence.months:
        month.bank_salary_credit = Decimal("90000")
    result = evaluate_salary_income(evidence, AS_OF)
    assert result.monthly_income == Decimal("90000.00")
    assert not result.requires_manual_review
    for month in evidence.months:
        month.bank_salary_credit = Decimal("75000")
    result = evaluate_salary_income(evidence, AS_OF)
    assert result.monthly_income == Decimal("75000.00")
    assert result.requires_manual_review
    for month in evidence.months:
        month.bank_salary_credit = Decimal("74999")
    assert evaluate_salary_income(evidence, AS_OF).blocked_reasons


def test_salary_missing_slip_uses_credit_and_short_statements_route_to_review():
    evidence = salary()
    evidence.bank_statement_months = STATEMENTS[-3:]
    evidence.months[0].payslip_net = None
    evidence.months[0].payslip_variable_net = None
    evidence.months[0].payslip_source = None
    result = evaluate_salary_income(evidence, AS_OF)
    assert result.monthly_income == Decimal("100000.00")
    assert len(result.warnings) == 2
    assert result.requires_manual_review
    evidence.months[1].payslip_net = None
    evidence.months[1].payslip_variable_net = None
    evidence.months[1].payslip_source = None
    assert evaluate_salary_income(evidence, AS_OF).monthly_income is None


def test_salary_excludes_variable_and_caps_consistent_variable_pay():
    evidence = salary()
    for month in evidence.months:
        month.payslip_variable_net = Decimal("20000")
        month.bank_variable_net = Decimal("20000")
    assert evaluate_salary_income(evidence, AS_OF).monthly_income == Decimal("80000.00")
    evidence.variable_incentives_monthly = [
        VariableIncentiveMonth(month=date(year, month, 1), net_amount=Decimal("20000"), source=SOURCE)
        for year, months in ((2024, range(11, 13)), (2025, range(1, 13)), (2026, range(1, 11)))
        for month in months
    ]
    evidence.variable_consistency_confirmed = True
    assert evaluate_salary_income(evidence, AS_OF).monthly_income == Decimal("90000.00")
    evidence.variable_consistency_confirmed = False
    assert evaluate_salary_income(evidence, AS_OF).monthly_income is None


def test_cash_credit_and_missing_months_block_salary_evaluation():
    evidence = salary()
    evidence.months[0].is_employer_transfer = False
    evidence.bank_statement_months = STATEMENTS[-2:]
    result = evaluate_salary_income(evidence, AS_OF)
    assert result.monthly_income is None
    assert len(result.blocked_reasons) >= 2


def test_business_decline_threshold_and_bank_reconciliation():
    assert evaluate_business_income(business("1200000", "960000"), AS_OF).monthly_income == (
        Decimal("90000.00")
    )
    evidence = business("1200000", "948000")
    assert evaluate_business_income(evidence, AS_OF).monthly_income == Decimal("79000.00")
    evidence.bank_reconciliation_confirmed = False
    assert evaluate_business_income(evidence, AS_OF).monthly_income is None


def test_salary_rejects_stale_period_and_unexplained_gap():
    evidence = salary()
    evidence.months[0].month = date(2026, 7, 1)
    evidence.months[1].unexplained_gap_over_30_days = True
    result = evaluate_salary_income(evidence, AS_OF)
    assert result.monthly_income is None
    assert len(result.blocked_reasons) >= 2
