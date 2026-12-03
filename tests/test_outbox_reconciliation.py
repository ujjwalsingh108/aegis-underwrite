import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.common.identity_schemas import AuditActorRole
from src.engine.decision_store import PostgresDecisionStore
from src.engine.outbox import (
    InMemoryOutboxStore,
    OutboxDispatcher,
    OutboxEvent,
    OutboxStatus,
    WebhookOutboxSink,
)
from src.vision.document_service import (
    DocumentService,
    RetentionReconciliationReport,
    StorageObject,
)
from tests.conftest import PG_URL, requires_db

UTC = timezone.utc


def _outbox_event(now: datetime, *, max_attempts: int = 2) -> OutboxEvent:
    return OutboxEvent(
        aggregate_type="CASE",
        aggregate_id="case-1",
        event_type="CASE_FINALIZED",
        idempotency_key="case-finalized:decision-1",
        payload_json={
            "case_id": "case-1",
            "decision_id": "decision-1",
            "status": "APPROVE",
        },
        max_attempts=max_attempts,
        next_attempt_at=now,
        created_at=now,
    )


@pytest.mark.asyncio
async def test_outbox_dispatch_retries_with_backoff_then_audits_dead_letter():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    event = _outbox_event(now)
    store = InMemoryOutboxStore([event])

    class FailingSink:
        async def deliver(self, unused_event):
            raise TimeoutError("downstream timeout")

    dispatcher = OutboxDispatcher(store, FailingSink())
    first = await dispatcher.dispatch_due(now=now)
    saved = store.events[event.event_id]
    assert first == {"claimed": 1, "delivered": 0, "retryable": 1, "dead_lettered": 0}
    assert saved.status == OutboxStatus.FAILED_RETRYABLE
    assert saved.attempt_count == 1
    assert saved.next_attempt_at == now + timedelta(seconds=30)
    assert saved.last_error_code == "TimeoutError"

    second = await dispatcher.dispatch_due(now=saved.next_attempt_at)
    saved = store.events[event.event_id]
    assert second == {"claimed": 1, "delivered": 0, "retryable": 0, "dead_lettered": 1}
    assert saved.status == OutboxStatus.DEAD_LETTER
    assert saved.attempt_count == 2
    assert store.audit_events[0].event_type == "OUTBOX_EVENT_DEAD_LETTERED"
    assert store.audit_events[0].actor_role == AuditActorRole.SYSTEM
    assert store.audit_events[0].actor_user_id is None


@pytest.mark.asyncio
async def test_outbox_payload_writer_rejects_non_allowlisted_fields():
    class CaptureConnection:
        args = None

        async def execute(self, query, *args):
            self.args = args

    conn = CaptureConnection()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    await PostgresDecisionStore._enqueue_outbox_event(
        conn,
        aggregate_type="CASE",
        aggregate_id="case-1",
        event_type="CASE_EVALUATED",
        idempotency_key="case-evaluated:evaluation-1",
        payload={"case_id": "case-1", "status": "APPROVE"},
        created_at=now,
    )
    assert conn.args is not None
    assert '"case_id"' in conn.args[5]
    assert "PAN" not in conn.args[5]

    with pytest.raises(ValueError, match="PII-safe allowlist"):
        await PostgresDecisionStore._enqueue_outbox_event(
            conn,
            aggregate_type="CASE",
            aggregate_id="case-1",
            event_type="CASE_EVALUATED",
            idempotency_key="case-evaluated:evaluation-2",
            payload={"case_id": "case-1", "applicant_pan": "ABCDE1234F"},
            created_at=now,
        )


