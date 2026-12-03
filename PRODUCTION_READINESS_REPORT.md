# Aegis Underwrite: Architecture Discovery and Production Readiness

Assessment date: 2026-12-03
Repository: `aegis-underwrite`
Assessment scope: tracked application source, tests, configuration templates, deployment definitions,
current local configuration presence (values withheld), and read-only Modal app inventory.

> **Verdict: not production-ready and not end-to-end usable for underwriting.** Case evaluation
> now requires fresh, trusted, cleared verification results and blocks incomplete cases with
> HTTP 409 or unavailable providers with HTTP 503. No live independent verification providers
> have been validated. Phase 12 outbox, replay, and retention-reconciliation code and migration,
> plus Phase 13 dependency-aware readiness, PII-safe telemetry, runbooks and alerts, are
> implemented in source; PostgreSQL migration/runtime validation is blocked by DNS. The
> user interface includes a server-rendered reviewer console and same-origin BFF, but deployed
> browser usability has not been validated. A deployed Modal app is listed, but that does not
> verify its code version, required secrets, health, storage, GPU workers, retention job, or
> complete workflow.

### Phase 1 implementation update

The verification foundation has since been implemented in the repository: typed verification
requests/results and per-type status transitions, provider-independent adapter interfaces with
unconfigured defaults, a fail-closed freshness/trust/completeness policy, case-scoped persistence,
and Alembic migrations. `UnderwriteRequest` now rejects caller-supplied verification scores,
flags, and result claims; trusted results cannot be submitted through the API. Startup checks the
migration revision and no longer mutates the schema. These changes do **not** integrate or
configure any external KYC, sanctions/PEP, fraud, or UBO provider. Evaluation and finalization
remain blocked with HTTP 503.

Current Phase 1 validation used the configured `.env` PostgreSQL database directly (no Docker).
All test-ledger rows were cleared with explicit authorization; the database is left at Alembic
revision `0002_verification_persistence` with empty ledger tables. The later Phase 2 migration
advances the configured database to `0003_identity_rbac_maker_checker`; current validation and
cleanup status are recorded below.

### Phase 2 implementation update

Phase 2 adds signed individual Bearer JWT authentication (OIDC JWKS with RS256/ES256, local/test
HS256 only), server-resolved per-person roles and MFA enrollment, JTI revocation checks, case and
document ownership isolation, MFA step-up dependencies, and MFA-protected identity administration.
Migration `0003_identity_rbac_maker_checker` adds `users`, `revoked_tokens`,
`maker_checker_requests`, and append-only `security_audit_events`. Income overrides and conditional
policy exceptions are durable maker-checker requests; the maker cannot self-approve, including an
ADMIN, and the repository independently verifies approved income overrides at confirmation.
Evaluation and finalization remain unconditionally blocked with HTTP 503 after auth, MFA, state,
and evidence preconditions. No external IdP/JWKS endpoint or verification provider is configured;
the first ADMIN must be provisioned through a controlled out-of-band database operation.

### Phase 3 implementation update

Document uploads now enter a private `quarantine/` object prefix and a `PENDING` database scan
state before scanning, rendering, or Vision. Development/test use the built-in EICAR, active-PDF,
and file-type heuristic; staging/production use configured ClamAV TCP INSTREAM and return 503
when it is absent or unavailable. Only a `CLEAN` result is promoted to `verified/`. Infected
uploads are rejected, audited, and purged from quarantine where possible. Download, linking, and
confirmation enforce clean scan state; download and confirmation verify SHA-256 integrity.
S3 writes request AES256 server-side encryption, object keys reject traversal, and retention
cleanup handles verified and quarantine objects. Central JSON logging redacts configured secrets,
bearer/S3 credentials, and PAN/Aadhaar-like values; vLLM schema-failure logs no longer contain
generated output.

Migration `0004_document_security_quarantine` adds checksums, byte sizes, scan state and scanner
metadata. It was the schema head at Phase 3 completion; Phase 4 advances it to
`0005_kyc_entity_metadata`, as recorded below. No production ClamAV endpoint or deployed storage
integration has been verified; the development heuristic is not a substitute for production AV.
Evaluation/finalization remain blocked with HTTP 503.

### Phase 4 implementation update

The local `DeterministicIndianKYCAdapter` now validates strict Indian PAN structure, decodes PAN
entity classes and derives `ubo_required`, checks declared entity type and PAN name initials, and
performs deterministic name, DOB/adult, PAN, PIN and address consistency checks against linked
clean-document identity candidates. Its provenance is explicitly `SYSTEM_DETERMINISTIC`; it does
not claim NSDL, CKYC or other registry verification. `POST /cases/{case_id}/verifications/kyc`
is authenticated, ownership-scoped, MFA-protected and idempotent, and persists the request,
result, history, case entity metadata and audit event. The policy accepts only the named local KYC
provenance and adds UBO to required checks when decoded entity metadata requires it.

Migration `0005_kyc_entity_metadata` adds `decoded_entity_type` and a fail-closed
`ubo_required=true` default to cases and permits the deterministic source-trust value. External
KYC registry, sanctions/PEP, fraud and ownership verification remain unconfigured; UBO
verification is not implemented. Evaluation and finalization remain blocked with HTTP 503.

### Phase 5 implementation update

The case screening route persists sanctions and PEP requests/results/history/audit in a
case-locked transaction, with idempotent replay. A sanctions match atomically creates a protected
rejection; senior-underwriter/ADMIN compliance triage requires fresh MFA, independent reviewer and
written rationale and cannot clear a sanctions match. Migration `0006_sanctions_pep_screening`
adds protection type/reason and triage records.

An OpenSanctions/yente HTTP adapter is implemented but no live provider has been configured or
verified. The local watchlist contains **synthetic test entries only**, not a consolidated sanctions
or Indian PEP reference list: it must never be treated as compliance screening. It is prohibited in
staging/production, where missing/unreachable OpenSanctions returns 503. Local results explicitly
record `watchlist_source=SYNTHETIC_TEST_FIXTURE` and `SYSTEM_DETERMINISTIC` trust; they are not
authoritative. A current authoritative source and live provider validation remain outstanding.
Fraud and UBO providers remain unconfigured; evaluation and finalization stay blocked with HTTP 503.

### Phase 6 implementation update

The owned-case fraud endpoint records idempotent requests, results, history and audit in a
case-locked transaction. Development/test local forensics checks clean, checksum-verified PDF and
image bytes, cross-case hashes and applicant history. Its `SYSTEM_DETERMINISTIC` provenance does
not represent an external fraud bureau. The HTTPS REST adapter has bounded timeouts and retries;
no external fraud bureau has been configured or verified. Unavailable or unreadable inputs fail
closed.

Confirmed fraud creates a protected rejection that cannot be reopened or cleared, including by
ADMIN. MFA and independent reviewer triage can clear an ambiguous result or confirm fraud with a
written rationale. Hash reuse and editing metadata are heuristic signals, not proof of fraud;
the automatic non-overridable lock and its thresholds require risk/legal validation before real
applicant use. Migration `0007_fraud_assessment` adds forensic lookup indexes and expands fraud
result/triage constraints. UBO verification remains pending in Phase 7; evaluation and
finalization remain blocked with HTTP 503.

### Phase 8 implementation update

Clean PDF/image uploads now persist page-level text and provenance-bound structured PDF tables
alongside the Vision candidates. Scanned pages and images use the local OCR adapter, selecting
Tesseract when installed and an offline no-op adapter otherwise. Pages, table cells and Vision
candidates carry document/checksum and extractor provenance and remain explicitly unverified.
Migration `0009_document_evidence_persistence` adds text-page metadata, extracted tables and
append-only document correction records. Authenticated evidence-read and MFA-protected correction
routes preserve raw extractions; confirmation validates source references and records whether the
claim matched an extracted value, a correction, or remains uncorroborated.

The migration is present and startup expects `0009_document_evidence_persistence`, but this
environment could not resolve the configured PostgreSQL host (`socket.gaierror`, Windows
`getaddrinfo failed`). Alembic's current revision, migration lifecycle, API/database integration,
and zero-row cleanup therefore could not be verified; do not treat the migration as applied.
Local extraction/reconciliation tests pass, repository Ruff and mypy pass, and the one-time full
suite is blocked by PostgreSQL DNS failures. Phase 9 implementation is now present in source;
its database migration and integration remain unverified. The unconditional verification gate
was still unconditional at Phase 8 close, when `evaluate` and `finalize` returned HTTP 503;
Phases 10–11 had not yet started.

### Phase 9 implementation update

The source now includes a persisted review queue with idempotent enqueueing for confirmation
discrepancies, low-confidence cited extractions, verification outcomes requiring review, and
maker-checker requests. Reviewers can filter, claim and resolve/escalate items; resolution
requires fresh MFA, an assigned reviewer, notes and four-eyes separation for verification and
maker-checker items. Resolution only changes the queue record and audit trail; it never changes a
verification result or opens the evaluation/finalization gate.

The disabled placeholder was replaced by a server-rendered reviewer console and same-origin BFF.
The browser receives an HttpOnly, SameSite=Strict opaque session cookie and a CSRF token; the
upstream JWT is kept in process memory and is not placed in HTML, JavaScript, query strings or
localStorage. BFF sessions are process-local, so multi-worker/shared-session deployment remains
an operational limitation.

Migration `0010_human_review_workflow` is chained to `0009_document_evidence_persistence`, and
startup now expects `0010_human_review_workflow`. The prerequisite Phase 8 PostgreSQL migration
check and Phase 9 `alembic upgrade head` both failed before connecting because the configured
PostgreSQL hostname could not resolve (`socket.gaierror`, Windows `getaddrinfo failed`). The
database revision, migration lifecycle, DB-backed queue/API behavior and all-table zero-row state
are therefore unverified; do not treat `0009` or `0010` as applied.

Phase 9 local validation: review/BFF in-process tests **4 passed, 1 deselected**; focused queue
scope/fail-closed API tests **2 passed, 58 deselected**; `python -m ruff check src tests`
**All checks passed**; `python -m mypy src` **Success: no issues found in 44 source files**.
The full-suite result is recorded in the validation table after its single final run.

### Phase 10 implementation update

The case evaluation path now uses an immutable `PolicyRegistry` (`in-retail-credit-v1.0.0`) with
a canonical SHA-256 rules hash, policy effective time, stable decision-rule identifiers, configured
credit thresholds, and income-policy constants. Evaluation requires fresh MFA, an active confirmed
snapshot, linked clean and unexpired documents whose bytes pass checksum verification, no
protected-rejection lock, and the latest trusted, fresh, cleared KYC, sanctions, PEP, fraud, and
conditionally UBO results. Verified KYC entity classification is required to omit UBO only for an
`INDIVIDUAL` or `HUF`. Missing, stale, failed, untrusted, matched, protected, or unreviewed results
fail closed with HTTP 409 and reason codes; provider `UNAVAILABLE`/`ERROR` returns HTTP 503. The
deterministic pipeline receives confirmed financial inputs and persisted verification results only.

Evaluations persist policy/rules identity, required verification result IDs and status/trust
metadata, document checksums, evaluation time/actor, and advisory model version. Optional
`Idempotency-Key` replay returns the persisted evaluation without rerunning rules or the advisory;
reusing a key for another snapshot or policy returns HTTP 409. Evaluation persistence, its
`CASE_EVALUATED` audit event, protected-fraud marker, and any `POLICY_EXCEPTION` review item are
transactional. If the optional LLM advisory fails or returns invalid output, a deterministic
approve/conditional outcome is escalated to `MANUAL_REVIEW`; a deterministic rejection is
preserved. Migration `0011_versioned_evaluation_engine` adds case/policy/idempotency metadata and
a partial unique idempotency index while backfilling legacy evaluations.

The Phase 10 evaluation implementation was completed with `0011_versioned_evaluation_engine`.
Phase 11 finalization implementation and validation status are summarized next; PostgreSQL remains
unreachable, so its migration is not claimed as applied.

### Phase 11 implementation update

Finalization is now enabled only for an individually authorized underwriting reviewer with fresh
MFA, a current evaluated snapshot, matching evaluation ID, current policy/version provenance,
fresh trusted and cleared required verifications, no applicable protected rejection or open
approval-blocking review item, and clean, unexpired, checksum-intact linked documents. Conditional
evaluations cannot be upgraded to unconditional approval; deterministic credit/fraud rejections
cannot be overridden, and manual-review approvals require a senior reviewer or ADMIN with
four-eyes separation. The PostgreSQL repository repeats the critical checks while locking the
case and documents, then atomically writes the final decision and MFA audit event, marks documents
`FINALIZED`, and transitions the case. Idempotent retries require the same case key, evaluation ID,
and disposition, including after snapshot expiry. Finalized decision rows have a database
append-only trigger.

Migration `0012_atomic_finalization_ledger` adds finalization provenance, idempotency indexes,
the append-only trigger and `FINALIZED` document status; startup now expects this revision. The
BFF forwards `Idempotency-Key`, and the reviewer console captures the evaluation ID for the
finalization request. At the Phase 11 checkpoint, source Alembic history reported `0012_atomic_finalization_ledger` as
the sole head. Phase 12 advances the source head and startup expectation to
`0013_outbox_queue_reconciliation`. The configured production PostgreSQL host still fails DNS
resolution, so neither migration is confirmed applied;
database revision, migration round-trip, database-backed finalization and all-table row counts
remain unverified. Do not treat `0012` as applied.

Phase 11 local validation: focused finalization/evaluation/review/API tests **17 passed, 2 deselected**
(migration tests excluded because PostgreSQL is unreachable); `python -m ruff check src tests`
**All checks passed**; `python -m mypy src` **Success: no issues found in 45 source files**.
The one final `python -m pytest -q` run reported **203 passed, 12 failed, 88 errors, 1 skipped**;
the failed migration connections and database-backed fixture setup errors were caused by
PostgreSQL DNS resolution (`socket.gaierror`, Windows `getaddrinfo failed`). Phase 12 work is
summarized next; live external-provider validation remains pending.

### Phase 12 implementation update

Implemented in source: `0013_outbox_queue_reconciliation` adds a durable outbox and a system audit
actor; case evaluation, finalization and trusted fraud/sanctions locks enqueue minimized
allowlisted events in their existing PostgreSQL transactions. A `FOR UPDATE SKIP LOCKED`
dispatcher commits claims before sink I/O, retries with capped exponential backoff, audits
dead-letter transitions, and is scheduled every minute. MFA-authenticated ADMIN replay and
ADMIN/AUDITOR inspection endpoints are available. Retention cleanup isolates snapshot, metadata
and object failures per item; a 60-minute-grace sweep deletes only old unreferenced `quarantine/`
and `verified/` objects and records an audit event.

The configured production PostgreSQL host failed DNS resolution on the required pre-migration
`alembic upgrade head`; no production migration was applied. The production database is not used
for pytest: destructive DB fixtures now require an explicit disposable `TEST_DATABASE_URL`, and
the migration round-trip test is isolated to that test database. No variables were added to `.env`.
The focused Phase 12 command reported **23 passed, 61 skipped**; the single final full-suite run
reported **209 passed, 103 skipped, 0 failed, 0 errors**. PostgreSQL-backed tests were skipped
because no disposable `TEST_DATABASE_URL` was configured. Ruff passed, mypy found no issues in 46
source files, and `python -m alembic heads` reports `0013_outbox_queue_reconciliation` as the sole
source head. Production database migration status and row counts remain unverified.

### Phase 13 implementation update

Implemented dependency-aware `/ready` reporting for PostgreSQL, bounded object-storage and
ClamAV checks, verification-provider configuration, outbox backlog, and explicit upload/evaluation/
finalization capabilities. Public `/health` is liveness-only. ADMIN/AUDITOR-protected `/metrics`
uses a bounded in-process Prometheus registry; `/admin/ops/summary` combines readiness and metrics.
Metrics labels are allowlisted and bounded; request/correlation IDs are validated, logged, returned
as headers, and attached to transactional outbox payloads. PII and token-shaped trace IDs are
rejected. Added operational runbooks and Prometheus alert rules; no migration or schema revision
was added.

### Phase 14 implementation update

Added a synthetic-only async E2E runner for in-process ASGI or explicitly confirmed HTTPS staging,
with individual/corporate workflows, failure-drill callbacks, distinct MFA identities, strict
synthetic fixture checks, telemetry leakage checks, and mandatory cleanup. Added four deterministic
in-process tests. Added a Terraform root for a dedicated disposable Neon staging project, branch,
database, application role, private object bucket and PITR retention, plus a least-privilege SQL
bootstrap. Added backup/PITR recovery procedures with proposed RPO/RTO targets and post-restore
ledger, trigger, object-reconciliation and outbox checks. No production service, database, or
credentials were used; no Terraform provisioning or PITR restore was attempted.
The runner checks telemetry endpoint access, format and leakage; exact cumulative metric-count
reconciliation and live append-only audit visibility still require an isolated-staging probe and
have not been validated by the fake ASGI service.

### Phase 15 final closure

Added `scripts/release_preflight.py` for secret-safe Alembic/environment configuration checks and
optional GET-only health/readiness probing, `tests/test_release_preflight.py`, and a GitHub Actions
pipeline with static/unit gates and a protected staging-only migration/deploy job. The pipeline
checks required Modal secret names without printing the listing; it cannot inspect remote secret
values. Added `docs/GO_LIVE_CHECKLIST.md` with 15-phase traceability and explicit operator sign-offs.
Engineering controls are implemented in source; this does not establish live IdP, ClamAV, provider,
Neon/S3, Modal secret-value parity, PITR restore, or credit-risk/legal approval. Production remains
blocked until those external prerequisites are evidenced and signed off.

## 1. Executive Summary

Phase 15 adds repeatable, redacted release gates and a protected staging deployment path. The
gate is a configuration/source-graph check, not a production certification: a successful staging
pre-flight cannot substitute for the live provider, identity, database/storage, recovery, or
policy/legal sign-offs listed in `docs/GO_LIVE_CHECKLIST.md`.

### What exists

- A FastAPI gateway in `src/api/main.py`, deployed as a Modal ASGI function.
- Individual signed Bearer JWT authentication with roles and active/MFA state resolved from the
  PostgreSQL identity directory. Shared `X-API-Key` values are not accepted on human routes.
- A PostgreSQL-only decision and case store. Alembic owns schema changes; startup checks the
  migration revision and does not perform schema DDL.
- A multi-document case API with evidence upload/linking, human confirmation, expiring input
  snapshots, optional evaluation records, reviewer finalization, and protected fraud-rejection
  state.
- Private S3-compatible object storage support for document originals, and a daily scheduled
  retention function.
- A Qwen2-VL Modal GPU worker that returns unverified financial figure candidates, not verified
  underwriting facts.
- A separate vLLM text worker intended to provide a non-binding advisory after deterministic
  rules.
- Unit and API tests, including synthetic tests for API behavior and local vision-result
  validation.

### Verified blockers

1. Case evaluation now runs only after MFA, snapshot/document integrity, protected-rejection, and
   fresh trusted verification gates pass. Missing, stale, failed, untrusted, matched, or
   unreviewed results return structured HTTP 409; provider `UNAVAILABLE`/`ERROR` returns
   structured HTTP 503. No live independent provider has been verified, so no production case
   is currently expected to pass these gates.
2. Case finalization now has source-level reviewer, MFA, evaluation, verification, evidence,
   disposition and repository-boundary controls. PostgreSQL migration `0012` is not applied or
   validated because the configured host fails DNS; no production database finalization is
   claimed.
3. Caller-controlled verification trust: **resolved in the Phase 1 implementation update.**
   The API schema rejects caller-supplied KYC/tampering scores, PEP/sanctions/UBO flags, and
   result claims; the metrics builder does not consume caller-supplied verification values.
   No independent provider is configured.
