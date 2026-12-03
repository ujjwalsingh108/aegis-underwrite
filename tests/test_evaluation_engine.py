from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient

from src.api.auth import AuthenticatedUser, get_current_user
from src.api.main import app, get_document_storage, get_orchestrator, get_store
from src.common.identity_schemas import SecurityAuditEvent
from src.common.schemas import (
    ApplicationCase,
    ApplicationCaseState,
    ConfirmedInputSnapshot,
    FinalizeCaseRequest,
    IncomeOverride,
    IncomePolicyResult,
    UnderwriteRequest,
)
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.decision_store import EvaluationIdempotencyConflictError
from src.engine.orchestrator import (
    FinalizationUnavailableError,
    PipelineOrchestrator,
    VerificationIncompleteError,
    VerificationProviderUnavailableError,
)
from src.engine.pipeline import UnderwritingPipeline

NOW = datetime.now(timezone.utc)


def _case_and_snapshot() -> tuple[ApplicationCase, ConfirmedInputSnapshot]:
    application = UnderwriteRequest(
        applicant_id="APP-1",
        requested_loan_amount=100_000,
        stated_monthly_income=20_000,
        verified_monthly_income=20_000,
        total_monthly_debt=1_000,
        liquid_reserves=30_000,
        verified_liquid_reserves=30_000,
    )
    override = IncomeOverride(
        monthly_income=Decimal("20000"), reason="Approved independent income evidence"
    )
    case = ApplicationCase(
        case_id="case-1",
        applicant_id="APP-1",
        created_by="reviewer-1",
        created_at=NOW,
        updated_at=NOW,
        state=ApplicationCaseState.CONFIRMED,
        active_snapshot_id="snapshot-1",
        decoded_entity_type="INDIVIDUAL",
        ubo_required=False,
    )
    snapshot = ConfirmedInputSnapshot(
        snapshot_id="snapshot-1",
        case_id=case.case_id,
        currency="INR",
        application=application,
        document_ids=[],
        confirmed_by="reviewer-1",
        confirmed_by_role="UNDERWRITER",
        confirmed_at=NOW,
        expires_at=NOW + timedelta(days=90),
        income_result=IncomePolicyResult(monthly_income=Decimal("20000")),
        income_override=override,
    )
    return case, snapshot


def _result(
    verification_type: VerificationType,
    status: VerificationStatus,
    *,
    details: dict | None = None,
) -> VerificationResult:
    return VerificationResult(
        case_id="case-1",
        verification_request_id=f"request-{verification_type.value}",
        verification_type=verification_type,
        provider_id=f"{verification_type.value.lower()}-provider",
        adapter_version="1",
        status=status,
        checked_at=NOW - timedelta(minutes=5),
        expires_at=NOW + timedelta(hours=1),
        review_status=VerificationReviewStatus.NOT_REQUIRED,
        source_trust_level=SourceTrustLevel.SERVER_NORMALIZED,
        match_details=details or {},
        normalization_metadata=(
            {"fraud_risk_score": 0.02}
            if verification_type == VerificationType.FRAUD
            else {}
        ),
    )


def _passing_results() -> list[VerificationResult]:
    return [
        _result(
            VerificationType.KYC,
            VerificationStatus.VERIFIED,
            details={"decoded_entity_type": "INDIVIDUAL", "ubo_required": False},
        ),
        _result(VerificationType.SANCTIONS, VerificationStatus.CLEAR),
        _result(VerificationType.PEP, VerificationStatus.CLEAR),
        _result(VerificationType.FRAUD, VerificationStatus.VERIFIED),
    ]


