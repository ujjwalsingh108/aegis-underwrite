import asyncio
import os
import uuid
from datetime import date, datetime, timezone

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.exc import DBAPIError

from src.common.config import settings
from src.common.ubo_schemas import OwnershipEdge, OwnershipGraph, OwnershipNode
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationStatus,
    VerificationType,
)
from src.engine.ubo_verification import (
    OwnershipGraphAdapter,
    RestUBOAdapter,
    resolve_ownership_graph,
    screen_resolved_owners,
)
from tests.conftest import PG_URL, requires_db
from tests.test_verification_migrations import _schema_execute, _schema_fetchval

ROOT_DOCUMENT = "00000000-0000-0000-0000-000000000001"


def _individual(node_id="person", *, pan="ABCPD1234F", name="Example Person",
                dob=date(1980, 1, 1), nationality="IN", **kwargs):
    return OwnershipNode(
        node_id=node_id, node_type="INDIVIDUAL", full_name=name, pan=pan,
        date_of_birth=dob, nationality=nationality, **kwargs,
    )


def _company_graph(*, pct=25.0, holding_pct=60.0, entity_kind="COMPANY"):
    return OwnershipGraph(
        root_entity_id="applicant",
        nodes=[
            OwnershipNode(
                node_id="applicant", node_type="ENTITY", full_name="Applicant Co", pan="U12345",
            ),
            OwnershipNode(
                node_id="holding", node_type="ENTITY", full_name="Holding Co", pan="U67890",
            ),
            _individual(),
            _individual(node_id="other-owner", pan="ABCPD5678F", name="Other Owner"),
            _individual(node_id="direct-owner", pan="ABCPD9876F", name="Direct Owner"),
        ],
        edges=[
            OwnershipEdge(
                owner_node_id="holding", owned_entity_node_id="applicant",
                ownership_pct=pct, evidence_document_id=ROOT_DOCUMENT,
            ),
            OwnershipEdge(
                owner_node_id="person", owned_entity_node_id="holding",
                ownership_pct=holding_pct, evidence_document_id=ROOT_DOCUMENT,
            ),
            OwnershipEdge(
                owner_node_id="other-owner", owned_entity_node_id="holding",
                ownership_pct=100 - holding_pct, evidence_document_id=ROOT_DOCUMENT,
            ),
            OwnershipEdge(
                owner_node_id="direct-owner", owned_entity_node_id="applicant",
                ownership_pct=100 - pct, evidence_document_id=ROOT_DOCUMENT,
            ),
        ],
    )


def test_company_multihop_effective_ownership_and_stored_pan_minimization():
    result = resolve_ownership_graph(_company_graph(), "COMPANY")
    assert result.status == VerificationStatus.VERIFIED
    owner = next(item for item in result.owners if item["node_id"] == "person")
    assert owner["effective_ownership_pct"] == 15.0
    assert owner["ownership_type"] == "INDIRECT"
    assert owner["pan_masked"] == "XXXXX1234F"
    assert len(owner["pan_sha256"]) == 64
    assert "_pan" in owner


def test_entity_thresholds_use_strict_pmla_rule_9_3_boundaries():
    person = _individual()
    company = OwnershipGraph(
        root_entity_id="root",
        nodes=[
            OwnershipNode(node_id="root", node_type="ENTITY", full_name="Co", pan="CIN123"),
            person,
        ],
        edges=[OwnershipEdge(
            owner_node_id="person", owned_entity_node_id="root",
            ownership_pct=10.0, evidence_document_id=ROOT_DOCUMENT,
        )],
    )
    assert "MISSING_UBO_OR_SMO" in resolve_ownership_graph(company, "COMPANY").reason_codes
    aop = company.model_copy(update={
        "edges": [company.edges[0].model_copy(update={"ownership_pct": 15.0})]
    })
    assert "MISSING_UBO_OR_SMO" in resolve_ownership_graph(aop, "AOP").reason_codes
    aop_16 = OwnershipGraph(
        root_entity_id="root",
        nodes=[
            OwnershipNode(node_id="root", node_type="ENTITY", full_name="Co", pan="CIN123"),
            _individual(node_id="a", pan="ABCPD1234F"),
            _individual(node_id="b", pan="ABCPD5678F"),
        ],
        edges=[
            OwnershipEdge(owner_node_id="a", owned_entity_node_id="root", ownership_pct=16,
                          evidence_document_id=ROOT_DOCUMENT),
            OwnershipEdge(owner_node_id="b", owned_entity_node_id="root", ownership_pct=84,
                          evidence_document_id=ROOT_DOCUMENT),
        ],
    )
    assert resolve_ownership_graph(aop_16, "AOP").status == VerificationStatus.VERIFIED