4. A server-rendered reviewer console and same-origin BFF are now present in `src/ui/`; the
   in-process workflow is tested, but no deployed/browser end-to-end validation has been run.
5. The live vision worker was called with synthetic content in an earlier observed check. It
   quoted the visible amounts and currency but returned null for the amounts and page numbers.
   The local source now has stronger decoding/parsing and smoke-test assertions, but the
   deployed app's code version is not established by the read-only app listing. Do not equate
   that local code with deployed behavior.
6. The local `.env` was checked without displaying values: environment is `development`, database
   and object-storage settings are present, and LLM review is enabled. Presence is not
   connectivity or production validation. Modal lists one deployed `aegis-underwrite` app with
   zero active tasks; no endpoint, secrets, database, storage, or new GPU health check was
   performed for this report.

### Validation performed for this assessment

| Check | Result | Scope and limitation |
|---|---|---|
| Earlier baseline: `python -m pytest -q` without a database URL | 78 passed, 51 skipped | Historical run; PostgreSQL integration tests were skipped. |
| Earlier baseline: `python -m pytest -q` with `.env` | 128 passed, 1 failed | Historical test-isolation failure, superseded by the passing Phase 1 run below. |
| Phase 1: `python -m pytest -q` with configured `.env` PostgreSQL | **164 passed, 0 failed, 0 errors, 0 skipped** | Includes unit/API-negative tests, PostgreSQL persistence, clean/legacy migration, downgrade/re-upgrade, and isolated-storage coverage. No Docker was used. |
| Phase 2: `python -m pytest -q` with configured `.env` PostgreSQL | **189 passed, 0 failed, 0 errors, 0 skipped** (377.46 s) | Includes Phase 2 JWT/OIDC, RBAC, MFA, maker-checker and PostgreSQL migration/persistence coverage. No Docker was used. |
| Phase 3: `python -m pytest -q` with configured `.env` PostgreSQL | **204 passed, 0 failed, 0 errors, 0 skipped** (571.16 s) | Includes scanner/quarantine, API/storage integrity, log-redaction, and migration upgrade/downgrade/re-upgrade coverage. |
| Phase 4 targeted: `tests/test_kyc_local.py tests/test_api.py -q` | **76 passed** | Covers local PAN/entity and cross-document behavior plus API persistence, replay, ownership and fail-closed evaluation. |
| Phase 4 focused: `tests/test_kyc_local.py tests/test_candidate_parsing.py -q` | **40 passed** | Covers KYC edge cases and structured identity extraction schema/parsing. |
| Phase 4: `python -m pytest -q` with configured `.env` PostgreSQL | **227 passed, 0 failed, 0 errors, 0 skipped** (561.71 s) | Includes Phase 4 KYC/API/idempotency and Alembic upgrade/downgrade/re-upgrade coverage. No Docker was used. |
| Phase 5: `python -m pytest -q` | **239 passed, 4 failed** (749.65 s) | Four API tests encountered expired MFA freshness on module-level test JWTs during the long run. The fixture was corrected afterward; the full suite was not rerun. |
| Phase 5 targeted after fixture fix: `python -m pytest tests/test_api.py tests/test_sanctions_pep.py -q` | **71 passed** (270.54 s) | Includes all four previously failing API cases, synthetic watchlist, mocked HTTP, concurrent replay and compliance triage; no live provider call. |
| Phase 6: `python -m pytest -q` with configured `.env` PostgreSQL | **261 passed, 0 failed, 0 errors, 0 skipped** (730.90 s) | Full suite, including fraud forensics, API, triage and isolated migration lifecycle tests; no Docker or live provider call. |
| Phase 6 targeted fraud and compliance checks | **19 passed** (153.05 s) | Fraud adapter, migration and fraud/sanctions API tests after final transaction changes. |
| Phase 6: `python -m ruff check src tests` | **All checks passed!** | Final repository lint command. |
| Phase 6: `python -m mypy src` | **Success: no issues found in 40 source files** | Mypy notes that untyped function bodies are not checked by default. |
| Phase 6 Alembic revision and test-row cleanup | **Passed** | Database at `0007_fraud_assessment`; all 15 application tables have 0 rows after tests. |
| Phase 8 focused extraction/reconciliation tests: `python -m pytest tests/test_document_evidence.py -k "not migration" tests/test_candidate_parsing.py -q` | **24 passed, 1 deselected** | Local extraction and reconciliation tests; PostgreSQL migration test excluded. |
| Phase 8: `python -m pytest -q` | **181 passed, 10 failed, 88 errors** (46.86 s) | PostgreSQL-dependent API fixtures and migration checks could not resolve the configured host (`socket.gaierror`, `getaddrinfo failed`); no DB-backed Phase 8 validation is claimed. |
| Phase 8: `python -m ruff check src tests` | **All checks passed!** | Final repository lint command. |
| Phase 8: `python -m mypy src` | **Success: no issues found in 42 source files** | Mypy notes that untyped function bodies are not checked by default. |
| Phase 8 Alembic current revision and test-row cleanup | **Not verified** | `python -m alembic current` failed at PostgreSQL DNS resolution; migration `0009_document_evidence_persistence` was not applied or confirmed, and database row counts could not be checked. |
| Phase 9 review/BFF in-process tests | **4 passed, 1 deselected** | Queue RBAC, four-eyes, MFA, audit behavior and BFF cookie/CSRF/no-token-leak/proxy/fail-closed behavior; PostgreSQL migration test deselected. |
| Phase 9 focused API checks | **2 passed, 58 deselected** | Queue scoping and evaluation fail-closed checks; full API fixture needs PostgreSQL. |
| Phase 9: `.venv\Scripts\python.exe -m pytest -q` | **186 passed, 11 failed, 88 errors** (59.67 s) | All 11 migration-test failures and 88 DB-backed fixture errors stemmed from PostgreSQL DNS resolution (`socket.gaierror`, `getaddrinfo failed`); no DB-backed validation is claimed. |
| Phase 9: `python -m ruff check src tests` | **All checks passed!** | Final repository lint command. |
| Phase 9: `python -m mypy src` | **Success: no issues found in 44 source files** | Mypy notes that untyped function bodies are not checked by default. |
| Phase 9 local Alembic graph: `python -m alembic heads` | **`0010_human_review_workflow` was the sole head** | Historical source graph check; the Phase 10 source graph advances this to `0011_versioned_evaluation_engine`. |
| Phase 9 Alembic upgrade, migration lifecycle and test-row cleanup | **Not verified** | `alembic upgrade head` failed before connecting because the configured PostgreSQL hostname did not resolve; database revision and table row counts are unknown. |
| Phase 10 focused: evaluation/policy/guardrail and mocked API tests | **38 passed** | In-process gates, policy hashes/UBO classification, idempotency, MFA, audit, document-integrity callback and Phase 11 503; no PostgreSQL. |
| Phase 10 BFF regression after updating the evaluation contract | **1 passed** | The test now expects fail-closed HTTP 409 for missing verification results; BFF session/CSRF flow remains functional. |
| Phase 10: `python -m ruff check src tests` | **All checks passed** | Latest source-and-test lint result before final validation. |
| Phase 10: `python -m mypy src` | **Success: no issues found in 45 source files** | Does not validate PostgreSQL runtime behavior. |
| Phase 10 local Alembic graph: `python -m alembic history` | **`0011_versioned_evaluation_engine` is the sole head** | Source migration chain only; it does not confirm that the database is migrated. |
| Phase 10: `python -m pytest -q` | **195 passed, 13 failed, 88 errors** (91.74 s) | PostgreSQL DNS failure (`socket.gaierror`, `getaddrinfo failed`) caused 12 migration/startup failures and 88 DB-backed fixture errors. One BFF assertion still expected Phase 9's HTTP 503; updated to Phase 10's HTTP 409 afterward and verified with the focused test above. Full suite was run once; not rerun after the focused test-only correction. |
| Phase 10 Alembic migration and database row cleanup | **Not verified** | PostgreSQL name resolution failed before connection; no database revision or table row counts are claimed. |
| Phase 11 focused: finalization, evaluation, review, and API tests | **17 passed, 2 deselected** | In-process MFA, disposition, evidence-integrity callback, provider outage, idempotency, BFF header forwarding, API behavior, and evaluation/review coverage. DB migration tests excluded because PostgreSQL DNS is unavailable. |
| Phase 11: `python -m pytest -q` | **203 passed, 12 failed, 88 errors, 1 skipped** (72.23 s) | The single full-suite run preceded the final repository audit-metadata consistency guard; all 12 migration connection failures and 88 PostgreSQL-backed fixture setup errors were caused by configured-host DNS resolution (`socket.gaierror`, Windows `getaddrinfo failed`). Focused tests were rerun after the guard. No database-backed Phase 11 validation is claimed. |
| Phase 11: `python -m ruff check src tests` | **All checks passed!** | Final repository lint command. |
| Phase 11: `python -m mypy src` | **Success: no issues found in 45 source files** | Mypy notes that untyped function bodies are not checked by default. |
| Phase 11 local Alembic graph: `python -m alembic heads` | **`0012_atomic_finalization_ledger` is the sole head** | Source migration graph only; PostgreSQL did not resolve and `0012` was not applied. |
| Phase 11 Alembic upgrade, migration round-trip and row cleanup | **Not verified** | Configured PostgreSQL host failed DNS resolution; actual database revision and table row counts are unknown. |
| Phase 12 focused: `python -m pytest tests/test_outbox_reconciliation.py tests/test_document_service.py tests/test_api.py -q` | **23 passed, 61 skipped** | Unit/API behavior passed; skipped PostgreSQL tests require a dedicated disposable `TEST_DATABASE_URL`. |
| Phase 12: `python -m pytest -q` | **209 passed, 103 skipped, 0 failed, 0 errors** | Single final full-suite run; PostgreSQL integration tests skipped because no disposable test URL was configured. |
| Phase 12: `python -m ruff check src tests` | **All checks passed!** | Final repository lint command. |
| Phase 12: `python -m mypy src` | **Success: no issues found in 46 source files** | Mypy notes that untyped function bodies are not checked by default. |
| Phase 12 local Alembic graph: `python -m alembic heads` | **`0013_outbox_queue_reconciliation` is the sole head** | Source migration graph only; it does not confirm the production database is migrated. |
| Phase 12 production Alembic upgrade and DB migration lifecycle | **Not verified** | The configured production PostgreSQL hostname failed DNS resolution before connection; no migration was applied and row counts are unknown. |
| Phase 13 targeted: readiness, API, outbox reconciliation and review workflow | **18 passed, 61 skipped** | `python -m pytest tests/test_observability_readiness.py tests/test_api.py tests/test_outbox_reconciliation.py tests/test_review_workflow.py -q`; PostgreSQL-dependent tests were skipped. |
| Phase 13: `python -m pytest -q` | **213 passed, 103 skipped, 2 failed** (9.90 s) | Single full-suite run. It exposed a mock `execute()` result assumption and a FastAPI `{path:path}` metric-route validation failure; both were fixed and the focused regressions pass, but the full suite was not rerun under the one-run constraint. PostgreSQL-dependent tests were skipped. |
| Phase 13: `python -m ruff check src tests` | **All checks passed** | Final repository lint after regression fixes. |
| Phase 13: `python -m mypy src` | **Success: no issues found in 47 source files** | Mypy notes that untyped function bodies are not checked by default. |
| Phase 13 local Alembic graph: `python -m alembic heads` | **`0013_outbox_queue_reconciliation` is the sole head** | No Phase 13 migration was added; production DB migration state remains unverified. |
| Phase 14 targeted: `python -m pytest tests/test_synthetic_e2e.py -q` | **4 passed** | Deterministic fake-ASGI workflow and failure-drill tests; no live services or database. |
| Phase 14: `python -m pytest -q` | **219 passed, 103 skipped, 0 failed** | Single final full-suite run. `TEST_DATABASE_URL` was blank; PostgreSQL integration tests were skipped and no production DB was accessed. |
| Phase 14: `python -m ruff check src tests scripts` | **All checks passed!** | Final repository lint command. |
| Phase 14: `python -m mypy src scripts` | **Success: no issues found in 48 source files** | Mypy notes that untyped function bodies are not checked by default. |
| Phase 14 local Alembic graph: `python -m alembic heads` | **`0013_outbox_queue_reconciliation` is the sole head** | No Phase 14 schema migration was added; this does not verify a database migration. |
| Phase 14 `git diff --check` | **Passed** | No whitespace errors. |
| Phase 14 Terraform validation/provisioning | **Not run** | Terraform is not installed in the environment. No plan, apply, or destroy was attempted. |
| Phase 15 targeted: `python -m pytest tests/test_release_preflight.py -q` | **23 passed** | Deterministic target/configuration, fail-closed provider/scanner/JWT, redaction, and mocked live-probe tests. |
| Phase 15: `python -m pytest -q` | **242 passed, 103 skipped, 0 failed, 1 warning** | Final full-suite run with `TEST_DATABASE_URL` blank; PostgreSQL integration tests were skipped and no production database was accessed. The warning is a Starlette/AnyIO deprecation. |
| Phase 15: `python -m ruff check src tests scripts` | **All checks passed!** | Final repository lint command. |
| Phase 15: `python -m mypy src scripts` | **Success: no issues found in 49 source files** | Mypy notes that untyped function bodies are not checked by default. |
| Phase 15 local Alembic graph: `python -m alembic heads` | **`0013_outbox_queue_reconciliation` is the sole head** | No Phase 15 migration was added; source graph only, not a database migration check. |
| Phase 15 `git diff --check` | **Passed** | No whitespace errors in the tracked worktree diff. |
| Phase 15 CI/deployment/live endpoint gate | **Not run** | Protected GitHub Environment, Modal secret names/values, live staging URL, provider endpoints and credentials are not available for verification here. |
| Phase 15 KYC and Terraform/PITR sign-offs | **SKIPPED / OPEN** | External KYC readiness and isolated Terraform apply/PITR restore require separate operator execution; the release gate does not claim these passed. |
| Local environment configuration | Presence checks only | No values, URLs, key lengths, or secrets are printed in this report. Does not prove service reachability. |
| Modal `app list` | One app reported deployed; zero active tasks | Does not establish serving URL health, deployed commit, attached secret contents, or worker readiness. |
| Deployed vision output | Earlier synthetic invocation returned evidence/currency but null values and pages | A failed extraction check; not a deployment-wide test. |

The historical Phase 1 run and final Phase 3 run used the configured `.env` PostgreSQL database
after explicit authorization. Phase 3 fixtures truncate case, document, decision, verification,
identity, revocation, maker-checker, and audit tables and clear them after each fixture. The Phase
4 full suite also used the configured `.env` PostgreSQL database directly; post-run verification
confirmed Alembic head `0005_kyc_entity_metadata` and zero rows in all 14 application tables.
Phase 5 targeted tests used that database directly. Following the interrupted full run, the
identified test case and fixture users were removed, and all 15 application tables were verified
empty at `0006_sanctions_pep_screening`. Never use these fixtures on a database without explicit
authorization. Phase 6 used the configured PostgreSQL database directly and verified it empty
before and after the full run at `0007_fraud_assessment`. Phase 8/9 could not resolve the configured PostgreSQL host, so the current Alembic revision and
row cleanup are unverified; no connection string or other secret is included here.

## 2. Scope and Assessment Methodology

The repository was inspected by tracing API route handlers into the orchestrator, income policy,
deterministic engine, repository transactions, document service, Modal workers, and tests. The
assessment distinguishes source implementation from a successful deployed test. Configuration
presence was checked through booleans only; secret values were neither copied nor included.

The reviewed application tree is `src/api`, `src/common`, `src/engine`, `src/serving`,
`src/training`, `src/ui`, and `src/vision`, plus `tests/`, `pyproject.toml`, `.env.example`,
`README.md`, and this report. `.env` is local and is not tracked. A frontend application and queue
definition are absent. Versioned Alembic migrations and provider-independent verification
adapter interfaces are now present; concrete external verification providers remain unconfigured.

The earlier sections of this report contained results from prior repository states, including
historical smoke-test claims. Those are not treated as current evidence unless repeated and
dated here. In particular, a previously recorded successful text-worker smoke test does not
prove the current deployment's model, code version, or end-to-end workflow.

Evidence labels used below:

- **Implemented** means the path is present in source. It does not imply a deployed test.
- **Verified** means an explicit test or observed execution supports the stated behavior.
- **Unverified** means the code/configuration exists but the claimed environment or operational
  behavior was not tested.
- **Proposed** means target architecture, not current functionality.

## 3. Application Overview

Aegis is a loan/credit underwriting service. Its API accepts an applicant's stated information,
uploads documents, requests human-entered evidence confirmation, and defines deterministic
credit rules with an optional LLM advisory. It is not an insurance premium/rating engine.

The current case workflow is intended to be:

1. Authenticate an individual Bearer JWT and resolve the user's role/MFA state from PostgreSQL.
2. Create a draft case for an applicant.
3. Upload and link one or more PDF, PNG, or JPEG documents.
4. Render pages, request Vision candidates, persist candidate metadata and the original file.
5. Let a reviewer inspect the original and manually enter structured application and income data.
6. Confirm an INR-only, expiring input snapshot and run deterministic income-policy checks.
7. Evaluate only after fresh MFA, document integrity, protected-rejection, and required
   verification-result gates pass; bind the rules result to the snapshot and policy version.
8. Finalize only after fresh reviewer MFA, evidence and verification checks, and policy constraints.

Steps 1-8 are implemented in source, subject to database/storage configuration, trusted provider
results, and human actions. Evaluation and finalization return structured 409/503 responses when
their gates fail. Finalization source and reviewer-console integration are not database- or
deployment-validated; the reviewer console has not been browser-validated.

## 4. Existing Architecture

### 4.1 Existing system context

```mermaid
flowchart LR
    U[Underwriter or auditor]
    BFF[External frontend or BFF - not in repository]
    TRAIN[Offline dataset and Modal training path]
    API[FastAPI gateway on Modal]
    DB[(Neon PostgreSQL)]
    OBJ[(Private Neon Object Storage)]
    VIS[Modal Qwen2-VL GPU worker]
    LLM[Modal vLLM text worker]
    HF[Hugging Face model registry]
    GROQ[Groq API - offline dataset generation only]
    VERIFY[Independent KYC, AML, sanctions, fraud, UBO providers - missing]
    AUDIO[Speech-to-text provider - missing]

    U --> BFF
    BFF -->|Authorization: Bearer OIDC JWT| API
    API --> DB
    API --> OBJ
    API --> VIS
    API -.->|case evaluation blocked before advisory| LLM
    VIS --> HF
    LLM --> HF
    GROQ -->|synthetic training data only| TRAIN
    TRAIN -.->|adapter stored on Modal volume| LLM
    API -.->|not integrated| VERIFY
    API -.->|not integrated| AUDIO
```

### 4.2 Existing component architecture

```mermaid
flowchart TB
    subgraph Existing[Existing repository components]
      ROUTES[FastAPI routes and dependency injection]
      AUTH[OIDC JWT and per-person RBAC/MFA]
      ORCH[PipelineOrchestrator]
      INCOME[Income policy]
      RULES[Deterministic ratio and decision engine]
      GUARD[LLM advisory reconciliation]
      REPO[DecisionRepository protocol and PostgreSQL implementation]
      DOCS[Document validation and page rendering]
      PARSE[Vision candidate parsing]
      VISION[Modal Qwen2-VL worker]
      TEXT[Modal vLLM advisory worker]
      UI[Gradio placeholder; submit disabled]
      SCHED[Modal daily cleanup function]
    end
    subgraph Infra[Configured infrastructure dependencies]
      PG[(PostgreSQL)]
      S3[(S3-compatible private object storage)]
      GPU[Modal GPU containers]
    end
    subgraph Missing[Missing or explicitly blocked]
      VER[Independent verification adapters]
      WEB[Case-management frontend]
      QUEUE[Durable queue and dead-letter handling]
      AUDIO[Audio transcription]
    end

    ROUTES --> AUTH
    ROUTES --> ORCH
    ORCH --> INCOME
    ORCH --> RULES
    ORCH -.->|not reached while gate raises| GUARD
    ORCH --> REPO
    ROUTES --> DOCS
    DOCS --> VISION
    VISION --> PARSE
    ROUTES --> REPO
    REPO --> PG
    DOCS --> S3
    VISION --> GPU
    TEXT --> GPU
    SCHED --> REPO
    SCHED --> S3
    ROUTES -.-> VER
    UI -.-> WEB
    ROUTES -.-> QUEUE
    ROUTES -.-> AUDIO
```

