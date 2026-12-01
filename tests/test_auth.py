import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from src.api.auth import _mfa_state, get_current_user
from src.common.config import settings
from src.common.identity_schemas import IdentityRecord, UserRole


def _claims() -> dict:
    now = int(time.time())
    return {
        "iss": settings.auth_jwt_issuer,
        "aud": settings.auth_jwt_audience,
        "sub": "individual-subject",
        "jti": str(uuid.uuid4()),
        "email": "reviewer@example.test",
        "display_name": "Individual Reviewer",
        "iat": now,
        "nbf": now - 1,
        "exp": now + 300,
        "auth_time": now,
        "amr": ["pwd", "totp"],
        "role": "ADMIN",
    }


def _token(claims: dict | None = None, *, algorithm: str = "HS256") -> str:
    return jwt.encode(
        _claims() if claims is None else claims,
        settings.auth_jwt_secret.get_secret_value() if algorithm != "none" else "",
        algorithm=algorithm,
    )


def _test_app():
    record = IdentityRecord(
        user_id="reviewer-1",
        external_subject="individual-subject",
        email="reviewer@example.test",
        display_name="Registered Reviewer",
        role=UserRole.UNDERWRITER,
        is_active=True,
        mfa_enabled=True,
    )
    store = MagicMock()
    store.get_identity_by_external_subject = AsyncMock(return_value=record)
    store.is_token_revoked = AsyncMock(return_value=False)
    test_app = FastAPI()
    test_app.state.store = store

    @test_app.get("/me")
    async def me(user=Depends(get_current_user)):
        return user.model_dump(mode="json")

    return test_app, store


@pytest.mark.asyncio
async def test_valid_jwt_resolves_server_role_and_individual():
    app, _ = _test_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/me", headers={"Authorization": f"Bearer {_token()}"})
    assert response.status_code == 200
    assert response.json()["user_id"] == "reviewer-1"
    assert response.json()["role"] == "UNDERWRITER"
    assert response.json()["mfa_verified"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate",
    [
        "expired",
        "tampered",
        "wrong_issuer",
        "wrong_audience",
        "missing_sub",
        "missing_jti",
        "missing_email",
        "missing_display_name",
        "missing_iat",
        "missing_nbf",
    ],
)
async def test_invalid_jwt_claims_are_rejected(mutate):
    claims = _claims()
    if mutate == "expired":
        claims["exp"] = int(time.time()) - 30
    elif mutate == "wrong_issuer":
        claims["iss"] = "https://wrong.example/"
    elif mutate == "wrong_audience":
        claims["aud"] = "other-api"
    elif mutate.startswith("missing_"):
        claims.pop(mutate.removeprefix("missing_"))
    token = _token(claims)
    if mutate == "tampered":
        parts = token.split(".")
        signature = parts[2]
        parts[2] = ("A" if signature[0] != "A" else "B") + signature[1:]
        token = ".".join(parts)
    app, _ = _test_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_unsigned_jwt_and_revoked_token_are_rejected():
    app, store = _test_app()
    unsigned = _token(algorithm="none")
    store.is_token_revoked.return_value = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        unsigned_response = await client.get(
            "/me", headers={"Authorization": f"Bearer {unsigned}"}
        )
        revoked = _token()
        store.is_token_revoked.return_value = True
        revoked_response = await client.get(
            "/me", headers={"Authorization": f"Bearer {revoked}"}
        )
    assert unsigned_response.status_code == 401
    assert revoked_response.status_code == 401


@pytest.mark.asyncio
async def test_oidc_jwks_accepts_asymmetric_signature_without_network(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class FakeJwksClient:
        def __init__(self, url: str, timeout: int):
            assert url == "https://idp.example.test/jwks"
            assert timeout == 5

        def get_signing_key_from_jwt(self, token: str):
            return SimpleNamespace(key=private_key.public_key())

    monkeypatch.setattr(settings, "auth_jwt_secret", None)
    monkeypatch.setattr(settings, "auth_jwks_url", "https://idp.example.test/jwks")
    monkeypatch.setattr("src.api.auth.PyJWKClient", FakeJwksClient)
    token = jwt.encode(
        _claims(), private_key, algorithm="RS256", headers={"kid": "test-key"}
    )
    app, _ = _test_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json()["role"] == "UNDERWRITER"


def test_mfa_requires_registered_factor_and_fresh_auth_time():
    record = IdentityRecord(
        user_id="reviewer-1",
        external_subject="individual-subject",
        email="reviewer@example.test",
        display_name="Reviewer",
        role=UserRole.UNDERWRITER,
        is_active=True,
        mfa_enabled=True,
    )
    valid, claim_present, _ = _mfa_state(
        {"amr": ["pwd", "webauthn"], "auth_time": int(time.time())}, record
    )
    stale, stale_claim, _ = _mfa_state(
        {
            "mfa_verified": True,
            "auth_time": int(time.time()) - settings.mfa_max_age_seconds - 1,
        },
        record,
    )
    assert valid and claim_present
    assert not stale and stale_claim
