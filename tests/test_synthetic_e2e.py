import hashlib
from collections.abc import Mapping
from datetime import date, timedelta

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.responses import Response

from scripts.synthetic_e2e import (
    ROLE_NAMES,
    CaseRunResult,
    LockedCaseDrill,
    SyntheticCase,
    SyntheticE2ERunner,
    SyntheticFailureDrills,
)


def synthetic_pdf() -> bytes:
    return b"%PDF-1.4\n% synthetic fixture bytes\n%%EOF\n"


def make_case(kind: str, applicant_suffix: str) -> SyntheticCase:
    pan = "ZZZPX1234Z" if kind == "INDIVIDUAL" else "ZZZCX1234Z"
    latest_month = date.today().replace(day=1)
    recent_months = []
    for _ in range(3):
        latest_month = (latest_month - timedelta(days=1)).replace(day=1)
        recent_months.append(latest_month.isoformat())
    recent_months.reverse()
    application = {
        "applicant_id": f"SYNTH-E2E-{applicant_suffix}",
        "entity_type": "INDIVIDUAL" if kind == "INDIVIDUAL" else "COMPANY",
        "pan": pan,
        "applicant_name": "Synthetic Test Applicant" if kind == "INDIVIDUAL" else None,
        "registered_entity_name": "Synthetic Test Holdings" if kind == "CORPORATE" else None,
        "date_of_birth": "1985-01-01" if kind == "INDIVIDUAL" else None,
        "nationality": "IN" if kind == "INDIVIDUAL" else None,
        "requested_loan_amount": 500000,
        "stated_monthly_income": 100000,
        "verified_monthly_income": 100000,
        "total_monthly_debt": 10000,
        "liquid_reserves": 300000,
    }
    correction = {
        "field_path": "income.monthly",
        "target_page_number": 1,
        "target_cell_ref": "0,0",
        "original_value": "1100000" if kind == "CORPORATE" else "90000",
        "corrected_value": "1200000" if kind == "CORPORATE" else "100000",
        "correction_reason": "Synthetic fixture correction.",
    }
    if kind == "INDIVIDUAL":
        income_evidence = {
            "months": [
                {
                    "month": month,
                    "payslip_net": 100000,
                    "payslip_variable_net": 0,
                    "payslip_source": {
                        "document_id": "$DOCUMENT_ID",
                        "page_number": 1,
                        **(
                            {"table_index": 0, "cell_ref": "0,0", "correction_id": "$CORRECTION_ID"}
                            if index == 0 else {}
                        ),
                    },
                    "bank_salary_credit": 100000,
                    "bank_variable_net": 0,
                    "bank_source": {"document_id": "$DOCUMENT_ID", "page_number": 1},
                    "is_employer_transfer": True,
                    "unexplained_gap_over_30_days": False,
                }
                for index, month in enumerate(recent_months)
            ],
            "bank_statement_months": [
                {
                    "month": month,
                    "source": {"document_id": "$DOCUMENT_ID", "page_number": 1},
                }
                for month in recent_months
            ],
        }
    else:
        fiscal_year = date.today().year if date.today() >= date(date.today().year, 4, 1) else date.today().year - 1
        latest_year_end = date(fiscal_year, 3, 31)
        previous_year_end = date(fiscal_year - 1, 3, 31)
        income_evidence = {
            "years": [
                {
                    "period_end": year_end.isoformat(),
                    "profit_after_tax": 1200000,
                    "depreciation": 0,
                    "itr_source": {
                        "document_id": "$DOCUMENT_ID",
                        "page_number": 1,
                        **(
                            {"table_index": 0, "cell_ref": "0,0", "correction_id": "$CORRECTION_ID"}
                            if index == 1 else {}
                        ),
                    },
                    "computation_source": {"document_id": "$DOCUMENT_ID", "page_number": 1},
                }
                for index, year_end in enumerate((previous_year_end, latest_year_end))
            ],
            "bank_statement_months": [
                {
                    "month": month,
                    "source": {"document_id": "$DOCUMENT_ID", "page_number": 1},
                }
                for month in recent_months
            ],
            "bank_reconciliation_confirmed": True,
            "latest_returns_confirmed": True,
        }
    confirm_request = {
        "currency": "INR",
        "application": application,
        "income_evidence": income_evidence,
    }
    ownership_graph = None
    if kind == "CORPORATE":
        ownership_graph = {
            "root_entity_id": "SYNTH-ENTITY",
            "nodes": [
                {
                    "node_id": "SYNTH-ENTITY",
                    "node_type": "ENTITY",
                    "full_name": "Synthetic Test Holdings",
                    "pan": pan,
                },
                {
                    "node_id": "SYNTH-OWNER",
                    "node_type": "INDIVIDUAL",
                    "full_name": "Synthetic Test Owner",
                    "pan": "ZZZPX0001Z",
                    "date_of_birth": "1980-01-01",
                    "nationality": "IN",
                },
            ],
            "edges": [{
                "owner_node_id": "SYNTH-OWNER",
                "owned_entity_node_id": "SYNTH-ENTITY",
                "ownership_pct": 100,
                "evidence_document_id": "$DOCUMENT_ID",
            }],
        }
    return SyntheticCase(
        entity_kind=kind,
        applicant_id=f"SYNTH-E2E-{applicant_suffix}",
        application=application,
        correction=correction,
        confirm_request=confirm_request,
        pdf_bytes=synthetic_pdf(),
        ownership_graph=ownership_graph,
        sensitive_markers=(pan, "Synthetic Test Applicant", "Synthetic Test Holdings"),
    )


