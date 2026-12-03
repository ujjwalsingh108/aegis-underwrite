# Aegis Underwrite: Go-Live Sign-Off

## Release boundary

This checklist is the sign-off record for the 15 engineering phases. Repository source and
in-process tests are not proof that external production dependencies are reachable or approved.
The production-readiness report remains **not production-ready** until every external prerequisite
below has an owner, evidence, and approval.

The release gate reads process environment variables only; it does not load `.env` or read secret
values from Modal. It reports only `PASS`, `FAIL`, or `SKIPPED` with fixed, redacted descriptions.
An optional `--base-url` probe performs GET requests only. CI separately checks that the required
Modal secret names exist in the protected `staging` environment; listing names does not verify
secret contents. A passing pre-flight is not a production approval.

## 15-phase P0/P1 control traceability

| Phase | P0/P1 control delivered | Primary code and migration | Focused test suite | Release pre-flight / CI check IDs |
|---|---|---|---|---|
| 1 | Typed, fail-closed verification requests/results, trust and freshness gates | `src/engine/verification_policy.py`, `src/engine/verification_adapters.py`; `0002_verification_persistence` | `tests/test_verification.py`, `tests/test_verification_policy.py`, `tests/test_verification_store.py` | `ALEMBIC-HEAD`, `OIDC-ISSUER`, `OIDC-JWKS`, `OIDC-AUDIENCE`; live provider approval is manual |
| 2 | Per-person OIDC/JWT identity, RBAC, MFA, revocation and maker-checker | `src/api/auth.py`, `src/common/identity_schemas.py`; `0003_identity_rbac_maker_checker` | `tests/test_auth.py`, `tests/test_api.py`, `tests/test_review_workflow.py` | `OIDC-ISSUER`, `OIDC-JWKS`, `OIDC-AUDIENCE`, `JWT-SYMMETRIC` |
| 3 | Quarantine-first document flow, scanner gates, integrity checks and log minimization | `src/vision/document_service.py`, `src/vision/scanner.py`; `0004_document_security_quarantine` | `tests/test_document_service.py`, `tests/test_api.py` | `CLAMAV`, `S3-PRIVATE`, `LIVE-READY` |
| 4 | Deterministic local PAN/entity KYC and cross-document consistency | `src/engine/kyc_local.py`; `0005_kyc_entity_metadata` | `tests/test_kyc_local.py` | `KYC-EXTERNAL` (manual/live provider sign-off; local checks are not registry verification) |
| 5 | Sanctions/PEP adapter, normalized results and protected match triage | `src/engine/sanctions_pep.py`; `0006_sanctions_pep_screening` | `tests/test_sanctions_pep.py` | `PROVIDER-SANCTIONS` |
| 6 | Fraud forensics/provider adapter and non-overridable protected locks | `src/engine/fraud_assessment.py`; `0007_fraud_assessment` | `tests/test_fraud_assessment.py` | `PROVIDER-FRAUD` |
| 7 | UBO requirement and ownership graph/provider verification | `src/engine/ubo_verification.py`; `0008_ubo_verification` | `tests/test_ubo_verification.py` | `PROVIDER-UBO` |
| 8 | Multi-document persistence, structured extraction, provenance and corrections | `src/vision/document_service.py`, `src/api/main.py`; `0009_document_evidence_persistence` | `tests/test_document_evidence.py`, `tests/test_api.py` | `DATABASE-URL`, `S3-PRIVATE`, `LIVE-DATABASE` |
| 9 | Durable reviewer queue, ownership, four-eyes checks and BFF isolation | `src/engine/review_queue.py`, `src/ui/bff.py`, `src/ui/dashboard.py`; `0010_human_review_workflow` | `tests/test_review_workflow.py` | `OIDC-ISSUER`, `OIDC-JWKS`, `OIDC-AUDIENCE`, `JWT-SYMMETRIC` |
| 10 | Versioned deterministic evaluation, provenance/hash and fail-closed gates | `src/engine/policy_registry.py`, `src/engine/orchestrator.py`; `0011_versioned_evaluation_engine` | `tests/test_evaluation_engine.py`, `tests/test_orchestrator.py` | `ALEMBIC-HEAD`, `DATABASE-URL`, `LIVE-DATABASE` |
| 11 | Atomic append-only decision finalization, MFA, disposition and idempotency | `src/engine/decision_store.py`, `src/api/main.py`; `0012_atomic_finalization_ledger` | `tests/test_finalization.py`, `tests/test_api.py` | `ALEMBIC-HEAD`, `DATABASE-URL`, `LIVE-DATABASE` |
| 12 | Transactional outbox/DLQ, retry/replay and item-isolated retention/orphan reconciliation | `src/engine/outbox.py`, `src/vision/document_service.py`, `src/serving/modal_app.py`; `0013_outbox_queue_reconciliation` | `tests/test_outbox_reconciliation.py`, `tests/test_document_service.py` | `ALEMBIC-HEAD`, `DATABASE-URL`, `S3-PRIVATE`, `LIVE-DATABASE` |
| 13 | Dependency-aware readiness, PII-safe metrics, correlation IDs, alerts/runbooks | `src/api/main.py`, `src/api/middleware.py`, `src/common/telemetry.py`; no migration | `tests/test_observability_readiness.py`, `tests/test_api.py` | `LIVE-HEALTH`, `LIVE-READY`, `LIVE-DATABASE` |
| 14 | Synthetic lifecycle/failure harness, isolated staging IaC and PITR/DR procedures | `scripts/synthetic_e2e.py`, `infra/`, `docs/BACKUP_AND_DR_RUNBOOK.md`; no migration | `tests/test_synthetic_e2e.py` | `S3-PRIVATE`, `DATABASE-URL`, `LIVE-READY`; `TERRAFORM-PITR` is manual |
| 15 | Secret-safe configuration gate, protected staged CI/CD and final sign-off | `scripts/release_preflight.py`, `.github/workflows/ci-release.yml`, this checklist; no migration | `tests/test_release_preflight.py` | `ALEMBIC-HEAD`, `ENV-TARGET`, all `OIDC-*`, `JWT-SYMMETRIC`, `CLAMAV`, all `PROVIDER-*`, `S3-PRIVATE`, `DATABASE-URL`, `LIVE-*`; `MODAL-SECRET-NAMES` is checked by the workflow |

