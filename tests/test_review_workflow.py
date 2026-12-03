import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient

from src.api.auth import AuthenticatedUser, get_current_user
from src.api.main import (
    _enqueue_verification_review,
    app,
    get_document_storage,
    get_orchestrator,
    get_store,
)
from src.common.identity_schemas import SecurityAuditEvent, UserRole
from src.common.schemas import (
    ApplicationCase,
    ApplicationCaseState,
    ReviewEvidenceRef,
    ReviewItemType,
    ReviewPriority,
    ReviewQueueItem,
    ReviewQueueStatus,
    ReviewResolutionDisposition,
)
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.decision_store import (
    ReviewQueueConflictError,
    ReviewQueueForbiddenError,
    ReviewQueueItemNotFoundError,
)
from src.engine.orchestrator import PipelineOrchestrator
from src.engine.review_queue import build_review_queue_item, reviewer_satisfies_four_eyes
from tests.conftest import PG_URL, requires_db

_TOKEN_USER = {
    "owner-token": ("owner-1", UserRole.UNDERWRITER, True),
    "other-token": ("other-1", UserRole.UNDERWRITER, True),
    "senior-token": ("senior-1", UserRole.SENIOR_UNDERWRITER, True),
    "stale-token": ("senior-1", UserRole.SENIOR_UNDERWRITER, False),
    "auditor-token": ("auditor-1", UserRole.AUDITOR, True),
    "admin-token": ("admin-1", UserRole.ADMIN, True),
}


def _user(user_id: str, role: UserRole, mfa: bool = True) -> AuthenticatedUser:
    now = datetime.now(timezone.utc)
    return AuthenticatedUser(
        user_id=user_id,
        role=role,
        email=f"{user_id}@example.test",
        display_name=user_id,
        mfa_enabled=True,
        mfa_verified=mfa,
        mfa_claim_present=True,
        auth_time=int(now.timestamp()) if mfa else int((now - timedelta(hours=2)).timestamp()),
        jti=f"jti-{user_id}",
        token_expires_at=now + timedelta(hours=1),
    )


class InMemoryReviewStore:
    backend = "test"

    def __init__(self) -> None:
        self.cases: dict[str, ApplicationCase] = {}
        self.snapshots: dict[str, object] = {}
        self.items: dict[str, ReviewQueueItem] = {}
        self.enqueue_by_source: dict[tuple[str, str], str] = {}
        self.verification_result_status = VerificationStatus.NEEDS_REVIEW

    async def create_application_case(self, case: ApplicationCase) -> None:
        self.cases[case.case_id] = case

    async def get_application_case(self, case_id: str) -> ApplicationCase | None:
        return self.cases.get(case_id)

    async def get_case_snapshot(self, case_id: str) -> object | None:
        return self.snapshots.get(case_id)

    async def list_latest_verification_results(self, case_id: str) -> list[VerificationResult]:
        return []

    async def case_has_protected_rejection(self, case_id: str) -> bool:
        return False

    async def enqueue_review_queue_item(self, item: ReviewQueueItem) -> ReviewQueueItem:
        key = (item.case_id, item.source_key)
        if key in self.enqueue_by_source:
            return self.items[self.enqueue_by_source[key]]
        self.enqueue_by_source[key] = item.review_item_id
        self.items[item.review_item_id] = item
        return item

    async def list_review_queue_items(
        self,
        user_id: str,
        role: UserRole,
        *,
        status: ReviewQueueStatus | None = None,
        priority: ReviewPriority | None = None,
        assigned_to_me: bool = False,
        limit: int = 100,
    ) -> list[ReviewQueueItem]:
        items = list(self.items.values())
        if role == UserRole.UNDERWRITER:
            items = [
                item for item in items
                if self.cases[item.case_id].created_by == user_id
                or item.assigned_to_user_id == user_id
            ]
        if status is not None:
            items = [item for item in items if item.status == status]
        if priority is not None:
            items = [item for item in items if item.priority == priority]
        if assigned_to_me:
            items = [item for item in items if item.assigned_to_user_id == user_id]
        return items[:limit]

    async def claim_review_queue_item(
        self, review_item_id: str, user_id: str, role: UserRole, event: SecurityAuditEvent
    ) -> ReviewQueueItem:
        item = self.items.get(review_item_id)
        if item is None:
            raise ReviewQueueItemNotFoundError(review_item_id)
        if role == UserRole.UNDERWRITER and (
            self.cases[item.case_id].created_by != user_id
            and item.assigned_to_user_id != user_id
        ):
            raise ReviewQueueForbiddenError("outside case scope")
        if item.status not in {ReviewQueueStatus.OPEN, ReviewQueueStatus.IN_REVIEW}:
            raise ReviewQueueConflictError("item is closed")
        if item.assigned_to_user_id not in {None, user_id}:
            raise ReviewQueueConflictError("item is already assigned")
        updated = item.model_copy(update={
            "status": ReviewQueueStatus.IN_REVIEW,
            "assigned_to_user_id": user_id,
        })
        self.items[review_item_id] = updated
        return updated

    async def resolve_review_queue_item(
        self,
        review_item_id: str,
        user_id: str,
        role: UserRole,
        disposition: ReviewResolutionDisposition,
        notes: str,
        event: SecurityAuditEvent,
    ) -> ReviewQueueItem:
        item = self.items.get(review_item_id)
        if item is None:
            raise ReviewQueueItemNotFoundError(review_item_id)
        case_creator = self.cases[item.case_id].created_by
        if not reviewer_satisfies_four_eyes(
            item.item_type, user_id, case_creator, item.initiated_by_user_id
        ):
            raise ReviewQueueForbiddenError("four-eyes separation required")
        status = (
            ReviewQueueStatus.ESCALATED
            if disposition == ReviewResolutionDisposition.ESCALATED_TO_SENIOR
            else ReviewQueueStatus.RESOLVED
        )
        updated = item.model_copy(update={
            "status": status,
            "resolution_disposition": disposition,
            "resolution_notes": notes,
            "resolved_by_user_id": user_id,
            "resolved_at": event.created_at,
        })
        self.items[review_item_id] = updated
        return updated


