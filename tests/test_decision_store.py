"""
Decision ledger backends. Every test runs against SQLite, and against PostgreSQL too when
TEST_DATABASE_URL is set, e.g.

    docker compose up -d
    TEST_DATABASE_URL=postgresql://aegis:aegis_local_dev@localhost:5433/aegis pytest tests/test_decision_store.py

WARNING: point TEST_DATABASE_URL at a throwaway database. These tests empty the `decisions` table.
"""

import asyncio
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from pydantic import SecretStr

from src.common.config import AppSettings
from src.common.schemas import (
    DecisionRecord,
    LLMAdvisory,
    LLMAdvisoryStatus,
    UnderwritingDecision,
    UnderwritingMemo,
)
from src.engine.decision_store import (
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
        await s.pool.execute("TRUNCATE decisions")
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
