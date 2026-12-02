"""
PostgreSQL decision ledger. Runs against TEST_DATABASE_URL, e.g.

    TEST_DATABASE_URL='postgresql://USER:PASSWORD@HOST/aegis_test?sslmode=require' pytest

WARNING: point TEST_DATABASE_URL at a throwaway database. These tests empty every ledger table.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from pydantic import SecretStr, ValidationError

from src.common.config import AppSettings
from src.common.identity_schemas import MakerCheckerAction, MakerCheckerStatus, UserRole
from src.common.schemas import (
    ApplicationCase,
    ApplicationCaseState,
    CaseEvaluation,
    DecisionRecord,
    DocumentExtractionStatus,
    DocumentFinancialCandidates,
    DocumentScanStatus,
    FinancialFigureCandidate,
    IncomeOverride,
    LLMAdvisory,
    LLMAdvisoryStatus,
    StoredDocumentExtraction,
    UnderwriteRequest,
    UnderwritingDecision,
    UnderwritingMemo,
)
from src.engine.decision_store import (
    ApplicationCaseEvidenceError,
    ApplicationCaseNotFoundError,
    ApplicationCaseStateError,
    DocumentExtractionForbiddenError,
    DocumentExtractionNotConfirmableError,
    DocumentExtractionNotFoundError,
    MakerCheckerSeparationError,
    MakerCheckerStateError,
    PostgresDecisionStore,
    create_decision_store,
)
from tests.conftest import PG_URL, requires_db

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _record(n: int, app_id: str = "APP-1", decision=UnderwritingDecision.APPROVE) -> DecisionRecord:
    return DecisionRecord(
        decision_id=f"dec-{n:04d}",
        request_id=f"req-{n}",
        decided_at=T0 + timedelta(minutes=n),
        decided_by="underwriter-svc",
        decided_by_role="UNDERWRITER",
        decision_rule="R7_ALL_POLICIES_PASSED",
        decision_reasons=["All credit, liquidity, collateral and fraud policies passed."],
        memo=UnderwritingMemo(
            application_id=app_id,
            decision=decision,
            calculated_dti=0.3,
            calculated_dscr=float("inf"),  # zero-debt edge case must survive storage
            liquidity_runway_months=float("inf"),
            approved_loan_amount=0.0 if decision.value.startswith("REJECT") else 100000.0,
        ),
        llm_advisory=LLMAdvisory(status=LLMAdvisoryStatus.DISABLED),
    )


@pytest.fixture
async def store(pg_store):
    yield pg_store


async def test_save_and_get_round_trip(store):
    record = _record(1)
    await store.save(record)
    loaded = await store.get(record.decision_id)
    assert loaded == record
    assert loaded.memo.calculated_dscr == float("inf")


async def test_get_missing_returns_none(store):
    assert await store.get("does-not-exist") is None


async def test_duplicate_decision_id_is_rejected(store):
    await store.save(_record(1))
    with pytest.raises(asyncpg.UniqueViolationError):
        await store.save(_record(1))


async def test_list_is_newest_first_with_pagination(store):
    for n in range(5):
        await store.save(_record(n))
    page = await store.list(limit=2, offset=1)
    assert page.total == 5
    assert [r.decision_id for r in page.items] == ["dec-0003", "dec-0002"]


async def test_list_filters(store):
    await store.save(_record(1, app_id="APP-A"))
    await store.save(_record(2, app_id="APP-B"))
    await store.save(_record(3, app_id="APP-A", decision=UnderwritingDecision.REJECT_FRAUD))

    by_app = await store.list(application_id="APP-A")
    assert by_app.total == 2
    both = await store.list(application_id="APP-A", decision=UnderwritingDecision.REJECT_FRAUD)
    assert [r.decision_id for r in both.items] == ["dec-0003"]
    assert (await store.list(decision=UnderwritingDecision.MANUAL_REVIEW)).total == 0


async def test_ping(store):
    assert await store.aping() is True


def _document_record(*, expires_at: datetime | None = None) -> StoredDocumentExtraction:
    now = datetime.now(timezone.utc)
    return StoredDocumentExtraction(
        document_id=str(uuid.uuid4()),
        uploaded_by="underwriter-svc",
        filename="statement.png",
        content_type="image/png",
        object_key=f"underwriting-documents/{uuid.uuid4()}/statement.png",
        extracted_at=now,
        expires_at=expires_at or now + timedelta(days=90),
        candidates=DocumentFinancialCandidates(
            monthly_income=FinancialFigureCandidate(
                value=9500.0,
                currency="USD",
                period="monthly",
                confidence=0.8,
                page_number=1,
                evidence="Monthly income: $9,500",
            )
        ),
        sha256_checksum="0" * 64,
        byte_size=1,
        scan_status=DocumentScanStatus.CLEAN,
        scanner_version="test-scanner-1",
        scanned_at=now,
    )


async def test_document_extraction_confirmation_is_atomic(store):
    extraction = _document_record()
    await store.save_document_extraction(extraction)
    assert await store.get_document_extraction(extraction.document_id) == extraction

    decision = _record(1).model_copy(update={"source_document_id": extraction.document_id})
    await store.save_confirmed_document_decision(
        decision, extraction.document_id, "underwriter-svc"
    )
    saved_extraction = await store.get_document_extraction(extraction.document_id)
    assert saved_extraction.status == DocumentExtractionStatus.CONFIRMED
    assert saved_extraction.decision_id == decision.decision_id
    assert await store.get(decision.decision_id) == decision

    with pytest.raises(DocumentExtractionNotConfirmableError):
        await store.save_confirmed_document_decision(
            _record(2).model_copy(update={"source_document_id": extraction.document_id}),
            extraction.document_id,
            "underwriter-svc",
        )


async def test_document_extraction_confirmation_checks_owner(store):
    extraction = _document_record()
    await store.save_document_extraction(extraction)
    with pytest.raises(DocumentExtractionForbiddenError):
        await store.save_confirmed_document_decision(
            _record(1).model_copy(update={"source_document_id": extraction.document_id}),
            extraction.document_id,
            "other-underwriter",
        )
    assert (await store.get_document_extraction(extraction.document_id)).status == (
        DocumentExtractionStatus.PENDING_CONFIRMATION
    )


async def test_expired_document_extractions_are_deletable(store):
    now = datetime.now(timezone.utc)
    extraction = _document_record(expires_at=now - timedelta(seconds=1))
    await store.save_document_extraction(extraction)
    expired = await store.list_expired_document_extractions(now)
    assert [item.document_id for item in expired] == [extraction.document_id]
    assert await store.delete_expired_document_extraction(extraction.document_id, now)
    assert await store.get_document_extraction(extraction.document_id) is None


def _case(applicant_id: str = "APP-111") -> ApplicationCase:
    now = datetime.now(timezone.utc)
    return ApplicationCase(
        case_id=str(uuid.uuid4()),
        applicant_id=applicant_id,
        created_by="underwriter-svc",
        created_at=now,
        updated_at=now,
    )


async def test_case_multiple_documents_confirmation_and_finalization(store, underwrite_payload):
    case = _case()
    await store.create_application_case(case)
    assert await store.get_application_case(case.case_id) == case
    with pytest.raises(ApplicationCaseStateError):
        await store.mark_case_evaluated(case.case_id)

    documents = [_document_record(), _document_record()]
    for document in documents:
        await store.save_document_extraction(document)
        await store.link_case_document(case.case_id, document.document_id)
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.EVIDENCE_UPLOADED
    linked = await store.list_case_documents(case.case_id)
    assert {item.document.document_id for item in linked} == {item.document_id for item in documents}
    assert linked[0].document.candidates.monthly_income.evidence

    snapshot = await store.confirm_application_case(
        case.case_id, UnderwriteRequest(**underwrite_payload), "underwriter-svc", "INR"
    )
    assert snapshot.document_ids == sorted(item.document_id for item in documents)
    assert snapshot.expires_at - snapshot.confirmed_at == timedelta(days=90)
    assert await store.get_case_snapshot(case.case_id) == snapshot
    with pytest.raises(ApplicationCaseStateError):
        await store.link_case_document(case.case_id, documents[0].document_id)
    await store.mark_case_evaluated(case.case_id)
    decision = _record(123, app_id=case.applicant_id)
    await store.finalize_application_case(case.case_id, decision)
    saved = await store.get_application_case(case.case_id)
    assert saved.state == ApplicationCaseState.FINALIZED
    assert saved.final_decision_id == decision.decision_id
    assert await store.get(decision.decision_id) == decision
    for document in documents:
        assert (await store.get_document_extraction(document.document_id)).decision_id == decision.decision_id
    with pytest.raises(ApplicationCaseStateError):
        await store.reopen_application_case(case.case_id)
    with pytest.raises(ApplicationCaseStateError):
        await store.finalize_application_case(case.case_id, _record(124, app_id=case.applicant_id))

    assert await store.delete_expired_case_snapshots(snapshot.expires_at) == 1
    for document in documents:
        assert await store.delete_expired_document_extraction(document.document_id, document.expires_at)
    assert await store.get_case_snapshot(case.case_id) is None
    assert await store.list_case_documents(case.case_id) == []
    assert await store.get(decision.decision_id) == decision


async def test_case_creation_requires_an_unmodified_draft(store):
    case = _case()
    invalid = case.model_copy(update={"state": ApplicationCaseState.FINALIZED})
    with pytest.raises(ApplicationCaseStateError):
        await store.create_application_case(invalid)
    assert await store.get_application_case(case.case_id) is None


async def test_expired_evidence_cleanup_returns_empty_case_to_draft(store):
    case = _case()
    documents = [_document_record(), _document_record()]
    await store.create_application_case(case)
    for document in documents:
        await store.save_document_extraction(document)
        await store.link_case_document(case.case_id, document.document_id)

    assert not await store.delete_expired_document_extraction(
        documents[0].document_id, documents[0].expires_at - timedelta(seconds=1)
    )
    assert await store.delete_expired_document_extraction(documents[0].document_id, documents[0].expires_at)
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.EVIDENCE_UPLOADED
    assert await store.delete_expired_document_extraction(documents[1].document_id, documents[1].expires_at)
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.DRAFT


async def test_case_reopen_preserves_snapshots_and_allows_evidence_changes(store, underwrite_payload):
    case = _case()
    document = _document_record()
    await store.create_application_case(case)
    await store.save_document_extraction(document)
    await store.link_case_document(case.case_id, document.document_id)
    application = UnderwriteRequest(**underwrite_payload)
    first = await store.confirm_application_case(case.case_id, application, "underwriter-svc", "INR")
    await store.mark_case_evaluated(case.case_id)
    await store.reopen_application_case(case.case_id)
    assert await store.get_case_snapshot(case.case_id) is None
    assert await store.list_case_snapshots(case.case_id) == [first]
    await store.unlink_case_document(case.case_id, document.document_id)
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.DRAFT
    await store.link_case_document(case.case_id, document.document_id)
    second = await store.confirm_application_case(case.case_id, application, "underwriter-svc", "INR")
    assert second.snapshot_id != first.snapshot_id
    assert {s.snapshot_id for s in await store.list_case_snapshots(case.case_id)} == {
        first.snapshot_id, second.snapshot_id
    }
    assert await store.delete_expired_case_snapshots(max(first.expires_at, second.expires_at)) == 2


async def test_case_rejects_duplicate_wrong_owner_expired_and_long_retention_documents(store):
    case, other = _case(), _case()
    await store.create_application_case(case)
    await store.create_application_case(other)
    document = _document_record()
    await store.save_document_extraction(document)
    await store.link_case_document(case.case_id, document.document_id)
    with pytest.raises(ApplicationCaseEvidenceError):
        await store.link_case_document(other.case_id, document.document_id)
    foreign = _document_record().model_copy(update={"uploaded_by": "other"})
    await store.save_document_extraction(foreign)
    with pytest.raises(DocumentExtractionForbiddenError):
        await store.link_case_document(case.case_id, foreign.document_id)
    expired = _document_record(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    await store.save_document_extraction(expired)
    with pytest.raises(ApplicationCaseEvidenceError):
        await store.link_case_document(case.case_id, expired.document_id)
    extended = _document_record()
    extended.expires_at = extended.extracted_at + timedelta(days=91)
    with pytest.raises(ValueError, match="retention must not exceed 90"):
        await store.save_document_extraction(extended)
    with pytest.raises(ApplicationCaseNotFoundError):
        await store.link_case_document("unknown-case", document.document_id)
    with pytest.raises(DocumentExtractionNotFoundError):
        await store.link_case_document(case.case_id, "unknown-document")


async def test_case_conflict_currency_and_legacy_confirmation_are_rejected(store, underwrite_payload):
    case = _case()
    document = _document_record()
    await store.create_application_case(case)
    await store.save_document_extraction(document)
    await store.link_case_document(case.case_id, document.document_id)
    with pytest.raises(ApplicationCaseEvidenceError):
        await store.confirm_application_case(
            case.case_id, UnderwriteRequest(**{**underwrite_payload, "applicant_id": "OTHER"}), "u", "INR"
        )
    with pytest.raises(ValidationError):
        await store.confirm_application_case(
            case.case_id, UnderwriteRequest(**underwrite_payload), "u", "USD"
        )
    with pytest.raises(ValidationError, match="must be finite"):
        await store.confirm_application_case(
            case.case_id,
            UnderwriteRequest(**{**underwrite_payload, "requested_loan_amount": float("inf")}),
            "u", "INR",
        )
    with pytest.raises(DocumentExtractionNotConfirmableError):
        await store.save_confirmed_document_decision(
            _record(1).model_copy(update={"source_document_id": document.document_id}),
            document.document_id, "underwriter-svc",
        )
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.EVIDENCE_UPLOADED
    assert await store.list_case_snapshots(case.case_id) == []


async def test_case_cannot_evaluate_after_source_or_snapshot_expires(
    store, underwrite_payload, monkeypatch
):
    import src.engine.decision_store as decision_store

    case = _case()
    document = _document_record()
    await store.create_application_case(case)
    await store.save_document_extraction(document)
    await store.link_case_document(case.case_id, document.document_id)
    snapshot = await store.confirm_application_case(
        case.case_id, UnderwriteRequest(**underwrite_payload), "underwriter-svc", "INR"
    )

    class FutureDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return snapshot.expires_at + timedelta(seconds=1)

    monkeypatch.setattr(decision_store, "datetime", FutureDateTime)
    assert await store.get_case_snapshot(case.case_id) is None
    assert await store.list_case_documents(case.case_id) == []
    with pytest.raises(ApplicationCaseEvidenceError):
        await store.mark_case_evaluated(case.case_id)
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.CONFIRMED


async def test_case_blocks_evaluation_if_a_confirmed_document_is_deleted(store, underwrite_payload):
    case = _case()
    documents = [_document_record(), _document_record()]
    await store.create_application_case(case)
    for document in documents:
        await store.save_document_extraction(document)
        await store.link_case_document(case.case_id, document.document_id)
    await store.confirm_application_case(
        case.case_id, UnderwriteRequest(**underwrite_payload), "underwriter-svc", "INR"
    )
    assert await store.delete_expired_document_extraction(
        documents[0].document_id, documents[0].expires_at
    )
    with pytest.raises(ApplicationCaseEvidenceError):
        await store.mark_case_evaluated(case.case_id)
    await store.reopen_application_case(case.case_id)
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.EVIDENCE_UPLOADED


async def test_case_finalization_is_atomic_when_decision_id_conflicts(store, underwrite_payload):
    case = _case()
    document = _document_record()
    await store.create_application_case(case)
    await store.save_document_extraction(document)
    await store.link_case_document(case.case_id, document.document_id)
    await store.confirm_application_case(
        case.case_id, UnderwriteRequest(**underwrite_payload), "underwriter-svc", "INR"
    )
    await store.mark_case_evaluated(case.case_id)
    with pytest.raises(ApplicationCaseEvidenceError):
        await store.finalize_application_case(case.case_id, _record(776, app_id="OTHER"))
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.EVALUATED
    decision = _record(777, app_id=case.applicant_id)
    await store.save(decision)
    with pytest.raises(asyncpg.UniqueViolationError):
        await store.finalize_application_case(case.case_id, decision)
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.EVALUATED
    assert (await store.get_document_extraction(document.document_id)).status == (
        DocumentExtractionStatus.PENDING_CONFIRMATION
    )
    assert await store.get(decision.decision_id) == decision


async def test_evaluation_is_snapshot_bound_and_finalization_checks_evaluation_id(store, underwrite_payload):
    case = _case()
    document = _document_record()
    await store.create_application_case(case)
    await store.save_document_extraction(document)
    await store.link_case_document(case.case_id, document.document_id)
    snapshot = await store.confirm_application_case(
        case.case_id, UnderwriteRequest(**underwrite_payload), "underwriter-svc", "INR"
    )
    decision = _record(901, app_id=case.applicant_id)
    evaluation = CaseEvaluation(
        evaluation_id=str(uuid.uuid4()), snapshot_id=snapshot.snapshot_id, record=decision
    )
    await store.save_case_evaluation(case.case_id, evaluation)
    assert await store.get_case_evaluation(case.case_id) == evaluation
    with pytest.raises(ApplicationCaseEvidenceError):
        await store.finalize_application_case(case.case_id, decision, expected_evaluation_id="stale")
    assert await store.get(decision.decision_id) is None
    await store.reopen_application_case(case.case_id)
    assert await store.get_case_evaluation(case.case_id) is None
    await store.confirm_application_case(
        case.case_id, UnderwriteRequest(**underwrite_payload), "underwriter-svc", "INR"
    )
    with pytest.raises(ApplicationCaseEvidenceError):
        await store.save_case_evaluation(case.case_id, evaluation)
    assert (await store.get_application_case(case.case_id)).state == ApplicationCaseState.CONFIRMED
    assert await store.delete_expired_case_snapshots(snapshot.expires_at) == 1


async def test_concurrent_cases_cannot_link_the_same_document(store):
    cases = [_case(), _case()]
    document = _document_record()
    for case in cases:
        await store.create_application_case(case)
    await store.save_document_extraction(document)
    results = await asyncio.gather(
        *(store.link_case_document(case.case_id, document.document_id) for case in cases),
        return_exceptions=True,
    )
    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, ApplicationCaseEvidenceError) for result in results) == 1


async def test_maker_checker_persistence_is_atomic_and_separation_of_duties(store):
    now = datetime.now(timezone.utc)
    identities = [
        ("maker-user", "maker-sub", "maker@example.test", "Maker", "UNDERWRITER"),
        ("checker-one", "checker-one-sub", "checker-one@example.test", "Checker One", "CHECKER"),
        ("checker-two", "checker-two-sub", "checker-two@example.test", "Checker Two", "ADMIN"),
    ]
    await store.pool.executemany(
        """
        INSERT INTO users (user_id, external_subject, email, display_name, role, mfa_enabled)
        VALUES ($1, $2, $3, $4, $5, TRUE)
        """,
        identities,
    )
    assert (await store.get_identity_by_external_subject("maker-sub")).role == UserRole.UNDERWRITER
    case = _case()
    await store.create_application_case(case)
    request = await store.create_maker_checker_request(
        case.case_id,
        MakerCheckerAction.INCOME_EVIDENCE_OVERRIDE,
        {"monthly_income": "10000"},
        "maker-user",
        UserRole.UNDERWRITER,
        "Reasoned income review",
        now,
        now + timedelta(days=7),
        True,
    )
    assert request.status == MakerCheckerStatus.PENDING

    with pytest.raises(MakerCheckerSeparationError):
        await store.decide_maker_checker_request(
            request.request_id,
            "maker-user",
            UserRole.ADMIN,
            MakerCheckerStatus.APPROVED,
            "self approval attempt",
            now + timedelta(minutes=1),
            True,
        )

    results = await asyncio.gather(
        store.decide_maker_checker_request(
            request.request_id,
            "checker-one",
            UserRole.CHECKER,
            MakerCheckerStatus.APPROVED,
            "First independent review",
            now + timedelta(minutes=2),
            True,
        ),
        store.decide_maker_checker_request(
            request.request_id,
            "checker-two",
            UserRole.ADMIN,
            MakerCheckerStatus.REJECTED,
            "Concurrent second review",
            now + timedelta(minutes=2),
            True,
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, MakerCheckerStateError) for result in results) == 1
    persisted = await store.get_maker_checker_request(request.request_id)
    assert persisted.status in {MakerCheckerStatus.APPROVED, MakerCheckerStatus.REJECTED}
    assert persisted.maker_user_id != persisted.checker_user_id
    assert await store.pool.fetchval(
        "SELECT COUNT(*) FROM security_audit_events WHERE target_id = $1", request.request_id
    ) == 2

    jti = f"jti-{uuid.uuid4()}"
    assert not await store.is_token_revoked(jti)
    await store.revoke_token(jti, "maker-user", now + timedelta(hours=1))
    assert await store.is_token_revoked(jti)


async def test_income_override_requires_checker_approval_at_storage_boundary(
    store, underwrite_payload
):
    now = datetime.now(timezone.utc)
    await store.pool.executemany(
        """
        INSERT INTO users (user_id, external_subject, email, display_name, role, mfa_enabled)
        VALUES ($1, $2, $3, $4, $5, TRUE)
        """,
        [
            ("income-maker", "income-maker-sub", "income-maker@example.test", "Maker", "UNDERWRITER"),
            ("income-checker", "income-checker-sub", "income-checker@example.test", "Checker", "CHECKER"),
        ],
    )
    case = _case()
    await store.create_application_case(case)
    request = await store.create_maker_checker_request(
        case.case_id,
        MakerCheckerAction.INCOME_EVIDENCE_OVERRIDE,
        {"monthly_income": "9500"},
        "income-maker",
        UserRole.UNDERWRITER,
        "Approved alternative income evidence",
        now,
        now + timedelta(days=7),
        True,
    )
    override = IncomeOverride(
        monthly_income="9500", reason="Approved alternative income evidence"
    )
    with pytest.raises(ApplicationCaseStateError, match="maker-checker"):
        await store.confirm_application_case(
            case.case_id,
            UnderwriteRequest(**underwrite_payload),
            "income-maker",
            "INR",
            income_override=override,
            expected_document_ids=[],
        )

    await store.decide_maker_checker_request(
        request.request_id,
        "income-checker",
        UserRole.CHECKER,
        MakerCheckerStatus.APPROVED,
        "Independent verification completed",
        now + timedelta(minutes=1),
        True,
    )
    snapshot = await store.confirm_application_case(
        case.case_id,
        UnderwriteRequest(**underwrite_payload),
        "income-maker",
        "INR",
        income_override=override,
        expected_document_ids=[],
        approved_override_request_id=request.request_id,
    )
    assert snapshot.income_override == override


async def test_protected_rejection_cannot_be_approved_through_policy_exception(store):
    now = datetime.now(timezone.utc)
    await store.pool.executemany(
        """
        INSERT INTO users (user_id, external_subject, email, display_name, role, mfa_enabled)
        VALUES ($1, $2, $3, $4, $5, TRUE)
        """,
        [
            ("protected-maker", "protected-maker-sub", "protected-maker@example.test", "Maker", "UNDERWRITER"),
            ("protected-checker", "protected-checker-sub", "protected-checker@example.test", "Checker", "CHECKER"),
        ],
    )
    case = _case()
    await store.create_application_case(case)
    request = await store.create_maker_checker_request(
        case.case_id,
        MakerCheckerAction.POLICY_EXCEPTION_OVERRIDE,
        {"requested_outcome": "CONDITIONAL_APPROVAL", "policy_codes": ["DSCR"]},
        "protected-maker",
        UserRole.UNDERWRITER,
        "Request conditional policy exception",
        now,
        now + timedelta(days=7),
        True,
    )
    await store.pool.execute(
        "INSERT INTO case_protected_rejections (case_id) VALUES ($1)", case.case_id
    )
    with pytest.raises(ApplicationCaseStateError, match="cannot be overridden"):
        await store.create_maker_checker_request(
            case.case_id,
            MakerCheckerAction.POLICY_EXCEPTION_OVERRIDE,
            {"requested_outcome": "CONDITIONAL_APPROVAL", "policy_codes": ["DTI"]},
            "protected-maker",
            UserRole.UNDERWRITER,
            "Request another exception",
            now,
            now + timedelta(days=7),
            True,
        )
    with pytest.raises(MakerCheckerStateError, match="cannot be overridden"):
        await store.decide_maker_checker_request(
            request.request_id,
            "protected-checker",
            UserRole.CHECKER,
            MakerCheckerStatus.APPROVED,
            "Approve exception",
            now + timedelta(minutes=1),
            True,
        )


@requires_db
async def test_concurrent_cold_starts_verify_migrated_schema():
    """Concurrent application startups verify the pre-applied migration revision."""
    stores = [
        PostgresDecisionStore(PG_URL, min_size=0, max_size=1)
        for _ in range(5)
    ]
    await asyncio.gather(*(s.aopen() for s in stores))
    assert all([await s.aping() for s in stores])
    await asyncio.gather(*(s.aclose() for s in stores))


def _settings(**kwargs) -> AppSettings:
    return AppSettings(_env_file=None, **kwargs)  # type: ignore[call-arg]


def test_factory_requires_database_url():
    with pytest.raises(RuntimeError, match="DATABASE_URL is not set"):
        create_decision_store(_settings(database_url=None))


def test_factory_builds_postgres_store_from_settings():
    pg = create_decision_store(
        _settings(database_url=SecretStr("postgresql://u:p@db.example.com/aegis"), db_pool_max_size=7)
    )
    assert isinstance(pg, PostgresDecisionStore)
    assert pg._max_size == 7