@pytest.fixture
def in_process_app():
    store = InMemoryReviewStore()
    old_overrides = app.dependency_overrides.copy()

    async def current_user(request: Request) -> AuthenticatedUser:
        authorization = request.headers.get("authorization", "")
        token = authorization.removeprefix("Bearer ")
        user_id, role, mfa = _TOKEN_USER.get(token, ("owner-1", UserRole.UNDERWRITER, True))
        return _user(user_id, role, mfa)

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_orchestrator] = lambda: PipelineOrchestrator(
        store, llm_enabled=False
    )
    app.dependency_overrides[get_document_storage] = lambda: None
    try:
        yield store
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old_overrides)


def _item(
    *, case_id: str = "case-owner", item_type: ReviewItemType = ReviewItemType.VERIFICATION_NEEDS_REVIEW,
    initiator: str | None = "initiator-1",
) -> ReviewQueueItem:
    return build_review_queue_item(
        case_id=case_id,
        item_type=item_type,
        priority=ReviewPriority.HIGH,
        source_key=f"test:{uuid.uuid4()}",
        reason_codes=["NEEDS_REVIEW"],
        evidence_refs=[ReviewEvidenceRef(verification_result_id="result-1")],
        initiated_by_user_id=initiator,
    )


def test_review_queue_item_has_priority_sla_and_four_eyes_rules():
    now = datetime.now(timezone.utc)
    item = build_review_queue_item(
        case_id="case-owner",
        item_type=ReviewItemType.MAKER_CHECKER_APPROVAL,
        priority=ReviewPriority.HIGH,
        source_key="maker-checker:req-1",
        reason_codes=["INCOME_EVIDENCE_OVERRIDE"],
        now=now,
    )
    assert item.sla_due_at == now + timedelta(hours=4)
    assert not reviewer_satisfies_four_eyes(
        ReviewItemType.MAKER_CHECKER_APPROVAL, "owner-1", "owner-1", "maker-1"
    )
    assert not reviewer_satisfies_four_eyes(
        ReviewItemType.VERIFICATION_NEEDS_REVIEW, "maker-1", "owner-1", "maker-1"
    )
    assert reviewer_satisfies_four_eyes(
        ReviewItemType.POLICY_EXCEPTION, "owner-1", "owner-1", "owner-1"
    )


