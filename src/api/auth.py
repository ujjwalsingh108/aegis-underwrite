"""Individual JWT authentication and role/MFA dependencies."""

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient
from pydantic import BaseModel, ConfigDict

from src.common.config import settings
from src.common.identity_schemas import IdentityRecord, UserRole

_bearer_scheme = HTTPBearer(auto_error=False)
_STRONG_AMR = {"mfa", "totp", "hwk", "webauthn"}


class AuthenticatedUser(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: str
    role: UserRole
    email: str
    display_name: str
    mfa_enabled: bool
    mfa_verified: bool
    mfa_claim_present: bool
    auth_time: int | None
    jti: str
    token_expires_at: datetime


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "invalid_bearer_token", "message": "A valid individual Bearer token is required."},
        headers={"WWW-Authenticate": "Bearer"},
    )


def _mfa_state(claims: dict[str, Any], identity: IdentityRecord) -> tuple[bool, bool, int | None]:
    amr = claims.get("amr", [])
    methods = (
        {amr}
        if isinstance(amr, str)
        else {item for item in amr if isinstance(item, str)}
        if isinstance(amr, list)
        else set()
    )
    explicit = claims.get("mfa_verified") is True
    claim_present = bool(methods.intersection(_STRONG_AMR)) or explicit
    raw_auth_time = claims.get("auth_time")
    auth_time = (
        raw_auth_time
        if isinstance(raw_auth_time, int) and not isinstance(raw_auth_time, bool)
        else None
    )
    now = int(time.time())
    fresh = (
        auth_time is not None
        and auth_time <= now
        and now - auth_time <= settings.mfa_max_age_seconds
    )
    verified_method = bool(methods.intersection(_STRONG_AMR)) or explicit
    return identity.mfa_enabled and verified_method and fresh, claim_present, auth_time


async def _verification_key(token: str) -> tuple[Any, list[str]]:
    if settings.auth_jwks_url:
        algorithms = ["RS256", "ES256"]
        try:
            client = PyJWKClient(settings.auth_jwks_url, timeout=5)
            signing_key = await asyncio.to_thread(client.get_signing_key_from_jwt, token)
        except (jwt.PyJWKClientError, OSError, TimeoutError):
            raise _unauthorized() from None
        return signing_key.key, algorithms

    if settings.auth_jwt_secret is not None and settings.environment in {"development", "test"}:
        return settings.auth_jwt_secret.get_secret_value(), ["HS256"]
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"code": "identity_provider_unconfigured", "message": "JWT verification is not configured."},
    )


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> AuthenticatedUser:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized()
    token = credentials.credentials
    if not settings.auth_jwt_issuer or not settings.auth_jwt_audience:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "identity_provider_unconfigured", "message": "JWT issuer/audience is not configured."},
        )

    key, algorithms = await _verification_key(token)
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") not in algorithms:
            raise _unauthorized()
        claims = jwt.decode(
            token,
            key,
            algorithms=algorithms,
            issuer=settings.auth_jwt_issuer,
            audience=settings.auth_jwt_audience,
            options={
                "require": ["iss", "aud", "exp", "iat", "nbf", "sub", "jti", "email", "display_name"]
            },
        )
    except HTTPException:
        raise
    except jwt.PyJWTError:
        raise _unauthorized() from None

    subject = claims.get("sub")
    jti = claims.get("jti")
    email = claims.get("email")
    display_name = claims.get("display_name")
    expiration = claims.get("exp")
    if not isinstance(subject, str) or not subject.strip():
        raise _unauthorized()
    if not isinstance(jti, str) or not jti.strip():
        raise _unauthorized()
    if not isinstance(email, str) or not email.strip():
        raise _unauthorized()
    if not isinstance(display_name, str) or not display_name.strip():
        raise _unauthorized()
    if not isinstance(expiration, (int, float)) or isinstance(expiration, bool):
        raise _unauthorized()

    store = getattr(request.app.state, "store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Identity store is unavailable.")
    identity = await store.get_identity_by_external_subject(subject)
    if identity is None or not identity.is_active or identity.email.casefold() != email.casefold():
        raise _unauthorized()
    if await store.is_token_revoked(jti):
        raise _unauthorized()

    mfa_verified, mfa_claim_present, auth_time = _mfa_state(claims, identity)
    return AuthenticatedUser(
        user_id=identity.user_id,
        role=identity.role,
        email=identity.email,
        display_name=identity.display_name,
        mfa_enabled=identity.mfa_enabled,
        mfa_verified=mfa_verified,
        mfa_claim_present=mfa_claim_present,
        auth_time=auth_time,
        jti=jti,
        token_expires_at=datetime.fromtimestamp(expiration, tz=timezone.utc),
    )


class RoleChecker:
    """Reusable dependency enforcing a role allowlist."""

    def __init__(self, allowed_roles: list[UserRole]):
        self.allowed_roles = allowed_roles

    async def __call__(
        self, current_user: AuthenticatedUser = Depends(get_current_user)
    ) -> AuthenticatedUser:
        if current_user.role not in self.allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "forbidden", "message": "Role is not authorized for this operation."},
            )
        return current_user


async def require_mfa(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """Require a registered strong second factor with recent authentication time."""
    if not current_user.mfa_enabled or not current_user.mfa_claim_present:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "mfa_required", "message": "A verified MFA step-up is required."},
        )
    if not current_user.mfa_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "mfa_step_up_required", "message": "MFA authentication is stale; step up again."},
        )
    return current_user


__all__ = ["AuthenticatedUser", "RoleChecker", "UserRole", "get_current_user", "require_mfa"]
