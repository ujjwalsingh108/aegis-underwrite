# Aegis-Underwrite Architecture

## Production Enterprise Challenge: _Real-Time Multimodal Voice & Document AI Underwriting Engine_

In enterprise AI architecture, the industry frontier has moved beyond basic text RAG into asynchronous streaming, specialized fine-tuning, serverless GPU infrastructure, and multi-tier latency optimization.

This challenge requires you to build, train, benchmark, and deploy an Autonomous Multimodal Loan & Policy Underwriting Engine completely on Modal.com using serverless GPU containers, vLLM, custom LoRA adaptation, and structured vision-language pipelines.

## System Architecture

```text
                       [Incoming Client / Webhook]
                                   │
                                   ▼
             ┌───────────────────────────────────────────┐
             │         Modal Fastify/ASGI Gateway        │
             │         (Scale-to-Zero Entrypoint)        │
             └─────────────────────┬─────────────────────┘
                                   │
            ┌──────────────────────┴──────────────────────┐
            ▼                                             ▼
 [Modal CPU Volume Worker]                    [Modal Serverless A10G/L4]
  Document OCR & Layout Parser                 Custom LoRA Domain Adapter
  • Surya / Docling / PDF-Extract              • DeepSeek-R1-Distill / Qwen2.5-7B
  • Bounding box financial tables              • vLLM Engine with PagedAttention
            │                                             │
            └──────────────────────┬──────────────────────┘
                                   ▼
             ┌───────────────────────────────────────────┐
             │       Async Worker & Task Pipeline        │
             │   (Modal Shared Network Volumes + Queue)  │
             └─────────────────────┬─────────────────────┘
                                   │
                                   ▼
             ┌───────────────────────────────────────────┐
             │         Deterministic Guardrail &         │
             │            Verification Engine            │
             │  • Out-of-bounds ratio checks             │
             │  • Strict Pydantic JSON Schema Emission   │
             │  • Real-time WebSocket streaming audit    │
             └───────────────────────────────────────────┘

```

## Setting up virtual environment

- Create the virtual environment - `python -m venv .venv`

- Activate it in PowerShell - `.venv\Scripts\Activate.ps1`

## Installing dependencies in the pyproject.toml file

To install the current folder containing __pyproject.toml__, pass __.__ (the dot represents the current directory): `pip install -e .`

## Why we added `__init__.py` in the `src/` folder

- __Package Marker:__ In Python, placing `__init__.py` inside a folder explicitly marks it as a regular importable Python package rather than just an arbitrary file system directory.

- __Build Backend Recognition:__ Build tools like `hatchling` look for package identifiers when packing wheels. Because we specified `packages = ["src"]`, having `src/__init__.py` guarantees Hatchling treats `src` as the root distribution package without throwing packaging errors.

- __Clean Root-Level Imports:__ Once installed in editable mode (`pip install -e .`), any module or test in your repo can import cleanly from anywhere using absolute paths (for example, `from src.common.config import settings` or `from src.engine.pipeline import UnderwritingPipeline`) without needing fragile `sys.path.insert()` hacks.

## Significance of `config.py`

- `Decoupling Code from Parameters:` Hardcoding values like model names (`"Qwen/Qwen2.5-7B-Instruct"`), file paths, or numeric thresholds directly into deep pipeline files makes maintenance brittle. If you decide to evaluate a different model or change a threshold, you only change it in one place.

- `Environment Variable Injection:` Cloud and serverless platforms (like Modal or Kubernetes) pass secrets and dynamic configurations via system environment variables. A proper config module reads these variables automatically.

- `Type Safety & Early Failure:` Using Pydantic for configuration guarantees that if an environment variable is malformed (e.g., passing `"abc"` for a numeric ratio threshold), the application will crash during startup with a descriptive error instead of failing hours into a long GPU workload.

- `Separation of Secrets:` Database, OIDC, storage, and model credentials belong in the local `.env` file (ignored by Git); human routes do not use shared API keys.

## Running the API

```bash
python -m venv .venv && .venv\Scripts\Activate.ps1      # or: source .venv/bin/activate
pip install -e ".[dev]"                                  # gateway + tests (no GPU stack)
copy .env.example .env                                   # then configure local JWT and database settings
```

| Task | Command |
|---|---|
| Run API locally (no Modal/GPU) | `$env:LLM_REVIEW_ENABLED="false"; uvicorn src.api.main:app --port 8000` |
| Tests | `pytest` |
| Lint / typecheck | `ruff check src tests` / `mypy src --exclude src/ui` |
| Deploy gateway, GPU workers + retention job | `modal deploy src/serving/vllm_engine.py` |
| Text GPU smoke test | `modal run src/serving/vllm_engine.py::test_stream` |
| Vision GPU smoke test (synthetic statement) | `modal run src/serving/vision_engine.py::vision_smoke_test` |
| LoRA training | `modal run src/training/modal_train.py` |
| Generate teacher dataset | `pip install -e ".[data]"; python -m src.training.dataset_generator` |
| Legacy console (read-only placeholder) | `pip install -e ".[ui]"; $env:AEGIS_API_URL="..."; python -m src.ui.dashboard` |