### 4.3 Entry points and components

| Entry point / module | Actual responsibility |
|---|---|
| `src/api/main.py` | FastAPI app, lifespan, error handling, middleware installation, routes and repository dependency injection. |
| `src/serving/modal_app.py` | Modal images, secrets, ASGI gateway function, and daily retention function. |
| `src/serving/vllm_engine.py` | Text-generation Modal class; imports the Vision worker so both workers are registered for deployment. |
| `src/serving/vision_engine.py` | Qwen2-VL Modal class and synthetic local entrypoint for extraction checks. |
| `src/ui/dashboard.py` | Gradio placeholder. Its underwriting callback is nonfunctional and its submit button is disabled. |
| `src/training/dataset_generator.py` | Calls Groq to create synthetic profile/metric examples, labels with the deterministic pipeline, and writes JSONL splits. |
| `src/training/modal_train.py` | Modal entrypoint loading train/eval JSONL from a Modal volume and saving the LoRA adapter to that volume. |
| `src/engine/decision_store.py` | PostgreSQL repository, case/document/snapshot/evaluation/decision persistence, and transactions. |
| `src/vision/document_service.py` | Document validation/rendering, private S3-compatible storage, worker invocation, and expired-object cleanup. |

## 5. Existing Component Inventory

| Component | Source | Current implementation and limitations |
|---|---|---|
| Configuration | `src/common/config.py`, `.env.example` | Pydantic settings for database, storage, model, JWT, CORS, upload, retention, policy, and optional ClamAV host/port/timeout. Production requests fail closed if ClamAV is unconfigured or unavailable. |
| Authentication | `src/api/auth.py` | Validates required JWT signature/claims, OIDC JWKS or local/test HS256, user active status, email binding, MFA claims/freshness, and JTI revocation. External IdP/JWKS configuration is not installed here. |
| Authorization | `src/api/main.py` | Roles come from the individual `users` record; underwriters/senior underwriters are case-owner scoped, auditors are read-only, and ADMIN access is individually attributed. |
| Request hardening | `src/api/middleware.py` | Validated request/correlation IDs, route-template-only access logs, bounded HTTP counters/latency summaries, security headers, and in-process sliding-window rate limiting keyed by individual `user_id`. The limiter is per container, not a global cap. |
| Readiness and metrics | `src/api/main.py`, `src/common/telemetry.py`, `src/common/schemas.py` | Dependency-aware readiness, explicit workflow capability booleans, authenticated Prometheus exposition and ADMIN/AUDITOR operational summary. Metrics use bounded series and strict label contracts. |
| Case workflow | `src/api/main.py`, `src/engine/orchestrator.py` | Draft, evidence upload/link, confirmation, gated versioned evaluation, MFA/evidence/verification-gated finalization and reopen routes. Finalization writes atomically with repository rechecks and idempotency. |
| Income policy | `src/engine/income_policy.py` | Deterministic salary and business calculations based on reviewer-submitted typed evidence. Checks dates, source references, bank credits, years, and certain thresholds; confirmation now reconciles cited table/correction values where available, while mismatches remain uncorroborated. |
| Credit rules | `src/engine/ratio_calculator.py`, `src/engine/pipeline.py`, `src/engine/verification.py` | DTI/DSCR/LTV/liquidity calculations and ordered decision waterfall receive confirmed snapshot values plus persisted, gate-cleared verification results; caller-provided verification flags are not consumed. |
| Policy registry | `src/engine/policy_registry.py` | Immutable active version/effective time, canonical JSON rules and SHA-256 hash; includes threshold and income-policy constants and applies the verified-KYC entity rule for conditional UBO. |
| Advisory guardrail | `src/engine/guardrails.py` | Deterministic results are binding; completed advisory can only escalate, and failed/invalid advisory sends positive deterministic outcomes to `MANUAL_REVIEW`. Rejections remain unchanged. |
| Vision extraction | `src/serving/vision_engine.py`, `src/vision/candidate_parsing.py` | Qwen2-VL receives pages only after successful scan and promotion to `verified/`; financial candidates and identity evidence now carry document/checksum/page/extractor provenance and remain unverified. The deployed synthetic result check failed in the observed invocation. |
| Local KYC | `src/engine/kyc_local.py`, `src/api/main.py` | Deterministic PAN/entity classification and cross-document consistency checks on clean identity evidence; it does not perform registry verification. The authenticated KYC trigger persists results and entity/UBO metadata. |
| Sanctions / PEP | `src/engine/sanctions_pep.py`, `src/api/main.py` | OpenSanctions HTTP adapter and compliance triage; local mode uses synthetic test entries, not an actual screening list. No live provider verified. |
| Fraud forensics | `src/engine/fraud_assessment.py`, `src/api/main.py` | Local deterministic document/hash/history signals for development/test and a fail-closed HTTPS adapter; no live bureau configured or verified. |
| PDF parsing and evidence | `src/vision/parser.py`, `src/vision/document_service.py` | Active clean uploads extract per-page PDF text, structured tables/cells and image/scanned-page OCR; Tesseract is used when available, otherwise an offline no-op OCR adapter. Text, tables and Vision candidates persist provenance as unverified evidence. |
| Malware scanning | `src/vision/scanner.py`, `src/vision/document_service.py` | Built-in heuristic scanning in development/test; ClamAV TCP INSTREAM when configured. Uploads remain quarantined and are not parsed on infected, error, or unavailable outcomes. No production ClamAV host is configured or verified. |
| Object storage | `src/vision/document_service.py` | Private S3-compatible storage, `quarantine/` then `verified/`, AES256 SSE request, path-safe keys, checksum-gated reads, and cleanup of either prefix. No deployed connectivity or access-policy test was run. |
| Database | `src/engine/decision_store.py` | PostgreSQL only. No SQLite fallback. Startup expects Alembic head `0013_outbox_queue_reconciliation`; source migrations `0011`-`0013` add evaluation/finalization provenance, atomic outbox records and retry state. The configured production DB revision remains unverified because its host failed DNS resolution. |
| Logging and correlation | `src/common/logger.py`, `src/api/middleware.py`, `src/serving/vllm_engine.py` | Structured redaction of sensitive fields, Bearer/S3 query credentials, Indian PAN/Aadhaar-like identifiers; request/correlation IDs are validated and included in structured logs. vLLM schema failures log metadata only. |
| Operational procedures | `docs/OPERATIONAL_RUNBOOKS.md`, `ops/alerts.yml` | Runbooks cover DB, scanner/storage, providers/locks, outbox and retention; Prometheus rules cover readiness, 5xx, dead letters, scanning and cleanup. External alert delivery is not verified. |
| Final decision ledger and security audit | `decisions`, `security_audit_events` | Finalization records evaluation/policy/verification provenance and idempotency metadata; the transaction appends an MFA audit event and a database trigger rejects decision updates/deletes. System-generated outbox/reconciliation audit events use a null human actor and constrained `SYSTEM` role. Final records are not included in the 90-day snapshot cleanup. |
| Transactional outbox | `src/engine/outbox.py`, `outbox_events` | PII-minimized lifecycle events are inserted atomically with evaluation/finalization/lock transitions; scheduled delivery supports idempotent HTTPS webhook, bounded retries, dead-letter audit and MFA ADMIN replay. Database application and live delivery are unverified. |
| Frontend and BFF | `src/ui/dashboard.py`, `src/ui/bff.py` | Server-rendered authenticated reviewer console and same-origin BFF support case, evidence, correction, confirmation, verification and queue workflows. Sessions are process-local; no deployed/browser end-to-end validation has been run. |
| Audio | schemas only | `synthetic_voice_probability` exists as an optional input field. No audio upload, transcription, speaker attribution, persisted transcript, or voice verification flow exists. |
| Tests | `tests/` | Unit/API/JWT/MFA/maker-checker/scanner/redaction/KYC/document-evidence, in-process review/BFF and outbox/reconciliation tests plus isolated PostgreSQL migration/persistence tests. PostgreSQL DNS failure blocks DB validation; destructive fixtures require explicit `TEST_DATABASE_URL` and never use production `.env` credentials. No live Modal or browser end-to-end test was run. |

## 6. Actual End-to-End Workflow

### 6.1 Current case lifecycle

```mermaid
sequenceDiagram
    actor Reviewer
    participant BFF as External BFF or client
    participant API as FastAPI on Modal
    participant Auth as OIDC JWT identity/RBAC/MFA checker
    participant DB as PostgreSQL
    participant Store as Private object storage
    participant Vision as Modal Qwen2-VL
    participant Verify as Verification and evidence gate
    participant Orch as PipelineOrchestrator
    participant Rules as Versioned deterministic engine
    participant LLM as Optional vLLM advisory

    Reviewer->>BFF: Submit case workflow action
    BFF->>API: Authorization: Bearer JWT
    API->>Auth: Validate claims and resolve user record
    Auth-->>API: Individual user_id / DB role / MFA state
    API->>DB: POST /cases creates DRAFT
    API-->>BFF: ApplicationCase

    BFF->>API: POST /cases/{id}/documents (multipart)
    API->>API: Size/type checks and render pages
    API->>Vision: extract_candidates(page images)
    Vision-->>API: Unverified candidates (may contain null fields)
    API->>DB: Save candidate metadata and expiry
    API->>Store: Save private original
    API->>DB: Link document to case
    API-->>BFF: DocumentExtractionResponse

    Reviewer->>BFF: Inspect original, enter structured evidence
    BFF->>API: POST /cases/{id}/confirm (INR snapshot)
    API->>Store: Reopen linked source to validate page references
    API->>Orch: confirm_case
    Orch->>Orch: Income policy; reviewer-submitted evidence
    Orch->>DB: Persist expiring snapshot; state CONFIRMED
    API-->>BFF: ConfirmedInputSnapshot

    BFF->>API: POST /cases/{id}/evaluate
    API->>Orch: evaluate_case
    Orch->>DB: Read active snapshot and latest verification results
    Orch->>Store: Re-read linked clean document bytes and verify checksums
    Orch->>Verify: Check freshness, trust, clearance, entity-specific UBO and protected locks
    alt Missing / stale / failed / untrusted / unreviewed evidence
        Verify-->>API: Structured 409 with reason codes
    else Required provider unavailable or errored
        Verify-->>API: Structured 503 with reason codes
    else All preconditions pass
        Orch->>Rules: Confirmed metrics + persisted results + active policy version
        Rules-->>Orch: Deterministic recommendation and reasons
        opt Advisory enabled
            Orch->>LLM: Non-binding advisory
            LLM-->>Orch: Schema-validated result or safe failure
        end
        Orch->>DB: Persist evaluation provenance, audit and policy-exception queue item
        API-->>BFF: Versioned CaseEvaluation
    end

    BFF->>API: POST /cases/{id}/finalize (evaluation ID + Idempotency-Key)
    API->>Orch: finalize_case (fresh MFA)
    Orch->>DB: Recheck state, policy, verification, locks and evidence
    alt Preconditions fail or provider unavailable
        Orch-->>API: Structured 409 or 503; no final decision
    else Preconditions pass
        Orch->>DB: Atomic decision + audit + FINALIZED state
        API-->>BFF: Append-only DecisionRecord
    end
```

### 6.2 Actual end-to-end system flowchart

```mermaid
flowchart TD
    START[Reviewer with individual JWT and DB role]
    CREATE[POST /cases; insert DRAFT]
    UPLOAD[POST case document; validate, render, call Vision]
    PERSIST[Persist unverified candidates and original]
    INSPECT[Human inspects source and candidate]
    CONFIRM[POST confirm; references and income policy checks]
    SNAPSHOT[Persist INR snapshot; CONFIRMED]
    STATE{Current snapshot and valid case state?}
    EVAL[POST evaluate]
    GATE[Fresh verification, document integrity, MFA and protected-lock gates]
    RESULT409[HTTP 409; required result/evidence incomplete]
    RESULT503[HTTP 503; provider unavailable]
    RULES[Versioned deterministic evaluation]
    STORE[Persist provenance + evaluation audit + review exception]
    FINAL[POST finalize with evaluation ID and idempotency key]
    FINALGATE[Fresh MFA, policy, verification and evidence rechecks]
    FINAL503[HTTP 409 conflict / 503 provider outage; no decision written]
    LEDGER[Atomic append-only decision and audit; case FINALIZED]
    GET[GET /ready; PostgreSQL ping only]
    ENDPOINT[GET prior evaluation/decision if present]

    START --> CREATE --> UPLOAD --> PERSIST --> INSPECT --> CONFIRM --> SNAPSHOT
    SNAPSHOT --> STATE
    STATE -->|no; invalid state/evidence| CONFLICT[HTTP 409 or applicable 404/410]
    STATE -->|yes| EVAL --> GATE
    GATE -->|incomplete / stale / match / untrusted| RESULT409
    GATE -->|provider unavailable / error| RESULT503
    GATE -->|complete and eligible| RULES --> STORE
    STORE --> PRIOR[Persisted evaluation bound to snapshot and policy]
    PRIOR --> FINAL --> FINALGATE
    FINALGATE -->|ineligible| FINAL503
    FINALGATE -->|eligible| LEDGER
    GET -->|does not verify vision/storage/providers| ENDPOINT
```

### 6.3 Workflow behavior and failure handling

| Stage | Trigger and component | Inputs / output / persistence | Failure behavior and status |
|---|---|---|---|
| Authentication | Individual OIDC/JWT dependency on protected routes | Signed Bearer claims are validated; `sub` resolves to an active DB identity and DB role. MFA enrollment and JTI revocation are checked server-side. | Missing/malformed/expired/revoked tokens return 401; role and MFA failures return 403. Staging/production require HTTPS issuer/JWKS and reject HS256/static keys. |
| Create case | `POST /cases` | `applicant_id`; inserts `DRAFT` case row. | Database errors propagate to the generic 500 boundary. |
| Upload/link | `POST /cases/{id}/documents` | Multipart PDF/PNG/JPEG; render pages; synchronous Modal vision call; candidate JSON in PostgreSQL; original bytes in private object storage; case-document association in PostgreSQL. | Storage absent -> 503. Oversize/page-limit -> 413. Unsupported -> 415. Invalid -> 422. Vision timeout -> 504; other vision failure -> 502. Upload is not an asynchronous job. |
| Confirm evidence | `POST /cases/{id}/confirm` | Reviewer submits INR application values and typed salary/business evidence. API validates linked source pages/tables/corrections and reconciles cited amounts; uncorroborated claims remain labeled. Income policy calculates the eligible amount; PostgreSQL stores a 90-day snapshot. | Invalid/missing/conflicting evidence -> 409. Direct caller overrides are rejected; an approved, unexpired maker-checker request is required for an income override. |
| Evaluate | `POST /cases/{id}/evaluate` | Requires fresh MFA, active snapshot, exact linked clean/unexpired documents with checksum-verified bytes, no protected lock, and latest fresh/trusted/cleared verification results. Applies immutable policy and persists result provenance, audit, and manual-review queue item transactionally. | Missing/stale/failed/matched/untrusted/unreviewed results or invalid evidence -> structured 409; provider UNAVAILABLE/ERROR -> structured 503. Optional `Idempotency-Key` replays the saved evaluation; conflicting reuse -> 409. |
| Finalize | `POST /cases/{id}/finalize` | Requires fresh MFA, case access, evaluation ID and idempotency key; rechecks snapshot, policy, verifications, protected locks, approval-blocking review items and clean/checksum-intact documents before atomic persistence. | Invalid state/provenance/disposition -> structured 409; unavailable required provider -> 503. Successful finalization writes an immutable decision/audit and transitions the case to `FINALIZED`; exact idempotent retry returns the saved result. |
| Read prior evaluation | `GET /cases/{id}/evaluation` | Reads an evaluation stored against the active snapshot, if any. | A previously persisted evaluation can still be returned. Clients must not treat it as verified solely because this read succeeds. |
| Cleanup | Modal daily 02:00 UTC function | Deletes expired snapshots (and cascading evaluations), then expired object files and candidate metadata. | If object storage is absent it raises after snapshot cleanup. An object deletion/database error can fail the run; no durable retry queue or per-item dead-letter handling is defined. |

### 6.4 State transitions

```text
DRAFT -> EVIDENCE_UPLOADED -> CONFIRMED -> EVALUATED -> FINALIZED
                    ^              |           |
                    |              +-- reopen -+
                    +------ reopen (CONFIRMED or EVALUATED)
```

The repository permits evidence changes only in `DRAFT`/`EVIDENCE_UPLOADED`; reopening
`CONFIRMED`/`EVALUATED` clears the active snapshot and returns to a draft/evidence state.
Cases with a protected fraud rejection cannot be reopened. `FINALIZED` is terminal. An evaluation blocked by gates does not advance the case to `EVALUATED`; successful evaluation
does. Successful finalization atomically advances the case and linked documents to `FINALIZED`.

## 7. Data and Persistence Architecture

### 7.1 Existing data model

| PostgreSQL table | Content and relation | Retention / notes |
|---|---|---|
| `application_cases` | Case identity, applicant ID, creator, state, active snapshot ID, final decision ID. | No general case deletion/retention procedure is defined. |
| `document_extractions` | Upload identity, filename/content type, verified object key, quarantine key, SHA-256, byte size, scan status/version/threat/time, extracted/expiry timestamps, Vision candidates, lifecycle status and optional decision ID. | Migration `0004_document_security_quarantine`; unscanned legacy rows default to `PENDING` and cannot be linked/read/confirmed. Maximum configured retention is 90 days. |
| `document_extracted_tables` | Immutable structured table headers/rows, per-cell raw and parsed amount provenance, document checksum, page/table indexes and extractor version. | Migration `0009_document_evidence_persistence`; cascades with its extraction record. |
| `document_field_corrections` | Append-only reviewer correction, rationale, target page/cell, values and reviewer identity. | Migration `0009_document_evidence_persistence`; cascades with case and extraction records. |
| `case_documents` | Case/document association and link time. One document can be linked only once due the unique `document_id`. | Cascades when case/document is deleted. |
| `case_input_snapshots` | Confirmed application, typed income evidence/result, override, document IDs and reviewer identity in JSONB. | Expires exactly 90 days after confirmation. |
| `verification_requests`, `verification_results`, `verification_history` | Case-bound verification requests, normalized results and status history. | KYC, sanctions/PEP and fraud include idempotency, freshness and provenance. |
| `review_queue_items` | Case/snapshot-bound review items, evidence references, assignment, SLA, resolution and initiating actor. | Migration `0010`; enqueue idempotency is enforced per case/source trigger. Queue resolution does not mutate verification results. |
| `users`, `revoked_tokens`, `maker_checker_requests`, `security_audit_events` | Identity, revocations, maker-checker workflow and security audit. | Audit events reject row updates/deletes. |
| `case_evaluations` | Evaluation JSON and ID, case ID, policy version/rules hash, optional idempotency key, keyed by snapshot ID. Evaluation JSON includes verification/document provenance and advisory version. | Migration `0011`; partial unique `(case_id, idempotency_key)` when the key is present; cascades with snapshot/case. |
| `case_protected_rejections` | Case IDs that cannot be reopened after fraud rejection or a sanctions match; includes protection type and reason. | Case-level protected marker; cascades with case deletion. |
| `verification_triage_records` | Compliance reviewer, decision, rationale, MFA and result reference. | Created by migration `0006`; case/result foreign keys. |
| `decisions` | Final `DecisionRecord` JSONB plus case/snapshot/evaluation, policy/rules, required verification IDs, reviewer, disposition and idempotency metadata. | Migration `0012`; unique partial case/idempotency and evaluation indexes; append-only trigger. Not removed by snapshot/document retention job. |
| `outbox_events` | Minimized lifecycle events, stable idempotency key, delivery status, attempts, due time, last error code and delivery time. | Migration `0013`; unique idempotency key, due-delivery and aggregate indexes. Payloads are constrained to correlation IDs, status/disposition codes, timestamps and policy version. |

