"""Same-origin browser-for-frontend with server-side upstream token storage."""

import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.api.auth import AuthenticatedUser, get_current_user
from src.common.config import settings
from src.ui.dashboard import reviewer_console_page

SESSION_COOKIE = "aegis_bff_session"
SESSION_MAX_AGE_SECONDS = 8 * 60 * 60
_bearer = HTTPBearer(auto_error=False)
router = APIRouter()


@dataclass(frozen=True)
class BFFSession:
    user: AuthenticatedUser
    upstream_token: str
    csrf_token: str
    expires_at: datetime


_sessions: dict[str, BFFSession] = {}
_CASE_ID = r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}"
_REVIEW_ID = _CASE_ID
_ALLOWED_UPSTREAM_PATHS = (
    re.compile(r"cases"),
    re.compile(rf"cases/{_CASE_ID}"),
    re.compile(rf"cases/{_CASE_ID}/documents"),
    re.compile(rf"cases/{_CASE_ID}/documents/link"),
    re.compile(rf"cases/{_CASE_ID}/documents/{_CASE_ID}/content"),
    re.compile(rf"cases/{_CASE_ID}/documents/{_CASE_ID}/evidence"),
    re.compile(rf"cases/{_CASE_ID}/documents/{_CASE_ID}/corrections"),
    re.compile(rf"cases/{_CASE_ID}/confirm"),
    re.compile(rf"cases/{_CASE_ID}/snapshot"),
    re.compile(rf"cases/{_CASE_ID}/verifications/(kyc|sanctions-pep|fraud)"),
    re.compile(rf"cases/{_CASE_ID}/evaluate"),
    re.compile(rf"cases/{_CASE_ID}/finalize"),
    re.compile(r"review-queue"),
    re.compile(rf"review-queue/{_REVIEW_ID}/(claim|resolve)"),
)


def _session_response(session: BFFSession) -> dict[str, str | bool]:
    return {
        "user_id": session.user.user_id,
        "display_name": session.user.display_name,
        "role": session.user.role.value,
        "mfa_verified": session.user.mfa_verified,
        "csrf_token": session.csrf_token,
    }


async def require_bff_session(request: Request) -> BFFSession:
    session_id = request.cookies.get(SESSION_COOKIE)
    if not session_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "bff_session_required", "message": "Sign in to the reviewer console."},
        )
    session = _sessions.get(session_id)
    now = datetime.now(timezone.utc)
    if session is None or session.expires_at <= now or session.user.token_expires_at <= now:
        _sessions.pop(session_id, None)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "bff_session_expired", "message": "Sign in again."},
        )
    return session


async def _require_csrf(
    session: BFFSession = Depends(require_bff_session),
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> BFFSession:
    if x_csrf_token is None or not hmac.compare_digest(x_csrf_token, session.csrf_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "csrf_token_invalid", "message": "A valid CSRF token is required."},
        )
    return session


@router.get("/console", include_in_schema=False)
async def console() -> Response:
    return reviewer_console_page()


@router.post("/bff/session/login")
async def create_bff_session(
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, str | bool]:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail={"code": "operator_token_required"})
    now = datetime.now(timezone.utc)
    expires_at = min(
        user.token_expires_at,
        now + timedelta(seconds=SESSION_MAX_AGE_SECONDS),
    )
    if expires_at <= now:
        raise HTTPException(status_code=401, detail={"code": "operator_token_expired"})
    previous_session = request.cookies.get(SESSION_COOKIE)
    if previous_session:
        _sessions.pop(previous_session, None)
    for existing_id, existing in list(_sessions.items()):
        if existing.expires_at <= now:
            _sessions.pop(existing_id, None)
    session_id = secrets.token_urlsafe(32)
    session = BFFSession(
        user=user,
        upstream_token=credentials.credentials,
        csrf_token=secrets.token_urlsafe(32),
        expires_at=expires_at,
    )
    _sessions[session_id] = session
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=max(1, int((expires_at - now).total_seconds())),
        httponly=True,
        secure=settings.environment in {"staging", "production"},
        samesite="strict",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return _session_response(session)


@router.get("/bff/session")
async def get_bff_session(
    response: Response,
    session: BFFSession = Depends(require_bff_session),
) -> dict[str, str | bool]:
    response.headers["Cache-Control"] = "no-store"
    return _session_response(session)


@router.post("/bff/session/logout")
async def delete_bff_session(
    request: Request,
    response: Response,
    session: BFFSession = Depends(_require_csrf),
) -> dict[str, bool]:
    session_id = request.cookies.get(SESSION_COOKIE)
    if session_id:
        _sessions.pop(session_id, None)
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        httponly=True,
        secure=settings.environment in {"staging", "production"},
        samesite="strict",
    )
    return {"logged_out": True}


@router.api_route(
    "/bff/api/{upstream_path:path}",
    methods=["GET", "POST"],
    include_in_schema=False,
)
async def proxy_case_api(
    upstream_path: str,
    request: Request,
    session: BFFSession = Depends(require_bff_session),
) -> Response:
    method = request.method.upper()
    if not any(pattern.fullmatch(upstream_path) for pattern in _ALLOWED_UPSTREAM_PATHS):
        raise HTTPException(status_code=404, detail={"code": "bff_route_not_allowed"})
    if any(
        key.casefold() in {"token", "jwt", "authorization", "api_key"}
        for key in request.query_params
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "credential_query_parameter_forbidden"},
        )
    if method != "GET":
        csrf_token = request.headers.get("X-CSRF-Token")
        if csrf_token is None or not hmac.compare_digest(csrf_token, session.csrf_token):
            raise HTTPException(
                status_code=403,
                detail={"code": "csrf_token_invalid", "message": "A valid CSRF token is required."},
            )
    headers = {
        "Authorization": f"Bearer {session.upstream_token}",
        "Accept": request.headers.get("accept", "*/*"),
    }
    content_type = request.headers.get("content-type")
    if content_type:
        headers["Content-Type"] = content_type
    idempotency_key = request.headers.get("Idempotency-Key")
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    target = f"/{upstream_path}"
    if request.url.query:
        target = f"{target}?{request.url.query}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=request.app, raise_app_exceptions=False),
        base_url="http://aegis-bff.internal",
        timeout=30.0,
    ) as client:
        upstream = await client.request(
            method,
            target,
            headers=headers,
            content=await request.body() if method != "GET" else None,
        )
    response_headers = {
        key: upstream.headers[key]
        for key in ("content-type", "content-disposition", "cache-control", "x-request-id")
        if key in upstream.headers
    }
    response_headers["Cache-Control"] = "no-store"
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=response_headers,
    )