All configuration lives in `src/common/config.py` and is documented in `.env.example`.
Human workflow routes require an individual signed Bearer JWT. Staging/production require an
HTTPS OIDC issuer and JWKS endpoint; a local HS256 secret is accepted only in development/test.

### Decision database (PostgreSQL on Neon)

PostgreSQL is the only ledger backend; there is no local fallback. The API gateway refuses to
start without `DATABASE_URL` and verifies that the database is at the current Alembic revision.
It does not create or alter schema during startup. Apply migrations as a separate deployment step
before rolling out application containers:

```powershell
python -m alembic upgrade head
```

Migration `0001` adopts the existing seven-table ledger without dropping tables or data.
Migration `0002` creates verification persistence; migration `0003` adds individual identities,
revoked-token IDs, maker-checker requests, and append-only security audit events. Do not run
downgrades against production without an approved recovery plan.
Migration `0013_outbox_queue_reconciliation` adds transactional event delivery and system-attributed
audit entries. Deployments may set `OUTBOX_WEBHOOK_URL` to an HTTPS consumer; without it, the
dispatcher logs minimized events. On Modal, provide the optional value through the
`aegis-outbox-webhook` secret. The outbox dispatcher runs every minute, and administrators can
inspect/replay eligible failures through `/admin/outbox`.

| Where | How |
|---|---|
| Modal | `modal secret create aegis-database DATABASE_URL='postgresql://USER:PASSWORD@ep-xxxx-pooler.REGION.aws.neon.tech/neondb?sslmode=require'`, then redeploy. |
| Local API | Put the same kind of Neon URL in `.env` (ideally a separate Neon database or branch for development). |
| Tests | Set `TEST_DATABASE_URL` to a disposable PostgreSQL database. Fixtures truncate ledger, identity, audit, and outbox tables; they never fall back to `.env` `DATABASE_URL`, and tests without `TEST_DATABASE_URL` skip PostgreSQL coverage. |

Each gateway container opens up to `DB_POOL_MAX_SIZE` (default 5) connections. Use Neon's pooled
(`-pooler`) host on Modal; the store disables prepared-statement caching so it works behind it.

### Document extraction and private retention

Upload PDF, PNG or JPEG files (within `MAX_UPLOAD_MB` and `MAX_DOCUMENT_PAGES`) to a case.
Vision output is **unverified**: the reviewer must inspect the originals and explicitly submit
the evidence and application values. Candidates never set verified financial figures, KYC,
sanctions, or tampering scores automatically.

Create a **private** Neon Object Storage bucket, then create a credential scoped to
`storage:read` and `storage:write`. Copy the bucket name, S3 endpoint, access key, secret key and
region from Neon Console > Connect > Storage into the local `.env` settings shown in
`.env.example`. For Modal, add the same values to a secret named `aegis-document-storage` with
keys `NEON_STORAGE_BUCKET`, `AWS_ENDPOINT_URL_S3`, `AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY` and `AWS_REGION`; never commit or paste the credential values into source
control. The gateway and Qwen2-VL worker use the credentials server-side only.

The original file and extraction candidates expire after `DOCUMENT_RETENTION_DAYS` (90 by
default and maximum; shorter periods are allowed). The Modal app schedules daily 02:00 UTC
retention cleanup and reconciliation of old unreferenced `quarantine/` and `verified/` objects.
Per-item database/storage failures are returned in the job report; failed document metadata is
retained for retry, while expired case-input snapshots are handled independently. The final
decision record remains in the ledger. Case evaluations are deleted with their expiring snapshots.
Successful deployed execution is not yet verified. The synthetic vision smoke test checks
GPU/model/schema readiness and does not upload real applicant data.

The API provides a multi-document case lifecycle: a draft can link multiple unexpired documents,
then be confirmed with an INR-only input snapshot, evaluated, and finalized by a reviewer.
Confirmed or evaluated cases may be reopened to change evidence and reconfirm; finalized cases and
cases with an evaluated fraud/sanctions rejection cannot be reopened.
The per-case fraud/sanctions lock is retained even after the supporting snapshot expires.
Each confirmed snapshot expires 90 days after confirmation, including snapshots from earlier
revisions. Evaluation and finalization require the active snapshot and all its linked documents
to remain available and unexpired. Existing documents with retention exceeding 90 days cannot
be linked; their previous expiry metadata is not migrated.

### Case workflow and controls

