# Frontend integration: case workflow

This describes the current backend contract, not a production-readiness certification.
The existing Gradio dashboard does not implement this workflow. Use the generated OpenAPI
schema (`/openapi.json`, where enabled) and `src/common/schemas.py` for exact types and validation.

## Backend connection and configuration

### Where the backend runs

The whole backend is one Modal app (`aegis-underwrite`). There is no other server to deploy.

| Part | Where |
|---|---|
| FastAPI gateway (all endpoints below) | Modal web endpoint |
| Text LLM advisory (Qwen2.5-1.5B + LoRA, vLLM) | Modal GPU container, scales to zero |
| Vision extraction (Qwen2-VL-7B, vLLM) | Modal L40S GPU container, scales to zero |
| Nightly retention cleanup (02:00 UTC) | Modal cron |
| Cases, snapshots, evaluations, decisions | Neon PostgreSQL |
| Uploaded PDF/PNG/JPEG originals | Private Neon Object Storage bucket |

Base URL:

```
https://usingh2051--aegis-underwrite-web-endpoint.us-east.modal.run
```

The backend is redeployed with `modal deploy src/serving/vllm_engine.py`; the URL stays the same.
Interactive docs are at `{BASE}/docs` and the schema at `{BASE}/openapi.json` while the backend's
`ENVIRONMENT` is not `production` (set `ENABLE_DOCS` to override).

### Required frontend architecture: backend-for-frontend (BFF)

```
Browser ──(your session/cookie)──> Frontend server (e.g. Next.js route handlers / server actions)
                                      └──(X-API-Key, server-side only)──> Modal base URL
```

- The API authenticates with a static role key in the `X-API-Key` header. Anything in browser
  JavaScript is public, so the browser must never see a key and must never call Modal directly.
- The frontend owns user login, maps each signed-in user to a role, and calls the API with that
  role's key from the server.
- Because calls are server-to-server, CORS does not apply. If you ever call the API from a browser,
  the origin must be in the backend's `ALLOWED_ORIGINS` (allowed headers: `X-API-Key`,
  `Content-Type`, `X-Request-ID`; methods: GET, POST, DELETE).

Frontend server environment variables (never prefix them with `NEXT_PUBLIC_` or similar):

```env
AEGIS_API_BASE_URL=https://usingh2051--aegis-underwrite-web-endpoint.us-east.modal.run
AEGIS_ADMIN_API_KEY=        # backend MASTER_API_KEY      -> role ADMIN
AEGIS_UNDERWRITER_API_KEY=  # backend UNDERWRITER_API_KEY -> role UNDERWRITER
AEGIS_AUDITOR_API_KEY=      # backend AUDITOR_API_KEY     -> role AUDITOR
```

The key values come from the backend's `aegis-rbac-keys` Modal secret; get them from the backend
owner. `GET /auth/me` returns `{"user_id": "...", "role": "ADMIN" | "UNDERWRITER" | "AUDITOR"}`
for a key; call it at BFF startup to check the configuration.

### Timeouts, cold starts and redirects

The GPU containers scale to zero. The first request after an idle period has to start a GPU.

| Call | Warm | Cold (first call after idle) |
|---|---|---|
| Upload a document (vision) | ~5-10 s | ~2-3 min |
| Evaluate (LLM advisory) | seconds | ~3 min |
| Everything else | < 1 s | < 5 s (gateway start) |

- Modal answers any request still running after **150 s** with `303 See Other` pointing at a URL
  that returns the result when it is ready. Your HTTP client must follow redirects (`fetch` and
  undici do by default; set `follow_redirects=True` in httpx, `maxRedirects` in axios).
- Use a request timeout of **at least 300 s** for uploads and evaluation, and make sure your
  hosting allows server functions to run that long, or run these calls as background jobs and poll.
- Show a "processing, this can take a few minutes" state; don't let users double-submit.

### Limits

