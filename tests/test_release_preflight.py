import json

import httpx
import pytest

from scripts import release_preflight


def _staging_environment(target: str = "staging") -> dict[str, str]:
    return {
        "ENVIRONMENT": target,
        "DATABASE_URL": "postgresql://staging-user:SUPER_SECRET_KEY_12345@db.example.test/app",
        "AUTH_JWT_ISSUER": "https://identity.example.test/",
        "AUTH_JWKS_URL": "https://identity.example.test/.well-known/jwks.json",
        "AUTH_JWT_AUDIENCE": "aegis-underwrite-staging",
        "CLAMAV_HOST": "clamav.staging.internal",
        "CLAMAV_PORT": "3310",
        "SANCTIONS_PROVIDER_MODE": "opensanctions",
        "OPENSANCTIONS_BASE_URL": "https://screening.example.test",
        "OPENSANCTIONS_API_KEY": "SUPER_SECRET_KEY_12345",
        "FRAUD_PROVIDER_MODE": "rest",
        "FRAUD_PROVIDER_BASE_URL": "https://fraud.example.test",
        "FRAUD_PROVIDER_API_KEY": "SUPER_SECRET_KEY_12345",
        "UBO_PROVIDER_MODE": "rest",
        "UBO_PROVIDER_BASE_URL": "https://ubo.example.test",
        "UBO_PROVIDER_API_KEY": "SUPER_SECRET_KEY_12345",
        "NEON_STORAGE_BUCKET": "synthetic-staging-bucket",
        "AWS_ENDPOINT_URL_S3": "https://storage.example.test",
        "AWS_ACCESS_KEY_ID": "SUPER_SECRET_KEY_12345",
        "AWS_SECRET_ACCESS_KEY": "SUPER_SECRET_KEY_12345",
        "AWS_REGION": "us-east-1",
    }


def _check(report: dict[str, object], check_id: str) -> dict[str, str]:
    return next(
        item for item in report["checks"] if item["check_id"] == check_id
    )


def _pass_alembic_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        release_preflight,
        "_alembic_integrity",
        lambda _root=release_preflight.ROOT: release_preflight.CheckResult(
            "ALEMBIC-HEAD", "PASS", "Single expected head and revision graph resolved."
        ),
    )


def test_development_target_passes_with_local_deterministic_adapters():
    report = release_preflight.run_preflight(
        "development",
        environ={"ENVIRONMENT": "development"},
    )

    assert report["passed"] is True
    assert _check(report, "ALEMBIC-HEAD")["status"] == "PASS"
    assert _check(report, "ENV-TARGET")["status"] == "PASS"
    assert _check(report, "DEV-ADAPTERS")["status"] == "PASS"
    assert _check(report, "PROVIDER-SANCTIONS")["status"] == "SKIPPED"


@pytest.mark.parametrize("target", ["staging", "production"])
@pytest.mark.parametrize(
    ("name", "replacement", "check_id"),
    [
        ("SANCTIONS_PROVIDER_MODE", "local_watchlist", "PROVIDER-SANCTIONS"),
        ("FRAUD_PROVIDER_MODE", "local_forensics", "PROVIDER-FRAUD"),
        ("UBO_PROVIDER_MODE", "local_graph", "PROVIDER-UBO"),
        ("CLAMAV_HOST", "", "CLAMAV"),
        ("AUTH_JWT_SECRET", "SUPER_SECRET_KEY_12345", "JWT-SYMMETRIC"),
        ("AUTH_JWT_ALGORITHM", "HS256", "JWT-SYMMETRIC"),
    ],
)
def test_staging_and_production_fail_closed_for_unsafe_configuration(
    monkeypatch: pytest.MonkeyPatch, target: str, name: str, replacement: str, check_id: str
):
    _pass_alembic_check(monkeypatch)
    environ = _staging_environment(target)
    environ[name] = replacement

    report = release_preflight.run_preflight(target, environ=environ)

    assert report["passed"] is False
    assert _check(report, check_id)["status"] == "FAIL"


@pytest.mark.parametrize("target", ["staging", "production"])
def test_staging_and_production_pass_with_required_https_configuration(
    monkeypatch: pytest.MonkeyPatch, target: str
):
    _pass_alembic_check(monkeypatch)

    report = release_preflight.run_preflight(
        target,
        environ=_staging_environment(target),
    )

    assert report["passed"] is True
    for check_id in (
        "ENV-TARGET",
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
    ):
        assert _check(report, check_id)["status"] == "PASS"
    assert _check(report, "KYC-EXTERNAL")["status"] == "SKIPPED"


@pytest.mark.parametrize("target", ["staging", "production"])
def test_non_development_target_rejects_environment_mismatch(
    monkeypatch: pytest.MonkeyPatch, target: str
):
    _pass_alembic_check(monkeypatch)
    environ = _staging_environment(target)
    environ["ENVIRONMENT"] = "development"

    report = release_preflight.run_preflight(target, environ=environ)

    assert report["passed"] is False
    assert _check(report, "ENV-TARGET")["status"] == "FAIL"


