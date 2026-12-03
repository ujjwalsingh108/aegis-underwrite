"""
HTTP hardening for the gateway: request IDs, security headers, access logs, rate limiting.
Pure ASGI/Starlette, no extra dependencies.
"""

import base64
import re
import threading
import time
import uuid
from collections import deque

from fastapi import Depends, HTTPException, Request, status
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from src.api.auth import AuthenticatedUser, get_current_user
from src.common.config import settings
from src.common.logger import correlation_id_ctx, get_logger, request_id_ctx
from src.common.telemetry import metrics_registry

logger = get_logger("http")

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
_PII_ID_RE = re.compile(
    r"(?i)(?:\b[A-Z]{5}\d{4}[A-Z]\b|(?<!\d)(?:\d{4}[- ]?){2}\d{4}(?!\d)"
    r"|\b[^\s@]+@[^\s@]+\.[^\s@]+\b)"
)
_JWT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


def _safe_trace_id(value: str) -> bool:
    return bool(
        _REQUEST_ID_RE.fullmatch(value)
        and not _PII_ID_RE.search(value)
        and not _JWT_ID_RE.fullmatch(value)
    )

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    # Underwriting data is sensitive financial PII: never cache it.
    "Cache-Control": "no-store",
}


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Propagates safe correlation IDs, records bounded metrics, and writes access logs."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        incoming = request.headers.get("X-Request-ID", "")
        generated_id = (
            base64.b32encode(uuid.uuid4().bytes)
            .decode("ascii")
            .rstrip("=")
            .lower()
            .translate(str.maketrans("234567", "ghijkl"))
        )
        request_id = incoming if _safe_trace_id(incoming) else f"req-{generated_id}"
        incoming_correlation = request.headers.get("X-Correlation-ID", "")
        correlation_id = incoming_correlation if _safe_trace_id(incoming_correlation) else request_id
        request_token = request_id_ctx.set(request_id)
        correlation_token = correlation_id_ctx.set(correlation_id)
        started = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            route = getattr(request.scope.get("route"), "path", "/unmatched")
            if not isinstance(route, str) or not route.startswith("/"):
                route = "/unmatched"
            method = request.method.upper()
            if method not in _HTTP_METHODS:
                method = "OTHER"
            labels = {
                "method": method,
                "route": route,
                "status_class": f"{status_code // 100}xx",
            }
            metrics_registry.inc_counter("aegis_http_requests_total", labels)
            metrics_registry.observe(
                "aegis_http_request_duration_ms",
                elapsed_ms,
                {"method": method, "route": route},
            )
            logger.info(
                "request",
                extra={
                    "method": request.method,
                    "route": route,
                    "status": status_code,
                    "duration_ms": round(elapsed_ms, 1),
                },
            )
            correlation_id_ctx.reset(correlation_token)
            request_id_ctx.reset(request_token)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Correlation-ID"] = correlation_id
        for header, value in SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        return response


class SlidingWindowRateLimiter:
    """In-process sliding-window limiter keyed by caller identity.

    Limits are per container. Modal can run several gateway containers, so the effective global
    limit is ``limit x containers``; use a shared store (e.g. Redis/Modal Dict) for a hard cap.
    """

    def __init__(self, limit: int, window_seconds: float = 60.0):
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> float | None:
        """Records a hit; returns seconds to wait if the limit is exceeded, else None."""
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return self.window - (now - hits[0])
            hits.append(now)
            return None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


underwriting_limiter = SlidingWindowRateLimiter(settings.rate_limit_per_minute)


async def enforce_rate_limit(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> None:
    retry_after = underwriting_limiter.check(current_user.user_id)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded for underwriting requests.",
            headers={"Retry-After": str(max(1, int(retry_after)))},
        )
