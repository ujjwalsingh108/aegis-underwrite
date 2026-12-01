import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import asyncpg
import pytest

from src.common.schemas import ApplicationCase, ApplicationCaseState
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationResult,
    VerificationStatus,
    VerificationType,
)
from src.engine.decision_store import (
    ApplicationCaseNotFoundError,
    InvalidVerificationTransitionError,
    VerificationIdempotencyConflictError,
    VerificationRequestNotFoundError,
)


async def _create_case(store, applicant_id: str = "APP-VERIFY") -> str:
    now = datetime.now(timezone.utc)
    case = ApplicationCase(
        case_id=f"case-{uuid4().hex}",
        applicant_id=applicant_id,
        created_by="underwriter-svc",
        created_at=now,
        updated_at=now,
        state=ApplicationCaseState.DRAFT,
    )
    await store.create_application_case(case)
    return case.case_id


def _request(case_id: str, *, key: str = "key-1", applicant_id: str = "APP-VERIFY"):
    return VerificationRequest(
        case_id=case_id,
        applicant_id=applicant_id,
        verification_type=VerificationType.SANCTIONS,
        requesting_service="underwriting-api",
        requested_at=datetime.now(timezone.utc),
        idempotency_key=key,
        requested_attributes={"name_match": True},
    )


def _result(
    request: VerificationRequest,
    status: VerificationStatus,
    *,
    result_id: str | None = None,
    checked_at: datetime | None = None,
) -> VerificationResult:
    checked = checked_at or datetime.now(timezone.utc)
    return VerificationResult(
        verification_result_id=result_id or f"result-{uuid4().hex}",
        case_id=request.case_id,
        verification_request_id=request.verification_request_id,
        verification_type=request.verification_type,
        provider_id="test-adapter",
        adapter_version="test",
        status=status,
        checked_at=checked,
        expires_at=checked + timedelta(hours=1),
        source_trust_level=SourceTrustLevel.SERVER_NORMALIZED,
    )


async def test_verification_request_idempotency_and_case_scoping(pg_store):
    case_id = await _create_case(pg_store)
    request = _request(case_id)
    first = await pg_store.create_verification_request(request)
    retry = await pg_store.create_verification_request(
        request.model_copy(update={"verification_request_id": f"retry-{uuid4().hex}"})
    )
    assert retry == first
    assert await pg_store.get_verification_request(case_id, first.verification_request_id) == first
    assert await pg_store.list_verification_requests(case_id) == [first]
    assert len(await pg_store.list_verification_history(case_id)) == 1

    changed = request.model_copy(update={"requested_attributes": {"different": "value"}})
    with pytest.raises(VerificationIdempotencyConflictError):
        await pg_store.create_verification_request(changed)
    with pytest.raises(ApplicationCaseNotFoundError):
        await pg_store.create_verification_request(_request("missing-case"))


async def test_concurrent_idempotent_request_creation_is_serialized(pg_store):
    case_id = await _create_case(pg_store)
    request = _request(case_id, key="concurrent-key")
    retries = [
        request.model_copy(update={"verification_request_id": f"retry-{index}-{uuid4().hex}"})
        for index in range(6)
    ]
    created = await asyncio.gather(
        *(pg_store.create_verification_request(item) for item in retries)
    )
    assert len({item.verification_request_id for item in created}) == 1
    assert len(await pg_store.list_verification_history(case_id)) == 1


async def test_database_enforces_idempotency_and_case_bound_foreign_keys(pg_store):
    case_id = await _create_case(pg_store)
    other_case = await _create_case(pg_store, "APP-OTHER")
    request = await pg_store.create_verification_request(_request(case_id, key="unique-key"))
    with pytest.raises(asyncpg.UniqueViolationError):
        await pg_store.pool.execute(
            """
            INSERT INTO verification_requests (
                verification_request_id, case_id, applicant_id, verification_type,
                jurisdiction, requested_attributes, requesting_service, requested_at,
                idempotency_key, request_fingerprint, provider_routing_metadata
            ) VALUES ($1, $2, $3, $4, 'IN', '{}'::jsonb, 'test', now(),
                      'unique-key', 'different-fingerprint', '{}'::jsonb)
            """,
            f"duplicate-{uuid4().hex}",
            case_id,
            "APP-VERIFY",
            VerificationType.SANCTIONS.value,
        )

    checked_at = datetime.now(timezone.utc)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await pg_store.pool.execute(
            """
            INSERT INTO verification_results (
                verification_result_id, case_id, verification_request_id,
                verification_type, provider_id, adapter_version, status,
                evidence_refs, match_details, checked_at, expires_at, review_status,
                normalization_metadata, source_trust_level
            ) VALUES ($1, $2, $3, 'SANCTIONS', 'adapter', '1', 'CLEAR',
                      '[]'::jsonb, '{}'::jsonb, $4, $5, 'NOT_REQUIRED',
                      '{}'::jsonb, 'SERVER_NORMALIZED')
            """,
            f"cross-case-{uuid4().hex}",
            other_case,
            request.verification_request_id,
            checked_at,
            checked_at + timedelta(hours=1),
        )


async def test_verification_result_transitions_are_atomic_and_case_isolated(pg_store):
    case_id = await _create_case(pg_store)
    request = await pg_store.create_verification_request(_request(case_id))
    clear = _result(request, VerificationStatus.CLEAR, result_id="result-clear")
    assert await pg_store.append_verification_result(clear) == clear
    assert await pg_store.append_verification_result(clear) == clear

    invalid_transition = _result(
        request, VerificationStatus.MATCH, result_id="result-invalid"
    )
    with pytest.raises(InvalidVerificationTransitionError):
        await pg_store.append_verification_result(invalid_transition)
    assert len(await pg_store.list_verification_history(case_id)) == 2
    assert [r.status for r in await pg_store.list_latest_verification_results(case_id)] == [
        VerificationStatus.CLEAR
    ]

    expired = _result(
        request,
        VerificationStatus.EXPIRED,
        result_id="result-expired",
        checked_at=clear.checked_at + timedelta(minutes=1),
    )
    await pg_store.append_verification_result(expired)
    assert [r.status for r in await pg_store.list_latest_verification_results(case_id)] == [
        VerificationStatus.EXPIRED
    ]
    history = await pg_store.list_verification_history(case_id)
    assert [(item.from_status, item.to_status) for item in history] == [
        (VerificationStatus.NOT_STARTED, VerificationStatus.PENDING),
        (VerificationStatus.PENDING, VerificationStatus.CLEAR),
        (VerificationStatus.CLEAR, VerificationStatus.EXPIRED),
    ]

    other_case = await _create_case(pg_store, "APP-OTHER")
    cross_case_result = _result(
        request, VerificationStatus.CLEAR, result_id="result-cross-case"
    ).model_copy(update={"case_id": other_case})
    with pytest.raises(VerificationRequestNotFoundError):
        await pg_store.append_verification_result(cross_case_result)
    assert await pg_store.list_latest_verification_results(other_case) == []