Evaluation `AuditTrailEntry` objects are embedded within decision memo/evaluation JSON. The
separate `security_audit_events` table records security/admin events and rejects row updates and
deletes with a database trigger. No event broker or tamper-evident external ledger is configured.
Logs supplement but do not replace durable audit records.

### 7.2 Database transactions and consistency

- Startup opens an asyncpg pool and verifies Alembic head `0013_outbox_queue_reconciliation`;
  schema changes are applied separately and no startup DDL runs.
- Linking, confirmation, gated evaluation persistence, reopening, finalization, and cleanup operations
  use PostgreSQL transactions and row locks for relevant case/document rows.
- Document bytes are first written to `quarantine/` and metadata is inserted as `PENDING`. Scanner
  status and checksum metadata are persisted before clean bytes are promoted to `verified/`.
  Object-store and database operations are compensated on ordinary failures; reconciliation of
  orphaned objects after process termination remains an operational task.
- Finalization locks and rechecks the case, snapshot, active evaluation/policy, latest required
  verification results, protected locks, review items, linked document status/expiry/checksums and
  reviewer identity. Decision insertion, MFA audit event, document `FINALIZED` status and case
  state transition and minimized `CASE_FINALIZED` outbox event commit in one transaction. A DB
  trigger makes decision rows append-only.
- KYC, sanctions/PEP and fraud use case-scoped idempotency keys; sanctions/PEP and fraud results,
  audit and protection locks are committed together under a case row lock.
- Evaluation revalidates the current snapshot, latest persisted verification result IDs/statuses,
  active protected-rejection state and document checksums while locking the case; the evaluation,
  `CASE_EVALUATED` audit/outbox events, fraud lock, and any `POLICY_EXCEPTION` review item commit
  together. Trusted sanctions/fraud lock transitions also enqueue outbox events atomically.
- The policy registry binds each evaluation to canonical rules JSON, SHA-256 hash, policy version
  and effective time. Case-scoped idempotency is enforced both before execution and by a partial
  unique index at persistence.
- Confirmation discrepancies, verification outcomes requiring review and maker-checker requests
  enqueue review items idempotently; resolution and audit are committed transactionally, without
  changing verification results. Low-confidence cited extraction items are also enqueued on
  confirmation.
- Alembic migrations `0001`-`0013` provide versioned schema history in source; the configured
  production database revision and Phase 8-12 migration lifecycle were not verified because
  PostgreSQL DNS resolution failed. Outbox and orphan-object reconciliation are implemented in
  source; delivery and cleanup execution are not deployment-verified.

### 7.3 Data not persisted or not verified

- Structured PDF text and tables, per-cell provenance, and append-only correction records are
  implemented in the active clean-upload path; PostgreSQL persistence and migration execution
  remain unverified due database DNS failure.
- Vision candidates and extracted values are explicitly unverified hints; the model's confidence
  is uncalibrated.
- Reviewer-entered income data and source references are persisted in the expiring snapshot.
  Confirmation checks source existence and reconciles a cited table/correction amount where
  available; a mismatch is marked uncorroborated, not auto-corrected.
- Live independent KYC, sanctions/PEP, fraud, UBO, and audio-transcription results have not been
  verified; local synthetic screening is not a real provider-result source.
- Final `DecisionRecord` rows persist decision memo fields indefinitely; snapshot cleanup does
  not erase those final records.

### 7.4 Retention and deletion

`DOCUMENT_RETENTION_DAYS` is constrained to 1-90 days. Document extraction metadata is bounded
to at most 90 days from extraction. A confirmed snapshot is set to exactly 90 days. The scheduled
function isolates snapshot, object and metadata failures per item, then sweeps old unreferenced
objects under `verified/` and `quarantine/` after a 60-minute grace period. Unconfigured storage
does not stop snapshot cleanup; document metadata is retained when object deletion fails. The
deployed schedule, actual deletion, backup expiry, and object-store lifecycle policy were not
verified. Indefinite decision-record retention is a code behavior, not a confirmed legal retention
decision.

## 8. API and Integration Architecture

### 8.1 Existing route groups

| Method and path | Purpose and current behavior |
|---|---|
| `GET /health` | Public fast liveness response `{"status":"alive"}`; does not check dependencies. |
| `GET /ready` | Secret-free component report for PostgreSQL, object storage, malware scanner, verification providers, outbox backlog and workflow capabilities. Returns 503 for database loss or unavailable required staging/production storage/scanner dependencies; otherwise 200 with `ready` or `degraded`. |
| `GET /metrics` | ADMIN/AUDITOR-only Prometheus exposition with bounded labels and no applicant identifiers. |
| `GET /admin/ops/summary` | ADMIN/AUDITOR-only readiness report plus an in-process metrics snapshot. |
| `GET /auth/me` | Returns individual identity and server-resolved role from a signed Bearer JWT. |
| `/admin/users` | MFA-authenticated ADMIN can provision identities and update role, active, or MFA-enrollment state; actions are audited. |
| `GET /admin/outbox` | ADMIN and read-only AUDITOR can inspect outbox events by status and aggregate ID. |
| `POST /admin/outbox/{event_id}/replay` | Fresh-MFA ADMIN can replay failed/dead-letter events; replay and actor are audited transactionally. |
| `/cases/{case_id}/maker-checker-requests`, `/maker-checker-requests` | Submit and review durable income/policy-exception requests; approve/reject requires an independent MFA-authenticated checker. |
| `POST /cases`, `GET /cases/{case_id}` | Create and read case. |
| `POST /cases/{case_id}/documents`, `/documents/link`, `DELETE /cases/{case_id}/documents/{document_id}` | Upload/extract/link/unlink evidence. |
| `GET /cases/{case_id}/documents`, `GET /cases/{case_id}/documents/{document_id}/content` | Read unverified candidates and retained original. |
| `GET /cases/{case_id}/documents/{document_id}/evidence` | Read persisted page text, structured tables/cell provenance, Vision candidates and correction history after clean/checksum checks. |
| `POST /cases/{case_id}/documents/{document_id}/corrections` | Append a reviewer correction with MFA, ownership, clean-document, checksum and page-bound checks; raw extraction is not overwritten. |
| `POST /cases/{case_id}/confirm`, `GET /cases/{case_id}/snapshot` | Confirm inputs and read current expiring snapshot. |
| `POST /cases/{case_id}/verifications/kyc` | Run or replay the idempotent local deterministic KYC check for an owned case with a confirmed snapshot. |
| `POST /cases/{case_id}/verifications/sanctions-pep` | Run or replay sanctions and PEP screening for an owned confirmed case; provider unavailability returns 503. |
| `POST /cases/{case_id}/verifications/fraud` | Run or replay a case-locked fraud assessment on clean checksum-verified documents; unavailability returns 503. |
| `POST /cases/{case_id}/verifications/{result_id}/triage` | MFA-authenticated senior/ADMIN compliance review with four-eyes checks; sanctions matches and confirmed fraud cannot be cleared. |
| `GET /review-queue` | Lists prioritized work with status/priority/assignment filters and per-person underwriter case scoping; auditors are read-only. |
| `POST /review-queue/{review_item_id}/claim`, `/resolve` | Claim is audited; resolution requires fresh MFA, assignment and notes, applies four-eyes separation, and changes no verification result. |
| `GET /console`, `/bff/session/*`, `/bff/api/*` | Server-rendered reviewer console and authenticated same-origin BFF; opaque HttpOnly session cookie, server-side upstream token, CSRF header for mutations. |
| `POST /cases/{case_id}/evaluate` | Requires fresh MFA, current snapshot, clean/checksum-intact linked documents, no protected lock, and latest fresh/trusted/cleared required verifications. Applies versioned deterministic policy and optional fail-safe advisory; persists provenance/audit atomically. `Idempotency-Key` replays the saved evaluation; conflicting reuse returns 409. |
| `GET /cases/{case_id}/evaluation` | Reads an existing evaluation if present; it does not re-verify it. |
| `POST /cases/{case_id}/finalize` | Requires fresh MFA, an evaluation ID and idempotency key; checks current evaluation/policy, required verification results, protected locks, review items and document integrity before atomically persisting an append-only final decision and audit event. Conflicts return 409; required-provider outage returns 503. |
| `POST /cases/{case_id}/reopen` | Reopens eligible non-finalized cases unless protected rejection exists. |
| `POST /documents/extract`, `GET /documents/{document_id}` | Extract and read unverified candidates outside/within a case. |
| `GET /decisions`, `/decisions/{decision_id}`, `/decisions/{decision_id}/document` | Read final decision ledger and retained source document. |
| `POST /underwrite`, `/underwrite/pdf`, `/underwrite/document`, `/underwrite/document/confirm` | Disabled with HTTP 410. |

Protected calls use `Authorization: Bearer <JWT>`; `X-API-Key` is not accepted. JWT, RBAC,
MFA, and maker-checker failures return structured 401/403/409 responses. Validation is handled
by Pydantic/FastAPI. Known status paths include 401/403 authentication/authorization, 404 missing resources, 409 case/evidence conflicts and structured incomplete-verification/idempotency reason codes,
410 expired/disabled resources, 413 upload/page limits, 415 unsupported formats, 422 invalid
content, 429 in-process rate limits, 502 vision failure, 503 storage/verification unavailable,
and 504 vision timeout. The generic unhandled-error middleware returns a sanitized 500 with a
request ID and logs the exception server-side.

### 8.2 External integrations

| Integration | Current use | Authentication/configuration | Verified here? |
|---|---|---|---|
| Modal | API web function, text/vision GPU workers, scheduled cleanup and optional training job. | CLI identity and named Modal secrets/volumes defined in source. | App inventory only; no service health or current deployed commit validation. |
| Neon PostgreSQL | Decision ledger and case/evidence metadata. | `DATABASE_URL`, asyncpg pool. | Local configuration present; no database ping in this assessment. |
| Neon Object Storage | Original uploaded document bytes via S3-compatible API. | Bucket, HTTPS endpoint, scoped access key/secret and region. | Local settings present; no object put/get/delete test in this assessment. |
| Hugging Face | Base model/processor downloads in GPU containers. | `underwriting_hf_token` Modal secret. | Secret contents and GPU download path not inspected. |
| Groq | Offline synthetic dataset generation only. | `GROQ_API_KEY`, model setting. | No dataset generation call made. |
| Local KYC | Deterministic PAN structure/entity decoding and clean-document consistency checks. | Internal adapter; no external credentials. | Unit/API/PostgreSQL tests pass; no registry query is performed. |
| OpenSanctions/yente | HTTP adapter for sanctions and PEP; local mode has synthetic test data only. | `SANCTIONS_PROVIDER_MODE`, HTTPS endpoint and API key. | Mocked HTTP tests only; live provider not configured or verified. |
| Fraud bureau | HTTPS adapter implemented; local forensic heuristics restricted to development/test. | `FRAUD_PROVIDER_MODE`, HTTPS endpoint and secret. | Mocked HTTP only; no live bureau configured or verified. |
| External KYC registry (NSDL/CKYC) and UBO | None integrated. | No provider adapters or secrets found in application configuration. | Missing; case evaluation remains fail-closed. |
| Speech-to-text | None integrated. | No configuration or service. | Missing. |

No durable message queue or external integration event bus is defined. Vision and advisory
calls occur synchronously as part of request handling and rely on bounded timeouts and Modal
function timeouts. No general retry/circuit-breaker framework is present.

## 9. Security and Compliance Architecture

### Existing controls

- Human workflow routes require signed JWT Bearer authentication. Staging/production config
  requires HTTPS OIDC issuer/JWKS and rejects local symmetric signing keys and the legacy-key
  switch. Roles and active/MFA state are resolved from the identity table, never from role claims.
- JWT validation requires issuer, audience, signature, expiration, issue/not-before times,
  subject, JTI, email, and display name. Revoked JTIs are checked in PostgreSQL.
- MFA step-up with configurable freshness is enforced for overrides, maker-checker decisions,
  case confirmation/evaluation/finalization/reopen, and user/role administration. Case evaluation
  also passes the authenticated MFA state into the repository audit event, which rejects a
  non-MFA persistence attempt.
- Maker-checker decisions enforce distinct maker/checker identities in the orchestrator and
  repository transaction; PostgreSQL also has a `CHECK` constraint. Security audit events are
  append-only at the row-update/delete layer. `SYSTEM` audit actors are separately constrained to
  have no human user ID.
- Case/document reads and writes are per-person for underwriting roles; auditors are read-only.
- Rate limiting keys by the resolved individual `user_id`. Request logs do not include
  Authorization headers or token values.
- CORS is configured from `ALLOWED_ORIGINS`; middleware adds request IDs and security headers,
  including `Cache-Control: no-store`.
- Uploads have byte/magic/extension checks and a quarantine-first scanner gate. Development/test
  use built-in EICAR, active-PDF and file-type heuristics; production must use configured ClamAV.
  Only clean objects reach parsing/Vision and are promoted to `verified/`.
- Object keys reject traversal, S3 writes request AES256 server-side encryption, and checksums are
  checked on downloads and confirmation. Unclean files cannot be linked or confirmed; checksum
  mismatches are audited and mark the document scan state as failed.
- Central JSON logging redacts configured sensitive keys, Bearer and S3 signed credentials,
  PAN/Aadhaar-like identifiers; vLLM schema-failure logging omits generated output and exception
  text.
- Storage credentials use `SecretStr` in local configuration and Modal secrets in deployment
  configuration. This report does not disclose credential values.
- FastAPI validation errors hide environment inputs; generic unhandled errors return sanitized
  responses.
- Vision prompts explicitly treat document pages as untrusted input and instruct the model not
  to follow embedded instructions.
- Direct decision routes are retired. Evaluation and finalization run only after their persisted
  verification and evidence gates pass. Finalization additionally enforces conservative disposition,
  reviewer identity/MFA, and atomic repository rechecks.
- The local KYC endpoint requires underwriting role, case ownership/access, MFA and a confirmed
  snapshot; it records deterministic result provenance, verification history, audit data and
  decoded entity/UBO metadata. Local PAN structure and document consistency are not equivalent to
  government-registry identity validation.
- Sanctions matches create a protected case marker; compliance triage requires MFA, separation
  from the case creator and screening initiator, and a rationale. Sanctions matches are
  non-overridable at the orchestration and repository layers.
- Trusted fraud failures also create a non-overridable protection marker, including when
  independently confirmed through MFA compliance triage. Local signals are heuristic and require
  governance before use on real applicants.
- Extracted text, table cells and Vision candidates retain document/checksum/extractor provenance
  and are always unverified. Reviewer corrections are appended separately, are MFA/audit bound,
  and cannot modify the raw extraction records.
- Confirmation validates linked clean documents, checksum and cited page/table/correction
  existence; value agreement is recorded as matched extraction/correction or uncorroborated
  manual entry. A mismatch is not treated as verified evidence.
- The reviewer console BFF keeps the upstream JWT server-side, uses an HttpOnly/SameSite=Strict
  session cookie and CSRF tokens, and denies credential-like query parameters. Sessions currently
  live in process memory and are not shared across workers.
- Queue resolution requires fresh MFA, an eligible reviewer, assignment and audit logging; creator
  or initiator separation applies to verification/maker-checker items. Resolution cannot change
  provider-result status or bypass finalization's verification/evidence gates.
- Evaluation/finalization and trusted fraud/sanctions lock transitions persist minimized outbox
  events in the same PostgreSQL transaction. Dispatch occurs after commit; webhook URLs require
  HTTPS and are stored as secrets. Dead-letter and replay operations append audit records.
- Admin outbox inspection is limited to ADMIN/AUDITOR; replay requires fresh-MFA ADMIN. The
  scheduled storage reconciliation deletes only old, unreferenced keys beneath approved prefixes
  and audits the result without logging object names.

### Material gaps

- A production OIDC issuer/JWKS endpoint and user provisioning have not been configured or
  validated in the target environment. The first active ADMIN must be provisioned by an
  operator through a controlled DB process; there is no shared-key bootstrap.
- Individual JWT authentication, maker-checker workflow and in-process BFF tests are implemented,
  but no live IdP, deployed BFF, shared session backend or browser end-to-end run has been
  exercised.
- Policy exceptions can be recorded and queued when an evaluation requires manual review; queue
  resolution does not replace required provider results or enable finalization.
- Deterministic local KYC does not contact NSDL, CKYC or another identity registry. Live
  sanctions/PEP and fraud provider validation and UBO ownership verification are still absent;
  cases without current trusted results remain blocked by the evaluation gate.
- No production ClamAV endpoint is configured/verified. Built-in heuristics are not full
  antivirus, and content-disarm/reconstruction or provider checks of document authenticity are
  not implemented.
- The default OCR adapter is a deterministic no-op when Tesseract and `pytesseract` are absent;
  OCR quality and extraction accuracy need representative corpus evaluation. PostgreSQL-backed
  evidence persistence and the 0009 migration could not be verified because the configured
  database hostname failed DNS resolution.
- Retained source records and snapshots have configured expiry, but no verified deployed
  deletion, backup purge, legal hold, export, or subject-erasure workflow is present. The new
  cleanup isolates failures but does not replace backup expiry or legal hold controls.
- Outbox delivery, the optional production webhook, live dead-letter/replay behavior, and
  production migration `0013` remain unverified. A log-only sink is used when no webhook is set;
  that does not constitute a downstream notification integration.
- Log redaction and vLLM output minimization are implemented and unit-tested, but deployed log
  sink behavior, access controls, retention and incident procedures remain unverified.
- API rate limits are per process/container and per individual, not global. Modal scaling can
  multiply the effective limit.
- No independent security assessment, threat model sign-off, dependency/SBOM policy, disaster
  recovery exercise, or deployed access-control test was run.

No compliance certification, regulatory approval, or legal suitability is asserted.

## 10. Known Limitations and Verified Findings

### Evaluation flow (actual code)

```mermaid
flowchart TD
    CLIENT[Client submits confirmed claims only]
    SNAPSHOT[Active expiring confirmed snapshot]
    DOCS[Linked clean documents: expiry and byte checksum]
    VERIFY[Latest required trusted verification results]
    GATE{MFA, policy, evidence, freshness, clearance, protected-lock gates}
    INCOMPLETE[HTTP 409 with reason codes]
    UNAVAILABLE[HTTP 503 for UNAVAILABLE / ERROR provider]
    METRICS[Build metrics from snapshot and persisted results]
    POLICY[Immutable PolicyRegistry version and rules hash]
    RULES[Deterministic pipeline and optional safe advisory]
    SAVE[Transactional evaluation, audit, and policy-exception item]
    FINAL[Finalization: fresh MFA, exact evaluation, current policy and evidence rechecks]
    FINAL_OK[Atomic append-only decision and audit; FINALIZED]
    FINAL_BLOCK[HTTP 409 conflict or 503 provider outage]

    CLIENT --> SNAPSHOT --> DOCS --> GATE
    VERIFY --> GATE
    GATE -->|incomplete, stale, untrusted, match, unreviewed| INCOMPLETE
    GATE -->|provider outage| UNAVAILABLE
    GATE -->|eligible| METRICS --> POLICY --> RULES --> SAVE
    SAVE --> FINAL
    FINAL -->|all checks pass| FINAL_OK
    FINAL -->|check fails| FINAL_BLOCK
```