| Limit | Value | Error |
|---|---|---|
| Upload size | 10 MB (`MAX_UPLOAD_MB`) | 413 |
| Pages per PDF | 10 (`MAX_DOCUMENT_PAGES`) | 413 |
| File types | PDF, PNG, JPEG | 415 |
| Rate limit | 30 requests/min per API key (`RATE_LIMIT_PER_MINUTE`) on `POST /cases`, `POST /cases/{id}/documents`, `POST /documents/extract`, `POST /cases/{id}/confirm`, `POST /cases/{id}/evaluate` | 429 with `Retry-After` (seconds) |

All users behind the BFF share one rate-limit bucket per role key; queue or throttle on the server.

### Request IDs

Send an optional `X-Request-ID` header; the response echoes it in `X-Request-ID`. Log it with
errors so backend logs can be matched to frontend reports.

## Important limitation

Independent KYC, sanctions/PEP, fraud and UBO verification is not integrated. Caller-supplied
scores and flags are **unverified assertions**, not evidence of successful screening. The backend
currently returns HTTP 503 for evaluation and finalization of otherwise eligible cases, including
previously evaluated cases and ADMIN users; invalid case states may instead return 409.
Do not present an approval, fabricate verification scores, offer a bypass,
or claim the application can be finalized. `/ready` reports ledger connectivity and
`independent_verification: "unavailable"`; it does not certify end-to-end readiness.

Vision results are unverified candidates; a reviewer must inspect the original documents and
manually confirm financial evidence. Audio transcription is not implemented. Full PDF table
data is not automatically persisted as structured case evidence.

## Authentication and access

Send `X-API-Key` from a trusted backend-for-frontend, never from browser code. Keys represent
shared roles, not individual reviewers; production needs individual authentication and audit
identity. `GET /auth/me` returns the configured identity and role. ADMIN and UNDERWRITER can
create and modify cases; an underwriter's access is limited to their service identity's cases.
AUDITOR has read access, including to cases and decision history. Existing API role keys alone
are not a replacement for frontend authentication and authorization.

## Workflow

1. `POST /cases` with `{"applicant_id":"APP-111"}`. Save the returned `case_id`.
   The initial state is `DRAFT`.
2. Upload each PDF, PNG or JPEG with `POST /cases/{case_id}/documents` as multipart form
   field `file`. Each response includes `document_id`, `filename`, `content_type`,
   `extracted_at`, `expires_at`, `status`, and `candidates`. Uploading or linking evidence
   moves the case to `EVIDENCE_UPLOADED`; it does not verify its contents or make a decision.
   Alternatively, `POST /documents/extract` and then `POST /cases/{case_id}/documents/link`
   with `{"document_id":"..."}`. List with `GET /cases/{case_id}/documents`, inspect the
   original with `GET /cases/{case_id}/documents/{document_id}/content`, and unlink with
   `DELETE /cases/{case_id}/documents/{document_id}` when the case is editable.
3. Have the reviewer compare candidates against originals and enter the actual application and
   structured income evidence. `POST /cases/{case_id}/confirm` accepts `currency: "INR"`,
   `application` (`UnderwriteRequest`), and `income_evidence` (`SalaryIncomeEvidence` or
   `BusinessIncomeEvidence`). Income evidence references use a linked `document_id` and a
   1-based `page_number`. Sources and pages are checked, but their values are not automatically
   cross-checked against the file. The policy computes eligible income and replaces the
   application's `verified_monthly_income`. The snapshot has an expiry and is returned by
   `GET /cases/{case_id}/snapshot`.

   The current application schema still requires `kyc_confidence_score` and
   `document_tampering_score`, and defaults `pep_or_sanctions_hit` and `ubo_verified`. These
   fields do not establish independent verification, regardless of values. Do not invent values
   to satisfy the schema. Without genuine inputs the confirmation step cannot be completed;
   the verification gate still blocks all evaluations even if values are supplied.

   Salary evidence requires three latest completed months and sufficient matching bank
   statements; business evidence requires two tax years and bank statements. See
   `src/engine/income_policy.py` and the schema for all fields and policy checks.
   Invalid or conflicting evidence returns 409. An ADMIN may confirm a blocked income case with
   `income_override: {"monthly_income": 9500, "reason": "written explanation"}`; this does not
   bypass independent verification. An override is rejected if the evidence is not blocked.
