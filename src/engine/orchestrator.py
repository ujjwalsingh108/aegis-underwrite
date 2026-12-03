"""
Underwriting service: reviewed case inputs flow through deterministic rules and an optional
LLM advisory. Evaluation is stored against the confirmed snapshot; a human finalizes it.
Legacy helper methods remain for internal compatibility but are not exposed as decision routes.
"""

import asyncio
import math
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from src.common.config import settings
from src.common.identity_schemas import (
    MakerCheckerAction,
    MakerCheckerRequest,
    MakerCheckerStatus,
    UserRole,
)
from src.common.logger import get_logger, request_id_ctx
from src.common.prompts import build_inference_prompt
from src.common.schemas import (
    ApplicantProfile,
    AuditTrailEntry,
    CaseEvaluation,
    ConfirmCaseRequest,
    ConfirmedInputSnapshot,
    DecisionRecord,
    EvidenceReconciliation,
    ExtractedFinancialMetrics,
    FinalizeCaseRequest,
    IncomeOverride,
    LLMAdvisoryStatus,
    UnderwriteRequest,
    UnderwritingDecision,
    UnderwritingMemo,
)
from src.engine.decision_store import (
    ApplicationCaseEvidenceError,
    ApplicationCaseStateError,
    DecisionRepository,
    FraudMatchNonOverridableError,
    MakerCheckerNotFoundError,
    MakerCheckerSeparationError,
    MakerCheckerStateError,
    SanctionsMatchNonOverridableError,
)
from src.engine.guardrails import ESCALATION_RULE, reconcile_with_advisory
from src.engine.income_policy import (
    BusinessIncomeEvidence,
    IncomeEvidenceReference,
    IncomePolicyResult,
    SalaryIncomeEvidence,
    evaluate_business_income,
    evaluate_salary_income,
)
from src.engine.pipeline import UnderwritingPipeline
from src.engine.verification import build_verified_metrics
from src.engine.verification_policy import VerificationPolicyService

logger = get_logger("orchestrator")
audit_logger = get_logger("audit")


class CaseAuthorizationError(Exception):
    """The reviewer is not permitted to perform the requested override."""


class IndependentVerificationUnavailableError(Exception):
    """No independent KYC, sanctions, and fraud verification integration is available."""


def income_evidence_references(
    evidence: SalaryIncomeEvidence | BusinessIncomeEvidence | None,
) -> list[IncomeEvidenceReference]:
    if evidence is None:
        return []
    references = [item.source for item in evidence.bank_statement_months]
    if isinstance(evidence, SalaryIncomeEvidence):
        for month in evidence.months:
            references.append(month.bank_source)
            if month.payslip_source is not None:
                references.append(month.payslip_source)
        references.extend(item.source for item in evidence.variable_incentives_monthly)
    else:
        for year in evidence.years:
            references.extend([year.itr_source, year.computation_source])
    return references


def income_evidence_claim_values(
    evidence: SalaryIncomeEvidence | BusinessIncomeEvidence | None,
) -> list[Decimal | None]:
    """Return submitted figure values aligned with the income evidence source references."""
    if evidence is None:
        return []
    claims: list[Decimal | None] = [None for _ in evidence.bank_statement_months]
    if isinstance(evidence, SalaryIncomeEvidence):
        for month in evidence.months:
            claims.append(month.bank_salary_credit)
            if month.payslip_source is not None:
                claims.append(month.payslip_net)
        claims.extend(item.net_amount for item in evidence.variable_incentives_monthly)
    else:
        for year in evidence.years:
            claims.extend((year.profit_after_tax, year.depreciation))
    return claims


def _default_llm() -> Any:
    from src.serving.vllm_engine import UnderwritingLLMEngine

    return UnderwritingLLMEngine()


def _parse_pdf(path: str) -> tuple[str, int]:
    from src.vision.parser import FinancialDocumentParser

    parser = FinancialDocumentParser()
    return parser.extract_text(path), len(parser.extract_tables(path))