class FakeStagingAPI:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str]] = []
        self.cases: dict[str, dict] = {}
        self.documents: dict[str, bytes] = {}
        self.outbox: dict[str, dict] = {}
        self.queue: list[dict] = []
        self.identities = {
            role: {
                "role": role,
                "user_id": f"synthetic-e2e-{role.lower()}",
                "email": f"synthetic-{role.lower()}@example.test",
                "mfa_verified": True,
            }
            for role in ROLE_NAMES
        }
        self.roles = {f"token-{role.lower()}": role for role in ROLE_NAMES}
        self.app = FastAPI()

        @self.app.api_route("/{path:path}", methods=["GET", "POST"])
        async def route(path: str, request: Request):
            role = self.roles.get(request.headers.get("authorization", "").removeprefix("Bearer "))
            method_path = (request.method, "/" + path)
            self.requests.append((request.method, "/" + path, role or ""))
            if method_path == ("GET", "/auth/me"):
                return self.identities[role]
            if method_path == ("GET", "/health"):
                return {"status": "alive"}
            if method_path == ("GET", "/ready"):
                return {
                    "status": "ready",
                    "workflow_capabilities": {
                        "can_upload_documents": True,
                        "can_evaluate_cases": True,
                        "can_finalize_cases": True,
                    },
                }
            if method_path == ("GET", "/metrics"):
                if role is None:
                    return JSONResponse(status_code=401, content={"detail": "unauthorized"})
                if role == "UNDERWRITER":
                    return JSONResponse(status_code=403, content={"detail": "forbidden"})
                return PlainTextResponse(
                    "aegis_http_requests_total{route=\"/ready\"} 3\n",
                    media_type="text/plain; version=0.0.4",
                )
            if method_path == ("GET", "/admin/ops/summary"):
                if role is None:
                    return JSONResponse(status_code=401, content={"detail": "unauthorized"})
                if role == "UNDERWRITER":
                    return JSONResponse(status_code=403, content={"detail": "forbidden"})
                return {"readiness": {"status": "ready"}, "metrics": {"counts": 1}}
            if method_path == ("GET", "/review-queue"):
                return self.queue
            if method_path == ("POST", "/cases"):
                body = await request.json()
                case_id = f"case-{len(self.cases) + 1}"
                self.cases[case_id] = {
                    "applicant_id": body["applicant_id"],
                    "state": "DRAFT",
                }
                self.queue.append({
                    "review_item_id": f"review-{case_id}",
                    "case_id": case_id,
                    "status": "OPEN",
                })
                return {"case_id": case_id}

            parts = path.split("/")
            if len(parts) >= 2 and parts[0] == "cases":
                case_id = parts[1]
                if len(parts) == 2 and request.method == "GET":
                    return {"case_id": case_id, "state": self.cases[case_id]["state"]}
                if parts[-1] == "documents" and request.method == "POST":
                    form = await request.form()
                    upload = form["file"]
                    content = await upload.read()
                    if "eicar" in upload.filename:
                        return JSONResponse(status_code=422, content={"detail": "infected upload rejected"})
                    document_id = f"doc-{case_id}"
                    self.documents[document_id] = content
                    self.cases[case_id]["document_id"] = document_id
                    self.cases[case_id]["state"] = "EVIDENCE_UPLOADED"
                    return {"document_id": document_id}
                if len(parts) >= 5 and parts[-1] == "evidence":
                    document_id = parts[-2]
                    return {
                        "document_id": document_id,
                        "document_sha256": hashlib.sha256(self.documents[document_id]).hexdigest(),
                        "scan_status": "CLEAN",
                        "tables": [{"table_index": 0}],
                        "extracted_text_pages": [{"page_number": 1}],
                    }
                if len(parts) >= 5 and parts[-1] == "content":
                    return Response(content=self.documents[parts[-2]], media_type="application/pdf")
                if parts[-1] == "confirm":
                    self.cases[case_id]["state"] = "CONFIRMED"
                    return {
                        "currency": "INR",
                        "evidence_reconciliation": [{"reconciliation_status": "MATCHED_CORRECTION"}],
                    }
                if parts[-1] == "corrections":
                    return {"correction_id": f"correction-{case_id}"}
                if parts[-1] == "kyc":
                    return {"status": "VERIFIED"}
                if parts[-1] == "sanctions-pep":
                    return [{"status": "CLEAR"}, {"status": "CLEAR"}]
                if parts[-1] == "fraud":
                    return {"status": "VERIFIED"}
                if parts[-1] == "ubo":
                    return {"status": "VERIFIED"}
                if parts[-1] == "evaluate":
                    if case_id == "tampered":
                        return JSONResponse(status_code=409, content={"detail": "checksum mismatch"})
                    self.cases[case_id]["state"] = "EVALUATED"
                    return {
                        "evaluation_id": f"evaluation-{case_id}",
                        "provenance": {
                            "rules_hash": "a" * 64,
                            "verification_results": {"KYC": {}},
                            "document_checksums": {self.cases[case_id]["document_id"]: "b" * 64},
                        },
                    }
                if parts[-1] == "finalize":
                    if case_id == "tampered":
                        return JSONResponse(status_code=409, content={"detail": "checksum mismatch"})
                    self.cases[case_id]["state"] = "FINALIZED"
                    return {
                        "decision_id": f"decision-{case_id}",
                        "evaluation_id": f"evaluation-{case_id}",
                    }
            if method_path == ("GET", "/admin/outbox"):
                aggregate_id = request.query_params.get("aggregate_id")
                if (
                    aggregate_id == "dead-letter-aggregate"
                    or request.query_params.get("status") == "DEAD_LETTER"
                ):
                    event = self.outbox.get("dlq-event", {
                        "event_id": "dlq-event",
                        "aggregate_id": "dead-letter-aggregate",
                        "event_type": "CASE_FINALIZED",
                        "status": "DEAD_LETTER",
                        "attempt_count": 5,
                    })
                    return [event]
                if path.startswith("decisions/"):
                    decision_id = path.rsplit("/", 1)[-1]
                    case_id = decision_id.replace("decision-", "")
                    return {"decision_id": decision_id, "case_id": case_id}
                return [{
                    "event_id": "outbox-finalized",
                    "aggregate_id": aggregate_id,
                    "event_type": "CASE_FINALIZED",
                    "status": "DELIVERED",
                    "payload_json": {"status": "FINALIZED"},
                }]
            if path.endswith("/replay") and request.method == "POST":
                self.outbox["dlq-event"] = {
                    "event_id": "dlq-event",
                    "aggregate_id": "dead-letter-aggregate",
                    "event_type": "CASE_FINALIZED",
                    "status": "PENDING",
                    "attempt_count": 0,
                }
                return self.outbox["dlq-event"]
            if path.endswith("/reopen"):
                return JSONResponse(status_code=409, content={"detail": "protected"})
            if path.endswith("/triage"):
                return JSONResponse(status_code=409, content={"detail": "protected"})
            if path.endswith("/resolve") or path.endswith("/claim"):
                item_id = path.split("/")[-2]
                for item in self.queue:
                    if item["review_item_id"] == item_id:
                        item["status"] = "RESOLVED"
                return {"status": "RESOLVED"}
            if request.method == "GET" and path.startswith("decisions/"):
                decision_id = path.rsplit("/", 1)[-1]
                case_id = decision_id.replace("decision-", "")
                return {"decision_id": decision_id, "case_id": case_id}
            return JSONResponse(status_code=404, content={"detail": "not found"})