def test_s3_configuration_aliases_are_accepted(monkeypatch: pytest.MonkeyPatch):
    _pass_alembic_check(monkeypatch)
    environ = _staging_environment()
    for key in (
        "NEON_STORAGE_BUCKET",
        "AWS_ENDPOINT_URL_S3",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_REGION",
    ):
        environ.pop(key)
    environ.update({
        "S3_BUCKET": "synthetic-staging-bucket",
        "S3_ENDPOINT_URL": "https://storage.example.test",
        "S3_ACCESS_KEY_ID": "SUPER_SECRET_KEY_12345",
        "S3_SECRET_ACCESS_KEY": "SUPER_SECRET_KEY_12345",
        "S3_REGION": "us-east-1",
    })

    report = release_preflight.run_preflight("staging", environ=environ)

    assert report["passed"] is True
    assert _check(report, "S3-PRIVATE")["status"] == "PASS"
    assert "[PRESENT]" in _check(report, "S3-PRIVATE")["detail"]
    assert "SUPER_SECRET_KEY_12345" not in _check(
        report, "S3-PRIVATE"
    )["detail"]


def test_s3_preflight_reports_only_presence_for_missing_credentials(
    monkeypatch: pytest.MonkeyPatch,
):
    _pass_alembic_check(monkeypatch)
    environ = _staging_environment()
    environ.pop("AWS_SECRET_ACCESS_KEY")

    report = release_preflight.run_preflight("staging", environ=environ)
    storage = _check(report, "S3-PRIVATE")

    assert report["passed"] is False
    assert storage["status"] == "FAIL"
    assert "S3_SECRET_ACCESS_KEY=[MISSING]" in storage["detail"]


def test_secret_sentinel_never_appears_in_stdout_or_json(tmp_path, monkeypatch, capsys):
    _pass_alembic_check(monkeypatch)
    environ = _staging_environment()
    report_path = tmp_path / "preflight.json"

    exit_code = release_preflight.main(
        ["--target", "staging", "--json-out", str(report_path)],
        environ=environ,
    )

    output = capsys.readouterr().out
    serialized = report_path.read_text(encoding="utf-8")
    assert exit_code == 0
    assert "SUPER_SECRET_KEY_12345" not in output
    assert "SUPER_SECRET_KEY_12345" not in serialized
    assert "postgresql://" not in output + serialized
    assert "database.example.test" not in output + serialized
    assert json.loads(serialized)["passed"] is True


def test_live_probe_passes_for_healthy_endpoints(monkeypatch: pytest.MonkeyPatch):
    _pass_alembic_check(monkeypatch)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json=(
                {"status": "alive"}
                if request.url.path == "/health"
                else {"status": "ready", "database": {"status": "HEALTHY"}}
            ),
        )
    )

    report = release_preflight.run_preflight(
        "staging",
        environ=_staging_environment(),
        base_url="https://staging.example.test",
        transport=transport,
    )

    assert report["passed"] is True
    assert _check(report, "LIVE-HEALTH")["status"] == "PASS"
    assert _check(report, "LIVE-READY")["status"] == "PASS"
    assert _check(report, "LIVE-DATABASE")["status"] == "PASS"


def test_live_probe_fails_when_ready_returns_503(monkeypatch: pytest.MonkeyPatch):
    _pass_alembic_check(monkeypatch)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200 if request.url.path == "/health" else 503,
            json={"status": "alive"}
            if request.url.path == "/health"
            else {"status": "not_ready", "database": {"status": "UNAVAILABLE"}},
        )
    )

    report = release_preflight.run_preflight(
        "staging",
        environ=_staging_environment(),
        base_url="https://staging.example.test",
        transport=transport,
    )

    assert report["passed"] is False
    assert _check(report, "LIVE-HEALTH")["status"] == "PASS"
    assert _check(report, "LIVE-READY")["status"] == "FAIL"
    assert _check(report, "LIVE-DATABASE")["status"] == "FAIL"


def test_live_probe_rejects_and_does_not_report_secret_echo(
    monkeypatch: pytest.MonkeyPatch, capsys
):
    _pass_alembic_check(monkeypatch)
    environ = _staging_environment()
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            json={"detail": environ["OPENSANCTIONS_API_KEY"]},
        )
    )

    exit_code = release_preflight.main(
        [
            "--target",
            "staging",
            "--base-url",
            "https://staging.example.test",
        ],
        environ=environ,
        transport=transport,
    )

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "SUPER_SECRET_KEY_12345" not in output
    assert _check(
        release_preflight.run_preflight(
            "staging",
            environ=environ,
            base_url="https://staging.example.test",
            transport=transport,
        ),
        "LIVE-HEALTH",
    )["status"] == "FAIL"