class _EvaluationStore:
    backend = "memory"

    def __init__(self, *, results: list[VerificationResult] | None = None):
        self.case, self.snapshot = _case_and_snapshot()
        self.results = results if results is not None else _passing_results()
        self.evaluations = {}
        self.audit_events: list[SecurityAuditEvent] = []
        self.documents = []
        self.protected_rejection = False

    async def get_application_case(self, case_id: str):
        return self.case if case_id == self.case.case_id else None

    async def get_case_snapshot(self, case_id: str):
        return self.snapshot if case_id == self.case.case_id else None

    async def list_latest_verification_results(self, case_id: str):
        return self.results

    async def case_has_protected_rejection(self, case_id: str):
        return self.protected_rejection

    async def list_case_documents(self, case_id: str):
        return self.documents

    async def get_case_evaluation_by_idempotency_key(self, case_id: str, key: str):
        return self.evaluations.get(key)

    async def get_case_evaluation(self, case_id: str):
        return next(iter(self.evaluations.values()), None)

    async def save_case_evaluation(self, case_id: str, evaluation, event):
        if evaluation.idempotency_key in self.evaluations:
            return self.evaluations[evaluation.idempotency_key]
        self.evaluations[evaluation.idempotency_key] = evaluation
        self.case.state = ApplicationCaseState.EVALUATED
        self.audit_events.append(event)
        return evaluation

    async def append_security_audit_event(self, event):
        self.audit_events.append(event)


class _CountingPipeline(UnderwritingPipeline):
    def __init__(self):
        self.calls = 0

    def evaluate(self, profile, metrics):
        self.calls += 1
        return super().evaluate(profile, metrics)


@pytest.mark.asyncio
async def test_verified_case_evaluation_is_versioned_audited_and_idempotent():
    store = _EvaluationStore()
    pipeline = _CountingPipeline()
    orchestrator = PipelineOrchestrator(store, pipeline=pipeline, llm_enabled=False)
    result = await orchestrator.evaluate_case(
        "case-1",
        evaluated_by="reviewer-1",
        role="UNDERWRITER",
        mfa_verified=True,
        idempotency_key="evaluate-1",
    )
    replay = await orchestrator.evaluate_case(
        "case-1",
        evaluated_by="reviewer-1",
        role="UNDERWRITER",
        mfa_verified=True,
        idempotency_key="evaluate-1",
    )

    assert replay == result
    assert pipeline.calls == 1
    assert len(store.audit_events) == 1
    assert result.provenance is not None
    assert result.provenance.policy_version.startswith("in-retail-credit-")
    assert len(result.provenance.rules_hash) == 64
    assert set(result.provenance.verification_results) == {
        "KYC", "SANCTIONS", "PEP", "FRAUD"
    }


@pytest.mark.asyncio
async def test_verification_gates_return_reasoned_conflicts_and_provider_outages():
    case_store = _EvaluationStore(results=_passing_results()[1:])
    orchestrator = PipelineOrchestrator(case_store, llm_enabled=False)
    with pytest.raises(VerificationIncompleteError) as missing:
        await orchestrator.evaluate_case(
            "case-1", evaluated_by="reviewer-1", role="UNDERWRITER", mfa_verified=True
        )
    assert "MISSING_KYC" in missing.value.reason_codes
    assert "MISSING_UBO" in missing.value.reason_codes

    unavailable_results = _passing_results()
    unavailable_results[0] = _result(VerificationType.KYC, VerificationStatus.ERROR)
    outage_store = _EvaluationStore(results=unavailable_results)
    orchestrator = PipelineOrchestrator(outage_store, llm_enabled=False)
    with pytest.raises(VerificationProviderUnavailableError) as unavailable:
        await orchestrator.evaluate_case(
            "case-1", evaluated_by="reviewer-1", role="UNDERWRITER", mfa_verified=True
        )
    assert "UNAVAILABLE_KYC" in unavailable.value.reason_codes