@pytest.fixture
def fake_staging():
    return FakeStagingAPI()


@pytest.fixture
def tokens():
    return {role: f"token-{role.lower()}" for role in ROLE_NAMES}


@pytest.mark.asyncio
async def test_synthetic_individual_and_corporate_workflows_run_in_process_and_cleanup(fake_staging, tokens):
    cleaned: list[tuple[CaseRunResult, ...]] = []

    async def cleanup(case_ids, document_ids, results):
        assert len(case_ids) == len(document_ids) == 2
        cleaned.append(tuple(results))
        fake_staging.cases.clear()
        fake_staging.documents.clear()

    async def audit_probe(case_id: str) -> Mapping[str, bool]:
        return {"decision_record": True, "case_finalized_audit": True}

    async with SyntheticE2ERunner(
        app=fake_staging.app,
        tokens=tokens,
        cleanup=cleanup,
        audit_probe=audit_probe,
    ) as runner:
        results = await runner.run([
            make_case("INDIVIDUAL", "INDIVIDUAL-001"),
            make_case("CORPORATE", "CORPORATE-001"),
        ])

    assert len(results) == 2
    assert len(cleaned) == 1 and len(cleaned[0]) == 2
    assert not fake_staging.cases
    assert not fake_staging.documents
    assert any(path.endswith("/verifications/ubo") for _, path, _ in fake_staging.requests)
    assert any(path.endswith("/finalize") and role == "UNDERWRITER" for _, path, role in fake_staging.requests)
    assert any(path == "/admin/outbox" and role == "ADMIN" for _, path, role in fake_staging.requests)