def test_smo_gap_cycles_and_overallocation_fail_closed_or_review():
    graph = _company_graph(holding_pct=60)
    graph = graph.model_copy(update={
        "edges": [
            edge.model_copy(update={"ownership_pct": 30})
            if edge.owner_node_id == "other-owner" else edge
            for edge in graph.edges
        ]
    })
    result = resolve_ownership_graph(graph, "COMPANY")
    assert result.status == VerificationStatus.NEEDS_REVIEW
    assert "UNEXPLAINED_OWNERSHIP_GAP" in result.reason_codes

    smo_graph = OwnershipGraph(
        root_entity_id="root",
        nodes=[
            OwnershipNode(node_id="root", node_type="ENTITY", full_name="Co", pan="CIN123"),
            _individual(node_id="smo", is_smo=True),
        ],
        edges=[OwnershipEdge(
            owner_node_id="smo", owned_entity_node_id="root", ownership_pct=5,
            evidence_document_id=ROOT_DOCUMENT,
        )],
    )
    smo = resolve_ownership_graph(smo_graph, "COMPANY")
    assert smo.status == VerificationStatus.NEEDS_REVIEW
    assert "SMO_FALLBACK_APPLIED" in smo.reason_codes
    assert smo.owners[0]["ownership_type"] == "SMO"

    cycle = OwnershipGraph(
        root_entity_id="root",
        nodes=[
            OwnershipNode(node_id="root", node_type="ENTITY", full_name="Co", pan="CIN123"),
            OwnershipNode(node_id="hold", node_type="ENTITY", full_name="Hold", pan="CIN456"),
            _individual(),
        ],
        edges=[
            OwnershipEdge(owner_node_id="hold", owned_entity_node_id="root", ownership_pct=50,
                          evidence_document_id=ROOT_DOCUMENT),
            OwnershipEdge(owner_node_id="root", owned_entity_node_id="hold", ownership_pct=50,
                          evidence_document_id=ROOT_DOCUMENT),
            OwnershipEdge(owner_node_id="person", owned_entity_node_id="hold", ownership_pct=50,
                          evidence_document_id=ROOT_DOCUMENT),
        ],
    )
    assert resolve_ownership_graph(cycle, "COMPANY").reason_codes == ("CIRCULAR_OWNERSHIP_CYCLE",)
    over = OwnershipGraph(
        root_entity_id="root",
        nodes=[
            OwnershipNode(node_id="root", node_type="ENTITY", full_name="Co", pan="CIN123"),
            _individual(node_id="one"), _individual(node_id="two", pan="FGHIJ6789K"),
        ],
        edges=[
            OwnershipEdge(owner_node_id="one", owned_entity_node_id="root", ownership_pct=60,
                          evidence_document_id=ROOT_DOCUMENT),
            OwnershipEdge(owner_node_id="two", owned_entity_node_id="root", ownership_pct=50,
                          evidence_document_id=ROOT_DOCUMENT),
        ],
    )
    assert resolve_ownership_graph(over, "COMPANY").reason_codes == ("OWNERSHIP_EXCEEDS_100_PCT",)


@pytest.mark.parametrize(
    ("node", "reason"),
    [
        (_individual(pan="ABCPD1234F"), None),
        (_individual(pan="ABCPD1234F", dob=date(2010, 1, 1)), "UBO_INVALID_OR_UNDERAGE"),
        (_individual(pan="ABCCC1234F"), "UBO_NOT_NATURAL_PERSON"),
        (_individual(nationality=None), "UBO_MISSING_NATIONALITY"),
    ],
)
def test_ubo_natural_person_validation(node, reason):
    graph = OwnershipGraph(
        root_entity_id="root",
        nodes=[
            OwnershipNode(node_id="root", node_type="ENTITY", full_name="Co", pan="CIN123"),
            node,
            _individual(node_id="other", pan="ABCPD5678F"),
        ],
        edges=[
            OwnershipEdge(
                owner_node_id=node.node_id, owned_entity_node_id="root", ownership_pct=20,
                evidence_document_id=ROOT_DOCUMENT,
            ),
            OwnershipEdge(
                owner_node_id="other", owned_entity_node_id="root", ownership_pct=80,
                evidence_document_id=ROOT_DOCUMENT,
            ),
        ],
    )
    resolution = resolve_ownership_graph(graph, "COMPANY")
    if reason is None:
        assert resolution.status == VerificationStatus.VERIFIED
    else:
        assert resolution.status == VerificationStatus.FAILED
        assert reason in resolution.reason_codes