4. `POST /cases/{case_id}/evaluate` and `POST /cases/{case_id}/finalize` are currently blocked
   with HTTP 503 pending a real independent verification integration. If verification is added
   in future, evaluation is intended to run deterministic policy followed by optional LLM
   advisory using the same snapshot. The recommendation is not a final decision.
5. The intended review step is `POST /cases/{case_id}/finalize`. ADMIN-only decision changes
   require a reason and are limited to conditional approval or credit rejection; fraud and
   sanctions rejections cannot be overridden. These controls do not bypass the current 503.

`GET /cases/{case_id}` returns state and IDs. `GET /cases/{case_id}/evaluation` reads an existing
evaluation, which may predate the verification gate and must not be presented as verified.
`POST /cases/{case_id}/reopen` reopens an eligible confirmed/evaluated case for evidence changes.
The states are `DRAFT`, `EVIDENCE_UPLOADED`, `CONFIRMED`, `EVALUATED`, and `FINALIZED`.
Finalized cases cannot be reopened.

## Decisions, failures and retention

`GET /decisions` supports `limit`, `offset`, `application_id`, and `decision`; its response has
`items`, `total`, `limit`, and `offset`. `GET /decisions/{decision_id}` returns a record containing
`decision_rule`, `decision_reasons`, `memo`, and `llm_advisory`. Existing records may predate
independent verification and should not be represented as verified. The optional
`GET /decisions/{decision_id}/document` requires a retained source document.

Handle 401/403 for authentication/authorization, 404 for missing or expired resources, 409 for
state or evidence conflicts, 413/415/422 for invalid uploads or inputs, and 502/503/504 for
service failures. Show the API's safe `detail`, not a fabricated success. Rate limits can return
429. `/underwrite`, `/underwrite/pdf`, `/underwrite/document`, and
`/underwrite/document/confirm` return 410 and must not be used.

Source documents and candidates expire no later than 90 days after upload; confirmed snapshots
expire 90 days after confirmation. A scheduled job must run successfully for physical deletion;
case evaluations expire with snapshots, while final decision records are retained indefinitely.
Do not promise immediate deletion at expiry. `GET /health` is liveness; `/ready` checks the
database, not vision, storage, verification, or GPU readiness.

## Endpoint reference

Roles: **W** = ADMIN or UNDERWRITER (write); **R** = ADMIN, UNDERWRITER or AUDITOR (read).
An UNDERWRITER only sees cases created under its own identity; ADMIN sees all.

| Method | Path | Role | Request | Response |
|---|---|---|---|---|
| GET | `/health` | none | | `{"status":"ok","environment":"..."}` |
| GET | `/ready` | none | | `{"status":"ready","llm_review":bool,"independent_verification":"unavailable"}` or 503 |
| GET | `/auth/me` | R | | `{"user_id","role"}` |
| POST | `/cases` | W | `{"applicant_id"}` | `ApplicationCase` |
| GET | `/cases/{case_id}` | R | | `ApplicationCase` |
| POST | `/cases/{case_id}/documents` | W | multipart, field `file` | `DocumentExtractionResponse` |
| GET | `/cases/{case_id}/documents` | R | | `DocumentExtractionResponse[]` |
| GET | `/cases/{case_id}/documents/{document_id}/content` | R | | original file bytes (`Cache-Control: no-store`) |
| POST | `/cases/{case_id}/documents/link` | W | `{"document_id"}` | `ApplicationCase` |
| DELETE | `/cases/{case_id}/documents/{document_id}` | W | | `ApplicationCase` |
| POST | `/documents/extract` | W | multipart, field `file` | `DocumentExtractionResponse` (not linked to a case) |
| GET | `/documents/{document_id}` | R | | `DocumentExtractionResponse` |
| POST | `/cases/{case_id}/confirm` | W | `ConfirmCaseRequest` | `ConfirmedInputSnapshot` |
| GET | `/cases/{case_id}/snapshot` | R | | `ConfirmedInputSnapshot` |
| POST | `/cases/{case_id}/evaluate` | W | none | `CaseEvaluation` (currently 503, see above) |
| GET | `/cases/{case_id}/evaluation` | R | | `CaseEvaluation` |
| POST | `/cases/{case_id}/finalize` | W | `FinalizeCaseRequest` | `DecisionRecord` (currently 503, see above) |
| POST | `/cases/{case_id}/reopen` | W | none | `ApplicationCase` |
| GET | `/decisions?limit=50&offset=0&application_id=&decision=` | R | | `DecisionPage` (`limit` 1-200, newest first) |
| GET | `/decisions/{decision_id}` | R | | `DecisionRecord` |
| GET | `/decisions/{decision_id}/document` | R | | original file bytes |
| POST | `/underwrite`, `/underwrite/pdf`, `/underwrite/document`, `/underwrite/document/confirm` | W | | always 410; do not use |

