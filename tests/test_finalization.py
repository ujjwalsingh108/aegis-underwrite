import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from src.api.auth import AuthenticatedUser, get_current_user
from src.api.main import app, get_document_storage, get_orchestrator, get_store
from src.common.identity_schemas import SecurityAuditEvent, UserRole
from src.common.schemas import (
    ApplicationCase,
    ApplicationCaseState,
    DocumentScanStatus,
    FinalizationDisposition,
    FinalizationRequest,
    UnderwritingDecision,
)
from src.common.verification_schemas import VerificationStatus
from src.engine.decision_store import FinalizationConflictError
from src.engine.orchestrator import (
    CaseAuthorizationError,
    PipelineOrchestrator,
    VerificationProviderUnavailableError,
)
from tests.conftest import PG_URL, requires_db
from tests.test_evaluation_engine import _EvaluationStore

UTC = timezone.utc


class _FinalizationStore(_EvaluationStore):
    def __init__(self):
        super().__init__()
        self.finalized = {}
        self.finalization_events: list[SecurityAuditEvent] = []

    async def get_finalized_decision_by_idempotency_key(self, case_id: str, key: str):
        return self.finalized.get(key)

    async def finalize_application_case(
        self, case_id, decision, *, expected_evaluation_id=None, event=None
    ):
        existing = self.finalized.get(decision.idempotency_key)
        if existing is not None:
            if (
                existing.evaluation_id == expected_evaluation_id
                and existing.finalization_disposition == decision.finalization_disposition
            ):
                return existing
            raise FinalizationConflictError("idempotency_key_conflict", "Key was reused.")
        if self.case.state != ApplicationCaseState.EVALUATED:
            raise FinalizationConflictError("case_state_conflict", "Case is not evaluated.")
        self.finalized[decision.idempotency_key] = decision
        self.case.state = ApplicationCaseState.FINALIZED
        self.case.final_decision_id = decision.decision_id
        self.finalization_events.append(event)
        return decision


def _request(evaluation_id: str, disposition=FinalizationDisposition.APPROVE):
    return FinalizationRequest(
        evaluation_id=evaluation_id,
        disposition=disposition,
        reviewer_notes="Reviewed the evaluation and supporting evidence.",
        idempotency_key="finalize-1",
    )


async def _evaluated_store():
    store = _FinalizationStore()
    orchestrator = PipelineOrchestrator(store, llm_enabled=False)
    evaluation = await orchestrator.evaluate_case(
        "case-1",
        evaluated_by="reviewer-2",
        role=UserRole.SENIOR_UNDERWRITER.value,
        mfa_verified=True,
        idempotency_key="evaluate-1",
    )
    return store, orchestrator, evaluation


@pytest.mark.asyncio
async def test_finalization_persists_audited_decision_and_replays_after_snapshot_expiry():
    store, orchestrator, evaluation = await _evaluated_store()
    request = _request(evaluation.evaluation_id)
    now_epoch = int(datetime.now(UTC).timestamp())

    decision = await orchestrator.finalize_case(
        "case-1",
        request,
        reviewed_by="reviewer-2",
        role=UserRole.SENIOR_UNDERWRITER.value,
        mfa_verified=True,
        mfa_auth_time=now_epoch,
    )
    assert decision.finalization_disposition == request.disposition
    assert decision.evaluation_id == evaluation.evaluation_id
    assert decision.idempotency_key == request.idempotency_key
    assert len(store.finalization_events) == 1
    assert store.finalization_events[0].event_type == "CASE_FINALIZED"
    assert store.finalization_events[0].mfa_verified is True

    store.snapshot.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    replay = await orchestrator.finalize_case(
        "case-1",
        request,
        reviewed_by="reviewer-2",
        role=UserRole.SENIOR_UNDERWRITER.value,
        mfa_verified=True,
        mfa_auth_time=now_epoch,
    )
    assert replay == decision
    assert len(store.finalization_events) == 1


@pytest.mark.asyncio
async def test_finalization_rejects_reused_key_for_another_evaluation_or_disposition():
    store, orchestrator, evaluation = await _evaluated_store()
    now_epoch = int(datetime.now(UTC).timestamp())
    await orchestrator.finalize_case(
        "case-1",
        _request(evaluation.evaluation_id),
        reviewed_by="reviewer-2",
        role=UserRole.SENIOR_UNDERWRITER.value,
        mfa_verified=True,
        mfa_auth_time=now_epoch,
    )

    for request in (
        _request("different-evaluation"),
        _request(evaluation.evaluation_id, FinalizationDisposition.REJECT),
    ):
        with pytest.raises(FinalizationConflictError) as conflict:
            await orchestrator.finalize_case(
                "case-1",
                request,
                reviewed_by="reviewer-2",
                role=UserRole.SENIOR_UNDERWRITER.value,
                mfa_verified=True,
                mfa_auth_time=now_epoch,
            )
        assert conflict.value.error_code == "idempotency_key_conflict"