`ALEMBIC-HEAD` validates the source migration graph only. `DATABASE-URL` validates process
configuration only; `LIVE-DATABASE` is the optional read-only `/ready` check. Neither is a
substitute for a disposable PostgreSQL migration lifecycle test. `KYC-EXTERNAL` and
`TERRAFORM-PITR` remain explicit manual sign-offs, not automated success claims.

## Repository controls completed

| Control family | Repository evidence | Sign-off state |
|---|---|---|
| Verification, identity, document security and compliance workflows (Phases 1–9) | Typed controls, migrations and focused unit/API tests listed above | Implemented in source; any PostgreSQL-backed result must be distinguished from in-process coverage |
| Evaluation, atomic decisions, outbox, retention and readiness (Phases 10–13) | Versioned migrations through `0013`, fail-closed services, telemetry and operational tests | Implemented in source; external database/provider/storage execution remains unverified |
| Synthetic E2E, recovery and release controls (Phases 14–15) | ASGI harness/tests, Terraform definitions, DR runbook, release gate, CI workflow and this checklist | Implemented in repository; Terraform/provider deployment, live restore and protected CI environment require operational execution |
| Alembic source graph | `0013_outbox_queue_reconciliation` is the expected sole source head | `PASS` only when `ALEMBIC-HEAD` passes; does not certify any database |
| Secret hygiene | CLI/JSON contain statuses and fixed descriptions only; CI secret-name audit suppresses the Modal listing output | No secret values should appear in logs, artifacts, tickets, or reports |

## External and operational prerequisites before production traffic

