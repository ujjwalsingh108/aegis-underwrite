import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request
from httpx import ASGITransport, AsyncClient

from src.api.auth import AuthenticatedUser, UserRole, get_current_user
from src.api.main import (
    app,
    get_document_storage,
    get_malware_scanner,
    get_store,
)
from src.common.config import settings
from src.common.logger import correlation_id_ctx, request_id_ctx
from src.common.telemetry import MetricsRegistry, metrics_registry
from src.engine.decision_store import PostgresDecisionStore


class FakeStore:
    def __init__(self, *, database_ready: bool = True):
        self.database_ready = database_ready

    async def aping(self) -> bool:
        return self.database_ready

    async def outbox_backlog_counts(self) -> dict[str, int]:
        return {"pending_count": 3, "dead_letter_count": 1}


class FakeStorage:
    def __init__(self, *, healthy: bool = True):
        self.healthy = healthy

    def head_bucket(self) -> None:
        if not self.healthy:
            raise RuntimeError("private bucket endpoint credentials must not escape")


class FakeScanner:
    def __init__(self, *, healthy: bool = True):
        self.healthy = healthy

    def health_check(self) -> bool:
        return self.healthy


def _authenticated_user(role: UserRole) -> AuthenticatedUser:
    return AuthenticatedUser(
        user_id=f"operator-{role.value.lower()}",
        role=role,
        email="operator@example.test",
        display_name="Test Operator",
        mfa_enabled=True,
        mfa_verified=True,
        mfa_claim_present=True,
        auth_time=int(datetime.now(timezone.utc).timestamp()),
        jti=f"test-{role.value.lower()}",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


@pytest.fixture
def api_dependencies():
    previous_overrides = dict(app.dependency_overrides)
    store = FakeStore()
    storage = FakeStorage()
    scanner = FakeScanner()

    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_document_storage] = lambda: storage
    app.dependency_overrides[get_malware_scanner] = lambda: scanner

    async def current_user(request: Request) -> AuthenticatedUser:
        role_by_token = {
            "Bearer admin-test": UserRole.ADMIN,
            "Bearer auditor-test": UserRole.AUDITOR,
            "Bearer underwriter-test": UserRole.UNDERWRITER,
        }
        role = role_by_token.get(request.headers.get("authorization", ""))
        if role is None:
            raise HTTPException(status_code=401, detail="Invalid bearer token.")
        return _authenticated_user(role)

    app.dependency_overrides[get_current_user] = current_user
    try:
        yield SimpleNamespace(store=store, storage=storage, scanner=scanner)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


@pytest.fixture(autouse=True)
def clear_metrics():
    metrics_registry.reset()
    yield
    metrics_registry.reset()


@pytest.mark.asyncio
async def test_ready_reports_components_without_configuration_values(
    api_dependencies, monkeypatch
):
    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "neon_storage_bucket", "private-bucket-secret")
    monkeypatch.setattr(
        settings, "aws_endpoint_url_s3", "https://private-storage-secret.example"
    )
    monkeypatch.setattr(settings, "aws_access_key_id", "private-access-secret")
    monkeypatch.setattr(settings, "aws_secret_access_key", "private-secret-key")
    monkeypatch.setattr(settings, "clamav_host", None)
    monkeypatch.setattr(settings, "sanctions_provider_mode", "local_watchlist")
    monkeypatch.setattr(settings, "fraud_provider_mode", "local_forensics")
    monkeypatch.setattr(settings, "ubo_provider_mode", "local_graph")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/ready",
            headers={
                "X-Request-ID": "request-13",
                "X-Correlation-ID": "correlation-13",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["database"]["status"] == "HEALTHY"
    assert payload["database"]["latency_ms"] >= 0
    assert payload["object_storage"]["status"] == "HEALTHY"
    assert payload["malware_scanner"]["status"] == "LOCAL_HEURISTIC_DEV_ONLY"
    assert payload["verification_providers"]["kyc"]["status"] == "LOCAL_DETERMINISTIC_DEV_ONLY"
    assert set(payload["verification_providers"]) == {
        "kyc", "sanctions_pep", "fraud", "ubo",
    }
    assert payload["outbox"] == {
        "status": "HEALTHY",
        "pending_count": 3,
        "dead_letter_count": 1,
    }
    assert payload["workflow_capabilities"] == {
        "can_upload_documents": True,
        "can_evaluate_cases": True,
        "can_finalize_cases": True,
    }
    serialized = json.dumps(payload)
    assert "private-bucket-secret" not in serialized
    assert "private-storage-secret.example" not in serialized
    assert "private-access-secret" not in serialized
    assert "private-secret-key" not in serialized
    assert "credentials" not in serialized.lower()
    assert "database_url" not in serialized.lower()


@pytest.mark.asyncio
async def test_ready_reports_unconfigured_dependencies_and_degraded_capabilities(
    api_dependencies, monkeypatch
):
    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "neon_storage_bucket", None)
    monkeypatch.setattr(settings, "clamav_host", None)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/ready")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["object_storage"]["status"] == "NOT_CONFIGURED"
    assert payload["workflow_capabilities"]["can_upload_documents"] is False
    assert payload["workflow_capabilities"]["can_evaluate_cases"] is False