### Enums

- `ApplicationCaseState`: `DRAFT`, `EVIDENCE_UPLOADED`, `CONFIRMED`, `EVALUATED`, `FINALIZED`
- `UnderwritingDecision`: `APPROVE`, `CONDITIONAL_APPROVAL`, `MANUAL_REVIEW`, `REJECT_CREDIT`, `REJECT_FRAUD`
- `EntityType`: `INDIVIDUAL` (default), `LLC`, `CORP`, `TRUST`
- `DocumentExtractionStatus`: `PENDING_CONFIRMATION`, `CONFIRMED`
- `LLMAdvisoryStatus`: `COMPLETED`, `DISABLED`, `FAILED`

IDs (`applicant_id`) must match `^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}$`. Timestamps are ISO 8601 UTC.
Money is INR. Decimal fields in income evidence may be sent as strings (`"95000"`) or numbers.

### Response shapes

`ApplicationCase`

```json
{
  "case_id": "ecb3bffa-541d-474c-bb68-5eda4a12e3ed",
  "applicant_id": "APP-111",
  "created_by": "underwriter-svc",
  "created_at": "2026-11-30T08:33:22Z",
  "updated_at": "2026-11-30T08:33:22Z",
  "state": "DRAFT",
  "active_snapshot_id": null,
  "final_decision_id": null
}
```

`DocumentExtractionResponse`: every candidate is **unverified**. `value` may be null even when
`evidence` shows the text the model read; show both and let the reviewer type the figure.

```json
{
  "document_id": "aae46bb0-8010-4bb8-8364-c4191358a477",
  "filename": "payslip.png",
  "content_type": "image/png",
  "extracted_at": "2026-11-30T08:35:40Z",
  "expires_at": "2027-02-28T08:35:40Z",
  "status": "PENDING_CONFIRMATION",
  "candidates": {
    "document_type": "payslip",
    "document_date": "2026-10-31",
    "monthly_income":          {"value": 95000, "currency": "INR", "period": "2026-10", "confidence": 0.8, "page_number": 1, "evidence": "Net Pay: INR 95,000"},
    "monthly_liabilities":     {"value": null, "currency": null, "period": null, "confidence": null, "page_number": null, "evidence": null},
    "liquid_reserves":         {"...": "same shape"},
    "collateral_value":        {"...": "same shape"},
    "annual_operating_income": {"...": "same shape; value may be negative"},
    "annual_debt_service":     {"...": "same shape"}
  }
}
```

`CaseEvaluation` is `{"evaluation_id", "snapshot_id", "record": DecisionRecord}`. `DecisionRecord`:

```json
{
  "decision_id": "9a339ad4-...",
  "request_id": "3dbcfaea...",
  "decided_at": "2026-11-30T08:39:01Z",
  "decided_by": "underwriter-svc",
  "decided_by_role": "UNDERWRITER",
  "decision_rule": "G1_LLM_ADVISORY_ESCALATION",
  "decision_reasons": ["All credit, liquidity, collateral and fraud policies passed.", "..."],
  "llm_advisory": {"status": "COMPLETED", "suggested_decision": "CONDITIONAL_APPROVAL", "risk_factors": [], "escalated": true, "detail": null},
  "memo": {
    "application_id": "APP-111",
    "decision": "MANUAL_REVIEW",
    "calculated_dti": 0.2632, "calculated_dscr": null, "calculated_ltv": null,
    "liquidity_runway_months": 20.0, "overall_fraud_probability": 0.03,
    "approved_loan_amount": 0.0,
    "breached_policies": [], "risk_factors": ["..."], "required_covenants": [],
    "audit_trail": [{"step_name": "RatioEvaluation", "agent_role": "Deterministic_Math_Engine", "status": "PASS", "details": "..."}]
  },
  "source_document": null,
  "source_document_id": null
}
```