**Fail-closed:** Evaluation now requires fresh MFA, an active confirmed snapshot, linked clean and
unexpired documents with checksum-verified bytes, no protected rejection, and current trusted,
cleared KYC, sanctions, PEP, fraud, and conditionally UBO results. Missing/stale/failed/matched/
untrusted/unreviewed results return structured HTTP 409; provider `UNAVAILABLE`/`ERROR` returns
503. No live independent verification provider has been validated, so cases cannot be assumed
eligible. Finalization requires fresh reviewer MFA, an exact evaluation ID, required current
verification results, and clean checksum-intact evidence; conflicts return 409 and provider
outages return 503. `/ready` reports database connectivity, not overall workflow readiness.

1. `POST /cases` with `{"applicant_id":"APP-111"}`. Upload documents individually with
   `POST /cases/{id}/documents`, or use `/documents/extract` and link each returned ID through
   `POST /cases/{id}/documents/link` (`{"document_id":"..."}`). Inspect candidates and download
   the original through the case document endpoints. Uploading or linking does not make a decision.
2. `POST /cases/{id}/confirm` with `currency: "INR"`, an `application` matching
   `UnderwriteRequest`, and `income_evidence` matching either `SalaryIncomeEvidence` or
   `BusinessIncomeEvidence` in the OpenAPI schema. Every income source needs a linked
   `document_id` and a real 1-based `page_number`. These references establish provenance, not
   automatic verification of the figures; the reviewer must check them against the originals.
   The submitted `verified_monthly_income` is replaced by the income-policy result; amounts are
   interpreted as INR, and no currency conversion is performed.
3. Missing or conflicting income evidence blocks confirmation. An income override must first be
   submitted as a maker-checker request with a written reason, then approved by a distinct
   MFA-authenticated SENIOR_UNDERWRITER, CHECKER, or ADMIN. Confirmation references the
   approved request with `approved_override_request_id`; direct caller-supplied overrides are
   rejected. Even an ADMIN cannot self-approve, and overrides cannot bypass protected fraud,
   sanctions, or PEP outcomes.
4. `POST /cases/{id}/evaluate` with a fresh MFA token and optional `Idempotency-Key` evaluates
   only after required checks pass. The immutable policy version/rules hash, verification result
   IDs/statuses, document checksums, actor/time, and advisory model version are persisted with the
   recommendation. Replays return the saved evaluation; conflicting key reuse returns 409.
   Failed/invalid advisory output routes a positive deterministic result to `MANUAL_REVIEW`;
   deterministic rejections are preserved.
5. Finalize with the evaluation ID, an `Idempotency-Key`, a reviewer disposition, and written
   notes. Deterministic rejections cannot be overridden; conditional recommendations cannot be
   upgraded to unconditional approval. Manual-review approvals require a senior reviewer or ADMIN
   and four-eyes separation. Finalization, its audit event, document status, and case transition
   are atomic; exact retries return the saved record.

Resolving a review-queue item does not alter verification results or bypass finalization checks.
Migration `0012_atomic_finalization_ledger` adds finalization provenance and append-only decision
protection; `0013_outbox_queue_reconciliation` atomically persists minimized lifecycle events and
adds durable retry/dead-letter handling. The configured production PostgreSQL host currently
fails DNS resolution, so neither the forward migration nor database-backed outbox validation has
been verified.

Bearer JWTs identify individual users; roles and MFA enrollment are resolved from the PostgreSQL
`users` directory, and ownership checks are per person. `X-API-Key` is not accepted on human
routes. User provisioning and role/MFA-access changes use MFA-protected `/admin/users` routes;
the first ADMIN must be provisioned through a controlled out-of-band database operation. KYC,
sanctions, fraud, and required UBO providers remain unverified; evaluation depends on persisted,
trusted fresh results and rejects caller-supplied verification claims. Vision output remains
unverified. A server-rendered reviewer console and same-origin BFF are available in source, but
deployment/browser validation is outstanding.
The fraud/sanctions lock is per case; independent cases require authoritative screening and
identity matching to prevent an applicant from being resubmitted with altered data.
The case LLM prompt labels amounts INR, unlike the adapter's existing dollar-labelled training
format; validate model behavior before production. Modal deployment, vision GPU and object-storage
integration remain to be verified in the target environment.

### Endpoints

