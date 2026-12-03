import io
import os
import sys
from unittest.mock import MagicMock

from dotenv import dotenv_values

configured_database_url = (
    os.environ.get("TEST_DATABASE_URL")
    or os.environ.get("DATABASE_URL")
    or dotenv_values(".env").get("DATABASE_URL")
    or ""
).strip()

# --- Deterministic test configuration (env vars take precedence over a local .env) ---
os.environ.update(
    {
        "ENVIRONMENT": "test",
        "AUTH_JWT_ISSUER": "https://test.identity.local/",
        "AUTH_JWT_AUDIENCE": "aegis-underwrite-test",
        "AUTH_JWT_SECRET": "test-only-signing-key-not-for-deployment-000000000000",
        # PostgreSQL tests truncate ledger/identity tables. A dedicated TEST_DATABASE_URL takes
        # precedence; the configured .env database is used only when explicitly available.
        "DATABASE_URL": configured_database_url,
        "LLM_REVIEW_ENABLED": "false",
        "RATE_LIMIT_PER_MINUTE": "1000",
    }
)

# --- Windows Compatibility Mock ---
# vLLM requires uvloop, which is Linux-only and fails on Windows.
sys.modules["uvloop"] = MagicMock()
vllm_mock = MagicMock()
sys.modules["vllm"] = vllm_mock
sys.modules["vllm.lora"] = vllm_mock
sys.modules["vllm.lora.request"] = vllm_mock
sys.modules["vllm.sampling_params"] = vllm_mock
# ----------------------------------

import pytest  # noqa: E402

from src.common.schemas import ApplicantProfile, EntityType  # noqa: E402

PG_URL = os.environ["DATABASE_URL"]
LEDGER_TABLES = (
    "security_audit_events, maker_checker_requests, revoked_tokens, users, "
    "review_queue_items, "
    "document_field_corrections, document_extracted_tables, "
    "case_beneficial_owners, verification_triage_records, verification_history, verification_results, verification_requests, "
    "application_cases, case_documents, case_protected_rejections, case_evaluations, "
    "case_input_snapshots, decisions, document_extractions"
)
requires_db = pytest.mark.skipif(
    not PG_URL,
    reason="needs PostgreSQL: configure TEST_DATABASE_URL or DATABASE_URL in .env",
)


@pytest.fixture
async def pg_store():
    """A clean PostgreSQL ledger, opened and closed around each test."""
    if not PG_URL:
        pytest.skip(requires_db.kwargs["reason"])
    from src.engine.decision_store import PostgresDecisionStore

    store = PostgresDecisionStore(PG_URL, min_size=1, max_size=3)
    await store.aopen()
    await store.pool.execute(f"TRUNCATE {LEDGER_TABLES}")
    yield store
    await store.pool.execute(f"TRUNCATE {LEDGER_TABLES}")
    await store.aclose()


@pytest.fixture
def valid_individual_profile():
    return ApplicantProfile(
        applicant_id="APP-1234",
        entity_type=EntityType.INDIVIDUAL,
        requested_loan_amount=200000.0,
        stated_monthly_income=10000.0,
        total_monthly_debt=3500.0,
        liquid_assets=50000.0,
        annual_operating_income=0.0,
        annual_debt_service=0.0
    )


@pytest.fixture
def valid_llc_profile():
    return ApplicantProfile(
        applicant_id="APP-9999",
        entity_type=EntityType.LLC,
        requested_loan_amount=1000000.0,
        stated_monthly_income=0.0,
        total_monthly_debt=20000.0,
        liquid_assets=250000.0,
        annual_operating_income=800000.0,
        annual_debt_service=240000.0,
        stated_collateral_value=1500000.0
    )


@pytest.fixture
def blank_pdf_bytes() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.fixture
def underwrite_payload() -> dict:
    return {
        "applicant_id": "APP-111",
        "requested_loan_amount": 150000.0,
        "stated_monthly_income": 10000.0,
        "verified_monthly_income": 9500.0,
        "total_monthly_debt": 3000.0,
        "liquid_reserves": 50000.0,
        "anomaly_flags": [],
    }
