"""Secret-safe release configuration and source-schema pre-flight checks."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlsplit

import httpx

EXPECTED_ALEMBIC_HEAD = "0013_outbox_queue_reconciliation"
ROOT = Path(__file__).resolve().parents[1]
ENVIRONMENT_ALIASES = {
    "dev": "development",
    "local": "development",
    "stage": "staging",
    "prod": "production",
}
SENSITIVE_ENV_NAME = re.compile(
    r"(?:SECRET|PASSWORD|TOKEN|API_KEY|ACCESS_KEY|DATABASE_URL|PRIVATE_KEY)", re.IGNORECASE
)
BODY_SECRET_PATTERN = re.compile(
    r"(?i)(?:postgres(?:ql)?(?:\+[a-z0-9_]+)?://\S+|"
    r"https?://[^/\s:@]+:[^/\s@]+@|"
    r"bearer\s+[A-Za-z0-9._~+/-]+|"
    r"(?:password|secret|token|api[_-]?key|access[_-]?key)\s*[:=]\s*"
    r'[\'"]?[^,\s\'"}]+|AKIA[0-9A-Z]{16}|'
    r"\b[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b)"
)
EMAIL_PATTERN = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")
PAN_PATTERN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b", re.IGNORECASE)


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    status: str
    detail: str


class CheckReport(TypedDict):
    check_id: str
    status: str
    detail: str


class PreflightReport(TypedDict):
    target: str
    checks: list[CheckReport]
    passed: bool


def _result(check_id: str, passed: bool, detail: str) -> CheckResult:
    return CheckResult(check_id, "PASS" if passed else "FAIL", detail)


def _skipped(check_id: str, detail: str) -> CheckResult:
    return CheckResult(check_id, "SKIPPED", detail)


def _present(environ: Mapping[str, str], key: str) -> bool:
    value = environ.get(key)
    return isinstance(value, str) and bool(value.strip())


def _first_present(environ: Mapping[str, str], *keys: str) -> str | None:
    for key in keys:
        value = environ.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _https_url(value: str | None) -> bool:
    if not value:
        return False
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme.lower() == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


def _alembic_integrity(root: Path = ROOT) -> CheckResult:
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        script_directory = ScriptDirectory.from_config(
            Config(str(root / "alembic.ini"))
        )
        heads = script_directory.get_heads()
        revisions = list(script_directory.walk_revisions())
        revision_ids = {revision.revision for revision in revisions}
        broken_parent = any(
            parent not in revision_ids
            for revision in revisions
            for parent in (
                revision.down_revision
                if isinstance(revision.down_revision, tuple)
                else (revision.down_revision,)
            )
            if parent is not None
        )
        passed = (
            heads == [EXPECTED_ALEMBIC_HEAD]
            and not broken_parent
            and EXPECTED_ALEMBIC_HEAD in revision_ids
        )
        return _result(
            "ALEMBIC-HEAD",
            passed,
            "Single expected head and revision graph resolved."
            if passed
            else "Expected one intact Alembic head at 0013.",
        )
    except Exception:
        return CheckResult(
            "ALEMBIC-HEAD",
            "FAIL",
            "Alembic revision graph could not be resolved.",
        )


def _target_environment(environ: Mapping[str, str], target: str) -> CheckResult:
    raw = environ.get("ENVIRONMENT", "development").strip().lower()
    actual = ENVIRONMENT_ALIASES.get(raw, raw)
    return _result(
        "ENV-TARGET",
        actual == target,
        "Environment matches requested release target."
        if actual == target
        else "Environment does not match requested release target.",
    )


def _production_staging_checks(environ: Mapping[str, str]) -> list[CheckResult]:
    issuer = _first_present(environ, "OIDC_ISSUER_URL", "AUTH_JWT_ISSUER")
    jwks = _first_present(environ, "OIDC_JWKS_URL", "AUTH_JWKS_URL")
    checks = [
        _result("OIDC-ISSUER", _https_url(issuer), "HTTPS OIDC issuer configured.")
        if issuer
        else CheckResult("OIDC-ISSUER", "FAIL", "HTTPS OIDC issuer is missing."),
        _result("OIDC-JWKS", _https_url(jwks), "HTTPS OIDC JWKS endpoint configured.")
        if jwks
        else CheckResult("OIDC-JWKS", "FAIL", "HTTPS OIDC JWKS endpoint is missing."),
        _result(
            "OIDC-AUDIENCE",
            bool(_first_present(environ, "OIDC_AUDIENCE", "AUTH_JWT_AUDIENCE")),
            "OIDC JWT audience is present."
            if _first_present(environ, "OIDC_AUDIENCE", "AUTH_JWT_AUDIENCE")
            else "OIDC JWT audience is missing.",
        ),
    ]

    symmetric_secret_set = any(
        _present(environ, name)
        for name in ("AUTH_JWT_SECRET", "JWT_SECRET_KEY")
    )
    symmetric_algorithm_set = (
        _first_present(environ, "AUTH_JWT_ALGORITHM", "JWT_ALGORITHM") or ""
    ).upper() in {"HS256", "HS384", "HS512"}
    checks.append(
        _result(
            "JWT-SYMMETRIC",
            not (symmetric_secret_set or symmetric_algorithm_set),
            "No symmetric JWT signing configuration is present."
            if not (symmetric_secret_set or symmetric_algorithm_set)
            else "Symmetric JWT signing is forbidden for this target.",
        )
    )

    clam_host = _first_present(environ, "CLAMAV_HOST")
    clam_port = _first_present(environ, "CLAMAV_PORT")
    clam_host_ok = bool(
        clam_host
        and not any(character.isspace() for character in clam_host)
        and "://" not in clam_host
        and "/" not in clam_host
    )
    valid_port = False
    if clam_port:
        try:
            valid_port = 1 <= int(clam_port) <= 65535
        except ValueError:
            valid_port = False
    checks.append(
        _result(
            "CLAMAV",
            clam_host_ok and valid_port,
            "ClamAV TCP host and port are configured."
            if clam_host_ok and valid_port
            else "ClamAV TCP host or valid port is missing.",
        )
    )

    provider_specs = (
        (
            "SANCTIONS",
            "SANCTIONS_PROVIDER_MODE",
            "opensanctions",
            "OPENSANCTIONS_BASE_URL",
            "OPENSANCTIONS_API_KEY",
        ),
        (
            "FRAUD",
            "FRAUD_PROVIDER_MODE",
            "rest",
            "FRAUD_PROVIDER_BASE_URL",
            "FRAUD_PROVIDER_API_KEY",
        ),
        (
            "UBO",
            "UBO_PROVIDER_MODE",
            "rest",
            "UBO_PROVIDER_BASE_URL",
            "UBO_PROVIDER_API_KEY",
        ),
    )
    for check_id, mode_name, expected_mode, endpoint_name, key_name in provider_specs:
        mode_ok = environ.get(mode_name, "").strip().lower() == expected_mode
        endpoint = _first_present(environ, endpoint_name)
        endpoint_ok = _https_url(endpoint)
        key_ok = _present(environ, key_name)
        checks.append(
            _result(
                f"PROVIDER-{check_id}",
                mode_ok and endpoint_ok and key_ok,
                f"{expected_mode} mode, HTTPS endpoint, and API key presence verified."
                if mode_ok and endpoint_ok and key_ok
                else f"{expected_mode} mode, HTTPS endpoint, and API key are required.",
            )
        )

    storage_fields = (
        ("S3_BUCKET", ("S3_BUCKET", "NEON_STORAGE_BUCKET")),
        ("S3_ENDPOINT_URL", ("S3_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3")),
        ("S3_ACCESS_KEY_ID", ("S3_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID")),
        (
            "S3_SECRET_ACCESS_KEY",
            ("S3_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY"),
        ),
        ("S3_REGION", ("S3_REGION", "AWS_REGION")),
    )
    storage_presence = {
        field: _first_present(environ, *aliases) is not None
        for field, aliases in storage_fields
    }
    storage_endpoint = _first_present(
        environ, "S3_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"
    )
    storage_valid = (
        all(storage_presence.values()) and _https_url(storage_endpoint)
    )
    storage_detail = ", ".join(
        f"{field}=[{'PRESENT' if present else 'MISSING'}]"
        for field, present in storage_presence.items()
    )
    checks.append(
        _result(
            "S3-PRIVATE",
            storage_valid,
            storage_detail,
        )
    )
    database_url = _first_present(environ, "DATABASE_URL")
    valid_database_url = bool(
        database_url and database_url.startswith(("postgresql://", "postgres://"))
    )
    checks.append(
        _result(
            "DATABASE-URL",
            valid_database_url,
            "PostgreSQL database setting is present."
            if valid_database_url
            else "A PostgreSQL database setting is missing or invalid.",
        )
    )
    checks.append(
        _skipped(
            "KYC-EXTERNAL",
            "Live KYC provider readiness requires separate operator sign-off.",
        )
    )
    return checks


def _development_checks(environ: Mapping[str, str]) -> list[CheckResult]:
    expected_modes = (
        environ.get("SANCTIONS_PROVIDER_MODE", "local_watchlist").strip().lower()
        == "local_watchlist"
        and environ.get("FRAUD_PROVIDER_MODE", "local_forensics").strip().lower()
        == "local_forensics"
        and environ.get("UBO_PROVIDER_MODE", "local_graph").strip().lower()
        == "local_graph"
    )
    checks = [
        _result(
            "DEV-ADAPTERS",
            expected_modes,
            "Local deterministic provider adapters are selected."
            if expected_modes
            else "Development provider modes differ from local deterministic defaults.",
        )
    ]
    for check_id in (
        "OIDC-ISSUER",
        "OIDC-JWKS",
        "OIDC-AUDIENCE",
        "JWT-SYMMETRIC",
        "CLAMAV",
        "PROVIDER-SANCTIONS",
        "PROVIDER-FRAUD",
        "PROVIDER-UBO",
        "S3-PRIVATE",
        "DATABASE-URL",
        "KYC-EXTERNAL",
    ):
        checks.append(
            _skipped(check_id, "Live dependency configuration is not required for development.")
        )
    return checks


def _secret_values(environ: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(
        value.strip()
        for name, value in environ.items()
        if SENSITIVE_ENV_NAME.search(name)
        and isinstance(value, str)
        and value.strip()
        and len(value.strip()) >= 4
    )


def _body_is_safe(body: str, environ: Mapping[str, str]) -> bool:
    if BODY_SECRET_PATTERN.search(body) or EMAIL_PATTERN.search(body) or PAN_PATTERN.search(body):
        return False
    return not any(secret in body for secret in _secret_values(environ))


def _probe_live(
    base_url: str,
    environ: Mapping[str, str],
    target: str,
    transport: httpx.BaseTransport | None = None,
) -> list[CheckResult]:
    try:
        parsed = urlsplit(base_url)
        is_local_http = (
            parsed.scheme == "http"
            and target == "development"
            and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        )
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (parsed.scheme != "https" and not is_local_http)
        ):
            raise ValueError
    except ValueError:
        return [
            CheckResult("LIVE-HEALTH", "FAIL", "Probe URL must be HTTPS (or local HTTP for development)."),
            CheckResult("LIVE-READY", "FAIL", "Probe URL must be HTTPS (or local HTTP for development)."),
            CheckResult("LIVE-DATABASE", "FAIL", "Probe URL must be HTTPS (or local HTTP for development)."),
        ]

    try:
        with httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=5.0,
            follow_redirects=False,
            transport=transport,
        ) as client:
            health = client.get("/health")
            health_safe = _body_is_safe(health.text, environ)
            health_ok = health.status_code == 200 and health_safe
            ready = client.get("/ready")
            ready_safe = _body_is_safe(ready.text, environ)
            ready_ok = ready.status_code == 200 and ready_safe
            try:
                ready_body = ready.json()
            except ValueError:
                ready_body = {}
            database_ok = (
                ready_ok
                and isinstance(ready_body, dict)
                and isinstance(ready_body.get("database"), dict)
                and str(ready_body["database"].get("status", "")).upper() == "HEALTHY"
            )
        return [
            _result(
                "LIVE-HEALTH",
                health_ok,
                "Health endpoint returned HTTP 200 without secret-shaped data."
                if health_ok
                else "Health probe failed or response contained secret-shaped data.",
            ),
            _result(
                "LIVE-READY",
                ready_ok,
                "Readiness endpoint returned HTTP 200 without secret-shaped data."
                if ready_ok
                else "Readiness probe failed or response contained secret-shaped data.",
            ),
            _result(
                "LIVE-DATABASE",
                database_ok,
                "Readiness reports a healthy database."
                if database_ok
                else "Readiness does not report a healthy database.",
            ),
        ]
    except httpx.HTTPError:
        return [
            CheckResult("LIVE-HEALTH", "FAIL", "Health endpoint could not be reached."),
            CheckResult("LIVE-READY", "FAIL", "Readiness endpoint could not be reached."),
            CheckResult("LIVE-DATABASE", "FAIL", "Database readiness could not be verified."),
        ]


def run_preflight(
    target: str,
    *,
    environ: Mapping[str, str] | None = None,
    base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    root: Path = ROOT,
) -> PreflightReport:
    env = os.environ if environ is None else environ
    checks = [_alembic_integrity(root), _target_environment(env, target)]
    if target == "development":
        checks.extend(_development_checks(env))
    else:
        checks.extend(_production_staging_checks(env))
    checks.append(
        _skipped(
            "TERRAFORM-PITR",
            "Terraform plan/apply and PITR restore require separate operator validation.",
        )
    )

    if base_url:
        checks.extend(_probe_live(base_url, env, target, transport))
    else:
        checks.extend(
            [
                _skipped("LIVE-HEALTH", "No live base URL was supplied."),
                _skipped("LIVE-READY", "No live base URL was supplied."),
                _skipped("LIVE-DATABASE", "No live base URL was supplied."),
            ]
        )
    return {
        "target": target,
        "checks": [
            {
                "check_id": check.check_id,
                "status": check.status,
                "detail": check.detail,
            }
            for check in checks
        ],
        "passed": all(check.status != "FAIL" for check in checks),
    }


def _print_report(report: PreflightReport) -> None:
    print("CHECK ID             STATUS   RESULT")
    print("-------------------  -------  ------------------------------------------------")
    for check in report["checks"]:
        print(
            f"{check['check_id']:<19}  {check['status']:<7}  {check['detail']}"
        )


def main(
    argv: list[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target",
        required=True,
        choices=("development", "staging", "production"),
    )
    parser.add_argument("--base-url", help="Optional live API base URL; never written to reports.")
    parser.add_argument("--json-out", type=Path, help="Optional redacted JSON audit report path.")
    args = parser.parse_args(argv)
    report = run_preflight(
        args.target,
        environ=environ,
        base_url=args.base_url,
        transport=transport,
    )
    _print_report(report)
    if args.json_out is not None:
        try:
            args.json_out.write_text(
                json.dumps(report, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError:
            print("JSON report could not be written.", file=sys.stderr)
            return 1
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