@pytest.mark.asyncio
async def test_failure_drills_cover_locks_tamper_replay_and_retention(fake_staging, tokens):
    async def cleanup(_case_ids, _document_ids, _results):
        return None

    async def dispatch_once():
        event = fake_staging.outbox["dlq-event"]
        event["status"] = "DELIVERED"

    async def induce_failure():
        return True

    async def tamper():
        return True

    async def retention():
        return {
            "expired_artifacts_deleted": True,
            "orphan_objects_deleted": True,
            "decisions_preserved": True,
            "security_audit_events_preserved": True,
        }

    drills = SyntheticFailureDrills(
        infected_case={"case_id": "infected", "applicant_id": "SYNTH-E2E-INFECTED"},
        locked_cases=(
            LockedCaseDrill("locked-sanctions", "sanctions-result", "CLEAR_FALSE_POSITIVE"),
            LockedCaseDrill("locked-fraud", "fraud-result", "CLEAR_FALSE_POSITIVE"),
        ),
        tampered_case_id="tampered",
        tampered_finalization={
            "evaluation_id": "tampered-evaluation",
            "disposition": "APPROVE",
            "reviewer_notes": "synthetic tamper drill",
        },
        dead_letter_event_id="dlq-event",
        induce_outbox_sink_failure=induce_failure,
        dispatch_once=dispatch_once,
        tamper_document=tamper,
        reconcile_retention=retention,
    )
    async with SyntheticE2ERunner(
        app=fake_staging.app,
        tokens=tokens,
        cleanup=cleanup,
    ) as runner:
        await runner.run_failure_drills(drills)

    assert fake_staging.outbox["dlq-event"]["status"] == "DELIVERED"


def test_synthetic_fixtures_reject_non_synthetic_identity():
    case = make_case("INDIVIDUAL", "UNSAFE-001")
    with pytest.raises(ValueError, match="SYNTH-E2E"):
        SyntheticCase(
            entity_kind=case.entity_kind,
            applicant_id="REAL-APPLICANT-1",
            application={**case.application, "applicant_id": "REAL-APPLICANT-1"},
            correction=case.correction,
            confirm_request=case.confirm_request,
            pdf_bytes=case.pdf_bytes,
        )


@pytest.mark.asyncio
async def test_live_target_requires_https_and_cleanup_before_mutating_requests(fake_staging, tokens):
    with pytest.raises(ValueError, match="HTTPS"):
        SyntheticE2ERunner(base_url="http://staging.example.test", tokens=tokens)

    async with SyntheticE2ERunner(app=fake_staging.app, tokens=tokens) as runner:
        with pytest.raises(ValueError, match="cleanup callback"):
            await runner.run([make_case("INDIVIDUAL", "CLEANUP-001")])
    assert fake_staging.requests == []
