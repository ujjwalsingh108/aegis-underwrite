"""
API integration tests: auth/RBAC, validation, the end-to-end decision flow, the decision ledger,
document upload and error sanitisation.
"""

from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from PIL import Image

from src.api.main import app, get_orchestrator, get_store
from src.api.middleware import underwriting_limiter
from src.common.config import settings
from src.common.schemas import (
    DocumentFinancialCandidates,
    FinancialFigureCandidate,
    UnderwritingMemo,
)
from src.engine.orchestrator import PipelineOrchestrator
from tests.conftest import LEDGER_TABLES, PG_URL, requires_db

ADMIN = {"X-API-Key": settings.master_api_key.get_secret_value()}
UNDERWRITER = {"X-API-Key": settings.underwriter_api_key.get_secret_value()}
AUDITOR = {"X-API-Key": settings.auditor_api_key.get_secret_value()}


@pytest.mark.asyncio
async def test_unverified_case_cannot_be_evaluated_or_finalized():
    store = MagicMock()
    store.aping = AsyncMock()
    store.get_application_case = AsyncMock(return_value=MagicMock(created_by="underwriter-svc"))
    snapshot = MagicMock(snapshot_id="snapshot-1", income_result=MagicMock())
    store.get_case_snapshot = AsyncMock(return_value=snapshot)
    store.get_case_evaluation = AsyncMock(return_value=MagicMock(snapshot_id="snapshot-1"))
    store.save_case_evaluation = AsyncMock()
    store.finalize_application_case = AsyncMock()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_orchestrator] = lambda: PipelineOrchestrator(store, llm_enabled=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ready = await client.get("/ready")
            assert ready.json()["independent_verification"] == "unavailable"
            for role in (UNDERWRITER, ADMIN):
                evaluated = await client.post("/cases/case-1/evaluate", headers=role)
                finalized = await client.post("/cases/case-1/finalize", json={}, headers=role)
                assert evaluated.status_code == finalized.status_code == 503
                assert "Independent KYC" in evaluated.json()["detail"]
            override = await client.post(
                "/cases/case-1/finalize",
                json={
                    "decision": "CONDITIONAL_APPROVAL",
                    "approved_loan_amount": 1000,
                    "reason": "reviewed",
                },
                headers=ADMIN,
            )
            assert override.status_code == 503
    finally:
        app.dependency_overrides.pop(get_store, None)
        app.dependency_overrides.pop(get_orchestrator, None)
    store.save_case_evaluation.assert_not_awaited()
    store.finalize_application_case.assert_not_awaited()


@pytest.fixture
def client(monkeypatch):
    if not PG_URL:
        pytest.skip(requires_db.kwargs["reason"])
    # Test the pre-existing downstream rules independently of the verification gate.
    monkeypatch.setattr(
        "src.engine.orchestrator.PipelineOrchestrator._require_independent_verification",
        staticmethod(lambda: None),
    )
    underwriting_limiter.reset()
    with TestClient(app) as c:
        c.portal.call(app.state.store.pool.execute, f"TRUNCATE {LEDGER_TABLES}")
        yield c


class _FakeDocumentStorage:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def document_object_key(self, document_id: str, filename: str) -> str:
        return f"underwriting-documents/{document_id}/{filename}"

    def put_document(self, object_key: str, content_type: str, content: bytes) -> None:
        self.objects[object_key] = content

    def get_document(self, object_key: str) -> bytes:
        return self.objects[object_key]

    def delete_document(self, object_key: str) -> None:
        self.objects.pop(object_key, None)


class _FailingDocumentStorage(_FakeDocumentStorage):
    def __init__(self):
        super().__init__()
        self.document_id: str | None = None

    def document_object_key(self, document_id: str, filename: str) -> str:
        self.document_id = document_id
        return super().document_object_key(document_id, filename)

    def put_document(self, object_key: str, content_type: str, content: bytes) -> None:
        self.objects[object_key] = content
        raise RuntimeError("storage unavailable")


def _png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (32, 32), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def test_health_and_ready_are_public(client):
    assert client.get("/health").json()["status"] == "ok"
    ready = client.get("/ready")
    assert ready.status_code == 200 and ready.json()["status"] == "ready"
    assert "X-Request-ID" in ready.headers
    assert ready.headers["X-Content-Type-Options"] == "nosniff"


def test_request_id_is_propagated(client):
    response = client.get("/health", headers={"X-Request-ID": "trace-abc-123"})
    assert response.headers["X-Request-ID"] == "trace-abc-123"


def test_underwrite_requires_valid_key(client, underwrite_payload):
    assert client.post("/cases", json=underwrite_payload).status_code in (401, 403)
    bad = client.post("/cases", json=underwrite_payload, headers={"X-API-Key": "nope"})
    assert bad.status_code == 401


def test_auditor_cannot_underwrite(client, underwrite_payload):
    response = client.post("/cases", json=underwrite_payload, headers=AUDITOR)
    assert response.status_code == 403


@pytest.mark.parametrize(
    "path", ["/underwrite", "/underwrite/pdf", "/underwrite/document", "/underwrite/document/confirm"]
)
def test_direct_decision_routes_are_disabled(client, underwrite_payload, path):
    assert client.post(path, json=underwrite_payload, headers=ADMIN).status_code == 410


def test_document_extraction_requires_configured_storage(client):
    response = client.post(
        "/documents/extract",
        files={"file": ("statement.png", _png_bytes(), "image/png")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 503


def test_document_extraction_requires_supported_file_type_when_storage_is_ready(
    client, monkeypatch
):
    app.state.document_storage = _FakeDocumentStorage()
    response = client.post(
        "/documents/extract",
        files={"file": ("statement.txt", b"not a document", "text/plain")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 415


def test_storage_failure_does_not_leave_an_extraction_record(client, monkeypatch):
    storage = _FailingDocumentStorage()
    app.state.document_storage = storage
    monkeypatch.setattr(
        "src.api.main.extract_document_candidates",
        AsyncMock(return_value=DocumentFinancialCandidates()),
    )

    response = client.post(
        "/documents/extract",
        files={"file": ("statement.png", _png_bytes(), "image/png")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 503
    assert storage.objects == {}
    assert storage.document_id is not None
    assert client.get(
        f"/documents/{storage.document_id}", headers=UNDERWRITER
    ).status_code == 404


def test_document_candidates_require_confirmation_before_underwriting(
    client, underwrite_payload, monkeypatch
):
    storage = _FakeDocumentStorage()
    app.state.document_storage = storage
    candidates = DocumentFinancialCandidates(
        monthly_income=FinancialFigureCandidate(
            value=999999.0,
            currency="USD",
            period="monthly",
            confidence=0.99,
            page_number=1,
            evidence="Monthly income: $999,999",
        )
    )
    extractor = AsyncMock(return_value=candidates)
    monkeypatch.setattr("src.api.main.extract_document_candidates", extractor)

    uploaded = _png_bytes()
    response = client.post(
        "/documents/extract",
        files={"file": ("folder\\statement.png", uploaded, "image/png")},
        headers=UNDERWRITER,
    )
    assert response.status_code == 200, response.text
    extraction = response.json()
    document_id = extraction["document_id"]
    assert extraction["filename"] == "statement.png"
    assert extraction["candidates"]["monthly_income"]["value"] == 999999.0
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0

    fetched = client.get(f"/documents/{document_id}", headers=UNDERWRITER)
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "PENDING_CONFIRMATION"

    confirmed = client.post(
        "/underwrite/document/confirm",
        json={"document_id": document_id, "application": underwrite_payload},
        headers=UNDERWRITER,
    )
    assert confirmed.status_code == 410, confirmed.text
    assert client.get(f"/documents/{document_id}", headers=UNDERWRITER).json()["status"] == (
        "PENDING_CONFIRMATION"
    )


def test_unknown_decision_is_404(client):
    assert client.get("/decisions/does-not-exist", headers=AUDITOR).status_code == 404


def test_unhandled_errors_are_sanitized(client, underwrite_payload, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(app.state.store, "create_application_case", boom)
    response = client.post("/cases", json=underwrite_payload, headers=UNDERWRITER)
    assert response.status_code == 500
    assert "secret internal detail" not in response.text
    assert response.json()["request_id"]


def test_rate_limit(client, underwrite_payload, monkeypatch):
    monkeypatch.setattr(underwriting_limiter, "limit", 2)
    codes = [
        client.post("/cases", json=underwrite_payload, headers=UNDERWRITER).status_code
        for _ in range(3)
    ]
    assert codes == [200, 200, 429]


def _months(count):
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().replace(day=1)
    result = []
    for _ in range(count):
        today = (today - timedelta(days=1)).replace(day=1)
        result.append(today.isoformat())
    return result


def _salary_evidence(payslip_id, bank_id):
    source = lambda document_id: {"document_id": document_id, "page_number": 1}  # noqa: E731
    months = _months(6)
    return {
        "months": [
            {
                "month": month,
                "payslip_net": "9500",
                "payslip_variable_net": "0",
                "payslip_source": source(payslip_id),
                "bank_salary_credit": "9500",
                "bank_variable_net": "0",
                "bank_source": source(bank_id),
                "is_employer_transfer": True,
                "unexplained_gap_over_30_days": False,
            }
            for month in months[:3]
        ],
        "bank_statement_months": [
            {"month": month, "source": source(bank_id)} for month in months
        ],
    }


def _case_with_documents(client, monkeypatch):
    app.state.document_storage = _FakeDocumentStorage()
    monkeypatch.setattr(
        "src.api.main.extract_document_candidates",
        AsyncMock(return_value=DocumentFinancialCandidates(
            monthly_income=FinancialFigureCandidate(
                value=999999, currency="USD", page_number=1, evidence="unverified amount"
            )
        )),
    )
    response = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER)
    assert response.status_code == 200, response.text
    case_id = response.json()["case_id"]
    documents = []
    for filename in ("payslip.png", "bank.png"):
        response = client.post(
            f"/cases/{case_id}/documents",
            files={"file": (filename, _png_bytes(), "image/png")},
            headers=UNDERWRITER,
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "PENDING_CONFIRMATION"
        documents.append(response.json()["document_id"])
    return case_id, documents


def _confirm(client, case_id, application, evidence, *, headers=UNDERWRITER, override=None):
    return client.post(
        f"/cases/{case_id}/confirm",
        json={
            "currency": "INR", "application": application,
            "income_evidence": evidence, "income_override": override,
        },
        headers=headers,
    )


def test_case_happy_path_uses_reviewed_income_and_persists_only_after_finalization(
    client, monkeypatch, underwrite_payload
):
    case_id, documents = _case_with_documents(client, monkeypatch)
    original = client.get(f"/cases/{case_id}/documents/{documents[0]}/content", headers=UNDERWRITER)
    assert original.status_code == 200 and original.content == _png_bytes()
    assert original.headers["cache-control"] == "no-store"
    assert "object_key" not in client.get(f"/cases/{case_id}/documents", headers=AUDITOR).text
    evidence = _salary_evidence(*documents)
    confirmed = _confirm(client, case_id, {**underwrite_payload, "verified_monthly_income": 1}, evidence)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["application"]["verified_monthly_income"] == 9500
    assert set(confirmed.json()["document_ids"]) == set(documents)
    assert client.get(f"/cases/{case_id}/snapshot", headers=AUDITOR).status_code == 200
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0

    llm = MagicMock()
    llm.generate_memo.remote.aio = AsyncMock(return_value=UnderwritingMemo(
        application_id="APP-111", decision="APPROVE", liquidity_runway_months=12
    ))
    app.state.orchestrator.llm_enabled, app.state.orchestrator._llm = True, llm
    evaluated = client.post(f"/cases/{case_id}/evaluate", headers=UNDERWRITER)
    assert evaluated.status_code == 200, evaluated.text
    record = evaluated.json()["record"]
    assert record["memo"]["decision"] == "APPROVE"
    assert record["memo"]["calculated_dti"] == round(3000 / 9500, 4)
    assert "Verified Monthly Income: INR 9,500.00" in llm.generate_memo.remote.aio.call_args.args[0]
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0
    assert client.get(f"/cases/{case_id}/evaluation", headers=AUDITOR).status_code == 200
    final = client.post(f"/cases/{case_id}/finalize", json={}, headers=UNDERWRITER)
    assert final.status_code == 200, final.text
    assert final.json()["decision_id"] == record["decision_id"]
    assert client.get(f"/decisions/{record['decision_id']}", headers=AUDITOR).status_code == 200
    assert client.get(f"/cases/{case_id}", headers=UNDERWRITER).json()["state"] == "FINALIZED"
    assert all(
        client.get(f"/documents/{doc}", headers=UNDERWRITER).json()["status"] == "CONFIRMED"
        for doc in documents
    )
    assert client.post(f"/cases/{case_id}/finalize", json={}, headers=ADMIN).status_code == 409


def test_income_missing_conflicts_and_invalid_sources_block_confirmation(
    client, monkeypatch, underwrite_payload
):
    case_id, docs = _case_with_documents(client, monkeypatch)
    assert _confirm(client, case_id, underwrite_payload, None).status_code == 409
    evidence = _salary_evidence(*docs)
    for month in evidence["months"]:
        month["bank_salary_credit"] = "7000"
    blocked = _confirm(client, case_id, underwrite_payload, evidence)
    assert blocked.status_code == 409
    assert "25%" in blocked.json()["detail"]
    evidence = _salary_evidence(*docs)
    evidence["months"][0]["payslip_source"]["page_number"] = 2
    assert "does not exist" in _confirm(client, case_id, underwrite_payload, evidence).json()["detail"]
    evidence["months"][0]["payslip_source"]["document_id"] = "unlinked"
    assert "not linked" in _confirm(client, case_id, underwrite_payload, evidence).json()["detail"]
    assert client.post(f"/cases/{case_id}/evaluate", headers=UNDERWRITER).status_code == 409
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0


def test_admin_income_override_is_audited_and_requires_later_admin_review(client, underwrite_payload):
    case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER).json()["case_id"]
    override = {"monthly_income": "9500", "reason": "Reviewed alternative evidence"}
    assert _confirm(client, case, underwrite_payload, None, override=override).status_code == 403
    assert _confirm(client, case, underwrite_payload, None, headers=ADMIN,
                    override={**override, "reason": "  "}).status_code == 422
    assert _confirm(client, case, underwrite_payload, None, headers=ADMIN,
                    override={**override, "monthly_income": 0}).status_code == 422
    confirmed = _confirm(client, case, underwrite_payload, None, headers=ADMIN, override=override)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["document_ids"] == []
    evaluated = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER).json()["record"]
    assert evaluated["memo"]["decision"] == "MANUAL_REVIEW"
    assert evaluated["memo"]["approved_loan_amount"] == 0
    assert any("Reviewed alternative evidence" in item["details"] for item in evaluated["memo"]["audit_trail"])
    assert client.post(f"/cases/{case}/finalize", json={}, headers=ADMIN).status_code == 409
    review = {"decision": "CONDITIONAL_APPROVAL", "approved_loan_amount": 100000, "reason": "Reviewed"}
    assert client.post(f"/cases/{case}/finalize", json=review, headers=UNDERWRITER).status_code == 403
    assert client.post(f"/cases/{case}/finalize", json={**review, "reason": " "}, headers=ADMIN).status_code == 409
    assert client.post(f"/cases/{case}/finalize", json={**review, "decision": "APPROVE"},
                       headers=ADMIN).status_code == 409
    assert client.post(
        f"/cases/{case}/finalize",
        json={**review, "approved_loan_amount": 200000}, headers=ADMIN,
    ).status_code == 409
    final = client.post(f"/cases/{case}/finalize", json=review, headers=ADMIN)
    assert final.status_code == 200, final.text
    assert final.json()["memo"]["decision"] == "CONDITIONAL_APPROVAL"
    assert any(item["step_name"] == "reviewer_decision_override"
               for item in final.json()["memo"]["audit_trail"])


@pytest.mark.parametrize("fraud", [{"pep_or_sanctions_hit": True}, {"document_tampering_score": 0.99}])
def test_fraud_and_sanctions_cannot_be_overridden_even_with_income_override(
    client, underwrite_payload, fraud
):
    case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER).json()["case_id"]
    confirmation = _confirm(
        client, case, {**underwrite_payload, **fraud}, None, headers=ADMIN,
        override={"monthly_income": "9500", "reason": "Income documents unavailable"},
    )
    assert confirmation.status_code == 200, confirmation.text
    evaluated = client.post(f"/cases/{case}/evaluate", headers=ADMIN).json()["record"]
    assert evaluated["memo"]["decision"] == "REJECT_FRAUD"
    assert client.post(f"/cases/{case}/reopen", headers=ADMIN).status_code == 409
    response = client.post(
        f"/cases/{case}/finalize",
        json={"decision": "CONDITIONAL_APPROVAL", "approved_loan_amount": 100, "reason": "test"},
        headers=ADMIN,
    )
    assert response.status_code == 409
    assert client.post(f"/cases/{case}/finalize", json={}, headers=ADMIN).json()["memo"]["decision"] == (
        "REJECT_FRAUD"
    )


def test_case_reopen_requires_new_confirmation_and_evaluation(client, monkeypatch, underwrite_payload):
    case, docs = _case_with_documents(client, monkeypatch)
    evidence = _salary_evidence(*docs)
    assert _confirm(client, case, underwrite_payload, evidence).status_code == 200
    assert client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER).status_code == 200
    assert client.post(f"/cases/{case}/reopen", headers=UNDERWRITER).status_code == 200
    assert client.get(f"/cases/{case}/evaluation", headers=UNDERWRITER).status_code == 404
    assert client.post(f"/cases/{case}/finalize", json={}, headers=ADMIN).status_code == 409
    assert _confirm(client, case, underwrite_payload, evidence).status_code == 200
    assert client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER).status_code == 200


def test_business_income_and_short_bank_history_route_to_manual_review(
    client, monkeypatch, underwrite_payload
):
    case, docs = _case_with_documents(client, monkeypatch)
    months = _months(3)
    current = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    latest = current.year if (current.month, current.day) > (3, 31) else current.year - 1
    source = {"document_id": docs[0], "page_number": 1}
    evidence = {
        "years": [
            {"period_end": f"{year}-03-31", "profit_after_tax": "114000", "depreciation": "0",
             "itr_source": source, "computation_source": source}
            for year in (latest - 1, latest)
        ],
        "bank_statement_months": [
            {"month": month, "source": {"document_id": docs[1], "page_number": 1}}
            for month in months
        ],
        "bank_reconciliation_confirmed": True,
        "latest_returns_confirmed": True,
    }
    confirmed = _confirm(client, case, underwrite_payload, evidence)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["application"]["verified_monthly_income"] == 9500
    evaluated = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER)
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["record"]["memo"]["decision"] == "MANUAL_REVIEW"
    assert evaluated.json()["record"]["memo"]["approved_loan_amount"] == 0


def test_llm_escalation_is_not_finalized_without_reviewer(
    client, monkeypatch, underwrite_payload
):
    case, docs = _case_with_documents(client, monkeypatch)
    assert _confirm(client, case, underwrite_payload, _salary_evidence(*docs)).status_code == 200
    llm = MagicMock()
    llm.generate_memo.remote.aio = AsyncMock(return_value=UnderwritingMemo(
        application_id="APP-111", decision="REJECT_CREDIT", liquidity_runway_months=12,
    ))
    app.state.orchestrator.llm_enabled, app.state.orchestrator._llm = True, llm
    record = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER).json()["record"]
    assert record["memo"]["decision"] == "MANUAL_REVIEW"
    assert record["memo"]["approved_loan_amount"] == 0
    assert record["llm_advisory"]["escalated"] is True
    assert client.get("/decisions", headers=AUDITOR).json()["total"] == 0


def test_llm_failure_is_visible_and_does_not_change_deterministic_result(
    client, monkeypatch, underwrite_payload
):
    case, docs = _case_with_documents(client, monkeypatch)
    assert _confirm(client, case, underwrite_payload, _salary_evidence(*docs)).status_code == 200
    llm = MagicMock()
    llm.generate_memo.remote.aio = AsyncMock(side_effect=RuntimeError("private worker detail"))
    app.state.orchestrator.llm_enabled, app.state.orchestrator._llm = True, llm
    response = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER)
    assert response.status_code == 200, response.text
    assert response.json()["record"]["llm_advisory"]["status"] == "FAILED"
    assert response.json()["record"]["memo"]["decision"] == "APPROVE"
    assert "private worker detail" not in response.text


