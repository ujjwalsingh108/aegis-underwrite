"""
Decision ledger backends. Every test runs against SQLite, and against PostgreSQL too when
TEST_DATABASE_URL is set, e.g.

    docker compose up -d
    TEST_DATABASE_URL=postgresql://aegis:aegis_local_dev@localhost:5433/aegis pytest tests/test_decision_store.py

WARNING: point TEST_DATABASE_URL at a throwaway database. These tests truncate ledger tables.
"""

import asyncio
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from pydantic import SecretStr

from src.common.config import AppSettings
from src.common.schemas import (
    DecisionRecord,
    DocumentExtractionStatus,
    DocumentFinancialCandidates,
    FinancialFigureCandidate,
    LLMAdvisory,
    LLMAdvisoryStatus,
    StoredDocumentExtraction,
    UnderwritingDecision,
    UnderwritingMemo,
)
from src.engine.decision_store import (
    DocumentExtractionForbiddenError,
    DocumentExtractionNotConfirmableError,
    PostgresDecisionStore,
    SQLiteDecisionStore,
    create_decision_store,
)

PG_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
BACKENDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(
    not PG_URL, reason="TEST_DATABASE_URL not set"))]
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


@pytest.fixture(params=BACKENDS)
async def store(request):
    if request.param == "sqlite":
        s = SQLiteDecisionStore(":memory:")
        await s.aopen()
    else:
        s = PostgresDecisionStore(PG_URL, min_size=1, max_size=3)
        await s.aopen()
        await s.pool.execute("TRUNCATE decisions, document_extractions")
    yield s
    await s.aclose()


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
    with pytest.raises((sqlite3.IntegrityError, asyncpg.UniqueViolationError)):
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


@pytest.mark.skipif(not PG_URL, reason="TEST_DATABASE_URL not set")
async def test_concurrent_cold_starts_create_schema_once():
    """Several Modal containers starting together must not race on CREATE TABLE."""
    stores = [PostgresDecisionStore(PG_URL, min_size=0, max_size=1) for _ in range(5)]
    await asyncio.gather(*(s.aopen() for s in stores))
    assert all([await s.aping() for s in stores])
    await asyncio.gather(*(s.aclose() for s in stores))


def _settings(**kwargs) -> AppSettings:
    return AppSettings(_env_file=None, **kwargs)  # type: ignore[call-arg]


def test_factory_picks_backend_from_settings():
    assert isinstance(create_decision_store(_settings(database_url=None)), SQLiteDecisionStore)
    pg = create_decision_store(
        _settings(database_url=SecretStr("postgresql://u:p@db.example.com/aegis"), db_pool_max_size=7)
    )
    assert isinstance(pg, PostgresDecisionStore)
    assert pg._max_size == 7