@pytest.mark.asyncio
async def test_reused_idempotency_key_for_new_snapshot_conflicts_and_finalization_stays_blocked():
    store = _EvaluationStore()
    orchestrator = PipelineOrchestrator(store, llm_enabled=False)
    await orchestrator.evaluate_case(
        "case-1",
        evaluated_by="reviewer-1",
        role="UNDERWRITER",
        mfa_verified=True,
        idempotency_key="evaluate-1",
    )

    case, snapshot = _case_and_snapshot()
    case.active_snapshot_id = "snapshot-2"
    case.state = ApplicationCaseState.CONFIRMED
    store.case = case
    store.snapshot = snapshot.model_copy(update={
        "snapshot_id": "snapshot-2",
        "confirmed_at": NOW + timedelta(seconds=1),
        "expires_at": NOW + timedelta(seconds=1, days=90),
    })
    with pytest.raises(EvaluationIdempotencyConflictError):
        await orchestrator.evaluate_case(
            "case-1",
            evaluated_by="reviewer-1",
            role="UNDERWRITER",
            mfa_verified=True,
            idempotency_key="evaluate-1",
        )

    with pytest.raises(FinalizationUnavailableError):
        await orchestrator.finalize_case(
            "case-1", FinalizeCaseRequest(), reviewed_by="reviewer-1", role="UNDERWRITER"
        )


@pytest.mark.asyncio
async def test_document_integrity_callback_is_mandatory_for_linked_snapshot_documents():
    store = _EvaluationStore()
    document = type("Document", (), {
        "document_id": "document-1",
        "scan_status": "CLEAN",
        "expires_at": NOW + timedelta(days=1),
        "sha256_checksum": "a" * 64,
    })()
    store.documents = [type("CaseDocument", (), {"document": document})()]
    store.snapshot = store.snapshot.model_copy(update={"document_ids": ["document-1"]})
    orchestrator = PipelineOrchestrator(store, llm_enabled=False)

    with pytest.raises(VerificationIncompleteError) as missing_validator:
        await orchestrator.evaluate_case(
            "case-1", evaluated_by="reviewer-1", role="UNDERWRITER", mfa_verified=True
        )
    assert "DOCUMENT_CONTENT_VALIDATOR_REQUIRED" in missing_validator.value.reason_codes

    verified = []

    async def validate(document_metadata):
        verified.append(document_metadata.document_id)

    await orchestrator.evaluate_case(
        "case-1",
        evaluated_by="reviewer-1",
        role="UNDERWRITER",
        mfa_verified=True,
        document_integrity_validator=validate,
    )
    assert verified == ["document-1"]


@pytest.mark.asyncio
async def test_evaluate_api_requires_mfa_gates_checks_and_replays_idempotently():
    store = _EvaluationStore(results=_passing_results()[1:])
    orchestrator = PipelineOrchestrator(store, llm_enabled=False)
    user = AuthenticatedUser(
        user_id="reviewer-1",
        role="UNDERWRITER",
        email="reviewer@example.test",
        display_name="Reviewer",
        mfa_enabled=True,
        mfa_verified=True,
        mfa_claim_present=True,
        auth_time=int(datetime.now(timezone.utc).timestamp()),
        jti="evaluation-test",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    current_user = [user]
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[get_document_storage] = lambda: None
    app.dependency_overrides[get_current_user] = lambda: current_user[0]
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            current_user[0] = user.model_copy(update={
                "mfa_verified": False, "mfa_claim_present": False
            })
            no_mfa = await client.post("/cases/case-1/evaluate")
            assert no_mfa.status_code == 403
            current_user[0] = user

            missing = await client.post("/cases/case-1/evaluate")
            assert missing.status_code == 409
            assert "MISSING_KYC" in missing.json()["detail"]["reason_codes"]

            store.results = _passing_results()
            headers = {"Idempotency-Key": "evaluation-api-1"}
            first = await client.post("/cases/case-1/evaluate", headers=headers)
            replay = await client.post("/cases/case-1/evaluate", headers=headers)
            assert first.status_code == replay.status_code == 200
            assert first.json() == replay.json()
            assert len(store.audit_events) == 2
            blocked = await client.post(
                "/cases/case-1/finalize",
                json={},
                headers={"Authorization": "Bearer synthetic"},
            )
            assert blocked.status_code == 503
            assert blocked.json()["detail"]["code"] == "phase_11_finalization_unavailable"
    finally:
        app.dependency_overrides.pop(get_store, None)
        app.dependency_overrides.pop(get_orchestrator, None)
        app.dependency_overrides.pop(get_document_storage, None)
        app.dependency_overrides.pop(get_current_user, None)