def test_client_cannot_inject_nonfinite_values_or_income_results(client, monkeypatch, underwrite_payload):
    case, docs = _case_with_documents(client, monkeypatch)
    bad = {**underwrite_payload, "requested_loan_amount": "Infinity"}
    assert _confirm(client, case, bad, _salary_evidence(*docs)).status_code == 422
    evidence = _salary_evidence(*docs)
    for month in evidence["months"]:
        month["bank_salary_credit"] = "7000"
    response = client.post(
        f"/cases/{case}/confirm",
        json={"currency": "INR", "application": underwrite_payload, "income_evidence": evidence,
              "income_result": {"monthly_income": "9500", "blocked_reasons": []}},
        headers=UNDERWRITER,
    )
    assert response.status_code == 409


def test_link_existing_document_and_case_ownership(client, monkeypatch):
    app.state.document_storage = _FakeDocumentStorage()
    monkeypatch.setattr(
        "src.api.main.extract_document_candidates",
        AsyncMock(return_value=DocumentFinancialCandidates()),
    )
    document = client.post(
        "/documents/extract", files={"file": ("file.png", _png_bytes(), "image/png")},
        headers=UNDERWRITER,
    ).json()["document_id"]
    case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=UNDERWRITER).json()["case_id"]
    link = {"document_id": document}
    assert client.post(f"/cases/{case}/documents/link", json=link, headers=AUDITOR).status_code == 403
    assert client.post(f"/cases/{case}/documents/link", json=link, headers=UNDERWRITER).status_code == 200
    assert client.post(f"/cases/{case}/documents/link", json=link, headers=UNDERWRITER).status_code == 409
    assert client.delete(f"/cases/{case}/documents/{document}", headers=UNDERWRITER).json()["state"] == "DRAFT"
    admin_case = client.post("/cases", json={"applicant_id": "APP-111"}, headers=ADMIN).json()["case_id"]
    assert client.get(f"/cases/{admin_case}", headers=UNDERWRITER).status_code == 403
    assert client.get(f"/cases/{admin_case}", headers=AUDITOR).status_code == 200


def test_admin_can_conditionally_override_credit_rejection(client, monkeypatch, underwrite_payload):
    case, docs = _case_with_documents(client, monkeypatch)
    application = {**underwrite_payload, "total_monthly_debt": 6000, "liquid_reserves": 1000}
    assert _confirm(client, case, application, _salary_evidence(*docs)).status_code == 200
    evaluated = client.post(f"/cases/{case}/evaluate", headers=UNDERWRITER).json()["record"]
    assert evaluated["memo"]["decision"] == "REJECT_CREDIT"
    review = {"decision": "CONDITIONAL_APPROVAL", "approved_loan_amount": 50000, "reason": "Mitigants"}
    assert client.post(f"/cases/{case}/finalize", json=review, headers=UNDERWRITER).status_code == 403
    final = client.post(f"/cases/{case}/finalize", json=review, headers=ADMIN)
    assert final.status_code == 200, final.text
    assert final.json()["memo"]["breached_policies"]
    assert final.json()["memo"]["approved_loan_amount"] == 50000