@pytest.mark.asyncio
async def test_webhook_sink_uses_idempotency_header_and_bounded_timeout(monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    event = _outbox_event(now)
    observed = {}

    class Response:
        def raise_for_status(self):
            observed["status_checked"] = True

    class Client:
        def __init__(self, *, timeout):
            observed["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def post(self, url, *, headers, json):
            observed.update({"url": url, "headers": headers, "body": json})
            return Response()

    monkeypatch.setattr("src.engine.outbox.httpx.AsyncClient", Client)
    await WebhookOutboxSink("https://events.example.test/hook", timeout_seconds=4).deliver(event)

    assert observed["timeout"] == 4
    assert observed["headers"] == {"X-Idempotency-Key": event.idempotency_key}
    assert observed["status_checked"] is True
    assert "payload" in observed["body"]


@requires_db
@pytest.mark.asyncio
async def test_outbox_event_insert_obeys_transaction_rollback_and_commit(pg_store):
    now = datetime.now(UTC)
    with pytest.raises(RuntimeError, match="force rollback"):
        async with pg_store.pool.acquire() as conn, conn.transaction():
            await PostgresDecisionStore._enqueue_outbox_event(
                conn,
                aggregate_type="CASE",
                aggregate_id="case-rollback",
                event_type="CASE_EVALUATED",
                idempotency_key="case-evaluated:rollback",
                payload={"case_id": "case-rollback", "status": "APPROVE"},
                created_at=now,
            )
            raise RuntimeError("force rollback")
    assert await pg_store.pool.fetchval(
        "SELECT count(*) FROM outbox_events WHERE aggregate_id = 'case-rollback'"
    ) == 0

    async with pg_store.pool.acquire() as conn, conn.transaction():
        await PostgresDecisionStore._enqueue_outbox_event(
            conn,
            aggregate_type="CASE",
            aggregate_id="case-commit",
            event_type="CASE_FINALIZED",
            idempotency_key="case-finalized:commit",
            payload={"case_id": "case-commit", "status": "APPROVE"},
            created_at=now,
        )
    saved = await pg_store.pool.fetchrow(
        "SELECT payload_json::text AS payload FROM outbox_events "
        "WHERE aggregate_id = 'case-commit'"
    )
    assert saved is not None
    assert '"case_id":"case-commit"' in saved["payload"]
    assert "PAN" not in saved["payload"]


class _RetentionStore:
    def __init__(self):
        self.expired_documents = [
            SimpleNamespace(
                document_id="doc-broken",
                object_key="verified/doc-broken/file.pdf",
                quarantine_object_key="quarantine/doc-broken/file.pdf",
            ),
            SimpleNamespace(
                document_id="doc-good",
                object_key="verified/doc-good/file.pdf",
                quarantine_object_key=None,
            ),
        ]
        self.deleted_documents = []
        self.deleted_snapshots = []
        self.audit_events = []

    async def list_expired_case_snapshot_ids(self, now):
        return ["snapshot-broken", "snapshot-good"]

    async def delete_expired_case_snapshot(self, snapshot_id, now):
        if snapshot_id == "snapshot-broken":
            raise OSError("database unavailable")
        self.deleted_snapshots.append(snapshot_id)
        return True

    async def list_expired_document_extractions(self, now):
        return self.expired_documents

    async def delete_expired_document_extraction(self, document_id, now):
        self.deleted_documents.append(document_id)
        return True

    async def append_security_audit_event(self, event):
        self.audit_events.append(event)

    async def list_referenced_document_object_keys(self):
        return {"verified/referenced/kept.pdf"}


class _RetentionStorage:
    def __init__(self):
        self.deleted = []
        self.listed = {
            "verified/": [
                StorageObject("verified/referenced/kept.pdf", datetime(2025, 1, 1, tzinfo=UTC)),
                StorageObject("verified/orphan/old.pdf", datetime(2025, 1, 1, tzinfo=UTC)),
                StorageObject("verified/fresh/new.pdf", datetime(2026, 1, 2, tzinfo=UTC)),
            ],
            "quarantine/": [],
        }

    def delete_document(self, object_key):
        if object_key == "quarantine/doc-broken/file.pdf":
            raise OSError("object store unavailable")
        self.deleted.append(object_key)

    def list_objects(self, prefix):
        return self.listed[prefix]


@pytest.mark.asyncio
async def test_retention_cleanup_isolates_failed_items_and_preserves_metadata():
    now = datetime(2026, 1, 2, tzinfo=UTC)
    store = _RetentionStore()
    storage = _RetentionStorage()

    report = await DocumentService.cleanup_expired_artifacts(store, storage, now=now)

    assert report.snapshots_deleted == 1
    assert report.documents_deleted == 1
    assert "doc-broken" not in store.deleted_documents
    assert "doc-good" in store.deleted_documents
    assert any(item["item_type"] == "document_object" for item in report.failed_items)
    assert "verified/doc-good/file.pdf" in storage.deleted


@pytest.mark.asyncio
async def test_orphan_reconciliation_deletes_only_old_unreferenced_objects_and_audits():
    now = datetime(2026, 1, 2, tzinfo=UTC)
    store = _RetentionStore()
    storage = _RetentionStorage()

    report = await DocumentService.reconcile_orphan_objects(
        store, storage, grace_period_minutes=60, now=now
    )

    assert isinstance(report, RetentionReconciliationReport)
    assert report.orphans_deleted == 1
    assert storage.deleted == ["verified/orphan/old.pdf"]
    assert store.audit_events[0].event_type == "STORAGE_ORPHANS_RECONCILED"
    assert store.audit_events[0].actor_role == AuditActorRole.SYSTEM


@requires_db
@pytest.mark.asyncio
async def test_outbox_migration_0012_0013_round_trip_in_isolated_schema():
    import asyncpg
    from alembic.config import Config

    from alembic import command

    schema = f"aegis_outbox_{uuid.uuid4().hex}"
    conn = await asyncpg.connect(PG_URL, statement_cache_size=0)
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    previous_schema = os.environ.get("ALEMBIC_SCHEMA")

    def migrate(action: str, revision: str) -> None:
        getattr(command, action)(Config("alembic.ini"), revision)

    try:
        os.environ["ALEMBIC_SCHEMA"] = schema
        await asyncio.to_thread(migrate, "upgrade", "0012_atomic_finalization_ledger")
        await asyncio.to_thread(migrate, "upgrade", "0013_outbox_queue_reconciliation")
        assert await conn.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0013_outbox_queue_reconciliation"
        assert await conn.fetchval(f'SELECT count(*) FROM "{schema}".outbox_events') == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = $1 "
            "AND indexname IN ('ix_outbox_events_status_next_attempt', "
            "'ix_outbox_events_aggregate')",
            schema,
        ) == 2
        await asyncio.to_thread(migrate, "downgrade", "0012_atomic_finalization_ledger")
        await asyncio.to_thread(migrate, "upgrade", "0013_outbox_queue_reconciliation")
        assert await conn.fetchval(
            f'SELECT version_num FROM "{schema}".alembic_version'
        ) == "0013_outbox_queue_reconciliation"
        assert await conn.fetchval(f'SELECT count(*) FROM "{schema}".outbox_events') == 0
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()
