"""Startup configuration guardrails."""

import pytest
from pydantic import ValidationError

from src.common.config import AppSettings

PG = "postgresql://aegis:secret-password@db.example.com:5432/aegis?sslmode=require"
STRONG = {
    "master_api_key": "m" * 20,
    "underwriter_api_key": "u" * 20,
    "auditor_api_key": "a" * 20,
}
OIDC = {
    "auth_jwt_issuer": "https://idp.example.com/",
    "auth_jwt_audience": "aegis-underwrite",
    "auth_jwks_url": "https://idp.example.com/.well-known/jwks.json",
    "auth_jwt_secret": None,
}


def _settings(**kwargs) -> AppSettings:
    return AppSettings(_env_file=None, **kwargs)  # type: ignore[call-arg]


def test_production_rejects_symmetric_jwt_authentication():
    with pytest.raises(ValidationError, match="asymmetric OIDC JWKS"):
        _settings(
            environment="production",
            database_url=PG,
            auth_jwt_issuer="https://idp.example.com/",
            auth_jwt_audience="aegis-underwrite",
            auth_jwt_secret="local-only-secret",
        )


def test_production_accepts_strong_keys_and_disables_docs():
    settings = _settings(environment="prod", database_url=PG, **STRONG, **OIDC)
    assert settings.environment == "production"
    assert settings.docs_enabled is False


def test_production_requires_database_url():
    with pytest.raises(ValidationError, match="DATABASE_URL is required in production"):
        _settings(environment="production", database_url=None, **STRONG, **OIDC)


def test_document_storage_requires_complete_neon_settings():
    with pytest.raises(ValidationError, match="Neon Object Storage requires"):
        _settings(neon_storage_bucket="private-documents")

    configured = _settings(
        neon_storage_bucket="private-documents",
        aws_endpoint_url_s3="https://branch.storage.example",
        aws_access_key_id="access-key",
        aws_secret_access_key="secret-key",
        aws_region="ap-southeast-1",
    )
    assert configured.document_storage_configured


def test_document_storage_requires_https_endpoint():
    with pytest.raises(ValidationError, match="AWS_ENDPOINT_URL_S3 must use HTTPS"):
        _settings(
            neon_storage_bucket="private-documents",
            aws_endpoint_url_s3="http://branch.storage.example",
            aws_access_key_id="access-key",
            aws_secret_access_key="secret-key",
            aws_region="ap-southeast-1",
        )


def test_document_retention_cannot_exceed_90_days():
    assert _settings(document_retention_days=90).document_retention_days == 90
    with pytest.raises(ValidationError):
        _settings(document_retention_days=91)


def test_database_url_scheme_checked_without_leaking_password():
    with pytest.raises(ValidationError) as exc:
        _settings(database_url="mysql://u:secret-password@h/db", **STRONG)
    assert "postgresql://" in str(exc.value)
    assert "secret-password" not in str(exc.value)


def test_blank_database_url_is_unset():
    assert _settings(database_url="  ", **STRONG).database_url is None


def test_database_url_hidden_in_repr():
    assert "secret-password" not in repr(_settings(database_url=PG, **STRONG))


def test_static_api_keys_are_not_an_identity_configuration():
    configured = _settings(
        **{**STRONG, "auditor_api_key": STRONG["master_api_key"]}
    )
    assert configured.allow_legacy_api_keys is False


def test_wildcard_cors_rejected_outside_development():
    with pytest.raises(ValidationError, match="ALLOWED_ORIGINS"):
        _settings(environment="staging", allowed_origins=["*"], **STRONG, **OIDC)


def test_secrets_are_not_exposed_in_repr():
    assert STRONG["master_api_key"] not in repr(_settings(**STRONG))