@pytest.mark.asyncio
async def test_ready_fails_closed_for_database_and_required_staging_dependencies(
    api_dependencies, monkeypatch
):
    monkeypatch.setattr(settings, "environment", "staging")
    monkeypatch.setattr(settings, "neon_storage_bucket", "private-bucket-secret")
    monkeypatch.setattr(settings, "clamav_host", "clamav-internal-secret")
    api_dependencies.storage.healthy = False
    api_dependencies.scanner.healthy = False

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        required_dependency_response = await client.get("/ready")
        api_dependencies.store.database_ready = False
        database_response = await client.get("/ready")

    assert required_dependency_response.status_code == 503
    assert required_dependency_response.json()["status"] == "not_ready"
    assert database_response.status_code == 503
    body = json.dumps(database_response.json())
    assert "private-bucket-secret" not in body
    assert "clamav-internal-secret" not in body
    assert "credentials" not in body.lower()


def test_metrics_registry_supports_counter_gauge_summary_and_rejects_pii_labels():
    registry = MetricsRegistry()
    registry.inc_counter(
        "aegis_http_requests_total",
        {"method": "GET", "route": "/health", "status_class": "2xx"},
    )
    registry.set_gauge("aegis_outbox_pending_events", 4)
    registry.observe(
        "aegis_http_request_duration_ms", 10,
        {"method": "GET", "route": "/health"},
    )
    registry.observe(
        "aegis_http_request_duration_ms", 30,
        {"method": "GET", "route": "/health"},
    )

    snapshot = registry.snapshot()
    assert snapshot["counters"]["aegis_http_requests_total"][0]["value"] == 1
    assert snapshot["gauges"]["aegis_outbox_pending_events"][0]["value"] == 4
    summary = snapshot["summaries"]["aegis_http_request_duration_ms"][0]
    assert summary["count"] == 2 and summary["sum"] == 40
    assert "aegis_http_request_duration_ms_count" in registry.prometheus_text()

    expected_labels = {
        "method": "GET",
        "route": "/cases/{case_id}",
        "status_class": "2xx",
    }
    for disallowed_key in ("case_id", "user_id", "applicant_id", "pan", "email", "token"):
        with pytest.raises(ValueError, match="requires labels"):
            registry.inc_counter(
                "aegis_http_requests_total",
                {**expected_labels, disallowed_key: "sensitive-value"},
            )
    with pytest.raises(ValueError, match="PII"):
        registry.inc_counter(
            "aegis_document_scans_total",
            {"scanner_id": "ABCDE1234F", "outcome": "CLEAN"},
        )


@pytest.mark.asyncio
async def test_metrics_and_ops_summary_enforce_admin_auditor_roles(api_dependencies):
    metrics_registry.inc_counter(
        "aegis_document_scans_total",
        {"scanner_id": "clamav", "outcome": "CLEAN"},
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/metrics")).status_code == 401
        assert (
            await client.get("/metrics", headers={"Authorization": "Bearer underwriter-test"})
        ).status_code == 403
        assert (await client.get("/admin/ops/summary")).status_code == 401
        for token in ("admin-test", "auditor-test"):
            headers = {"Authorization": f"Bearer {token}"}
            metric_response = await client.get("/metrics", headers=headers)
            summary_response = await client.get("/admin/ops/summary", headers=headers)
            assert metric_response.status_code == 200
            assert metric_response.headers["content-type"].startswith("text/plain; version=0.0.4")
            assert "aegis_document_scans_total" in metric_response.text
            assert summary_response.status_code == 200
            assert "readiness" in summary_response.json()
            assert "metrics" in summary_response.json()
        assert (
            await client.get(
                "/admin/ops/summary",
                headers={"Authorization": "Bearer underwriter-test"},
            )
        ).status_code == 403


@pytest.mark.asyncio
async def test_correlation_ids_reach_response_headers_and_outbox_payload(api_dependencies):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/health",
            headers={"X-Request-ID": "request-13", "X-Correlation-ID": "correlation-13"},
        )
    assert response.json() == {"status": "alive"}
    assert response.headers["X-Request-ID"] == "request-13"
    assert response.headers["X-Correlation-ID"] == "correlation-13"

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        rejected_ids = await client.get(
            "/health",
            headers={
                "X-Request-ID": "ABCDE1234F",
                "X-Correlation-ID": "header.payload.signature",
            },
        )
    assert rejected_ids.headers["X-Request-ID"] != "ABCDE1234F"
    assert rejected_ids.headers["X-Correlation-ID"] == rejected_ids.headers["X-Request-ID"]

    request_token = request_id_ctx.set("request-13")
    correlation_token = correlation_id_ctx.set("correlation-13")
    conn = SimpleNamespace(execute=AsyncMock(return_value="INSERT 0 1"))
    try:
        await PostgresDecisionStore._enqueue_outbox_event(
            conn,
            aggregate_type="CASE",
            aggregate_id="case-safe-id",
            event_type="CASE_EVALUATED",
            idempotency_key="eval-safe-id",
            payload={"case_id": "case-safe-id", "status": "EVALUATED"},
            created_at=datetime.now(timezone.utc),
        )
    finally:
        correlation_id_ctx.reset(correlation_token)
        request_id_ctx.reset(request_token)

    outbox_payload = json.loads(conn.execute.await_args.args[6])
    assert outbox_payload["request_id"] == "request-13"
    assert outbox_payload["correlation_id"] == "correlation-13"