The evaluation metric and policy path is active only after all persisted-result and document
integrity gates pass. Finalization also rechecks the persisted evaluation, document integrity,
verification freshness/trust/clearance and reviewer authority before writing a final record.

| Observation | Confirmed evidence and root cause | Impact / security implication | Remediation, dependencies, acceptance and tests |
|---|---|---|---|
| Readiness is dependency-aware but deployment reachability is unverified | `GET /ready` reports database latency, object storage, scanner, provider configuration, outbox backlog and workflow capabilities; required DB/storage/scanner failures return 503 in staging/production. Local implementation tests do not establish live service reachability. | A ready response is time-bound and does not prove external providers, production configuration or deployment health. | Monitor readiness and capability metrics; verify each dependency and alert behavior in staging, without exposing secrets or using production for destructive tests. |
| KYC is deterministic, not registry-verified | Local PAN/entity and clean-document consistency adapter persists trusted normalized results, but no NSDL/CKYC or equivalent live source is configured. Caller schemas reject verification scores/flags. | Structural checks do not prove identity against an authoritative registry. | Configure and validate an approved registry adapter; the policy requires fresh trusted KYC and verified entity classification before omitting UBO. |
| Sanctions / PEP provider unverified | OpenSanctions adapter and local synthetic-only mode persist results; live source and list freshness are not verified. | Synthetic fixtures cannot establish compliance clearance. | Configure an authoritative production provider and validate list freshness, match review, ambiguity, outage, and non-overridable sanctions locks. |
| Fraud provider unverified | Local forensics and a REST adapter persist results; no live bureau configured. | Heuristic signals are not a calibrated fraud bureau result. | Validate provider, false-positive policy, score semantics, result freshness and protected-lock behavior before production. |
| UBO verification is conditional | The policy requires UBO unless fresh verified KYC confirms `INDIVIDUAL`/`HUF`; no external ownership registry is configured. | Corporate/entity cases remain blocked without a fresh trusted UBO result. | Integrate authoritative ownership evidence and validate nested owners, mismatch, missing owners and outage behavior. |
| Evaluation fails closed on required checks | `PolicyRegistry`, `VerificationPolicyService`, and `PipelineOrchestrator.evaluate_case()` check MFA, active snapshot, document bytes/checksums, lock state, result freshness/trust/clearance and entity-specific UBO; store rechecks latest result IDs/statuses and document checksums while locking the case. | Missing/stale/failed/matched/unreviewed evidence returns structured 409; provider UNAVAILABLE/ERROR returns structured 503. | Keep providers fail-closed; test all result classes, concurrent changes, idempotency, no writes on block, provenance, and per-person authorization. |
| Finalization fails closed | Orchestrator and repository require fresh MFA, active evaluation/snapshot, current policy and required verification provenance, clean/checksum-intact evidence, no applicable protection/review block, and an eligible reviewer. Repository locks and rechecks state before writing. | Invalid state or changed evidence returns 409; provider outage/error returns 503; no partial decision is committed. | Complete PostgreSQL round-trip/concurrency tests; retain exact-key/evaluation/disposition replay and append-only trigger behavior. |
| Finalization idempotency | Required `Idempotency-Key` plus explicit evaluation ID and disposition are stored; finalized replay returns the prior record only for the same key/evaluation/disposition. | Retries after an unknown client outcome cannot create a second decision; conflicting reuse fails with 409. | Validate under PostgreSQL and concurrent requests; preserve the immutable decision and event. |
| Finalization role and disposition | Underwriting roles require fresh MFA; a conditional evaluation cannot be upgraded, deterministic rejections cannot be overridden, and manual-review approvals require senior/ADMIN plus four-eyes separation. | No caller flag or queue resolution can bypass verification/evidence or deterministic rejection controls. | Exercise all roles, dispositions, four-eyes cases and repository-boundary failures in a reachable isolated DB. |
| Policy and advisory provenance | New evaluations persist policy version/effective time, canonical-rules hash, required verification result IDs/status/trust, document checksums, actor/time, and advisory model version. Legacy rows are marked `legacy-unversioned` by migration `0011`. | Older evaluations do not acquire trustworthy provenance merely through migration; evaluation idempotency is case-scoped. | Reject idempotency-key reuse across snapshots/policies; preserve legacy rows, validate migration backfill and downgrade guard. |
| Vision outputs are unverified | `DocumentFinancialCandidates` and vision prompt explicitly mark candidates as unverified. Human confirmation is required. | OCR/vision mistakes can be silently copied into user input if review is inadequate. | Preserve evidence/page references and explicit reviewer comparison; add calibrated performance corpus, acceptance thresholds, uncertainty and manual review. Do not auto-trust model output. |
| Deployed vision synthetic check failed | Prior remote synthetic invocation returned evidence/currency for visible INR amounts but null `value` and `page_number` fields. The current local worker has a stricter decoder/parser/smoke check; deployed version was not confirmed. | A successful RPC was not a successful extraction; upload may yield unusable candidate values. | Deploy a known revision only after approval; rerun the stricter synthetic test on deployed GPU. Acceptance must require exact values, page 1, currency, and evidence, plus negative/ambiguous cases. |
| Manual review is required | Candidate extraction never confirms evidence; `confirm_case()` receives human structured values. | Reviewer workload and human transcription error remain material. | Provide a real case UI, side-by-side source/document review, provenance highlighting, corrections, reviewer audit, and queue. Usability and authorization tests required. |
| Audio transcription absent | Only an optional synthetic-voice probability schema field exists. No upload/transcription path. | Oral statements cannot be ingested or reconciled with structured claims. | Treat as a separate optional feature; create an audio consent/privacy decision, secure upload, speech-to-text adapter, confidence/provenance, reviewer confirmation and tests. |
| PDF/OCR and table persistence | Structured page/table/cell provenance and append-only correction records are implemented in source; migration `0009` and PostgreSQL persistence remain unverified due DNS. | Extracted values remain unverified; OCR/table quality and DB state are not proven. | Validate multi-page extraction, checksum/page gates, corrections and migration lifecycle against reachable PostgreSQL. |
| Production readiness still depends on external service state | `/ready` now checks database, bounded object-storage/ClamAV health, provider configuration, outbox backlog and explicit workflow capabilities. | A successful process or DB probe alone does not establish that production underwriting is usable; provider checks are configuration status, not live verification calls. | Deploy probes and ADMIN/AUDITOR telemetry, configure alert scraping, and validate provider/storage/scanner states in staging without exposing configuration values. |
| Reviewer console deployment unverified | Server-rendered console and same-origin BFF are in source with process-local sessions and in-process tests; no deployed browser E2E was run. | Multi-worker session sharing and actual user experience are unverified; PostgreSQL finalization was not exercised. | Validate deployment session strategy, browser workflow and errors in isolated staging. |
| Local `.env` and Modal deployment differ in verification evidence | Local settings indicate development mode and configured DB/storage plus enabled LLM. Modal app inventory reports a deployed app, but secret contents, app config, DB and storage connectivity and deployed code version were not checked. | Local configuration does not establish production deployment readiness or secret parity. | Reconcile environment through a redacted checklist/secret metadata, verify health/readiness and each integration in staging, record deployed commit/image and test results. Never print secret values. |
| Phase 11-12 migrations not applied or tested against production | Source revision `0013_outbox_queue_reconciliation` chains to `0012`; startup expects `0013`. Production upgrade failed at DNS resolution. | Configured production database head and row counts remain unknown. | Apply forward `0013` after approval; test `0012` -> `0013` -> `0012` -> `0013` only in a disposable isolated DB, including append-only/audit constraints and zero-row cleanup. |
| Operational telemetry implemented in source; deployment integration unverified | PII-safe in-process counters/gauges/summaries, authenticated metrics/ops routes, correlation propagation, alert rules and runbooks are tracked. | In-process metrics reset on restart and do not aggregate across Modal replicas; alerts require an external Prometheus/blackbox scrape configuration. No distributed tracing or live alert delivery is verified. | Configure scrape targets, blackbox readiness probe, alert routing, retention and on-call ownership; validate thresholds and multi-replica aggregation in staging. |

## 11. Current Production Readiness Matrix

Statuses below use only the categories requested by the architecture-discovery prompt.

| Feature | Current status | Evidence | Business impact | Target architecture | Priority | Dependencies | Acceptance criteria |
|---|---|---|---|---|---|---|---|
| PostgreSQL repository/schema | Phases 1–12 migrations implemented in source; production DB status unverified | `decision_store.py`, Alembic `0001`-`0013`; local graph is at `0013`, live upgrade failed DNS | Cannot confirm production schema head, migration state, or row cleanup. | Managed HA PostgreSQL, versioned migrations, tested pooling/restore. | P0 | Database owner, production secret, backup policy | Apply forward `0013` to the approved production DB; run round-trip only in disposable isolated PostgreSQL; verify test-schema cleanup and backups. |
| Dependency-aware readiness | Implemented in source; production integrations unverified | `/health` is liveness; `/ready` reports DB, storage, scanner, provider configuration, outbox and explicit workflow capabilities with required staging/production dependencies returning 503 | A ready process is not necessarily ready to upload, evaluate or finalize; actual external reachability and production provider readiness still need deployment validation. | Separate liveness/readiness with secret-free component health and capability flags. | P0 | Reachable production DB, private object storage, ClamAV and approved verification providers | Exercise healthy, unavailable and unconfigured component states in staging; confirm response bodies contain no secrets or PII and status codes follow policy. |
| PII-safe telemetry and operations | Implemented in source; monitoring integration unverified | Admin/Auditor `/metrics` and `/admin/ops/summary`, bounded counters/gauges/summaries, correlation propagation, runbooks and Prometheus alerts | Per-process metrics do not aggregate across replicas or survive restarts; alert delivery is not established. | Scraped telemetry, routed alerts, operational response ownership and synthetic drills. | P1 | Prometheus/blackbox scrape targets, alert manager, on-call owner | Validate exposition/RBAC, zero PII labels, readiness/5xx/DLQ/scanner/retention alerts and runbook response in staging. |
| Durable final decision ledger | Atomic finalization and outbox enqueue implemented; PostgreSQL validation blocked | Transactional `finalize_application_case()`, indexed decision provenance/idempotency, append-only decision trigger, audit and `CASE_FINALIZED` outbox event | Source is fail-closed, but database persistence, concurrency and migration state are unverified. | Immutable decision record and append-only audit trail with durable post-commit delivery. | P0 | Reachable PostgreSQL, identity, provider and policy validation | Prove repository rechecks, outbox commit/rollback, exact idempotency replay, disposition guardrails and no role/queue bypass. |
| Transactional outbox and DLQ | Implemented in source; PostgreSQL and downstream delivery unverified | Migration `0013`, allowlisted payload writer, `SKIP LOCKED` dispatcher, retries, dead-letter audit, ADMIN/AUDITOR inspection and MFA ADMIN replay | Notifications are not proven delivered; current DB migration is not applied. | Idempotent event delivery, bounded retry, operator replay and monitored DLQ. | P1 | Reachable PostgreSQL, optional approved webhook, scheduled Modal job | Isolated rollback/commit, retry/backoff/DLQ audit, replay RBAC/MFA and HTTPS sink tests pass; no PII in payload. |
| Local deterministic KYC | Implemented; external registry verification not implemented | `DeterministicIndianKYCAdapter`, owned-case API trigger, persisted `VerificationResult`, history/audit and migration `0005`; PAN structure/entity and clean-document checks | Does not establish identity against NSDL/CKYC or another authoritative registry. | Retain structural checks and add an approved independent registry provider. | P0 | Provider/legal selection, data agreements | Local checks and idempotency pass; registry match/ambiguity/outage tests remain required before enabling decisions. |
| Sanctions/PEP screening | Adapter and triage implemented; live provider unverified; local list synthetic only | HTTP adapter, case-level screening and protected match marker; no authoritative local list or live provider validation | Synthetic test data cannot establish compliance clearance. | Current authoritative lists, operational provider and human escalation. | P0 | Jurisdiction, provider, data licensing and policy approval | Live provider matches, ambiguity, freshness and outages validated; no synthetic list in production. |
| Fraud verification | Local forensics and REST adapter implemented; live bureau unverified | Clean-document metadata/hash/history checks, stored provenance, triage and protected locks | Local signals are heuristic and can misclassify legitimate cases; irreversible locks require risk/legal validation. | Governed independent bureau and reviewed evidence with calibrated thresholds. | P0 | Provider/model governance | Validate provider, false-positive rates, triage and non-overridable-lock policy before deployment. |
| UBO requirement classification | Implemented from PAN entity class; ownership verification not implemented | Migration-backed `decoded_entity_type` and fail-closed `ubo_required`; policy adds UBO requirement for applicable decoded classes | Correctly flags cases requiring UBO checks but does not establish beneficial owners. | Add ownership graph, registry/provider evidence and reviewer workflow. | P0 | Entity policy and jurisdiction | Missing/mismatched owners block or review; all owners traceable to evidence. |
| Case evaluation | Implemented behind fail-closed verification and document gates | `PolicyRegistry`, `VerificationPolicyService`, API MFA, result/document checks, provenance and idempotent persistence; targeted in-process tests pass | No live provider/database validation; cases with incomplete results cannot be evaluated. | Verification-gated deterministic evaluation; advisory remains non-binding. | P0 | Live KYC, sanctions/PEP, fraud, required UBO, reachable PostgreSQL | Fresh required results; exact provenance/hash; replay/conflict/concurrency and no-write-on-block tests on PostgreSQL. |
| Finalization / human decision | Implemented in source; PostgreSQL validation unverified | Fresh MFA, evaluation/policy/verification/evidence checks, conservative dispositions, four-eyes manual-review approval, idempotency and append-only ledger | Database-backed outcomes and live provider readiness are not established; invalid/incomplete requests fail closed. | Atomic, idempotent finalization with reviewer authorization and immutable audit. | P0 | Reachable PostgreSQL, external providers, production identity and policy approval | Migration round-trip and DB tests pass; 409/503 behavior, replay, four-eyes, locks and rollback validated. |
| Multi-document case schema | Implemented in source; PostgreSQL status unverified | PostgreSQL case/document/snapshot/evaluation tables and fixture cleanup; DB DNS failure blocks current integration validation | Operational migration/restore behavior and current DB state are unknown. | Migration-backed schema and retention-tested store. | P1 | PostgreSQL test schema, migration tool | Integration tests pass on an isolated schema and restore/migration matrix. |
| Income evidence policy | Implemented; database persistence unverified | Confirmation reconciles cited extraction/correction amounts; mismatches remain uncorroborated | Human entry and extraction quality still require review; no automatic evidence verification. | Provenance-linked extraction + reviewer correction + policy versioning. | P1 | Document extraction/UI, credit-policy sign-off | Source values reproducibly verified and policy cases approved by risk owner. |
| Vision candidate extraction | Failing in prior deployed check; provenance-enhanced locally | Prior deployed synthetic output had null values/pages; local candidates now carry document/checksum/page/extractor provenance | Candidate values may not be usable; reviewer must check originals. | Validated OCR/Vision with source coordinates, calibrated confidence, fallback and review. | P0 | Known deployment revision, GPU capacity, test corpus | Deployed synthetic/representative set meets agreed field/page/evidence thresholds. |
| PDF text, tables and reviewer corrections | Implemented in source; PostgreSQL persistence unverified | Active clean-upload extraction, OCR fallback, table/cell provenance, append-only corrections, evidence endpoints and reconciliation; migration `0009` not verified against DB | OCR/table accuracy and database migration status remain unproven; all extracted values remain unverified. | Maintain provenance and human review; validate extraction quality and deployment. | P1 | PostgreSQL reachability, representative extraction corpus, reviewer UI | Multi-page tables and OCR persist with exact provenance; corrections are append-only; checksum/page gates and confirmation reconciliation pass on PostgreSQL. |
| Human review queue and BFF console | Implemented in source; PostgreSQL migration and deployment unverified | Idempotent queue triggers, role-scoped listing, audited claim/resolve, fresh MFA/four-eyes checks, BFF CSRF/session isolation; migration `0010` | Queue persistence and shared-session behavior are unverified; no deployed browser flow. | Durable review work queue and authenticated reviewer console. | P0 | Reachable PostgreSQL, deployment session strategy, reviewer policy | Migration lifecycle and zero-row cleanup pass; browser workflow proves ownership, MFA/four-eyes, audit, evaluation reason-code gates, and finalization 409/503 banners. |
| Malware scanning and quarantine | Implemented; production scanner unconfigured | Quarantine-first flow; built-in heuristic tests; ClamAV TCP adapter; no production endpoint configured | Heuristics are not full antivirus; production upload must remain fail-closed until scanner health is verified. | Managed scanner, monitored availability, quarantine lifecycle and incident response. | P0 | ClamAV service/secret, storage policy | Staging EICAR/malicious fixtures are blocked before parsing; scanner outage fails closed. |
| Private document storage | Implemented but unverified | Neon S3 client; quarantine/verified prefixes, AES256 request and checksum gates; no live I/O test | Upload/download/retention can fail in deploy. | Private bucket, least-privilege keys, encryption and operational lifecycle tests. | P0 | Neon bucket/Modal secret | Staging upload/download/delete, permissions, outage and retention checks pass. |
| 90-day retention and orphan reconciliation | Item-isolated cleanup implemented; production schedule/storage unverified | Expiry metadata deletion per item, orphan sweep for old unreferenced `quarantine/` and `verified/` objects, structured failures and system audit | Expired PII may remain if job/storage fails; backup/legal hold is not covered. | Monitored idempotent cleanup, alerts and approved backup/legal-hold policy. | P0 | Storage connectivity, schedule, data policy | Isolated expired and orphan fixtures prove referenced/fresh objects remain, failures do not stop other items, and audit evidence persists. |
| Authentication and reviewer identity | Implemented; production IdP unconfigured | JWT/OIDC verifier, database-backed roles and revocations, MFA freshness, per-person ownership, admin user management, migration `0003` | No target IdP/JWKS or browser/BFF deployment has been configured; first ADMIN needs controlled bootstrap. | Configure OIDC/JWKS and exercise onboarding/rotation in staging. | P0 | Identity provider and frontend BFF | Signed issuer tokens, per-person authorization, MFA and audit pass in deployed staging. |
| Frontend case workflow | Implemented in source; deployment/E2E unverified | Same-origin BFF and server-rendered reviewer console; in-process cookie, CSRF, proxy and fail-closed tests | Multi-worker session sharing and deployed usability are not established. | Secure BFF and case-management/review console. | P0 | Deployment session strategy and browser validation | Browser E2E covers create-to-review; API keys never reach browser. |
| Audio ingestion/transcription | Not implemented | No audio route or transcription worker | Oral application details cannot be ingested as evidence. | Optional consented async transcription and reviewer confirmation. | P2 | Product/privacy decision, provider | Explicit user consent, transcript provenance/confidence and correction tests. |
| Text LLM advisory | Implemented but unverified | Modal worker source and historical smoke-test note; no current live check | Cold starts/model availability and INR behavior unproven for deployed code. | Versioned advisory, deterministic controls and monitored timeouts. | P1 | Modal GPU, model/version and validation corpus | Current deployed smoke and evaluation corpus pass; LLM cannot relax binding result. |
| Readiness/observability | Implemented in source; deployment integration unverified | `/health`, dependency-aware `/ready`, protected Prometheus metrics/ops summary, bounded labels, request/correlation propagation and runbooks | Per-process metrics do not aggregate or persist across restarts; production scrape/alert delivery is unverified. | Dependency-aware probes, scraped metrics, routed alerts, tracing/SLOs and on-call response. | P1 | Prometheus/blackbox deployment, alert manager and service owner | Component states, RBAC, PII exclusion, correlation, alert thresholds and incident procedures validated in isolated staging. |
| Log redaction | Implemented; deployed sinks unverified | Redaction filter and vLLM schema-failure metadata-only logging; synthetic sensitive-string tests | Deployed sink configuration/access/retention are not established. | Structured, minimized, access-controlled logs with retention and alert policy. | P1 | Modal log sink and privacy policy | Deployed synthetic-secret test shows no tokens, signed URLs, identifiers or raw generated text. |
| Isolated staging IaC | Configuration implemented; not provisioned or Terraform-validated | Neon Terraform resources, staging-only guard, redacted outputs, and manual least-privilege role bootstrap in `infra/` | An incorrect project ID or state can affect/delete its imported project; provider resources have not been validated locally. | Separate disposable staging project, encrypted state and reviewed plan/apply/destroy. | P0 | Dedicated Neon staging project, provider API key from secret manager, Terraform 1.10+ | Validate provider schema and reviewed plan against a disposable staging-only project; verify role grants, migration and teardown without production credentials. |
| Backups/disaster recovery | Runbook and staging PITR configuration documented; restore unverified | `docs/BACKUP_AND_DR_RUNBOOK.md` defines proposed ledger/evidence RPO/RTO, Neon PITR branch recovery, append-only trigger checks, object reconciliation and outbox replay | Targets are proposed and not approved; neither PITR availability nor restoration has been exercised. | Managed PITR, isolated recovery branch, tested reconciliation and owner-approved recovery objectives. | P0 | Neon plan/retention, database and storage owners, compliance approval | Isolated restore proves Alembic `0013`, both immutability triggers, storage alignment and replay behavior while meeting approved RPO/RTO. |
| Scheduled cleanup deployment | Implemented but unverified | Modal cron function defined in source | Expiry obligations are unmet if deployment/schedule fails. | Monitored job with retry and failure reporting. | P0 | Modal secret, DB and storage | Successful synthetic retention run in staging; alert on failure and verify object plus row deletion. |
| End-to-end production workflow | Synthetic runner and in-process harness implemented; live staging not run | `scripts/synthetic_e2e.py`, `tests/test_synthetic_e2e.py`; individual/corporate journey and failure-drill interfaces; cleanup is mandatory | The harness tests the contract against a fake ASGI service; no live provider, DB, storage, Modal or browser flow is validated. | Isolated staging with provider sandboxes, database, private storage and exact candidate deployment. | P0 | All P0 work above; disposable staging target and synthetic fixtures | Run happy paths and failure drills on isolated staging; verify persistent decision/audit/outbox, reconciliation, cleanup and no telemetry leakage. |
| Automated release pre-flight | Implemented and unit-tested; staging credentials/endpoints unverified | `scripts/release_preflight.py` checks source Alembic integrity, environment parity, OIDC/ClamAV/provider/S3/DB presence, and optional health/readiness without logging values | Configuration presence is not endpoint reachability; KYC sign-off and Terraform/PITR remain manual. | Fail-closed redacted pre-deploy gate with optional read-only live probe. | P0 | Protected staging variables/secrets, live API URL and operator sign-off | All required checks pass for staging; endpoint reports healthy DB; no secret values in stdout/JSON. |
| Secret parity and staged CI/CD | Workflow implemented; protected environment and Modal values not validated | `.github/workflows/ci-release.yml` runs static, type, migration and unit gates; checks required Modal secret names; staging-only migration/deploy runs under GitHub Environment protection | Modal secret names do not prove their values/keys match GitHub configuration; production deployment is intentionally absent. | Reviewed CI release promotion with separate secret managers and audited configuration parity. | P0 | GitHub `staging` Environment protection, Modal staging auth/secrets, staging migration URL | Exercise protected main/tag release; verify Modal secret contents through approved metadata process without exposing values; test rollback and post-deploy readiness. |