| Prerequisite | Evidence required | Owner | Status / sign-off |
|---|---|---|---|
| Live OIDC identity provider | HTTPS issuer/JWKS, approved audience and claims, role provisioning, MFA freshness, key rotation and staged authentication test | Identity owner | OPEN |
| Production ClamAV daemon | Reachable TCP host/port, EICAR rejection before parsing, scanner outage remains fail-closed, monitoring | Security/platform | OPEN |
| Live KYC source | Approved provider contract, lawful data basis, credentials, authoritative match semantics and integration test; current local PAN checks are deterministic only | Compliance/product | OPEN |
| OpenSanctions screening | Approved list/provider account, HTTPS endpoint/API key, list freshness and match/ambiguity/outage tests | Compliance | OPEN |
| Fraud service | Approved REST provider, HTTPS endpoint/API key, score semantics, calibration/false-positive review and outage tests | Fraud/risk owner | OPEN |
| UBO/ownership source | Approved REST provider/registry, HTTPS endpoint/API key, ownership evidence and exception workflow | Compliance/legal | OPEN |
| Isolated Neon PostgreSQL and S3-compatible storage | Dedicated staging branch/database/bucket; run migrations and API/storage smoke tests with a separate disposable `TEST_DATABASE_URL`; verify least privilege and cleanup | Database/platform | OPEN |
| Terraform staging apply and PITR restore | Review plan against a disposable staging-only Neon project, apply there, run restore drill, verify `0013`, append-only triggers, object reconciliation and outbox recovery | Platform/database | OPEN |
| Runtime secret parity | Compare required key names/configuration in protected GitHub `staging` environment with Modal `aegis-app-config`, `aegis-rbac-keys`, `aegis-database`, and `aegis-document-storage`; verify only presence/rotation metadata, never copy or print values | Platform/security | OPEN |
| Risk/legal approval | Approve policy thresholds/dispositions, provider use, data residency/retention, privacy/legal basis, RPO/RTO and decision/audit retention | Credit risk/legal | OPEN |
| Production observability and response | Prometheus/blackbox scrape, alert routing, dashboards, on-call ownership, retention/DLQ/scanner/database incident drills | SRE/security | OPEN |
| Production release authorization | Approved change record, exact commit/image, rollback plan, successful isolated staging sign-off and named approvers | Release owner | OPEN |

No production traffic is authorized while any prerequisite is `OPEN`. A pre-flight exit code of zero
means only that the requested target's automated configuration checks passed; it is not legal,
credit-risk, security, database, provider, or deployment approval.

## Release sequence

1. Merge through pull request after `static-and-secret-hygiene` and
   `unit-contract-and-synthetic-e2e` pass.
2. Use the protected GitHub `staging` environment. Confirm the release commit is reachable from
   `main` and the required Modal secret names exist in Modal's `staging` environment. The name
   check does not read or print secret values.
3. Run `python scripts/release_preflight.py --target staging`; stop on any `FAIL`. `SKIPPED`
   `KYC-EXTERNAL`/`TERRAFORM-PITR` are manual release prerequisites, not passes.
4. Run `python -m alembic upgrade head` only with the staging migration-owner `DATABASE_URL`.
   Preserve Alembic head `0013_outbox_queue_reconciliation`; no Phase 15 migration is introduced.
5. Deploy with `modal deploy --env staging src/serving/modal_app.py`, then run
   `python scripts/release_preflight.py --target staging --base-url <staging-https-url>`.
6. Execute synthetic lifecycle, negative security and retention drills against isolated staging;
   verify cleanup and record redacted results and approver names.
7. Reconcile this checklist and the [production readiness report](../PRODUCTION_READINESS_REPORT.md).
   Production release remains a separate manually approved process; this workflow does not deploy
   production.

## Safe command examples

```powershell
python scripts/release_preflight.py --target development
python scripts/release_preflight.py --target staging --json-out release-preflight.json
python scripts/release_preflight.py --target staging --base-url https://staging.example.test
python -m alembic heads
```

The JSON report omits endpoint URLs and configuration values. Do not upload `.env`, Terraform
state/plan files, database URLs, tokens, credentials, document content, or unredacted CI logs as
release evidence.