Ratios can be the string `"Infinity"` for zero-debt or zero-income edge cases; render them as "n/a".
`DecisionPage` is `{"items": DecisionRecord[], "total", "limit", "offset"}`.

### Request bodies

`POST /cases/{case_id}/confirm` with salary evidence (exactly the 3 latest completed months, plus
1-6 bank statement months). Every `document_id` must be linked to the case and every
`page_number` must exist in that document.

```json
{
  "currency": "INR",
  "application": {
    "applicant_id": "APP-111",
    "entity_type": "INDIVIDUAL",
    "requested_loan_amount": 1500000,
    "stated_monthly_income": 95000,
    "verified_monthly_income": 95000,
    "total_monthly_debt": 25000,
    "detected_monthly_liabilities": null,
    "liquid_reserves": 500000,
    "verified_liquid_reserves": null,
    "stated_collateral_value": null,
    "verified_collateral_value": null,
    "annual_operating_income": null,
    "annual_debt_service": null,
    "kyc_confidence_score": 0.97,
    "document_tampering_score": 0.02,
    "synthetic_voice_probability": null,
    "pep_or_sanctions_hit": false,
    "ubo_verified": true,
    "anomaly_flags": []
  },
  "income_evidence": {
    "months": [
      {
        "month": "2026-10-01",
        "payslip_net": "95000",
        "payslip_variable_net": "0",
        "payslip_source": {"document_id": "<payslip id>", "page_number": 1},
        "bank_salary_credit": "95000",
        "bank_variable_net": "0",
        "bank_source": {"document_id": "<bank statement id>", "page_number": 1},
        "is_employer_transfer": true,
        "unexplained_gap_over_30_days": false
      }
    ],
    "bank_statement_months": [
      {"month": "2026-10-01", "source": {"document_id": "<bank statement id>", "page_number": 1}}
    ],
    "variable_incentives_monthly": [],
    "variable_consistency_confirmed": false
  },
  "income_override": null
}
```

(`months` above is shortened to one entry; send three.) `month` is the first day of the month.
`verified_monthly_income` is replaced by the policy-computed income. The KYC/tampering scores
must be genuine inputs from a real source (see "Important limitation"); the values above are
placeholders that show the format only.

Business evidence (`LLC`, `CORP`, `TRUST`): replace `income_evidence` with

```json
{
  "years": [
    {"period_end": "2026-03-31", "profit_after_tax": "1200000", "depreciation": "80000",
     "itr_source": {"document_id": "...", "page_number": 1},
     "computation_source": {"document_id": "...", "page_number": 2}}
  ],
  "bank_statement_months": [{"month": "2026-10-01", "source": {"document_id": "...", "page_number": 1}}],
  "bank_reconciliation_confirmed": true,
  "latest_returns_confirmed": true
}
```

(`years`: exactly two tax years.) ADMIN-only `income_override`:
`{"monthly_income": "90000", "reason": "written explanation"}`.

`POST /cases/{case_id}/finalize`: `{}` accepts the evaluated decision. An ADMIN change is
`{"decision": "CONDITIONAL_APPROVAL" | "REJECT_CREDIT", "reason": "...", "approved_loan_amount": 1000000}`
(`approved_loan_amount` > 0, only meaningful for an approval).

### Error format

Handled errors return `{"detail": "human-readable message"}`. Request validation errors (422)
return FastAPI's list form: `{"detail": [{"loc": ["body", "application", "applicant_id"], "msg": "...", "type": "..."}]}`;
map `loc` to form fields. Unexpected errors return 500 with
`{"detail": "Internal server error", "request_id": "..."}`; log the `request_id`.
Status codes: 401 invalid key, 403 missing `X-API-Key` header, wrong role or not your case, 404 not found or expired,
409 state/evidence conflict, 410 retired endpoint or expired document, 413/415/422 bad upload or input,
429 rate limit, 502 vision failed, 503 storage/verification unavailable, 504 vision timed out.