def _verification_request():
    return VerificationRequest(
        case_id="case-ubo", applicant_id="app-ubo", verification_type=VerificationType.UBO,
        requesting_service="test", requested_at=datetime.now(timezone.utc),
        idempotency_key="ubo-key", requested_attributes={"snapshot_id": "snap"},
    )


@pytest.mark.asyncio
async def test_local_adapter_fail_closed_outside_dev_and_not_required():
    graph = _company_graph()
    request = _verification_request()
    local = OwnershipGraphAdapter(settings)
    assessment = await local.assess_graph(request, graph, "COMPANY", required=True)
    assert assessment.result.source_trust_level == SourceTrustLevel.SYSTEM_DETERMINISTIC
    unavailable = await OwnershipGraphAdapter(
        settings.model_copy(update={"environment": "staging"})
    ).assess_graph(request, graph, "COMPANY", required=True)
    assert unavailable.result.status == VerificationStatus.UNAVAILABLE
    not_required = await local.assess_graph(request, None, "INDIVIDUAL", required=False)
    assert not_required.result.status == VerificationStatus.VERIFIED
    assert not_required.result.match_details["reason_code"] == "UBO_NOT_REQUIRED_FOR_ENTITY_CLASS"


@pytest.mark.asyncio
async def test_owner_watchlist_maps_sanctions_and_pep_results():
    request = _verification_request()
    sanctioned_owner = {
        "node_id": "person",
        "full_name": "Test Sanctioned Person",
        "dob": date(1970, 1, 2),
        "nationality": "IN",
        "_pan": "ABCDE1234F",
        "watchlist_status": "PENDING",
    }
    status, code, owners = await screen_resolved_owners(request, (sanctioned_owner,), settings)
    assert status == VerificationStatus.FAILED and code == "UBO_SANCTIONS_MATCH"
    assert owners[0]["watchlist_status"] == "SANCTIONS_MATCH"
    pep_owner = {
        **sanctioned_owner, "node_id": "pep", "full_name": "Test Public Office Holder",
        "dob": date(1980, 1, 1),
    }
    status, code, owners = await screen_resolved_owners(request, (pep_owner,), settings)
    assert status == VerificationStatus.NEEDS_REVIEW
    assert code == "UBO_PEP_OR_WATCHLIST_REVIEW"
    assert owners[0]["watchlist_status"] == "PEP_REVIEW"


@pytest.mark.asyncio
async def test_rest_ubo_adapter_sends_graph_retries_and_never_clears_errors(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(500)
        return httpx.Response(200, json={"status": "VERIFIED", "reason_codes": []})

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "src.engine.ubo_verification.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    config = settings.model_copy(update={
        "ubo_provider_mode": "rest",
        "ubo_provider_base_url": "https://registry.example.test/verify",
        "ubo_provider_api_key": SecretStr("fake-ubo-key"),
    })
    request = _verification_request()
    result = await RestUBOAdapter(config).assess_graph(
        request, _company_graph(), "COMPANY", required=True
    )
    assert result.result.status == VerificationStatus.VERIFIED
    assert result.result.source_trust_level == SourceTrustLevel.SERVER_NORMALIZED
    assert len(requests) == 2
    assert requests[0].headers["authorization"] == "Bearer fake-ubo-key"
    assert "ABCPD1234F" in requests[0].content.decode()

    transport.handler = lambda req: httpx.Response(500)
    unavailable = await RestUBOAdapter(config).assess_graph(
        request, _company_graph(), "COMPANY", required=True
    )
    assert unavailable.result.status == VerificationStatus.UNAVAILABLE
    transport.handler = lambda req: (_ for _ in ()).throw(
        httpx.ReadTimeout("private provider error", request=req)
    )
    unavailable = await RestUBOAdapter(config).assess_graph(
        request, _company_graph(), "COMPANY", required=True
    )
    assert unavailable.result.status == VerificationStatus.UNAVAILABLE
    assert "private provider error" not in unavailable.result.model_dump_json()
    unconfigured = await RestUBOAdapter(
        config.model_copy(update={"ubo_provider_api_key": None})
    ).assess_graph(request, _company_graph(), "COMPANY", required=True)
    assert unconfigured.result.status == VerificationStatus.UNAVAILABLE