## 12. Target Production Architecture

### 12.1 Proposed target context and components

```mermaid
flowchart LR
    Customer[Applicant / relationship manager]
    Reviewer[Underwriter]
    Approver[Independent approver / ADMIN]
    BFF[Authenticated frontend BFF]
    API[FastAPI API]
    IAM[OIDC identity and policy authorization]
    CASE[Case service]
    DOC[Document intelligence service]
    VERIFY[Verification orchestration]
    EVAL[Versioned deterministic evaluator]
    REVIEW[Review queue and decision UI]
    LEDGER[(PostgreSQL ledger)]
    OBJECT[(Encrypted private object storage)]
    QUEUE[Durable job queue and DLQ]
    KYC[KYC provider]
    AML[Sanctions and PEP provider]
    FRAUD[Fraud provider]
    UBO[UBO / registry source]
    STT[Optional speech-to-text provider]
    LLM[Non-binding LLM advisory]
    OBS[Metrics, traces, logs and alerts]

    Customer --> BFF
    Reviewer --> BFF
    Approver --> BFF
    BFF --> IAM --> API
    API --> CASE
    CASE --> LEDGER
    API --> DOC --> OBJECT
    DOC --> QUEUE
    QUEUE --> VERIFY
    VERIFY --> KYC
    VERIFY --> AML
    VERIFY --> FRAUD
    VERIFY --> UBO
    VERIFY --> LEDGER
    DOC -->|optional and consented| STT
    CASE --> EVAL
    VERIFY -->|trusted normalized results| EVAL
    EVAL --> LLM
    EVAL --> REVIEW
    REVIEW --> Approver
    REVIEW --> LEDGER
    API --> OBS
    DOC --> OBS
    VERIFY --> OBS
    EVAL --> OBS
```

### 12.2 Proposed verification integration architecture

```mermaid
flowchart LR
    CASE[Case service and confirmed snapshot]
    ORCH[Verification orchestrator]
    QUEUE[Durable queue]
    KYCAD[KYC adapter]
    AMLAD[Sanctions and PEP adapter]
    FRAUDAD[Fraud adapter]
    UBOAD[UBO adapter]
    KYC[KYC provider]
    AML[Screening provider]
    FRAUD[Fraud provider]
    REG[Registry / ownership source]
    NORMALIZE[Normalized VerificationResult]
    DB[(Encrypted result records)]
    REVIEW[Manual match, ambiguity, stale, or outage review]
    EVAL[Evaluation gate]

    CASE --> ORCH --> QUEUE
    QUEUE --> KYCAD --> KYC
    QUEUE --> AMLAD --> AML
    QUEUE --> FRAUDAD --> FRAUD
    QUEUE --> UBOAD --> REG
    KYC --> NORMALIZE
    AML --> NORMALIZE
    FRAUD --> NORMALIZE
    REG --> NORMALIZE
    NORMALIZE --> DB
    NORMALIZE -->|MATCH / POTENTIAL_MATCH / ERROR / EXPIRED| REVIEW
    DB --> EVAL
    REVIEW -->|review resolution with evidence| DB
    DB -->|complete, trusted, fresh required set only| EVAL
```

### 12.3 Proposed evaluation and finalization sequence

```mermaid
sequenceDiagram
    actor Reviewer
    participant API
    participant Case as Case service
    participant Verify as Verification store
    participant Rules as Versioned deterministic engine
    participant LLM as Optional advisory
    participant DB as PostgreSQL
    participant Outbox as Transactional outbox

    Reviewer->>API: Evaluate case + idempotency key
    API->>Case: Authorize person; lock current case/snapshot
    Case->>Verify: Load required fresh provider results
    Verify-->>Case: Normalized trusted result set
    alt Missing, stale, ambiguous, or unavailable result
        Case-->>API: Hold / manual review; no automatic approval
        API-->>Reviewer: Review required with reason codes
    else Complete trusted evidence
        Case->>Rules: Snapshot + result IDs + policy version
        Rules-->>Case: Deterministic recommendation and reasons
        opt Advisory enabled
            Case->>LLM: Same snapshot; non-binding advisory
            LLM-->>Case: Schema-validated advisory
        end
        Case->>DB: Persist evaluation bound to snapshot and versions
        Case-->>API: Evaluation
        API-->>Reviewer: Recommendation and review requirements
    end
    Reviewer->>API: Finalize with reviewer disposition
    API->>Case: Re-authorize; lock case; recheck all preconditions
    Case->>DB: One transaction: decision + audit + state + outbox
    DB-->>Case: Commit or rollback
    Case-->>API: Idempotent final result
    API-->>Reviewer: Final decision record
    Outbox-->>API: Deliver notifications after commit
```

### 12.4 Proposed human-review and exception workflow

```mermaid
flowchart TD
    IN[Uploaded documents and provider results]
    AUTO[Automated parsing and screening]
    QUALITY{Evidence complete, fresh, and unambiguous?}
    QUEUE[Create review item with reason codes and assignment]
    REVIEWER[Reviewer inspects original and provider evidence]
    ACTION{Reviewer disposition}
    CORRECT[Correct or annotate extracted evidence]
    RESCREEN[Request approved rescreen or provider retry]
    ESCALATE[Escalate match, fraud, policy exception, or outage]
    SECOND[Independent second approver when policy requires]
    RESOLVE[Persist human resolution and audit event]
    EVAL[Re-evaluate against current snapshot]
    FINAL[Authorized atomic finalization]
    HOLD[Remain blocked; no approval]

    IN --> AUTO --> QUALITY
    QUALITY -->|yes| EVAL
    QUALITY -->|no| QUEUE --> REVIEWER --> ACTION
    ACTION -->|correct source data| CORRECT --> RESOLVE --> EVAL
    ACTION -->|retry provider| RESCREEN --> AUTO
    ACTION -->|match or exception| ESCALATE --> SECOND --> RESOLVE
    ACTION -->|insufficient evidence| HOLD
    EVAL -->|policy permits| FINAL
    EVAL -->|still unresolved| QUEUE
```

### 12.5 Design principles

1. Keep provider-specific payloads and secrets behind adapters; normalize only outcomes and
   evidence needed by policy.
2. A client may submit claims and upload evidence, but cannot create trusted verification status.
3. Never interpret missing, stale, ambiguous, or failed provider results as a clear/no-hit result.
4. Keep deterministic policy as the binding decision system. LLM output is advisory and cannot
   change a result to a less conservative outcome.
5. Bind every evaluation and decision to immutable input, extraction, verification, policy, and
   model/version identifiers.
6. Make asynchronous processing observable and idempotent. Persist jobs/outbox records before
   enqueueing work and make retries safe.
7. Separate the short-retention evidence store from the durable decision/audit ledger, with
   explicit legal and retention approval for each data class.

## 13. Missing Components and Required Integrations

### 13.1 Provider-independent verification layer (proposed)

Define normalized schemas before selecting a provider:

- `VerificationRequest`: case/applicant/entity identifiers, check type, normalized name/
  registration identifiers, country/jurisdiction, consent/legal basis reference, idempotency
  key, requested-at time, and minimum necessary attributes.
- `VerificationResult`: provider and adapter version, check type, `CLEAR`, `MATCH`,
  `POTENTIAL_MATCH`, `UNAVAILABLE`, `ERROR`, or `EXPIRED` status; match evidence references;
  confidence only when provider defines its semantics; checked-at and expires-at; provider
  correlation ID; normalized explanation; and review status.
- Persist sensitive provider response payloads only when necessary and authorized. Prefer
  minimized normalized fields, encrypted references, and strict access controls.

Provider adapters should implement explicit service-to-service authentication, bounded
timeouts, retry only for transient failures, provider-specific rate limits, idempotency,
circuit-breaker behavior, and structured sanitized logs. A provider timeout or ambiguous result
must block automatic evaluation and enter manual review; it must never be converted into
`CLEAR`. Keep provider data freshness and list/update timestamps in the case snapshot.

### 13.2 Document intelligence

Extend the active upload path with quarantine and malware scanning before parsing. Add explicit
OCR/text extraction and structured PDF table output alongside Vision candidates. Persist each
candidate with document hash, page, bounding box or table cell, exact text, parser/model version,
confidence semantics, and reviewer correction history. Keep extracted content untrusted; prompt
injection defense is not a substitute for file scanning or deterministic validation. Preserve
originals in private encrypted object storage with least-privilege access and prove deletion.

### 13.3 Human review

Create a review queue for low-confidence or conflicting figures, provider match/ambiguity,
provider outage, missing evidence, policy exception, and LLM escalation. A review item should
contain a case/snapshot reference, reason codes, required action, assignment, SLA timestamps,
document/evidence links, reviewer comments, disposition, and append-only audit. Apply separation
of duties where policy requires it; do not make a UI button equivalent to a trusted verification
result.

### 13.4 Audio (optional, not implemented)

If product/legal approves audio, add consent capture, supported media validation, quarantine,
private storage, asynchronous speech-to-text, word/segment timestamps, language/provider/model
metadata, confidence semantics, transcript review/correction, and explicit linkage from each
confirmed statement to a source segment. Audio statements remain applicant claims until verified.
Do not treat synthetic voice scores as present functionality.

## 14. Evaluation and Finalization Remediation

### Evaluation contract (Phase 10 implemented)

1. Require fresh MFA and load the current unexpired confirmed snapshot; reject wrong case state.
2. Verify all snapshot documents remain linked, clean, unexpired, checksum-valid in metadata, and
   byte-integrity-valid through private object storage.
3. Require the latest trusted, fresh, cleared result for KYC, sanctions, PEP and fraud; require
   UBO unless verified KYC entity classification proves `INDIVIDUAL` or `HUF`. A protected
   rejection always blocks. Missing/stale/failed/matched/untrusted/unreviewed results return
   structured 409; `UNAVAILABLE`/`ERROR` returns structured 503.
4. Build financial metrics from the confirmed snapshot and stored verification results; never
   consume caller-supplied verification scores or flags.
5. Apply the immutable policy version and canonical rules hash. A failed/invalid optional LLM
   advisory escalates positive deterministic outcomes to `MANUAL_REVIEW`; deterministic
   rejections are unchanged.
6. Persist the evaluation, actor/time/policy/advisory/document/verification provenance,
   `CASE_EVALUATED` audit and outbox events, fraud lock, and any `POLICY_EXCEPTION` review item
   atomically. `Idempotency-Key` replay returns the exact saved evaluation; conflicting reuse
   returns 409.
7. Finalization independently rechecks reviewer MFA, evaluation/policy provenance, required
   verifications, protected locks and evidence; queue resolution cannot open these gates.

### Finalization contract (Phase 11 implemented in source; DB validation pending)

1. Require an authenticated owner-authorized underwriting reviewer, fresh MFA, explicit evaluation
   ID, disposition, reviewer notes and idempotency key.
2. Lock the case and re-check active snapshot, evaluation/policy ID, required verification
   freshness/trust/clearance, protected rejection, open approval-blocking review items and linked
   document status/expiry/checksum inside one PostgreSQL transaction.
3. Enforce deterministic rejection and conservative disposition rules. A manual-review approval
   requires senior-underwriter/ADMIN role and separation from the case creator and confirmer.
4. Insert an immutable final decision and MFA audit event, enqueue a minimized `CASE_FINALIZED`
   outbox event, transition documents/case to `FINALIZED`, and commit atomically. An exact
   same-key/evaluation/disposition replay returns the prior record.
5. Migration `0013_outbox_queue_reconciliation` adds post-commit delivery state. The scheduled
   dispatcher commits `SKIP LOCKED` claims before HTTP I/O, retries with capped exponential
   backoff, dead-letters exhausted events with a system audit record, and exposes MFA ADMIN
   replay. No webhook delivery occurs inside a PostgreSQL transaction.
6. Live migration, database transaction, concurrency and rollback validation remain outstanding
   because the configured production PostgreSQL host fails DNS resolution. Production will only
   receive a forward migration; round-trip testing is restricted to an isolated disposable test DB.

## 15. Document Intelligence and Human Review

### Existing document path

```mermaid
flowchart TD
    UP[Case upload]
    SIZE[Byte limit and file signature]
    QUARANTINE[Persist PENDING in quarantine]
    SCAN[Malware scanner]
    PROMOTE[Promote CLEAN bytes to verified]
    RENDER[PDF page limit / image bounds / render]
    VISION[Remote Qwen2-VL]
    PARSE[Candidate schema and per-field validation]
    OCR[Local OCR adapter: Tesseract or no-op]
    TABLES[PDF text / tables / cell provenance]
    PG[(Candidates, text, tables and corrections in PostgreSQL)]
    OBJ[(Original bytes in private object storage)]
    HUMAN[Reviewer inspects original and candidate]
    CORRECT[Append-only MFA correction + audit]
    CONFIRM[Reviewer submits typed evidence and income inputs]
    POLICY[Income policy computes eligible monthly income]

    UP --> SIZE --> QUARANTINE --> SCAN
    SCAN -->|CLEAN| PROMOTE --> RENDER --> VISION --> PARSE
    SCAN -->|INFECTED / ERROR / UNAVAILABLE| REJECT[Reject; do not parse or invoke Vision]
    PARSE --> PG
    RENDER --> TABLES --> PG
    RENDER -->|Image or low embedded text| OCR --> PG
    PROMOTE --> OBJ
    PARSE --> HUMAN --> CORRECT --> PG
    HUMAN --> CONFIRM --> POLICY
```

Vision processing is synchronous inside the upload request. The active API validates PDF/image
signatures, applies upload/page and image-dimension bounds, and requires a clean scan before
rendering pages or invoking Vision. Development/test use built-in heuristics; staging/production
must have reachable ClamAV configured or uploads fail closed. The local OCR adapter uses Tesseract
when installed and otherwise produces no OCR text; page text, structured tables, cell provenance
and Vision candidates are persisted as unverified. Reviewer corrections are appended and audited
without changing raw extraction. Confirmation checks the document/checksum/page/table/correction
references and records value reconciliation where a cited amount is available. Extraction quality
and PostgreSQL migration behavior remain unverified in Phase 8 because the configured database
host could not be resolved.

## 16. Operational Readiness

### Existing operational mechanisms

- `/health` is a fast public liveness probe; `/ready` reports component states and workflow
  capability booleans. Database loss and required staging/production storage/scanner failures
  return HTTP 503; other partial capability gaps are reported as `degraded`.
- ADMIN/AUDITOR-only `/metrics` exposes bounded Prometheus metrics; `/admin/ops/summary` combines
  the secret-free readiness report with an in-process metrics snapshot.
- JSON logs include validated request/correlation IDs; middleware records route-template-only
  request counts and latency, without logging raw path identifiers.
- Alert definitions and procedures are tracked in `ops/alerts.yml` and
  `docs/OPERATIONAL_RUNBOOKS.md`; Prometheus scrape and alert routing remain deployment tasks.
- Modal gateway timeout is configured above the vision/LLM call timeouts; worker timeouts and
  scheduled cleanup and outbox dispatch are declared in `modal_app.py`.
- Retention and orphan reconciliation are scheduled daily at 02:00 UTC; outbox dispatch runs each
  minute in source. Actual scheduled execution, webhook delivery and successful deletion have not
  been verified.
- `docs/OPERATIONAL_RUNBOOKS.md` and `ops/alerts.yml` document incident procedures and Prometheus
  alert conditions. No production scrape target, alert routing, or on-call response has been tested.
- `infra/` defines an isolated, disposable Neon staging environment and a manual least-privilege
  role bootstrap. Terraform was unavailable in this environment, so provider validation and a
  staging plan/apply were not run; provisioning must use a dedicated staging-only project.
- `docs/BACKUP_AND_DR_RUNBOOK.md` documents proposed RPO/RTO targets, PITR branch recovery and
  post-restore checks. These targets are not approved SLAs and no restore exercise was performed.

### Deployment architecture: existing and proposed