@pytest.mark.asyncio
async def test_finalization_cannot_override_a_deterministic_rejection():
    store, orchestrator, evaluation = await _evaluated_store()
    rejected_memo = evaluation.record.memo.model_copy(update={
        "decision": UnderwritingDecision.REJECT_CREDIT,
    })
    rejected_record = evaluation.record.model_copy(update={"memo": rejected_memo})
    store.evaluations["evaluate-1"] = evaluation.model_copy(
        update={"record": rejected_record}
    )

    with pytest.raises(FinalizationConflictError) as conflict:
        await orchestrator.finalize_case(
            "case-1",
            _request(evaluation.evaluation_id, FinalizationDisposition.APPROVE),
            reviewed_by="reviewer-2",
            role=UserRole.SENIOR_UNDERWRITER.value,
            mfa_verified=True,
            mfa_auth_time=int(datetime.now(UTC).timestamp()),
        )
    assert conflict.value.error_code == "cannot_override_deterministic_reject"
    assert store.finalized == {}


@pytest.mark.asyncio
async def test_finalization_cannot_upgrade_a_conditional_evaluation():
    store, orchestrator, evaluation = await _evaluated_store()
    conditional_memo = evaluation.record.memo.model_copy(update={
        "decision": UnderwritingDecision.CONDITIONAL_APPROVAL,
    })
    conditional_record = evaluation.record.model_copy(update={"memo": conditional_memo})
    store.evaluations["evaluate-1"] = evaluation.model_copy(
        update={"record": conditional_record}
    )

    with pytest.raises(FinalizationConflictError) as conflict:
        await orchestrator.finalize_case(
            "case-1",
            _request(evaluation.evaluation_id, FinalizationDisposition.APPROVE),
            reviewed_by="reviewer-2",
            role=UserRole.SENIOR_UNDERWRITER.value,
            mfa_verified=True,
            mfa_auth_time=int(datetime.now(UTC).timestamp()),
        )
    assert conflict.value.error_code == "cannot_upgrade_conditional_approval"
    assert store.finalized == {}


@pytest.mark.asyncio
async def test_finalization_requires_byte_integrity_validation_for_linked_documents():
    store, orchestrator, evaluation = await _evaluated_store()
    checksum = "a" * 64
    store.snapshot.document_ids = ["document-1"]
    store.documents = [SimpleNamespace(document=SimpleNamespace(
        document_id="document-1",
        scan_status=DocumentScanStatus.CLEAN,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        sha256_checksum=checksum,
    ))]
    provenance = evaluation.provenance.model_copy(update={
        "document_checksums": {"document-1": checksum},
    })
    evaluation = evaluation.model_copy(update={"provenance": provenance})
    store.evaluations["evaluate-1"] = evaluation

    with pytest.raises(FinalizationConflictError) as conflict:
        await orchestrator.finalize_case(
            "case-1",
            _request(evaluation.evaluation_id),
            reviewed_by="reviewer-2",
            role=UserRole.SENIOR_UNDERWRITER.value,
            mfa_verified=True,
            mfa_auth_time=int(datetime.now(UTC).timestamp()),
        )
    assert conflict.value.error_code == "document_validator_required"
    assert store.finalized == {}


@pytest.mark.asyncio
async def test_finalization_requires_fresh_mfa_and_blocks_provider_outage():
    store, orchestrator, evaluation = await _evaluated_store()
    no_key = _request(evaluation.evaluation_id).model_copy(
        update={"idempotency_key": None}
    )
    with pytest.raises(FinalizationConflictError) as key_error:
        await orchestrator.finalize_case(
            "case-1",
            no_key,
            reviewed_by="reviewer-2",
            role=UserRole.SENIOR_UNDERWRITER.value,
            mfa_verified=True,
            mfa_auth_time=int(datetime.now(UTC).timestamp()),
        )
    assert key_error.value.error_code == "idempotency_key_required"

    with pytest.raises(CaseAuthorizationError, match="Fresh MFA"):
        await orchestrator.finalize_case(
            "case-1",
            _request(evaluation.evaluation_id),
            reviewed_by="reviewer-2",
            role=UserRole.SENIOR_UNDERWRITER.value,
            mfa_verified=True,
            mfa_auth_time=int(datetime.now(UTC).timestamp()) - 3600,
        )
    store.results[0] = store.results[0].model_copy(update={
        "status": VerificationStatus.ERROR,
    })
    with pytest.raises(VerificationProviderUnavailableError):
        await orchestrator.finalize_case(
            "case-1",
            _request(evaluation.evaluation_id),
            reviewed_by="reviewer-2",
            role=UserRole.SENIOR_UNDERWRITER.value,
            mfa_verified=True,
            mfa_auth_time=int(datetime.now(UTC).timestamp()),
        )