@requires_db
@pytest.mark.asyncio
async def test_ubo_migration_lifecycle_and_downgrade_data_guard():
    schema = f"aegis_ubo_{uuid.uuid4().hex}"
    conn = await asyncpg.connect(PG_URL, statement_cache_size=0)
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    previous_schema = os.environ.get("ALEMBIC_SCHEMA")
    os.environ["ALEMBIC_SCHEMA"] = schema

    def migrate(action, revision):
        from alembic.config import Config

        from alembic import command

        getattr(command, action)(Config("alembic.ini"), revision)

    try:
        await asyncio.to_thread(migrate, "upgrade", "0007_fraud_assessment")
        await asyncio.to_thread(migrate, "upgrade", "0008_ubo_verification")
        assert await _schema_fetchval(conn, schema, "SELECT version_num FROM alembic_version") == "0008_ubo_verification"
        assert await _schema_fetchval(
            conn, schema, "SELECT count(*) FROM pg_indexes WHERE schemaname = $1 AND indexname IN "
            "('ix_case_beneficial_owners_case_id', 'ix_case_beneficial_owners_result_id')", schema,
        ) == 2
        await asyncio.to_thread(migrate, "downgrade", "0007_fraud_assessment")
        assert await _schema_fetchval(conn, schema, "SELECT to_regclass('case_beneficial_owners')") is None
        await asyncio.to_thread(migrate, "upgrade", "head")
        assert await _schema_fetchval(conn, schema, "SELECT version_num FROM alembic_version") == "0008_ubo_verification"
        await _schema_execute(
            conn, schema,
            "INSERT INTO application_cases (case_id, applicant_id, created_by, created_at, updated_at, state) "
            "VALUES ('ubo-case', 'APP-1', 'user-1', now(), now(), 'DRAFT')",
        )
        await _schema_execute(
            conn, schema,
            "INSERT INTO verification_requests (verification_request_id, case_id, applicant_id, "
            "verification_type, requesting_service, requested_at, idempotency_key, request_fingerprint) "
            "VALUES ('ubo-req', 'ubo-case', 'APP-1', 'UBO', 'test', now(), 'key', 'fp')",
        )
        await _schema_execute(
            conn, schema,
            "INSERT INTO verification_results (verification_result_id, case_id, verification_request_id, "
            "verification_type, provider_id, adapter_version, status, checked_at, expires_at, "
            "review_status, source_trust_level) VALUES ('ubo-result', 'ubo-case', 'ubo-req', 'UBO', "
            "'local-ubo-graph-v1', '1', 'VERIFIED', now(), now() + interval '90 days', "
            "'NOT_REQUIRED', 'SYSTEM_DETERMINISTIC')",
        )
        await _schema_execute(
            conn, schema,
            "INSERT INTO case_beneficial_owners (owner_id, case_id, verification_result_id, full_name, "
            "pan_masked, pan_sha256, dob, nationality, ownership_type, effective_ownership_pct, "
            "chain_depth, watchlist_status, created_at) VALUES ('owner', 'ubo-case', 'ubo-result', "
            "'Example Person', 'XXXXX1234F', repeat('a',64), '1980-01-01', 'IN', 'INDIRECT', "
            "15, 2, 'CLEAR', now())",
        )
        with pytest.raises(DBAPIError, match="Cannot downgrade"):
            await asyncio.to_thread(migrate, "downgrade", "0007_fraud_assessment")
        assert await _schema_fetchval(conn, schema, "SELECT count(*) FROM case_beneficial_owners") == 1
    finally:
        if previous_schema is None:
            os.environ.pop("ALEMBIC_SCHEMA", None)
        else:
            os.environ["ALEMBIC_SCHEMA"] = previous_schema
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()