| Method | Path | Roles | Purpose |
|---|---|---|---|
| GET | `/health` | public | Liveness |
| GET | `/ready` | public | Readiness (decision ledger reachable) |
| GET | `/auth/me` | all authenticated roles | Individual identity / database role |
| GET | `/admin/users` | MFA-authenticated ADMIN | List identity records |
| POST | `/admin/users` | MFA-authenticated ADMIN | Provision an identity |
| PATCH | `/admin/users/{user_id}` | MFA-authenticated ADMIN | Update role, active, or MFA-enrollment state |
| POST | `/cases` | ADMIN, UNDERWRITER, SENIOR_UNDERWRITER | Create a draft case owned by the individual |
| GET | `/cases/{id}` | case owner, ADMIN, AUDITOR | Read case state |
| POST | `/cases/{id}/documents` | case owner, ADMIN | Upload, extract and link one document |
| POST | `/cases/{id}/documents/link` | case owner, ADMIN | Link a previously extracted document |
| GET | `/cases/{id}/documents` | case owner, ADMIN, AUDITOR | List unverified candidates |
| GET | `/cases/{id}/documents/{document_id}/content` | case owner, ADMIN, AUDITOR | Download original for review |
| DELETE | `/cases/{id}/documents/{document_id}` | case owner, ADMIN | Unlink evidence from a draft |
| POST | `/cases/{id}/confirm` | MFA-authenticated case owner, ADMIN | Confirm application and income evidence; approved override reference only |
| POST | `/cases/{id}/maker-checker-requests` | MFA-authenticated case owner, ADMIN | Submit income or conditional policy exception for independent review |
| GET | `/maker-checker-requests` | SENIOR_UNDERWRITER, CHECKER, ADMIN | List pending requests |
| GET | `/maker-checker-requests/{request_id}` | maker, reviewer, ADMIN, AUDITOR | Read a request |
| POST | `/maker-checker-requests/{request_id}/decision` | MFA-authenticated SENIOR_UNDERWRITER, CHECKER, ADMIN | Approve/reject with written reason; no self-approval |
| GET | `/cases/{id}/snapshot` | case owner, ADMIN, AUDITOR | Read the active confirmed snapshot |
| POST | `/cases/{id}/evaluate` | MFA-authenticated case owner, ADMIN | Evaluate confirmed inputs after evidence and verification gates; optional `Idempotency-Key`; missing checks 409, provider unavailable 503 |
| GET | `/cases/{id}/evaluation` | case owner, ADMIN, AUDITOR | Read current evaluation |
| POST | `/cases/{id}/reopen` | MFA-authenticated case owner, ADMIN | Reopen a confirmed or evaluated case |
| POST | `/cases/{id}/finalize` | MFA-authenticated case owner, ADMIN | Requires evaluation ID and idempotency key; finalizes atomically after policy, verification, disposition, and evidence checks (409 conflict, 503 provider outage) |
| POST | `/documents/extract` | ADMIN, UNDERWRITER, SENIOR_UNDERWRITER | Upload PDF/PNG/JPEG and receive unverified candidates; no decision is made |
| GET | `/documents/{document_id}` | uploader, ADMIN, AUDITOR | Read extraction candidates and evidence |
| POST | `/underwrite`, `/underwrite/pdf`, `/underwrite/document`, `/underwrite/document/confirm` | ADMIN, UNDERWRITER | Disabled (HTTP 410); use the case workflow |
| GET | `/decisions` | ADMIN, AUDITOR, own records for underwriters | Paginated decision ledger (`limit`, `offset`, `application_id`, `decision`) |
| GET | `/decisions/{decision_id}` | ADMIN, AUDITOR, decision owner | One decision record |
| GET | `/decisions/{decision_id}/document` | ADMIN, AUDITOR, decision owner | Download the retained private source document |

Send `Authorization: Bearer <OIDC JWT>` on authenticated routes. The token must contain a
valid signature, issuer, audience, expiry, issue/not-before times, subject, JTI, email, and
display name. Sensitive operations additionally require a recent strong MFA claim. Rate limits
are keyed by the resolved individual `user_id`. OpenAPI docs are at `/docs` (disabled by default
in production).

### How a decision is made

1. **Financial metrics** (`src/engine/verification.py`): built from reviewer-confirmed snapshot
   values and the latest persisted, policy-cleared verification results; caller verification
   claims are not consumed.
2. **Policy and rules** (`src/engine/policy_registry.py`, `src/engine/pipeline.py`): immutable
   version/effective time and canonical SHA-256 rules hash bind deterministic ratios and
   waterfall rules to the evaluation.
3. **LLM advisory** (`src/serving/vllm_engine.py`, optional): the advisory cannot make a
   deterministic result less conservative. Timeout/schema failure escalates a positive outcome
   to `MANUAL_REVIEW`, while deterministic rejections remain unchanged.
4. **Evaluation ledger + audit** (`src/engine/decision_store.py`): evaluation provenance,
   `CASE_EVALUATED` audit, fraud lock, and any policy-exception queue item commit transactionally.
   `Idempotency-Key` replays the saved evaluation without repeating rules or model calls.

No live independent verification providers have been validated; missing or invalid required
results block evaluation/finalization with HTTP 409, provider `UNAVAILABLE`/`ERROR` returns 503.
Source-level finalization is implemented, but PostgreSQL migration and persistence validation
remain blocked by DNS resolution.