```mermaid
flowchart TB
    subgraph Current[Existing deployment definitions; runtime state only partly verified]
      USER[External user or BFF]
      GW[Modal CPU FastAPI gateway]
      VGPU[Modal L40S Vision worker]
      TGPU[Modal text LLM worker]
      CRON[Modal 02:00 UTC retention and orphan reconciliation]
      OUTBOXCRON[Modal per-minute outbox dispatcher]
      PG[(Neon PostgreSQL)]
      OBJ[(Private Neon Object Storage)]
      HF[Hugging Face model downloads]
      GWSECRETS[Gateway secrets: app config, RBAC, database, HF, optional storage]
      JOBSECRETS[Cleanup secrets: app config, RBAC, database, optional storage]
      HFSECRET[GPU Hugging Face token]
      USER --> GW
      GW --> PG
      GW --> OBJ
      GW --> VGPU
      GW -.->|blocked case path does not call currently| TGPU
      VGPU --> HF
      TGPU --> HF
      CRON --> PG
      CRON --> OBJ
      OUTBOXCRON --> PG
      GWSECRETS -.-> GW
      JOBSECRETS -.-> CRON
      HFSECRET -.-> VGPU
      HFSECRET -.-> TGPU
    end
    subgraph Target[Proposed production deployment controls]
      CI[Reviewed build, tests, SBOM, signed image]
      STAGE[Isolated staging: DB, bucket, provider sandboxes]
      PROD[Approved production deployment and rollback]
      MON[Metrics, tracing, alerts and on-call]
      BACKUP[PostgreSQL PITR and restore-tested backups]
      KMS[Managed secret rotation and encryption keys]
      QUEUE[Durable queue, retries and dead-letter queue]
      CI --> STAGE --> PROD
      PROD --> MON
      PROD --> BACKUP
      PROD --> KMS
      PROD --> QUEUE
    end
```

### Operational gaps and required evidence

| Area | Current gap | Required evidence before go-live |
|---|---|---|
| Monitoring | Bounded in-process metrics, Prometheus alert definitions and runbooks are implemented; no distributed tracing, production scrape target, dashboard, alert routing or delivery is verified. | Configure scrape/blackbox targets, multi-replica aggregation, request/error/provider/queue/DB/storage/cleanup metrics and tested alert delivery. |
| Readiness | Dependency-aware liveness/readiness and workflow capability reporting are implemented; external reachability and deployed response behavior are unverified. | Exercise healthy, unavailable and unconfigured states in staging; confirm fail-closed status codes and accurate upload/evaluation/finalization capability flags. |
| Retries | Transactional outbox with capped retries, idempotency, DLQ and audited replay is implemented; no deployed webhook or dispatcher evidence. | Configure an approved HTTPS consumer if needed; test sink outage, retry, DLQ, MFA replay and alerting. |
| Database | Alembic `0001`-`0013` migrations are implemented in source; forward upgrade and managed backup/restore evidence are absent. | Apply forward migration on production only after operational approval; run migration round-trip only in an isolated disposable test database; verify empty test tables, managed backup/PITR and approved RPO/RTO. |
| Retention | Item-isolated cleanup and orphan sweep are implemented; deployed cron and storage operations are unverified. | Staging expiry/orphan tests, cleanup success/failure alert and retry verification; align DB backup/object version expiry with policy. |
| Deployment | Modal app exists, but deployed revision/secrets/health not established. | Record app deployment revision, image/dependency lock, secret names/required-key presence (never values), endpoint health, GPU smoke, storage checks and rollback plan. |
| Logging/privacy | Central redaction and vLLM output minimization are implemented; deployed sink access/retention remain unverified. | Classify logs, restrict access and configure retention; test deployed sinks with synthetic sensitive strings. |
| Capacity | DB pool is per container; rate limiter is process-local; GPU model cold starts affect request duration. | Load/capacity tests, total connection budget, global rate policy and timeout/capacity behavior under Modal concurrency. |

No SLO, recovery objective, regulatory retention approval, or security sign-off is evidenced in
the repository. Do not infer these from a healthy `/health` response or a deployed Modal app.

## 17. Testing and Acceptance Criteria

### Existing validation evidence

The initial pytest run used an empty `TEST_DATABASE_URL` and skipped 51 PostgreSQL tests. A later
run used the configured `.env` `DATABASE_URL` with the user's explicit authorization: 128 tests
passed and one API test failed, with no skips. The failing test expected storage to be unconfigured,
but local object-storage settings were present, so the endpoint called the Modal vision path and
received `ExecutionError` (HTTP 502) instead of the expected HTTP 503. This test needs isolated
storage configuration before the suite can be considered green. PostgreSQL-backed tests ran in
that run, but `tests/conftest.py` truncates all seven ledger tables listed in Section 1; this run is
not a precedent for using an application database for tests. The results do not prove Modal
deployment health or deployed end-to-end readiness.

Phase 14 adds `tests/test_synthetic_e2e.py`, which exercises the synthetic runner against an
in-process fake ASGI service and requires cleanup callbacks before mutations. The targeted suite
passed **4 tests**. This verifies runner behavior, not integration with a live API, PostgreSQL,
object storage, providers, Modal, or a browser. `TEST_DATABASE_URL` was unset; no production
database was used.

The one final Phase 14 full-suite run reported **219 passed, 103 skipped, 0 failed**. The skips
are PostgreSQL integration cases because `TEST_DATABASE_URL` was blank. Ruff passed and mypy
reported no issues in 48 source files; `python -m alembic heads` reports the source head as
`0013_outbox_queue_reconciliation`. Terraform validation/provisioning and a PITR restore were not
run; the Terraform executable was unavailable. The fake ASGI suite checks telemetry access,
format and leakage, but does not prove cumulative metric-count accuracy or live audit-row
visibility.

### Required test layers

1. **Unit:** rule thresholds and rounding, income-policy edge cases, provider normalizers,
   freshness/status policy, candidate parsing, redaction, idempotency keys and state transition
   rules.
2. **Repository integration:** isolated disposable PostgreSQL; migration from prior schema;
   concurrent linking/evaluation/finalization; rollback on conflicts; cleanup and FK cascades.
3. **Storage integration:** private test bucket or disposable prefix; upload/get/delete;
   least-privilege failure, timeout, retry, and orphan-object reconciliation.
4. **Provider contract:** mocked deterministic provider fixtures plus provider sandbox tests;
   clear/match/potential/unavailable/error/stale outcomes and safe retry semantics.
5. **Modal component:** synthetic Vision field/page/evidence assertions on the exact deployed
   image and model; text advisory schema and timeout check; worker cold-start and failure check.
6. **API integration:** all roles, ownership, 409 vs 503 precedence, candidate not trusted,
   ADMIN override limitations, duplicate requests, and no final decision writes when gates fail.
7. **Browser end-to-end:** create case, upload synthetic document, inspect/correct candidate,
   confirm, simulate verification, evaluate, manual review, finalize, read ledger, and verify
   redacted failures. This must use synthetic data and a staging database/storage scope.
8. **Operational:** backup restore, migration deployment/rollback, cleanup schedule, alerting,
   failover, log redaction, rate/concurrency limits and dependency outage drills.

### Diagram and path verification

The Mermaid diagrams in this report were manually checked for syntax and correspondence with
the inspected source. No Mermaid renderer was run. Paths and line anchors in Section 21 point to
current symbols; they should be rechecked whenever application code changes.

## 18. Dependency-Aware Implementation Roadmap

No delivery dates or effort estimates are assigned. Complete items in dependency order; retain
the fail-closed evaluation/finalization behavior until the necessary integrations and tests pass.

### 18.1 Critical backend blockers

**Phase 1 foundation implemented; provider integration remains blocked**

- Implemented foundation: `src/common/verification_schemas.py`, provider-independent interfaces
  in `src/engine/verification_adapters.py`, fail-closed assessment in
  `src/engine/verification_policy.py`, and case-scoped persistence in
  `src/engine/decision_store.py`.
- Implemented security boundary: public underwriting input rejects caller verification scores,
  flags, and result claims; no client route creates trusted verification results.
- Implemented database changes: Alembic baseline adoption, verification and identity tables,
  document scan/integrity, KYC entity metadata and fraud indexes/constraints through revision
  `0013_outbox_queue_reconciliation`; schema changes are decoupled from application startup. Phase 8-12
  could not verify the configured production database head or migration lifecycle because its PostgreSQL
  hostname failed DNS resolution.
- Phase 4 implemented a local deterministic PAN/entity classifier and clean-document consistency
  checks, with persisted KYC results, idempotency, audit, and policy-derived UBO requirements.
- Phase 5 adds an OpenSanctions adapter and compliance triage; local screening uses synthetic
  fixtures only and does not provide authoritative sanctions or Indian PEP coverage.
- Phase 10 implements immutable policy/version/hash provenance, fresh MFA and document/verification
  gates, transactional evaluation/audit/exception persistence, case-scoped idempotency, and safe
  LLM-failure escalation. Missing or invalid checks return structured 409; provider errors return
  503. Focused unit/in-process tests pass.
- Still blocked: no external KYC registry, sanctions/PEP, fraud, or UBO ownership provider,
  credentials, jurisdiction/legal approvals, provider sandbox checks, or production runbook are
  configured. Cases without actual trusted, fresh results cannot pass the evaluation gate.
- Phase 11 finalization is implemented in source with fresh-MFA, evaluation/policy, verification,
  evidence, disposition, idempotency, append-only decision and atomic audit controls. Migration
  `0012` plus Phase 12 migration `0013` and database behavior are not validated because production
  PostgreSQL DNS fails.
- Next acceptance work: apply the forward migration `0013` after production approval and validate
  persistence against a reachable database,
  contract real providers, verify provider-specific error/match handling and retention, and add
  sandbox/deployed workflow checks. Do not remove fail-closed gates before these pass.

### 18.2 Security and access control

**Phase 2 individual identity controls are implemented**

- Implemented: OIDC/JWKS JWT validation, database identity and role resolution, individual case
  ownership, MFA freshness, identity administration, revocation checks, maker-checker separation,
  and migration-backed audit persistence.
- Remaining: configure a real issuer/JWKS and first ADMIN, connect the frontend/BFF, and verify
  the role/MFA setup in staging. Shared API keys cannot authenticate human routes.

**Phase 3 document security and log minimization are implemented**

- Existing: `src/vision/document_service.py`, `src/api/main.py`, `src/common/logger.py`,
- `src/serving/vllm_engine.py`, `src/vision/scanner.py`, and migration
  `0004_document_security_quarantine`.
- Implemented: quarantine-before-parse, scanner outcome persistence, clean-only promotion,
  checksum gates, encrypted-write request, traversal-safe object keys, infected-file audit, and
  cleanup of both object prefixes.
- Implemented: centralized log redaction and vLLM schema-failure logging without raw output.
- Remaining: configure/monitor production ClamAV, verify deployed object-store encryption/ACL and
  lifecycle behavior, assess heuristic limitations, and approve log access/retention/privacy
  policies.
- Tests: infected and unavailable/error scanners are rejected before Vision; clean upload,
  checksum mismatch, downstream scan gates, retention cleanup and synthetic log-redaction cases
  are covered. Deployed integration is not established.

**Phase 4 local deterministic KYC is implemented; registry verification remains pending**

- Existing: `src/engine/kyc_local.py`, KYC route in `src/api/main.py`,
  `src/engine/verification_policy.py`, and migration `0005_kyc_entity_metadata`.
- Implemented: strict PAN validation and entity decoding, PAN initial/entity matching, clean
  document identity consistency checks, 90-day normalized results, idempotent persistence,
  history/audit, case entity metadata and policy-driven UBO requirements.
- Trust boundary: the local adapter reports `SYSTEM_DETERMINISTIC` and only supports structural
  and evidence-consistency checks. It does not claim NSDL/CKYC registry verification.
- Remaining: contract external KYC registry, sanctions/PEP, fraud and required UBO providers;
  cases missing trusted, fresh provider results fail evaluation/finalization with 409/503.

### 18.3 Independent verification integrations

**Complete independent registry, sanctions/PEP, fraud and UBO integrations**

- Phase 5: OpenSanctions HTTP adapter and protected sanctions/triage persistence are implemented;
  real provider setup, list freshness and coverage validation remain outstanding.
- Phase 6: local forensic signals, fraud triage, protected locks and an HTTPS adapter are implemented;
  external bureau configuration, policy/threshold validation and live provider tests remain.

- Existing local KYC: `src/engine/kyc_local.py` performs deterministic PAN structure/entity
  classification and cross-document consistency only. Existing verification contracts:
  `src/common/verification_schemas.py`, `src/engine/verification_adapters.py`.
- New: one adapter/service per provider domain plus shared normalized result models and
  provider settings/secrets.
- Dependencies: provider procurement, supported jurisdictions, matching thresholds,
  compliance/legal policy and data-retention agreement.
- API/database: record provider/status/timestamps/evidence refs and freshness; client cannot set
  trusted state.
- Acceptance/tests: adapter contract and sandbox tests; mismatch, match, ambiguity, timeout,
  rate-limit and stale-data tests; outages remain non-clear and escalate safely.

### 18.4 Document intelligence and evidence persistence

**Phase 8 implemented in source; PostgreSQL migration validation is blocked**

- Implemented: active clean uploads extract per-page PDF text, PDF tables/cells and image/scanned
  page OCR through a pluggable local adapter (Tesseract when available, offline no-op otherwise).
  Text, table cells and Vision candidates retain document/checksum/page/extractor provenance and
  remain unverified.
- Implemented in source: migration `0009_document_evidence_persistence`, persisted extracted
  tables and page metadata, clean/checksum-gated evidence read, MFA-protected append-only
  corrections with audit, and confirmation-time reference/value reconciliation.
- Validation: 24 focused local extraction/reconciliation tests passed; the full run had 181
  passed, 10 failed and 88 errors because PostgreSQL DNS resolution failed. The migration upgrade,
  API/database integration, database revision and zero-row cleanup are unverified.
- Remaining: validate the migration and API flows against reachable PostgreSQL, exercise
  representative OCR/PDF/table corpora, and approve extraction-quality thresholds. Phases 9–11
  are implemented in source but their PostgreSQL migrations remain unverified. Evaluation and
  finalization return structured 409/503 when their gates fail.

### 18.5 Human review

**Phase 9 implemented in source; PostgreSQL and deployment validation remain blocked**

- Implemented: persisted idempotent queue entries for confirmation discrepancies, low-confidence
  cited extractions, review-required verification outcomes and maker-checker requests; priority,
  SLA, evidence references, assignment, claim, resolution/escalation and audit.
- Implemented: per-person underwriter queue scoping, auditor read-only access, fresh-MFA
  resolution, four-eyes separation for verification/maker-checker items, and no mutation of
  verification results or evaluation/finalization gates.
- Implemented in source: `src/ui/bff.py` and server-rendered `src/ui/dashboard.py`, with an
  opaque HttpOnly/SameSite=Strict cookie, server-side upstream token, CSRF checks and case/evidence
  workflows. BFF sessions are process-local.
- Migration `0010_human_review_workflow` is chained after `0009`; the DB could not resolve its
  hostname, so migration lifecycle, persistence and all-table cleanup are unverified.
- Validation: 4 in-process review/BFF tests passed (1 DB migration test deselected); 2 focused
  API queue/fail-closed tests passed; Ruff and mypy passed. No deployed browser E2E was run.
- Remaining: validate migrations and persistence against reachable PostgreSQL, decide a
  multi-worker session-store strategy, and run browser E2E in isolated staging. Phase 10/11
  migrations and persistence remain unverified; evaluation and finalization fail closed with
  structured 409/503 responses when their gates fail.

### 18.6 Evaluation and finalization

**Phase 10 evaluation and Phase 11 finalization implemented in source**

- Implemented: `src/engine/policy_registry.py` binds the decision waterfall, credit thresholds,
  income constants, policy version/effective time and canonical SHA-256 rules hash.
- Implemented: evaluation requires fresh MFA, a current snapshot, linked clean and unexpired
  checksum-valid documents, no protected lock, and the latest fresh/trusted/cleared required
  verification results. Verified KYC entity classification controls the individual/HUF UBO
  exemption; other applicants require UBO.
- Implemented: persisted verification/document provenance, audit and idempotent evaluation
  storage; repository rechecks current result IDs/statuses and document checksums while locking
  the case. A policy exception queue entry is committed atomically when human review is needed.
- Implemented: LLM failure/schema error cannot lead to positive approval; a positive deterministic
  result escalates to `MANUAL_REVIEW`, while deterministic rejections stand.
- Implemented finalization: fresh reviewer MFA, evaluation ID and idempotency key, conservative
  dispositions, senior/four-eyes controls for manual-review approvals, repository-level
  verification/evidence rechecks, and atomic append-only decision/audit persistence. Evaluation,
  finalization and trusted fraud/sanctions lock transitions also enqueue minimized outbox events
  transactionally.
- Implemented Phase 12 outbox: `0013_outbox_queue_reconciliation`, HTTPS idempotent webhook or
  log-only sink, `SKIP LOCKED` claims after commit, capped exponential retry, dead-letter audit,
  and role/MFA-protected inspection and replay.
- Implemented item-isolated snapshot/document/object retention cleanup and a 60-minute-grace
  orphan sweep for old unreferenced `quarantine/` and `verified/` objects, with structured failures
  and an append-only system audit event.
- Validation: Phase 12 focused tests **23 passed, 61 skipped**; the single final full suite
  **209 passed, 103 skipped, 0 failed, 0 errors**. PostgreSQL integration tests were skipped because
  no disposable test URL was configured. Ruff passed; mypy reports no issues in 46 source files.
- Source migration `0013_outbox_queue_reconciliation` is the Alembic head and startup expectation;
  the Phase 11 source head was `0012_atomic_finalization_ledger`. The production
  database migration, DB round-trip, concurrency, outbox persistence/delivery and cleanup remain
  unverified because its host failed DNS. Exact retries are bound to case key, evaluation ID and
  disposition, including after snapshot expiry.

### 18.7 Ledger reliability

**Transactional events, versioned migrations and recovery**

- Implemented: `src/engine/outbox.py`, `outbox_events`, transactionally enqueued evaluation,
  finalization and protection-lock events, `FOR UPDATE SKIP LOCKED` dispatch after commit,
  bounded retries, dead-letter audit, and MFA ADMIN replay.
- Implemented: scheduled orphan-object and expiry reconciliation with per-item error isolation;
  no S3 deletion or webhook delivery occurs inside a PostgreSQL transaction.
- Documented: `docs/BACKUP_AND_DR_RUNBOOK.md` covers proposed RPO/RTO targets, isolated Neon PITR
  branch restoration, append-only trigger checks, storage reconciliation and outbox recovery.
- Still needed: approved recovery objectives, an exercised PITR restore, operational monitoring
  and validation of a configured downstream webhook.
- Dependencies: PostgreSQL owner, deployment procedure and approved RPO/RTO.
- API/database: schema version tracking expects `0013_outbox_queue_reconciliation`; migration is
  present in source but the forward production upgrade failed at DNS resolution. Preserve
  immutable decisions and audit data; production downgrade/round-trip is not run.
- Acceptance/tests: isolated disposable DB `0012` -> `0013` -> `0012` -> `0013`, clean install,
  event rollback/commit, retry/DLQ/replay, orphan safety, concurrent finalization, restore exercise
  and no destructive production tests.

### 18.8 Observability and operations

**PII-safe telemetry and dependency-aware readiness implemented; deployment integration remains**

- Implemented: fast public `/health`; structured `/ready` probes DB latency, bounded object-storage
  and ClamAV checks, configured verification providers, outbox backlog, and upload/evaluation/
  finalization capability flags. It returns 503 for DB loss or required staging/production
  storage/scanner failures, otherwise 200 with `ready` or `degraded`.
- Implemented: thread-safe bounded Prometheus counters, gauges and summaries with strict metric
  and label allowlists; ADMIN/AUDITOR-only `/metrics` and `/admin/ops/summary`.
