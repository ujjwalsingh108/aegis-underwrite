"""
Deterministic guardrails between the rules engine and the LLM advisory.

Policy:
* The deterministic rules engine is the decision of record.
* The LLM may only make an outcome MORE conservative, and only by routing it to MANUAL_REVIEW.
  It can never approve, relax, or auto-reject (an LLM-only adverse action would have no
  explainable, rule-based reason, which is unacceptable for adverse-action notices).
* Because the LLM cannot relax a decision, prompt injection through documents or anomaly
  flags cannot produce an approval.
* Escalation needs a material disagreement: either the LLM is at least two steps more
  conservative on DECISION_SEVERITY (e.g. APPROVE -> MANUAL_REVIEW or a rejection), or it is one
  step more conservative AND names at least one concrete risk factor the rules engine did not
  already report. A bare one-step suggestion (APPROVE -> CONDITIONAL_APPROVAL with no reasons) is
  recorded in the advisory and audit trail but does not change the decision; otherwise almost
  every clean application would be routed to manual review.
"""

from src.common.schemas import (
    DECISION_SEVERITY,
    AuditTrailEntry,
    LLMAdvisory,
    LLMAdvisoryStatus,
    UnderwritingDecision,
    UnderwritingMemo,
)

ESCALATION_RULE = "G1_LLM_ADVISORY_ESCALATION"

_ESCALATABLE = {UnderwritingDecision.APPROVE, UnderwritingDecision.CONDITIONAL_APPROVAL}

# A disagreement this many severity steps (or more) escalates even without stated risk factors.
_UNCONDITIONAL_ESCALATION_STEPS = 2


def reconcile_with_advisory(
    memo: UnderwritingMemo,
    llm_memo: UnderwritingMemo | None,
    advisory_status: LLMAdvisoryStatus,
    failure_detail: str | None = None,
) -> tuple[UnderwritingMemo, LLMAdvisory]:
    """Returns the final memo and a description of what the advisory contributed."""
    audit = list(memo.audit_trail)

    if llm_memo is None:
        unavailable_escalated = (
            advisory_status == LLMAdvisoryStatus.FAILED and memo.decision in _ESCALATABLE
        )
        decision = (
            UnderwritingDecision.MANUAL_REVIEW
            if unavailable_escalated
            else memo.decision
        )
        risk_factors = list(memo.risk_factors)
        if unavailable_escalated:
            risk_factors.append(
                "LLM advisory unavailable; positive deterministic outcome requires human review."
            )
        audit.append(
            AuditTrailEntry(
                step_name="LLMAdvisoryReview",
                agent_role="vLLM_LoRA_Advisor",
                status="UNAVAILABLE_ESCALATED" if unavailable_escalated else advisory_status.value,
                details=(
                    "LLM advisory unavailable; positive deterministic outcome routed to MANUAL_REVIEW."
                    if unavailable_escalated
                    else failure_detail or "LLM advisory not requested."
                ),
            )
        )
        return (
            memo.model_copy(update={
                "decision": decision,
                "approved_loan_amount": 0.0 if unavailable_escalated else memo.approved_loan_amount,
                "risk_factors": risk_factors,
                "audit_trail": audit,
            }),
            LLMAdvisory(
                status=advisory_status,
                detail=(
                    "Advisory unavailable; deterministic positive outcome escalated to human review."
                    if unavailable_escalated
                    else failure_detail
                ),
                escalated=unavailable_escalated,
            ),
        )

    steps = DECISION_SEVERITY[llm_memo.decision] - DECISION_SEVERITY[memo.decision]
    existing = {f.strip().casefold() for f in memo.risk_factors}
    new_factors: list[str] = []
    for factor in llm_memo.risk_factors:
        text = factor.strip() if factor else ""
        if text and text.casefold() not in existing and text not in new_factors:
            new_factors.append(text)

    material = steps >= _UNCONDITIONAL_ESCALATION_STEPS or (steps == 1 and bool(new_factors))
    escalate = material and memo.decision in _ESCALATABLE

    update: dict = {}
    if escalate:
        reason = (
            f"LLM advisory recommended {llm_memo.decision.value}"
            + (f" citing: {'; '.join(new_factors[:3])}" if new_factors else "")
            + "; routed to human review."
        )
        update["decision"] = UnderwritingDecision.MANUAL_REVIEW
        update["risk_factors"] = [*memo.risk_factors, reason[:500]]

    if escalate:
        status, outcome = "ESCALATED", "Escalated to MANUAL_REVIEW."
    elif steps > 0 and memo.decision in _ESCALATABLE:
        status = "DISAGREED_NOT_ESCALATED"
        outcome = ("One-step disagreement without new risk factors; "
                   "recorded only, deterministic decision stands.")
    else:
        status, outcome = "CONCURRED_OR_IGNORED", "Deterministic decision stands."
    audit.append(
        AuditTrailEntry(
            step_name="LLMAdvisoryReview",
            agent_role="vLLM_LoRA_Advisor",
            status=status,
            details=f"Deterministic={memo.decision.value}, LLM={llm_memo.decision.value}. {outcome}",
        )
    )
    update["audit_trail"] = audit

    return (
        memo.model_copy(update=update),
        LLMAdvisory(
            status=LLMAdvisoryStatus.COMPLETED,
            suggested_decision=llm_memo.decision,
            risk_factors=new_factors[:20],
            escalated=escalate,
        ),
    )
