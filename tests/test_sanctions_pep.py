from datetime import datetime, timezone

import httpx
import pytest
from pydantic import SecretStr

from src.common.config import AppSettings
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.sanctions_pep import (
    LocalWatchlistSanctionsPEPAdapter,
    OpenSanctionsHTTPAdapter,
)
from src.engine.verification_policy import VerificationAssessmentStatus, VerificationPolicyService


def _request(kind, name, **attributes):
    return VerificationRequest(
        case_id="case-test", applicant_id="APP-TEST", verification_type=kind,
        requested_attributes={"name": name, "entity_type": "INDIVIDUAL", **attributes},
        requesting_service="test", requested_at=datetime.now(timezone.utc), idempotency_key="key",
    )


@pytest.mark.parametrize(
    ("kind", "name", "expected"),
    [
        (VerificationType.SANCTIONS, "Test Sanctioned Person", VerificationStatus.MATCH),
        (VerificationType.PEP, "Test Public Office Holder", VerificationStatus.MATCH),
        (VerificationType.SANCTIONS, "Test Sanctioned Persons", VerificationStatus.MATCH),
        (VerificationType.SANCTIONS, "Zoe Q", VerificationStatus.CLEAR),
    ],
)
async def test_local_sample_screening(kind, name, expected):
    config = AppSettings(environment="test")
    result = await LocalWatchlistSanctionsPEPAdapter(kind, config).verify(_request(kind, name))
    assert result.status == expected
    assert result.source_trust_level == SourceTrustLevel.SYSTEM_DETERMINISTIC
    assert result.normalization_metadata["watchlist_version"] == "synthetic-test-v1"
    assert result.normalization_metadata["watchlist_source"] == "SYNTHETIC_TEST_FIXTURE"


async def test_local_potential_match_can_be_cleared_by_compliance():
    config = AppSettings(environment="test")
    adapter = LocalWatchlistSanctionsPEPAdapter(VerificationType.SANCTIONS, config)
    result = await adapter.verify(_request(VerificationType.SANCTIONS, "Test Sanctioned"))
    assert result.status == VerificationStatus.POTENTIAL_MATCH
    assert result.review_status == VerificationReviewStatus.NEEDS_REVIEW
    policy = VerificationPolicyService()
    before = policy.assess(case_id=result.case_id, results=[result], required_checks=(VerificationType.SANCTIONS,))
    assert before.status != VerificationAssessmentStatus.READY
    result = result.model_copy(update={"review_status": VerificationReviewStatus.CLEARED_BY_COMPLIANCE})
    after = policy.assess(case_id=result.case_id, results=[result], required_checks=(VerificationType.SANCTIONS,))
    assert after.status == VerificationAssessmentStatus.READY


async def test_opensanctions_payload_and_outage(monkeypatch):
    config = AppSettings(
        environment="test", opensanctions_base_url="https://screening.example.test",
        opensanctions_api_key=SecretStr("test-key"),
    )
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"responses": {"subject": {"results": [{"score": 0.9}]}}})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "src.engine.sanctions_pep.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    adapter = OpenSanctionsHTTPAdapter(VerificationType.SANCTIONS, config)
    result = await adapter.verify(_request(VerificationType.SANCTIONS, "Jane Example"))
    assert result.status == VerificationStatus.MATCH
    assert result.normalization_metadata["watchlist_source"] == "OPENSANCTIONS_API"
    assert result.provider_correlation_id == seen[0].headers["x-request-id"]
    assert seen[0].url.path == "/match/sanctions"
    assert b'"schema":"Person"' in seen[0].content
    assert seen[0].headers["authorization"] == "ApiKey test-key"

    def failure(request):
        return httpx.Response(500)

    monkeypatch.setattr(
        "src.engine.sanctions_pep.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(failure), **kwargs),
    )
    failed = await adapter.verify(_request(VerificationType.SANCTIONS, "Jane Example"))
    assert failed.status == VerificationStatus.UNAVAILABLE


async def test_opensanctions_timeout_is_unavailable(monkeypatch):
    config = AppSettings(
        environment="test", opensanctions_base_url="https://screening.example.test",
        opensanctions_api_key=SecretStr("test-key"),
    )
    real_client = httpx.AsyncClient

    def timeout(request):
        raise httpx.ReadTimeout("timeout", request=request)

    monkeypatch.setattr(
        "src.engine.sanctions_pep.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(timeout), **kwargs),
    )
    result = await OpenSanctionsHTTPAdapter(VerificationType.PEP, config).verify(
        _request(VerificationType.PEP, "Jane Example")
    )
    assert result.status == VerificationStatus.UNAVAILABLE


async def test_opensanctions_exact_identifier_and_name_is_match(monkeypatch):
    config = AppSettings(
        environment="test", opensanctions_base_url="https://screening.example.test",
        opensanctions_api_key=SecretStr("test-key"),
    )
    real_client = httpx.AsyncClient

    def handler(request):
        return httpx.Response(200, json={"responses": {"subject": {"results": [{
            "score": 0.4,
            "properties": {"name": ["Jane Example"], "idNumber": ["ABCPS1234X"]},
        }]}}})

    monkeypatch.setattr(
        "src.engine.sanctions_pep.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    result = await OpenSanctionsHTTPAdapter(VerificationType.SANCTIONS, config).verify(
        _request(VerificationType.SANCTIONS, "Jane Example", id_number="ABCPS1234X")
    )
    assert result.status == VerificationStatus.MATCH


async def test_alias_is_screened():
    result = await LocalWatchlistSanctionsPEPAdapter(
        VerificationType.SANCTIONS, AppSettings(environment="test")
    ).verify(_request(
        VerificationType.SANCTIONS, "Different Subject", aliases='["Test Sanctioned Person"]'
    ))
    assert result.status == VerificationStatus.MATCH


async def test_demographics_strengthen_a_plausible_name_match():
    adapter = LocalWatchlistSanctionsPEPAdapter(
        VerificationType.SANCTIONS, AppSettings(environment="test")
    )
    request = _request(VerificationType.SANCTIONS, "Test Sanctioned")
    without_demographics = await adapter.verify(request)
    with_demographics = await adapter.verify(request.model_copy(update={
        "requested_attributes": {
            **request.requested_attributes, "date_of_birth": "1970-01-02", "nationality": "IN"
        }
    }))
    assert with_demographics.match_details["score"] > without_demographics.match_details["score"]
    assert with_demographics.status == VerificationStatus.MATCH


@pytest.mark.parametrize("environment", ["staging", "production"])
async def test_local_screening_is_unavailable_outside_development(environment):
    config = AppSettings(environment="test").model_copy(update={"environment": environment})
    result = await LocalWatchlistSanctionsPEPAdapter(
        VerificationType.SANCTIONS, config
    ).verify(_request(VerificationType.SANCTIONS, "Jane Example"))
    assert result.status == VerificationStatus.UNAVAILABLE


@pytest.mark.parametrize("environment", ["staging", "production"])
async def test_opensanctions_requires_endpoint_and_key(environment):
    config = AppSettings(environment="test").model_copy(update={
        "environment": environment,
        "sanctions_provider_mode": "opensanctions",
        "opensanctions_base_url": None,
        "opensanctions_api_key": None,
    })
    result = await OpenSanctionsHTTPAdapter(VerificationType.PEP, config).verify(
        _request(VerificationType.PEP, "Jane Example")
    )
    assert result.status == VerificationStatus.UNAVAILABLE