- Implemented: HTTP request/latency metrics, document scan, verification, evaluation, finalization,
  outbox, and retention metrics. Validated request/correlation identifiers are propagated through
  response headers and structured logs, and into transactional outbox payloads.
- Implemented: `docs/OPERATIONAL_RUNBOOKS.md` and `ops/alerts.yml` for readiness, 5xx, malware,
  dead-letter and retention alerts. No database schema change was required; Alembic head remains
  `0013_outbox_queue_reconciliation`.
- Still needed: external Prometheus/blackbox scrape configuration, alert routing, multi-replica
  aggregation, distributed tracing, on-call ownership, and production outage drills.
- Security: ops responses and metrics labels exclude credentials, connection strings, bucket names,
  internal error details and applicant identifiers.
- Acceptance/tests: verify readiness transitions, RBAC, exposition, label rejection, correlation
  propagation, scrape/alert delivery and synthetic incident response in isolated staging.

### 18.9 End-to-end testing

**Synthetic harness and isolated staging definitions implemented; live validation remains**

- Implemented: async in-process/staging E2E runner in `scripts/synthetic_e2e.py`, with individual
  and corporate workflows, failure-drill callbacks, distinct synthetic MFA identities, HTTPS
  staging confirmation, PII/secret checks and mandatory cleanup.
- Implemented: `infra/` Terraform resources for a dedicated staging-only Neon project/branch,
  database, app role, private object bucket and PITR retention, with a least-privilege SQL bootstrap.
- Validation: four deterministic tests pass against a fake in-process ASGI service; this does not
  exercise actual API handlers or any live DB/storage/provider/Modal integration. Terraform was
  unavailable, so HCL/provider validation and provisioning were not run.
- Dependencies: dedicated disposable project, encrypted Terraform state, staging DB/bucket, Modal
  secrets, provider sandboxes and frontend.
- Security: synthetic fixture namespace and cleanup callback are required; live CLI requires HTTPS,
  explicit isolated-staging confirmation and explicit disposable teardown confirmation. No
  production database or credentials were used.
- Acceptance: validate and review plan, provision isolated staging, run the harness against the
  exact candidate deployment, verify final ledger/audit/outbox, negative drills, retention cleanup,
  telemetry leakage and resource teardown before production consideration.

### 18.10 Production deployment and go-live

**Deploy only after all P0 acceptance criteria**

- Existing: Modal app definitions in `src/serving/modal_app.py`.
- Implemented: `scripts/release_preflight.py` verifies the source migration graph and redacted
  process-environment configuration; optional GET-only probing validates `/health`, `/ready`, and
  database status without emitting response bodies or configuration values.
- Implemented: `.github/workflows/ci-release.yml` sequences static/secret-hygiene checks, the full
  unit/contract suite, protected staging secret-name audit, pre-flight, staging Alembic upgrade,
  Modal deployment to the `staging` environment, and post-deploy readiness probe.
- Implemented: `docs/GO_LIVE_CHECKLIST.md` maps all 15 phases to controls, code, migrations, tests
  and gate IDs, and separates repository completion from external operator approvals.
- Limitations: CI configuration and Modal/GitHub protected environment settings have not been
  exercised here. Modal secret-name presence does not verify secret values or key parity.
- Dependencies: verified database/storage, provider credentials/contracts, UI, identity,
  backups/restore, security and policy sign-off.
- API/database: deploy schema migration before app version; confirm backward-compatible client
  rollout and rollback plan.
- Acceptance/tests: record commit/image digest, verify names/key presence without values,
  `/health`, component readiness, text and Vision smoke tests, storage read/write/delete, case E2E,
  cleanup and rollback. Production go-live remains blocked until all required controls and manual
  sign-offs pass.

## 19. Production Go-Live Checklist

Use the [15-phase sign-off and traceability checklist](docs/GO_LIVE_CHECKLIST.md) and
[`release_preflight.py`](scripts/release_preflight.py). The release gate reports only redacted
statuses; it does not inspect `.env` or remote secret values. A passing configuration gate is not
production approval.

- [ ] Independent KYC, sanctions/PEP, fraud and UBO sources selected, contracted and integrated.
- [ ] Caller-controlled verification fields removed from trusted decision inputs.
- [ ] Evaluation and finalization pass trusted-result, freshness, role, state and atomicity tests.
- [ ] Individual user authentication and reviewer identity are available; ADMIN is not a shared
      bypass.
- [ ] Functional frontend/BFF supports case create, upload, review, evidence confirmation, status,
      409/503 failures, and final human action; no API secret is sent to browsers.
- [ ] Deployed Vision extraction passes synthetic value/page/evidence checks on the exact image
      and deployed worker version; representative quality is approved.
- [ ] PDF text/table persistence, file scanning, limits, and provenance meet product requirements.
- [ ] Object storage access is private/least-privilege; upload/download/delete and retention are
      verified in staging.
- [ ] Database migrations, backups, restore, RPO/RTO and ledger retention are approved and tested.
- [ ] Cleanup schedule is observed; failure alerts and retries are tested; data removal includes
      snapshots, candidate metadata, object files and applicable backups.
- [ ] Readiness clearly reflects enabled capabilities; monitoring, tracing, alerting, runbooks
      and on-call ownership are active.
- [ ] Security/privacy review, threat model, dependency review and policy/legal sign-off are
      recorded.
- [ ] Full synthetic E2E and rollback complete against the exact release candidate.
- [ ] `python scripts/release_preflight.py --target staging` passes in the protected GitHub
      `staging` Environment; required Modal secret names exist and value/key parity is reviewed
      through an approved secret-management process without printing values.
- [ ] After staging deployment, `python scripts/release_preflight.py --target staging
      --base-url <staging-https-url>` returns healthy health/readiness and database checks.
- [ ] Terraform staging apply and isolated Neon PITR restore drill pass; `0013` and append-only
      triggers are verified without a production database.
- [ ] Named credit-risk, compliance/legal, security, database, and release owners sign the
      remaining prerequisites in `docs/GO_LIVE_CHECKLIST.md`.

No checked item above is asserted complete solely from source-code presence or a deployed app
listing.

## 20. Open Questions and Architectural Decisions

1. Which countries and applicant/entity types are in the initial supported underwriting scope?
2. Which KYC, sanctions/PEP, fraud, registry/UBO providers are approved, and what are their
   result semantics, data locations, service levels, and freshness periods?
3. Which OIDC issuer, audience, identity claims, role assignments, MFA enrollment process, and
   administrator bootstrap/rotation controls will be approved for staging and production?
4. Which data classes may be retained indefinitely in final decisions, audit logs, backups,
   model telemetry, and provider records? What legal holds or erasure obligations apply?
5. Which documents and tables are mandatory by product/entity? Which figures require a second
   reviewer or provider verification?
6. What are the accepted Vision/OCR field-level accuracy, page attribution and confidence
   thresholds? Which fields always require manual review?
7. Is audio in scope, and what consent, recording, transcript retention, language, and speaker
   handling rules apply?
8. What approval/rejection/conditional policy is authorized? Which policy version, limit,
   override reason, approved amount, and escalation rules require credit-risk sign-off?
9. Should LLM advisory be enabled in the production decision path, given model version, cold
   starts, INR training/prompt behavior, cost, and audit requirements?
10. Which RPO/RTO, global rate limits, request timeouts, availability targets, and expected
    Modal concurrency must be supported?
11. Who owns production database/storage, provider credentials, alert response, key rotation,
    deployment approval, backup restoration and rollback?
12. What is the deployed Modal commit/image revision and base URL? Are required configuration
    and secret names attached in the intended environment? These were not validated here.
13. Does the staging environment have isolated database, object bucket/prefix, provider
    sandboxes, and synthetic-only data policy?

## 21. Source Code References

Line references refer to the inspected repository version on 2026-12-03. The report itself
cannot guarantee these anchors remain current after code changes.

### API, authentication and configuration

- FastAPI lifespan and app setup: `src/api/main.py:72`, `src/api/main.py:85`.
- Generic sanitized error boundary and middleware: `src/api/main.py:110`,
  `src/api/middleware.py:35`.
- API role guard dependencies: `src/api/main.py:136`.
- Liveness, dependency-aware readiness, Prometheus and operational summary:
  `src/api/main.py:701`, `src/api/main.py:706`, `src/api/main.py:894`,
  `src/api/main.py:907`, `src/api/main.py:915`.
- Readiness response contracts: `src/common/schemas.py:750`, `src/common/schemas.py:767`.
- Verification failure handler: `src/api/main.py:159`.
- Disabled legacy routes: `src/api/main.py:245`.
- Document extraction: `src/api/main.py:255`; document reads: `src/api/main.py:340`.
- Case KYC trigger and deterministic verification: `src/api/main.py`; `src/engine/kyc_local.py`.
- Case create/read/document/confirm/evaluate/finalize routes:
  `src/api/main.py:377`, `src/api/main.py:393`, `src/api/main.py:401`,
  `src/api/main.py:424`, `src/api/main.py:447`, `src/api/main.py:495`,
  `src/api/main.py:527`, `src/api/main.py:550`, `src/api/main.py:2049` (finalize).
- Document evidence read and append-only correction routes: `src/api/main.py:1174`,
  `src/api/main.py:1209`; confirmation-time provenance reconciliation:
  `src/api/main.py:1310`, `src/api/main.py:1471`.
- Decision ledger routes: `src/api/main.py:574`, `src/api/main.py:589`,
  `src/api/main.py:601`.
- Outbox inspection/replay routes: `src/api/main.py:762`, `src/api/main.py:777`.
- JWT identity, OIDC key resolution, MFA dependencies, and role checks: `src/api/auth.py`.
- Identity/maker-checker contracts and persistence: `src/common/identity_schemas.py`,
  `src/engine/decision_store.py`, `alembic/versions/0003_identity_rbac_maker_checker.py`.
- Request/correlation IDs, response headers, route-safe HTTP metrics and local rate limiter:
  `src/api/middleware.py:35`, `src/api/middleware.py:43`, `src/common/logger.py:18`.
- Thread-safe bounded Prometheus registry and label allowlists: `src/common/telemetry.py:104`.
- Settings, database/security validation and storage-configured property:
  `src/common/config.py:21`, `src/common/config.py:179`, `src/common/config.py:210`,
  `src/common/config.py:244`.
- Safe configuration template: `.env.example`.
- Release target/security checks and optional redacted live probe: `scripts/release_preflight.py`;
  unit tests: `tests/test_release_preflight.py`.
- CI static, unit, Modal secret-name and staging deploy gates:
  `.github/workflows/ci-release.yml`.
- 15-phase control traceability, external prerequisite register and go-live sign-offs:
  `docs/GO_LIVE_CHECKLIST.md`.

### Case and decision engine

- Applicant/metric/request/document/case/snapshot/decision models:
  `src/common/schemas.py:52`, `src/common/schemas.py:80`, `src/common/schemas.py:159`,
  `src/common/schemas.py:210`, `src/common/schemas.py:248`, `src/common/schemas.py:302`,
  `src/common/schemas.py:305`, `src/common/schemas.py:369`,
  `src/common/schemas.py:414`, `src/common/schemas.py:429`.
- Income evidence types and policy functions: `src/engine/income_policy.py:12`,
  `src/engine/income_policy.py:106`, `src/engine/income_policy.py:194`.
- Caller metric aggregation: `src/engine/verification.py:22`.
- Conservative ratio computation: `src/engine/ratio_calculator.py:63`,
  `src/engine/ratio_calculator.py:115`.
- Deterministic waterfall: `src/engine/pipeline.py:18`, `src/engine/pipeline.py:52`.
- LLM reconciliation rule: `src/engine/guardrails.py:1`, `src/engine/guardrails.py:29`.
- Explicit verification gate and case orchestration: `src/engine/orchestrator.py:58`,
  `src/engine/orchestrator.py:93`, `src/engine/orchestrator.py:113`,
  `src/engine/orchestrator.py:361` (evaluation), `src/engine/orchestrator.py:565`
  (finalization).
- Finalization request/disposition and decision provenance: `src/common/schemas.py:50`,
  `src/common/schemas.py:614`, `src/common/schemas.py:686`.
- Versioned policy identity and canonical rules hash: `src/engine/policy_registry.py:35`;
  evaluation provenance schema: `src/common/schemas.py:693`.
- Provider-result trust/freshness assessment and verified-metric construction:
  `src/engine/verification_policy.py:24`, `src/engine/verification.py:63`.
- Advisory reconciliation that escalates positive outcomes on failure:
  `src/engine/guardrails.py:36`.
- Legacy internal helper (not an exposed route): `src/engine/orchestrator.py:356`,
  `src/engine/orchestrator.py:439`.

### Persistence, document processing and Modal

- Repository protocol, PostgreSQL schema, pool/startup: `src/engine/decision_store.py:43`,
  `src/engine/decision_store.py:192`, `src/engine/decision_store.py:270`.
- Case evaluation persistence and idempotency lookup:
  `src/engine/decision_store.py:1321`, `src/engine/decision_store.py:1473`.
- Atomic finalization repository transaction and idempotency lookup:
  `src/engine/decision_store.py:1517`, `src/engine/decision_store.py:1582`; startup schema
  revision check at `src/engine/decision_store.py:599`.
- Versioned evaluation schema migration and backfill:
  `alembic/versions/0011_versioned_evaluation_engine.py:9`; evaluation tests:
  `tests/test_evaluation_engine.py:171`, migration-cycle test:
  `tests/test_verification_migrations.py:138`.
- Atomic finalization ledger migration and tests:
  `alembic/versions/0012_atomic_finalization_ledger.py:9`, `tests/test_finalization.py:88`;
  migration-cycle test is `tests/test_finalization.py:341` (PostgreSQL unreachable here).
- Transactional outbox schema/domain/dispatcher:
  `alembic/versions/0013_outbox_queue_reconciliation.py:9`, `src/engine/outbox.py:31`,
  `src/engine/outbox.py:122`, `src/engine/decision_store.py:2077`.
- Outbox backlog probe and correlation payload: `src/engine/decision_store.py:2111`,
  `src/engine/decision_store.py:3200`.
- Outbox payload, retry, retention, API and isolated migration tests:
  `tests/test_outbox_reconciliation.py`.
- Object storage, rendering, candidate calls, expiry cleanup and orphan reconciliation:
  `src/vision/document_service.py:39`, `src/vision/document_service.py:70`,
  `src/vision/document_service.py:103`, `src/vision/document_service.py:122`,
  `src/vision/document_service.py:317`,
  `src/vision/document_service.py:403`.
- Malware scanner protocol, built-in heuristic, ClamAV adapter and bounded health probe:
  `src/vision/scanner.py:98`, `src/vision/scanner.py:107`.
- Operational telemetry and readiness tests: `tests/test_observability_readiness.py`,
  `tests/test_api.py`.
- Operations runbooks and Prometheus alert rules: `docs/OPERATIONAL_RUNBOOKS.md`,
  `ops/alerts.yml`.
- Synthetic E2E runner and deterministic in-process tests: `scripts/synthetic_e2e.py`,
  `tests/test_synthetic_e2e.py`.
- Isolated Neon staging Terraform, redacted outputs, and least-privilege bootstrap:
  `infra/main.tf`, `infra/variables.tf`, `infra/outputs.tf`, `infra/bootstrap_least_privilege.sql`,
  `infra/README.md`.
- Backup, Neon PITR and post-restore disaster recovery procedures:
  `docs/BACKUP_AND_DR_RUNBOOK.md`.
- Document scan/checksum metadata migration: `alembic/versions/0004_document_security_quarantine.py`.
- KYC entity metadata migration and trust constraint: `alembic/versions/0005_kyc_entity_metadata.py`.
- Sanctions/PEP adapters and triage migration: `src/engine/sanctions_pep.py`,
  `alembic/versions/0006_sanctions_pep_screening.py`, `tests/test_sanctions_pep.py`.
- Fraud forensics, endpoint, protection and migration: `src/engine/fraud_assessment.py`,
  `src/api/main.py`, `src/engine/decision_store.py`,
  `alembic/versions/0007_fraud_assessment.py`, `tests/test_fraud_assessment.py`.
- Deterministic PAN/entity and cross-document KYC tests: `tests/test_kyc_local.py`;
  API/idempotency/ownership coverage: `tests/test_api.py`.
- Structured extraction, OCR fallback, reconciliation and PostgreSQL migration lifecycle:
  `tests/test_document_evidence.py`; correction/evidence API integration coverage:
  `tests/test_api.py` (PostgreSQL-backed validation unavailable in Phase 8 due DNS resolution).
- Review queue contracts/service and BFF in-process tests: `src/engine/review_queue.py`,
  `src/ui/bff.py`, `src/ui/dashboard.py`, `tests/test_review_workflow.py`; API queue routes and
  automatic enqueue triggers: `src/api/main.py`, `src/engine/decision_store.py`.
- Human review queue schema migration and lifecycle test:
  `alembic/versions/0010_human_review_workflow.py`, `tests/test_review_workflow.py`
  (PostgreSQL-backed validation unavailable due DNS resolution).
- Central log redaction filter/formatter: `src/common/logger.py`; vLLM schema-failure metadata logging:
  `src/serving/vllm_engine.py`.
- Candidate parser and per-field validation: `src/vision/candidate_parsing.py:38`,
  `src/vision/candidate_parsing.py:111`.
- PDF/OCR extraction adapters and structured table parsing: `src/vision/parser.py:20`,
  `src/vision/parser.py:35`, `src/vision/parser.py:51`, `src/vision/parser.py:78`.
- Clean-upload text/table/Vision provenance persistence: `src/vision/document_service.py:286`,
  `src/vision/document_service.py:523`; provenance/correction/reconciliation schemas:
  `src/common/schemas.py:234`, `src/common/schemas.py:286`, `src/common/schemas.py:332`.
- Evidence table/correction persistence and immutable extraction updates:
  `src/engine/decision_store.py:627`, `src/engine/decision_store.py:697`,
  `src/engine/decision_store.py:739`.
- Document evidence migration: `alembic/versions/0009_document_evidence_persistence.py`.
- Modal image/secrets/gateway/cleanup/outbox dispatch: `src/serving/modal_app.py:18`,
  `src/serving/modal_app.py:79`, `src/serving/modal_app.py:165`,
  `src/serving/modal_app.py:217`.
- Vision worker and synthetic check: `src/serving/vision_engine.py:71`,
  `src/serving/vision_engine.py:162`.
- Text vLLM worker and smoke entrypoint: `src/serving/vllm_engine.py:54`,
  `src/serving/vllm_engine.py:186`.

### UI, training, and test evidence

- Server-rendered reviewer console and CSP: `src/ui/dashboard.py`; session isolation, CSRF and
  allowlisted BFF proxy: `src/ui/bff.py`.
- Review queue and BFF tests: `tests/test_review_workflow.py`; API route and fail-closed coverage:
  `tests/test_api.py`.
- Groq synthetic data generation: `src/training/dataset_generator.py:27`.
- LoRA training and resume/save path: `src/training/lora_trainer.py:30`,
  `src/training/lora_trainer.py:100`.
- Modal training job: `src/training/modal_train.py:21`,
  `src/training/modal_train.py:33`.
- Disposable PostgreSQL test URL isolation and skip condition: `tests/conftest.py:7`,
  `tests/conftest.py:40`, `tests/conftest.py:48`.
- API verification gate coverage: `tests/test_api.py:32`.
- Database case, transaction, concurrency, and expiry tests:
  `tests/test_decision_store.py:196`, `tests/test_decision_store.py:242`,
  `tests/test_decision_store.py:392`, `tests/test_decision_store.py:416`,
  `tests/test_decision_store.py:445`.
- Retention and Vision smoke assertion tests:
  `tests/test_document_service.py:80`, `tests/test_document_service.py:101`,
  `tests/test_document_service.py:118`.