@pytest.mark.asyncio
async def test_verification_review_enqueue_is_idempotent(in_process_app):
    store = in_process_app
    now = datetime.now(timezone.utc)
    result = VerificationResult(
        case_id="case-owner",
        verification_request_id="request-1",
        verification_type=VerificationType.KYC,
        provider_id="test-provider",
        adapter_version="test-v1",
        status=VerificationStatus.NEEDS_REVIEW,
        checked_at=now,
        expires_at=now + timedelta(days=1),
        review_status=VerificationReviewStatus.NEEDS_REVIEW,
        source_trust_level=SourceTrustLevel.SYSTEM_DETERMINISTIC,
        evidence_refs=["doc-1"],
    )
    await _enqueue_verification_review(store, result, "initiator-1", "snapshot-1")
    await _enqueue_verification_review(store, result, "initiator-1", "snapshot-1")
    assert len(store.items) == 1
    item = next(iter(store.items.values()))
    assert item.item_type == ReviewItemType.VERIFICATION_NEEDS_REVIEW
    assert item.evidence_refs[0].verification_result_id == result.verification_result_id


@pytest.mark.asyncio
async def test_bff_cookie_csrf_proxy_and_no_token_leak(in_process_app):
    store = in_process_app
    raw_token = "test-only-upstream-jwt-not-for-html"
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        page = await client.get("/console")
        assert page.status_code == 200
        assert raw_token not in page.text
        assert "localStorage" not in page.text

        login = await client.post(
            "/bff/session/login",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert login.status_code == 200
        assert raw_token not in login.text
        cookie = login.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        csrf = login.json()["csrf_token"]

        leaked_query = await client.get("/bff/api/review-queue?token=should-not-be-forwarded")
        assert leaked_query.status_code == 400

        missing_csrf = await client.post(
            "/bff/api/cases", json={"applicant_id": "APP-BFF-001"}
        )
        bad_csrf = await client.post(
            "/bff/api/cases",
            headers={"X-CSRF-Token": "incorrect"},
            json={"applicant_id": "APP-BFF-001"},
        )
        assert missing_csrf.status_code == 403
        assert bad_csrf.status_code == 403

        created = await client.post(
            "/bff/api/cases",
            headers={"X-CSRF-Token": csrf},
            json={"applicant_id": "APP-BFF-001"},
        )
        assert created.status_code == 200
        assert created.json()["created_by"] == "owner-1"
        assert raw_token not in (await client.get("/console")).text
        case_id = created.json()["case_id"]
        store.cases[case_id] = store.cases[case_id].model_copy(update={
            "state": ApplicationCaseState.CONFIRMED,
        })
        store.snapshots[case_id] = SimpleNamespace(
            snapshot_id="snapshot-1", income_result=object()
        )
        evaluation = await client.post(
            f"/bff/api/cases/{case_id}/evaluate",
            headers={"X-CSRF-Token": csrf},
            json={},
        )
        assert evaluation.status_code == 409
        mismatched_finalization = await client.post(
            f"/bff/api/cases/{case_id}/finalize",
            headers={
                "X-CSRF-Token": csrf,
                "Idempotency-Key": "header-finalization-key",
            },
            json={
                "evaluation_id": "evaluation-1",
                "disposition": "APPROVE",
                "reviewer_notes": "Test idempotency header forwarding.",
                "idempotency_key": "body-finalization-key",
            },
        )
        assert mismatched_finalization.status_code == 409
        assert mismatched_finalization.json()["detail"]["code"] == "idempotency_key_conflict"

        logout = await client.post(
            "/bff/session/logout", headers={"X-CSRF-Token": csrf}, json={}
        )
        assert logout.status_code == 200
        assert (await client.get("/bff/session")).status_code == 401


@pytest.mark.asyncio
async def test_review_queue_rbac_claim_audit_and_mfa_resolution(in_process_app):
    store = in_process_app
    case = ApplicationCase(
        case_id="case-owner",
        applicant_id="APP-QUEUE-001",
        created_by="owner-1",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    await store.create_application_case(case)
    item = _item()
    await store.enqueue_review_queue_item(item)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        owner_list = await client.get("/review-queue", headers={"Authorization": "Bearer owner-token"})
        other_list = await client.get("/review-queue", headers={"Authorization": "Bearer other-token"})
        assert len(owner_list.json()) == 1
        assert other_list.json() == []

        auditor_claim = await client.post(
            f"/review-queue/{item.review_item_id}/claim",
            headers={"Authorization": "Bearer auditor-token"},
        )
        assert auditor_claim.status_code == 403

        claimed = await client.post(
            f"/review-queue/{item.review_item_id}/claim",
            headers={"Authorization": "Bearer owner-token"},
        )
        assert claimed.status_code == 200
        assert claimed.json()["status"] == "IN_REVIEW"
        assert claimed.json()["assigned_to_user_id"] == "owner-1"
        self_resolve = await client.post(
            f"/review-queue/{item.review_item_id}/resolve",
            headers={"Authorization": "Bearer owner-token"},
            json={
                "resolution_disposition": "APPROVED_WITH_EVIDENCE",
                "resolution_notes": "Cannot approve my own case.",
            },
        )
        assert self_resolve.status_code == 403

        stale = await client.post(
            f"/review-queue/{item.review_item_id}/resolve",
            headers={"Authorization": "Bearer stale-token"},
            json={
                "resolution_disposition": "APPROVED_WITH_EVIDENCE",
                "resolution_notes": "Reviewed source.",
            },
        )
        assert stale.status_code == 403
        assert store.verification_result_status == VerificationStatus.NEEDS_REVIEW

        second_item = _item(initiator="initiator-2")
        await store.enqueue_review_queue_item(second_item)
        senior_claim = await client.post(
            f"/review-queue/{second_item.review_item_id}/claim",
            headers={"Authorization": "Bearer senior-token"},
        )
        assert senior_claim.status_code == 200
        resolved = await client.post(
            f"/review-queue/{second_item.review_item_id}/resolve",
            headers={"Authorization": "Bearer senior-token"},
            json={
                "resolution_disposition": "APPROVED_WITH_EVIDENCE",
                "resolution_notes": "Reviewed source evidence.",
            },
        )
        assert resolved.status_code == 200
        assert resolved.json()["status"] == "RESOLVED"
        assert resolved.json()["resolved_by_user_id"] == "senior-1"
        assert store.verification_result_status == VerificationStatus.NEEDS_REVIEW

        senior_case = ApplicationCase(
            case_id="case-senior",
            applicant_id="APP-QUEUE-002",
            created_by="senior-1",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        await store.create_application_case(senior_case)
        creator_review = _item(case_id="case-senior", initiator="initiator-3")
        await store.enqueue_review_queue_item(creator_review)
        assert (
            await client.post(
                f"/review-queue/{creator_review.review_item_id}/claim",
                headers={"Authorization": "Bearer senior-token"},
            )
        ).status_code == 200
        self_created_resolution = await client.post(
            f"/review-queue/{creator_review.review_item_id}/resolve",
            headers={"Authorization": "Bearer senior-token"},
            json={
                "resolution_disposition": "APPROVED_WITH_EVIDENCE",
                "resolution_notes": "Cannot approve my own case.",
            },
        )
        assert self_created_resolution.status_code == 403

        initiated_by_senior = _item(initiator="senior-1")
        await store.enqueue_review_queue_item(initiated_by_senior)
        assert (
            await client.post(
                f"/review-queue/{initiated_by_senior.review_item_id}/claim",
                headers={"Authorization": "Bearer senior-token"},
            )
        ).status_code == 200
        self_initiated_resolution = await client.post(
            f"/review-queue/{initiated_by_senior.review_item_id}/resolve",
            headers={"Authorization": "Bearer senior-token"},
            json={
                "resolution_disposition": "APPROVED_WITH_EVIDENCE",
                "resolution_notes": "Cannot resolve my own verification.",
            },
        )
        assert self_initiated_resolution.status_code == 403
        assert store.verification_result_status == VerificationStatus.NEEDS_REVIEW


@requires_db
@pytest.mark.asyncio
async def test_review_queue_migration_upgrade_downgrade_and_reupgrade():
    import asyncpg
    from alembic.config import Config

    from alembic import command

    schema = f"aegis_review_{uuid.uuid4().hex}"
    conn = await asyncpg.connect(PG_URL, statement_cache_size=0)
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    previous_schema = os.environ.get("ALEMBIC_SCHEMA")

    def migrate(action: str, revision: str) -> None:
        getattr(command, action)(Config("alembic.ini"), revision)

    try:
        os.environ["ALEMBIC_SCHEMA"] = schema
        await asyncio.to_thread(migrate, "upgrade", "0009_document_evidence_persistence")
        await asyncio.to_thread(migrate, "upgrade", "0010_human_review_workflow")
        assert await conn.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0010_human_review_workflow"
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = $1 "
            "AND indexname IN ('ix_review_queue_status_priority_sla', "
            "'ix_review_queue_case_id', 'ix_review_queue_assigned_user')",
            schema,
        ) == 3
        await asyncio.to_thread(migrate, "downgrade", "0009_document_evidence_persistence")
        await asyncio.to_thread(migrate, "upgrade", "0010_human_review_workflow")
        assert await conn.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0010_human_review_workflow"
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()