class PipelineOrchestrator:
    def __init__(
        self,
        store: DecisionRepository,
        llm: Any | None = None,
        pipeline: UnderwritingPipeline | None = None,
        verification_policy: VerificationPolicyService | None = None,
        llm_enabled: bool | None = None,
    ):
        self.store = store
        self.pipeline = pipeline or UnderwritingPipeline()
        self.verification_policy = verification_policy or VerificationPolicyService()
        self.llm_enabled = settings.llm_review_enabled if llm_enabled is None else llm_enabled
        self._llm = llm

    @property
    def llm(self) -> Any:
        if self._llm is None:
            self._llm = _default_llm()
        return self._llm

    @staticmethod
    def _require_independent_verification() -> None:
        raise IndependentVerificationUnavailableError(
            "Independent KYC, sanctions, fraud, and UBO verification is not fully configured; "
            "evaluation and finalization are unavailable."
        )

    async def triage_screening(
        self, case_id: str, result_id: str, decision: str, rationale: str,
        reviewer_user_id: str, reviewer_role: UserRole, mfa_verified: bool,
        request_id: str | None,
    ) -> Any:
        result = await self.store.get_verification_result(case_id, result_id)
        if result is not None and (
            result.verification_type.value == "SANCTIONS" and result.status.value == "MATCH"
        ):
            raise SanctionsMatchNonOverridableError("A sanctions match cannot be overridden.")
        if result is not None and (
            result.verification_type.value == "UBO"
            and result.match_details.get("reason_code") == "UBO_SANCTIONS_MATCH"
        ):
            raise SanctionsMatchNonOverridableError("A UBO sanctions match cannot be cleared.")
        if result is not None and (
            result.verification_type.value == "FRAUD" and result.status.value == "FAILED"
        ):
            raise FraudMatchNonOverridableError("Confirmed fraud cannot be overridden.")
        return await self.store.triage_screening_result(
            case_id, result_id, decision, rationale, reviewer_user_id, reviewer_role,
            mfa_verified, request_id,
        )

    # ----------------------------------------------------------------------------------
    @staticmethod
    def build_metrics(request: UnderwriteRequest) -> ExtractedFinancialMetrics:
        return build_verified_metrics(
            stated_monthly_income=request.stated_monthly_income,
            verified_income=request.verified_monthly_income,
            detected_liabilities=(
                request.detected_monthly_liabilities
                if request.detected_monthly_liabilities is not None
                else request.total_monthly_debt
            ),
            verified_reserves=(
                request.verified_liquid_reserves
                if request.verified_liquid_reserves is not None
                else request.liquid_reserves
            ),
            verified_collateral_value=request.verified_collateral_value,
            supplied_flags=request.anomaly_flags,
        )

    async def _llm_advisory(
        self,
        profile: ApplicantProfile,
        metrics: ExtractedFinancialMetrics,
        document_excerpt: str | None,
        *,
        currency: str = "$",
    ) -> tuple[UnderwritingMemo | None, LLMAdvisoryStatus, str | None]:
        if not self.llm_enabled:
            return None, LLMAdvisoryStatus.DISABLED, "LLM advisory disabled by configuration."
        prompt = build_inference_prompt(profile, metrics, document_excerpt, currency=currency)
        try:
            raw = await asyncio.wait_for(
                self.llm.generate_memo.remote.aio(
                    prompt, correlation_id=request_id_ctx.get()
                ),
                timeout=settings.llm_timeout_seconds,
            )
            llm_memo = raw if isinstance(raw, UnderwritingMemo) else UnderwritingMemo.model_validate(raw)
            return llm_memo, LLMAdvisoryStatus.COMPLETED, None
        except Exception as exc:  # advisory must never take the decision path down
            logger.warning(
                "LLM advisory failed; deterministic decision stands",
                extra={"applicant_id": profile.applicant_id, "error_type": type(exc).__name__},
            )
            return None, LLMAdvisoryStatus.FAILED, f"LLM advisory unavailable ({type(exc).__name__})."

    async def confirm_case(
        self, case_id: str, request: ConfirmCaseRequest, *, confirmed_by: str, role: str,
        document_ids: list[str], reference_errors: list[str],
        evidence_reconciliation: list[EvidenceReconciliation] | None = None,
        income_override: IncomeOverride | None = None,
        approved_override_request_id: str | None = None,
    ) -> ConfirmedInputSnapshot:
        if role not in {"ADMIN", "UNDERWRITER", "SENIOR_UNDERWRITER"}:
            raise CaseAuthorizationError("A reviewer role is required.")
        if income_override is not None:
            if approved_override_request_id is None:
                raise CaseAuthorizationError("An approved maker-checker request is required.")
            approval = await self.store.get_maker_checker_request(approved_override_request_id)
            try:
                approved_income = (
                    Decimal(str(approval.payload["monthly_income"])) if approval else None
                )
            except (KeyError, InvalidOperation, ValueError):
                approved_income = None
            if (
                approval is None
                or approval.case_id != case_id
                or approval.action_type != MakerCheckerAction.INCOME_EVIDENCE_OVERRIDE
                or approval.status != MakerCheckerStatus.APPROVED
                or approval.maker_user_id != confirmed_by
                or approval.checker_user_id is None
                or approval.checker_user_id == approval.maker_user_id
                or approval.expires_at <= datetime.now(timezone.utc)
                or approved_income != income_override.monthly_income
                or approval.maker_reason != income_override.reason
            ):
                raise CaseAuthorizationError("Income override approval is invalid or expired.")
        elif approved_override_request_id is not None:
            raise CaseAuthorizationError("An override reference requires an income override.")
        evidence = request.income_evidence
        # Indian policy periods are calendar months in India, not UTC.
        as_of = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        try:
            if isinstance(evidence, SalaryIncomeEvidence):
                result = evaluate_salary_income(evidence, as_of)
            elif isinstance(evidence, BusinessIncomeEvidence):
                result = evaluate_business_income(evidence, as_of)
            else:
                result = IncomePolicyResult(
                    monthly_income=None, blocked_reasons=["Income evidence is missing."]
                )
        except (InvalidOperation, OverflowError) as exc:
            raise ApplicationCaseEvidenceError("Income evidence amounts are outside supported limits.") from exc
        if reference_errors:
            result.monthly_income = None
            result.blocked_reasons.extend(reference_errors)
        if result.blocked_reasons and income_override is None:
            raise ApplicationCaseEvidenceError("; ".join(result.blocked_reasons))
        if income_override is not None and not result.blocked_reasons:
            raise ApplicationCaseEvidenceError("An income override requires blocked evidence.")
        income = (
            income_override.monthly_income if income_override is not None else result.monthly_income
        )
        if income is None or not math.isfinite(float(income)):
            raise ApplicationCaseEvidenceError("Eligible monthly income is not finite.")
        application = UnderwriteRequest.model_validate(
            {**request.application.model_dump(), "verified_monthly_income": float(income)}
        )
        confirmed_role: Literal["ADMIN", "UNDERWRITER", "SENIOR_UNDERWRITER"]
        if role == "ADMIN":
            confirmed_role = "ADMIN"
        elif role == "SENIOR_UNDERWRITER":
            confirmed_role = "SENIOR_UNDERWRITER"
        else:
            confirmed_role = "UNDERWRITER"
        return await self.store.confirm_application_case(
            case_id, application, confirmed_by, request.currency,
            income_evidence=evidence, income_result=result, income_override=income_override,
            expected_document_ids=document_ids,
            confirmed_by_role=confirmed_role,
            approved_override_request_id=approved_override_request_id,
            evidence_reconciliation=evidence_reconciliation or [],
        )

    async def decide_maker_checker_request(
        self,
        request_id: str,
        checker_user_id: str,
        checker_role: UserRole,
        decision: MakerCheckerStatus,
        checker_reason: str,
        decided_at: datetime,
        mfa_verified: bool,
    ) -> MakerCheckerRequest:
        request = await self.store.get_maker_checker_request(request_id)
        if request is None:
            raise MakerCheckerNotFoundError(request_id)
        if request.maker_user_id == checker_user_id:
            raise MakerCheckerSeparationError("Maker and checker must be different users.")
        if (
            decision == MakerCheckerStatus.APPROVED
            and request.action_type == MakerCheckerAction.POLICY_EXCEPTION_OVERRIDE
            and await self.store.case_has_protected_rejection(request.case_id)
        ):
            raise MakerCheckerStateError("Fraud, sanctions, and PEP rejections cannot be overridden.")
        return await self.store.decide_maker_checker_request(
            request_id,
            checker_user_id,
            checker_role,
            decision,
            checker_reason,
            decided_at,
            mfa_verified,
        )

    async def evaluate_case(self, case_id: str, *, evaluated_by: str, role: str) -> CaseEvaluation:
        snapshot = await self.store.get_case_snapshot(case_id)
        if snapshot is None or snapshot.income_result is None:
            raise ApplicationCaseEvidenceError("A confirmed income-policy snapshot is required.")
        self._require_independent_verification()
        profile = snapshot.application.to_profile()
        metrics = self.build_metrics(snapshot.application)
        result = self.pipeline.evaluate(profile, metrics)
        llm_memo, status, detail = await self._llm_advisory(profile, metrics, None, currency="INR ")
        memo, advisory = reconcile_with_advisory(result.memo, llm_memo, status, detail)
        rule = ESCALATION_RULE if advisory.escalated else result.decision_rule
        reasons = list(result.decision_reasons)
        audit = list(memo.audit_trail)
        sources = sorted({
            f"{ref.document_id}#p{ref.page_number}"
            for ref in income_evidence_references(snapshot.income_evidence)
        })
        audit.append(AuditTrailEntry(
            step_name="income_evidence_confirmation",
            agent_role=snapshot.confirmed_by_role or "UNKNOWN",
            status="CONFIRMED",
            details=(
                f"Confirmed by {snapshot.confirmed_by}; policy income INR "
                f"{snapshot.application.verified_monthly_income:.2f}. "
                f"Warnings: {'; '.join(snapshot.income_result.warnings) or 'none'}. "
                f"Declared sources: {', '.join(sources) or 'none'}."
            ),
        ))
        if snapshot.income_override is not None:
            audit.append(AuditTrailEntry(
                step_name="income_evidence_override",
                agent_role="ADMIN",
                status="OVERRIDDEN",
                details=(
                    f"Admin {snapshot.confirmed_by}; monthly income INR "
                    f"{snapshot.income_override.monthly_income}; "
                    f"reason: {snapshot.income_override.reason}; "
                    f"blocked: {'; '.join(snapshot.income_result.blocked_reasons)}."
                ),
            ))
        needs_review = snapshot.income_override is not None or (
            snapshot.income_result.requires_manual_review
            and memo.decision in {UnderwritingDecision.APPROVE, UnderwritingDecision.CONDITIONAL_APPROVAL}
        )
        if needs_review and memo.decision != UnderwritingDecision.REJECT_FRAUD:
            memo = memo.model_copy(update={
                "decision": UnderwritingDecision.MANUAL_REVIEW, "approved_loan_amount": 0.0,
            })
            rule = "I1_INCOME_MANUAL_REVIEW"
            reasons.append("Income evidence requires manual review.")
        if memo.decision == UnderwritingDecision.MANUAL_REVIEW:
            memo = memo.model_copy(update={"approved_loan_amount": 0.0})
        if advisory.escalated:
            reasons.append("LLM advisory recommended a more conservative outcome; human review required.")
        audit.append(AuditTrailEntry(
            step_name="case_evaluation", agent_role=role, status="EVALUATED",
            details=f"Evaluation performed by {evaluated_by} using the confirmed case snapshot.",
        ))
        memo = memo.model_copy(update={"audit_trail": audit})
        record = DecisionRecord(
            decision_id=str(uuid.uuid4()), request_id=request_id_ctx.get(),
            decided_at=datetime.now(timezone.utc), decided_by=evaluated_by, decided_by_role=role,
            decision_rule=rule, decision_reasons=reasons, memo=memo, llm_advisory=advisory,
        )
        evaluation = CaseEvaluation(
            evaluation_id=str(uuid.uuid4()), snapshot_id=snapshot.snapshot_id, record=record,
        )
        await self.store.save_case_evaluation(case_id, evaluation)
        return evaluation

    async def finalize_case(
        self, case_id: str, request: FinalizeCaseRequest, *, reviewed_by: str, role: str,
    ) -> DecisionRecord:
        self._require_independent_verification()
        evaluation = await self.store.get_case_evaluation(case_id)
        snapshot = await self.store.get_case_snapshot(case_id)
        if evaluation is None or snapshot is None or evaluation.snapshot_id != snapshot.snapshot_id:
            raise ApplicationCaseStateError("An active case evaluation is required.")
        record = evaluation.record
        original = record.memo.decision
        target = request.decision or original
        changed = target != original
        if target == UnderwritingDecision.MANUAL_REVIEW:
            raise ApplicationCaseStateError("Manual review must be resolved before finalization.")
        if changed:
            if role != "ADMIN":
                raise CaseAuthorizationError("Only an ADMIN may override a decision.")
            trusted_results = await self.store.list_latest_verification_results(case_id)
            if (
                original == UnderwritingDecision.REJECT_FRAUD
                or self.verification_policy.is_protected_rejection(trusted_results)
            ):
                raise ApplicationCaseEvidenceError("Fraud or sanctions rejections cannot be overridden.")
            if target not in {
                UnderwritingDecision.CONDITIONAL_APPROVAL,
                UnderwritingDecision.REJECT_CREDIT,
            }:
                raise ApplicationCaseEvidenceError("This override outcome is not permitted.")
            if not request.reason or not request.reason.strip():
                raise ApplicationCaseEvidenceError("A written decision override reason is required.")
            if target == UnderwritingDecision.CONDITIONAL_APPROVAL:
                if (
                    request.approved_loan_amount is None
                    or request.approved_loan_amount > snapshot.application.requested_loan_amount
                ):
                    raise ApplicationCaseEvidenceError("Provide an approved amount within the request.")
                amount = request.approved_loan_amount
            else:
                if request.approved_loan_amount is not None:
                    raise ApplicationCaseEvidenceError("Only conditional approval accepts an amount.")
                amount = 0.0
            audit = [*record.memo.audit_trail, AuditTrailEntry(
                step_name="reviewer_decision_override", agent_role="ADMIN", status="OVERRIDDEN",
                details=f"Admin {reviewed_by} changed {original.value} to {target.value}: {request.reason}",
            )]
            memo = UnderwritingMemo.model_validate({
                **record.memo.model_dump(), "decision": target,
                "approved_loan_amount": amount, "audit_trail": audit,
            })
            record = record.model_copy(update={
                "memo": memo, "decision_rule": "H1_ADMIN_REVIEW_OVERRIDE",
                "decision_reasons": [*record.decision_reasons, f"Admin review: {request.reason}"],
            })
        elif request.reason is not None or request.approved_loan_amount is not None:
            raise ApplicationCaseEvidenceError("A reason or amount requires a changed decision.")
        record = record.model_copy(update={
            "memo": record.memo.model_copy(update={"audit_trail": [
                *record.memo.audit_trail,
                AuditTrailEntry(
                    step_name="human_review_finalization", agent_role=role, status="FINALIZED",
                    details=f"Reviewed and finalized by {reviewed_by} as {record.memo.decision.value}.",
                ),
            ]}),
        })
        record = record.model_copy(update={
            "decided_by": reviewed_by, "decided_by_role": role, "decided_at": datetime.now(timezone.utc),
            "request_id": request_id_ctx.get(),
        })
        await self.store.finalize_application_case(
            case_id, record, expected_evaluation_id=evaluation.evaluation_id
        )
        audit_logger.info("case_finalized", extra={
            "case_id": case_id, "decision_id": record.decision_id,
            "decision": record.memo.decision.value, "reviewed_by": reviewed_by,
        })
        return record

    async def underwrite(
        self,
        request: UnderwriteRequest,
        *,
        decided_by: str,
        decided_by_role: str,
        document_excerpt: str | None = None,
        source_document: str | None = None,
        source_document_id: str | None = None,
        allow_other_uploader: bool = False,
    ) -> DecisionRecord:
        profile = request.to_profile()
        metrics = self.build_metrics(request)

        result = self.pipeline.evaluate(profile, metrics)
        llm_memo, status, detail = await self._llm_advisory(profile, metrics, document_excerpt)
        final_memo, advisory = reconcile_with_advisory(result.memo, llm_memo, status, detail)
        if source_document_id is not None:
            final_memo.audit_trail.append(
                AuditTrailEntry(
                    step_name="document_figure_confirmation",
                    agent_role=decided_by_role,
                    status="CONFIRMED",
                    details=(
                        "Underwriter-confirmed application values were used; vision-extracted "
                        "candidates were not applied automatically."
                    ),
                )
            )

        decision_rule = ESCALATION_RULE if advisory.escalated else result.decision_rule
        reasons = list(result.decision_reasons)
        if advisory.escalated:
            reasons.append(
                f"LLM advisory recommended {advisory.suggested_decision.value}; "  # type: ignore[union-attr]
                "a human underwriter must review."
            )

        record = DecisionRecord(
            decision_id=str(uuid.uuid4()),
            request_id=request_id_ctx.get(),
            decided_at=datetime.now(timezone.utc),
            decided_by=decided_by,
            decided_by_role=decided_by_role,
            decision_rule=decision_rule,
            decision_reasons=reasons,
            memo=final_memo,
            llm_advisory=advisory,
            source_document=source_document,
            source_document_id=source_document_id,
        )
        if source_document_id is None:
            await self.store.save(record)
        else:
            await self.store.save_confirmed_document_decision(
                record,
                source_document_id,
                decided_by,
                allow_other_uploader=allow_other_uploader,
            )

        audit_logger.info(
            "underwriting_decision",
            extra={
                "event": "underwriting_decision",
                "decision_id": record.decision_id,
                "applicant_id": final_memo.application_id,
                "decision": final_memo.decision.value,
                "decision_rule": decision_rule,
                "breached_policies": final_memo.breached_policies,
                "fraud_probability": final_memo.overall_fraud_probability,
                "dti": final_memo.calculated_dti,
                "dscr": final_memo.calculated_dscr,
                "ltv": final_memo.calculated_ltv,
                "approved_loan_amount": final_memo.approved_loan_amount,
                "llm_advisory": advisory.status.value,
                "llm_escalated": advisory.escalated,
                "decided_by": decided_by,
                "decided_at": record.decided_at.isoformat(),
            },
        )
        return record

    async def process_application(
        self,
        request: UnderwriteRequest,
        file_bytes: bytes,
        filename: str,
        *,
        decided_by: str,
        decided_by_role: str,
    ) -> DecisionRecord:
        """Legacy PDF route: underwrites supplied figures and sends extracted text to the advisor.

        For evidence-backed figure candidates and explicit confirmation, use the separate
        document-extraction and confirmation endpoints.
        """
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            tmp.write(file_bytes)
            temp_path = tmp.name
        try:
            raw_text, table_count = await asyncio.to_thread(_parse_pdf, temp_path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

        logger.info(
            "document_parsed",
            extra={"doc_name": filename, "chars": len(raw_text), "tables": table_count},
        )
        return await self.underwrite(
            request,
            decided_by=decided_by,
            decided_by_role=decided_by_role,
            document_excerpt=raw_text or None,
            source_document=filename,
        )