@pytest.mark.asyncio
async def test_api_rejects_conflicting_idempotency_header_and_body():
    now = datetime.now(UTC)
    user = AuthenticatedUser(
        user_id="reviewer-1",
        role=UserRole.UNDERWRITER,
        email="reviewer@example.test",
        display_name="Reviewer",
        mfa_enabled=True,
        mfa_verified=True,
        mfa_claim_present=True,
        auth_time=int(now.timestamp()),
        jti="finalization-api-test",
        token_expires_at=now + timedelta(hours=1),
    )
    store = MagicMock()
    store.get_application_case = AsyncMock(return_value=ApplicationCase(
        case_id="case-1",
        applicant_id="APP-1",
        created_by=user.user_id,
        created_at=now,
        updated_at=now,
    ))
    orchestrator = MagicMock()
    orchestrator.finalize_case = AsyncMock()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[get_document_storage] = lambda: None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/cases/case-1/finalize",
                headers={"Idempotency-Key": "header-key"},
                json={
                    "evaluation_id": "evaluation-1",
                    "disposition": "APPROVE",
                    "reviewer_notes": "Review completed.",
                    "idempotency_key": "body-key",
                },
            )
            assert response.status_code == 409
            assert response.json()["detail"]["code"] == "idempotency_key_conflict"
            orchestrator.finalize_case.assert_not_awaited()

            orchestrator.finalize_case.side_effect = VerificationProviderUnavailableError(
                ["UNAVAILABLE_REQUIRED_VERIFICATION"]
            )
            response = await client.post(
                "/cases/case-1/finalize",
                headers={"Idempotency-Key": "header-key"},
                json={
                    "evaluation_id": "evaluation-1",
                    "disposition": "APPROVE",
                    "reviewer_notes": "Provider outage response.",
                },
            )
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "verification_provider_unavailable"
        assert response.json()["detail"]["reason_codes"] == [
            "UNAVAILABLE_REQUIRED_VERIFICATION"
        ]
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_store, None)
        app.dependency_overrides.pop(get_orchestrator, None)
        app.dependency_overrides.pop(get_document_storage, None)


@requires_db
@pytest.mark.asyncio
async def test_atomic_finalization_migration_round_trips_in_isolated_schema():
    from alembic.config import Config

    from alembic import command

    schema = f"aegis_finalization_{uuid.uuid4().hex}"
    try:
        connection = await asyncpg.connect(PG_URL, statement_cache_size=0)
    except OSError as exc:
        pytest.skip(f"Configured PostgreSQL is unreachable: {exc}")
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    previous_schema = os.environ.get("ALEMBIC_SCHEMA")

    def migrate(action: str, revision: str) -> None:
        getattr(command, action)(Config("alembic.ini"), revision)

    try:
        os.environ["ALEMBIC_SCHEMA"] = schema
        await asyncio.to_thread(migrate, "upgrade", "0011_versioned_evaluation_engine")
        await asyncio.to_thread(migrate, "upgrade", "0012_atomic_finalization_ledger")
        assert await connection.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0012_atomic_finalization_ledger"
        assert await connection.fetchval(
            "SELECT count(*) FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relname = 'decisions' "
            "AND t.tgname = 'trg_decisions_append_only' AND NOT t.tgisinternal",
            schema,
        ) == 1
        assert await connection.fetchval(
            f'SELECT count(*) FROM "{schema}".decisions'
        ) == 0

        await asyncio.to_thread(migrate, "downgrade", "0011_versioned_evaluation_engine")
        assert await connection.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0011_versioned_evaluation_engine"
        assert await connection.fetchval(
            f"SELECT count(*) FROM information_schema.columns "
            f"WHERE table_schema = '{schema}' AND table_name = 'decisions' "
            "AND column_name = 'evaluation_id'"
        ) == 0

        await asyncio.to_thread(migrate, "upgrade", "0012_atomic_finalization_ledger")
        assert await connection.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0012_atomic_finalization_ledger"
        assert await connection.fetchval(
            f'SELECT count(*) FROM "{schema}".decisions'
        ) == 0
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await connection.close()
        cleanup = await asyncpg.connect(PG_URL)
        try:
            await cleanup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await cleanup.close()
