# Frontend Integration Prompt — Aegis Underwriting API

> Paste this whole file into your frontend coding assistant (or hand it to a developer) as the
> source of truth for the backend. Everything below is taken from the backend code as of
> API version 1.1.0 (`src/api/main.py`, `src/common/schemas.py`, `src/api/auth.py`,
> `src/common/config.py`). If the backend changes, regenerate this from those files.

---

## Your task

Build a frontend for the Aegis loan-underwriting backend. It must:

1. Submit loan applications (JSON-only, or JSON + a supporting PDF) and display the decision.
2. Show *why* the decision was made (rule ID, reasons, ratios, audit trail, LLM advisory).
3. Browse and filter the decision history (audit ledger) and open a single decision.
4. Respect role-based access (ADMIN / UNDERWRITER / AUDITOR).

Do not invent endpoints, fields or enum values. Use only what is specified here.

---

## 1. Deployment topology (what talks to what)

```
Browser ──► Frontend server (BFF: Next.js route handlers / Express)  ──►  FastAPI gateway on Modal (CPU)
                     holds the API key                                    │
                                                                          ├──► vLLM worker on Modal (GPU, advisory only)
                                                                          └──► Decision ledger (database)
```

- **The frontend calls ONLY the FastAPI gateway.** It never calls the vLLM/Modal GPU worker and never
  connects to the database (Postgres or otherwise). The gateway does both on the server side.
- **Base URL** comes from an env var, never hardcoded:
  - Deployed: `https://<modal-workspace>--aegis-underwrite-web-endpoint.modal.run`
    (printed by `modal deploy src/serving/vllm_engine.py`, which deploys the gateway and the GPU worker together).
  - Local: `http://localhost:8000` (`uvicorn src.api.main:app --port 8000`).
- **Keep the API key on the server.** The backend authenticates with a static `X-API-Key` header.
  Anything shipped to the browser is public, so put the key in a server-only env var
  (e.g. `AEGIS_API_KEY`, NOT `NEXT_PUBLIC_*`) and proxy requests through server-side route handlers
  that add the header. The browser talks to your BFF; the BFF talks to the gateway.
- **CORS**: if you ever call the gateway straight from the browser, the backend only allows origins listed in its
  `ALLOWED_ORIGINS` env var (default `["http://localhost:3000"]`), methods `GET, POST, OPTIONS`, and
  request headers `X-API-Key, Content-Type, X-Request-ID`. It exposes the `X-Request-ID` response header.
  With a BFF, CORS does not apply.

### Frontend env vars

| Variable | Where | Example |
|---|---|---|
| `AEGIS_API_URL` | server only | `https://<workspace>--aegis-underwrite-web-endpoint.modal.run` |
| `AEGIS_API_KEY` | server only | the underwriter key, or one key per logged-in user's role |

---

## 2. Authentication & roles

Header on every request except `/health` and `/ready`:

```
X-API-Key: <key>
```

The backend maps each key to one identity:

| Key (backend env var) | `user_id` | `role` |
|---|---|---|
| `MASTER_API_KEY` | `system-admin` | `ADMIN` |
| `UNDERWRITER_API_KEY` | `underwriter-svc` | `UNDERWRITER` |
| `AUDITOR_API_KEY` | `compliance-auditor` | `AUDITOR` |

Permissions:

| Endpoint | ADMIN | UNDERWRITER | AUDITOR |
|---|---|---|---|
| `GET /auth/me` | ✅ | ✅ | ✅ |
| `POST /underwrite`, `POST /underwrite/document` | ✅ | ✅ | ❌ 403 |
| `GET /decisions`, `GET /decisions/{id}` | ✅ | ✅ | ✅ |

On load, call `GET /auth/me` and use `role` to show or hide the "New application" UI. Hide it for AUDITOR.
The backend still enforces the rule, so treat a 403 as possible anyway.

There are no user accounts, sessions, cookies or JWTs on the backend. If your app has its own login,
map each logged-in user to one of the three keys **on your server**.

---

## 3. Endpoints

### `GET /health` — public
`200 {"status": "ok", "environment": "development" | "test" | "staging" | "production"}`

### `GET /ready` — public
`200 {"status": "ready", "llm_review": boolean}` or `503 {"status": "unavailable"}`.
Use this for a status badge. It does **not** wake the GPU.

### `GET /auth/me`
`200 {"user_id": string, "role": "ADMIN" | "UNDERWRITER" | "AUDITOR"}`

### `POST /underwrite` — JSON application
- `Content-Type: application/json`, body = `UnderwriteRequest` (section 4).
- `200` → `DecisionRecord` (section 5).

### `POST /underwrite/document` — application + PDF
- `multipart/form-data` with exactly two parts:
  - `application`: **a string** containing the `UnderwriteRequest` JSON (`JSON.stringify(payload)`).
  - `file`: the PDF (`File` / `Blob`, filename preserved).
- The file must start with `%PDF-` (otherwise `415`) and be ≤ 10 MB (backend `MAX_UPLOAD_MB`; otherwise `413`).
  Validate both client-side before uploading.
- Do **not** set `Content-Type` manually. Let `fetch`/`FormData` set the multipart boundary.
- `200` → `DecisionRecord` with `source_document` = the filename.
- Note: the numbers (income, debt, scores) still come from the JSON. The PDF text is only given to the
  LLM reviewer as context. Label the upload "Supporting document", not "Auto-fill from PDF".

```ts
const form = new FormData();
form.append("application", JSON.stringify(payload));
form.append("file", pdfFile, pdfFile.name);
await fetch(`${AEGIS_API_URL}/underwrite/document`, {
  method: "POST",
  headers: { "X-API-Key": AEGIS_API_KEY },
  body: form,
});
```

### `GET /decisions` — ledger, newest first
Query params (all optional):

| Param | Type | Rules |
|---|---|---|
| `limit` | int | 1–200, default 50 |
| `offset` | int | ≥ 0, default 0 |
| `application_id` | string | ≤ 64 chars, exact match |
| `decision` | `UnderwritingDecision` | one enum value |

`200` → `DecisionPage` `{ items: DecisionRecord[], total: number, limit: number, offset: number }`.
Paginate with `offset += limit` and stop when `offset >= total`.

### `GET /decisions/{decision_id}`
`200` → `DecisionRecord`, `404 {"detail": "Decision not found."}`.

Docs: `/docs` and `/openapi.json` exist outside production only. You may generate TS types from
`/openapi.json` in dev, but the types below are authoritative.

---

## 4. Request contract — `UnderwriteRequest`

```ts
type EntityType = "INDIVIDUAL" | "LLC" | "CORP" | "TRUST";

interface UnderwriteRequest {
  applicant_id: string;                 // REQUIRED. /^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}$/
  entity_type?: EntityType;             // default "INDIVIDUAL"
  requested_loan_amount: number;        // REQUIRED, > 0

  stated_monthly_income: number;        // REQUIRED, >= 0  (what the applicant claims)
  verified_monthly_income: number;      // REQUIRED, >= 0  (from statements / verification)
  total_monthly_debt: number;           // REQUIRED, >= 0  (stated)
  detected_monthly_liabilities?: number | null; // >= 0, debts found in documents; default = stated debt
  liquid_reserves: number;              // REQUIRED, >= 0  (stated liquid assets)
  verified_liquid_reserves?: number | null;     // >= 0; default = stated
  stated_collateral_value?: number | null;      // >= 0
  verified_collateral_value?: number | null;    // >= 0

  // Business entities (LLC / CORP / TRUST). Without these the case goes to MANUAL_REVIEW (rule R3).
  annual_operating_income?: number | null;      // may be negative (losses)
  annual_debt_service?: number | null;          // >= 0

  kyc_confidence_score: number;         // REQUIRED, 0–1 (1 = perfect identity match)
  document_tampering_score: number;     // REQUIRED, 0–1 (probability documents were altered)
  synthetic_voice_probability?: number | null;  // 0–1, only if a voice check was done
  pep_or_sanctions_hit?: boolean;       // default false
  ubo_verified?: boolean;               // default true

  anomaly_flags?: string[];             // max 25 items, each <= 200 chars
}
```

Form guidance:
- Show the corporate fields only when `entity_type !== "INDIVIDUAL"`.
- Enter scores as 0–1 numbers. If you show percentages, divide by 100 before sending.
- Send `null` or omit optional fields. Don't send `""` or `NaN`. Send money as plain numbers with no currency formatting.
- Mirror the bounds above in client-side validation. The server returns `422` for anything outside them.

---

## 5. Response contract — `DecisionRecord`

```ts
type UnderwritingDecision =
  | "APPROVE" | "CONDITIONAL_APPROVAL" | "MANUAL_REVIEW" | "REJECT_CREDIT" | "REJECT_FRAUD";

type Ratio = number | "Infinity" | null; // "Infinity" when the denominator is 0 (e.g. zero debt)

interface AuditTrailEntry { step_name: string; agent_role: string; status: string; details: string; }

interface UnderwritingMemo {
  application_id: string;
  decision: UnderwritingDecision;     // the FINAL decision — display this
  calculated_dti: Ratio;              // debt-to-income, fraction (0.30 = 30%)
  calculated_dscr: Ratio;             // debt service coverage, multiple (1.25x); business only
  calculated_ltv: Ratio;              // loan-to-value, fraction; only with collateral
  liquidity_runway_months: number | "Infinity";
  overall_fraud_probability: number;  // 0–1
  approved_loan_amount: number;       // 0 for rejections / manual review
  breached_policies: string[];
  risk_factors: string[];
  required_covenants: string[];       // conditions attached to CONDITIONAL_APPROVAL
  audit_trail: AuditTrailEntry[];     // ordered steps, show as a timeline
}

type LLMAdvisoryStatus = "COMPLETED" | "DISABLED" | "FAILED";
interface LLMAdvisory {
  status: LLMAdvisoryStatus;
  suggested_decision: UnderwritingDecision | null; // the LLM's opinion (non-binding)
  risk_factors: string[];
  escalated: boolean;                 // true = LLM pushed the case to MANUAL_REVIEW
  detail: string | null;              // e.g. why it failed
}

interface DecisionRecord {
  decision_id: string;                // use as the route key: /decisions/:decision_id
  request_id: string | null;          // show it in error/support views
  decided_at: string;                 // ISO-8601 datetime (UTC)
  decided_by: string;                 // user_id
  decided_by_role: string;            // "ADMIN" | "UNDERWRITER"
  decision_rule: string;              // see table below
  decision_reasons: string[];         // plain-language reasons; show prominently
  memo: UnderwritingMemo;
  llm_advisory: LLMAdvisory;
  source_document: string | null;     // PDF filename if uploaded
}

interface DecisionPage { items: DecisionRecord[]; total: number; limit: number; offset: number; }
```

### Ratio display rules
- **Parse `"Infinity"` explicitly.** It is a string, not a number. Show it as "∞" or "No debt",
  and never call `.toFixed()` on it.
- `null` means not applicable. Show "—".
- DTI and LTV are fractions: show `(x * 100).toFixed(1) + "%"`. DSCR is a multiple: show `x.toFixed(2) + "×"`.
  Runway is in months.

### How the decision is made (explain it in the UI)

A deterministic rules engine makes the **binding** decision. The first rule that matches wins:

| `decision_rule` | Decision | Meaning |
|---|---|---|
| `R1_SANCTIONS_HIT` | REJECT_FRAUD | PEP / sanctions match |
| `R2_FRAUD_PROBABILITY` | REJECT_FRAUD | Fraud probability above 0.15 |
| `R3_INCOMPLETE_CORPORATE_FINANCIALS` | MANUAL_REVIEW | Business entity without operating income / debt service |
| `R4_UBO_UNVERIFIED` | MANUAL_REVIEW | Beneficial owners not verified |
| `R5_MULTIPLE_BREACHES_OR_INCOME_SHORTFALL` | REJECT_CREDIT | 2+ policy breaches, or verified income < 75% of stated |
| `R6_SINGLE_BREACH_OR_RISK_FACTORS` | CONDITIONAL_APPROVAL | One breach or risk factors, so covenants are attached |
| `R7_ALL_POLICIES_PASSED` | APPROVE | Clean |
| `G1_LLM_ADVISORY_ESCALATION` | MANUAL_REVIEW | The LLM reviewer flagged an APPROVE/CONDITIONAL case for a human |

Policy thresholds (for labels and tooltips, server-configurable): DTI ≤ 43%, DSCR ≥ 1.25×,
LTV ≤ 80%, liquidity runway ≥ 6 months, fraud probability ≤ 15%.

The LLM (Qwen 2.5 + LoRA, served by vLLM on a Modal GPU) is **advisory only**. It can escalate to
MANUAL_REVIEW but can never approve, relax or reject. In the UI:
- Always show `memo.decision` as the decision. Show `llm_advisory.suggested_decision` separately,
  labelled "AI reviewer opinion".
- `status: "FAILED"` or `"DISABLED"` is **not an error**. The decision is still valid. Show a muted
  "AI review unavailable" note.

Suggested decision colours: APPROVE green, CONDITIONAL_APPROVAL amber, MANUAL_REVIEW blue,
REJECT_CREDIT red, REJECT_FRAUD dark red.

---

## 6. Latency, timeouts and retries

- With LLM review on, the first request after the service has been idle wakes a GPU (cold start).
  It can take **up to ~5 minutes**: the backend waits up to 300 s for the LLM, then decides without it.
  Warm requests take seconds.
- Set the client/BFF request timeout to **≥ 330 s** for both `POST /underwrite*` endpoints. On
  Vercel or similar, raise the serverless function max duration too, or the proxy will cut the request off first.
- Show an in-progress state ("Running underwriting checks… the AI review can take a few minutes on first use").
  Disable the submit button while a request is in flight.
- **Don't retry POSTs automatically.** Every successful POST creates a new ledger record, so retrying creates duplicates.
  Retry only on `429` (after `Retry-After`) or network errors, and only after the user confirms.
- `GET` endpoints are fast and safe to retry.

---

## 7. Errors

Every response includes an `X-Request-ID` header. You may send your own `X-Request-ID`
(`/^[A-Za-z0-9._-]{1,64}$/`) to correlate frontend and backend logs. Show the ID in error toasts.

| Status | When | Body | UI handling |
|---|---|---|---|
| 401 | Missing or wrong API key | `{"detail": "Not authenticated"}` / `{"detail": "Invalid API Key"}` | Config/auth error page |
| 403 | Role not allowed | `{"detail": "Role 'AUDITOR' is not authorized to access this resource."}` | Hide the action, show the message |
| 404 | Unknown decision | `{"detail": "Decision not found."}` | Not-found view |
| 413 | PDF too large | `{"detail": "File exceeds 10.0 MB."}` | Inline file error |
| 415 | Not a PDF | `{"detail": "Only PDF documents are accepted."}` | Inline file error |
| 422 | Validation failed | `{"detail": [{ "type", "loc", "msg" }, ...]}` | Map to form fields (below) |
| 429 | Rate limit (30 underwriting calls/min per key) | `{"detail": ...}` + `Retry-After` header (seconds) | Countdown, then re-enable |
| 500 | Server bug | `{"detail": "Internal server error", "request_id": "..."}` | Generic error + request id |
| 503 | `/ready` only | `{"status": "unavailable"}` | Status badge red |

Mapping 422 errors to fields: on `POST /underwrite`, `loc` looks like `["body", "requested_loan_amount"]`.
On `POST /underwrite/document`, it looks like `["requested_loan_amount"]`. Use the **last** element of `loc` as the field name.

---

## 8. Screens to build

1. **Status bar**: `/ready` badge, environment from `/health`, current role from `/auth/me`.
2. **New application** (ADMIN/UNDERWRITER): the form from section 4, with an optional PDF drop zone. Submit to
   `/underwrite` (no file) or `/underwrite/document` (with file). Validate client-side.
3. **Decision result** (shared with the detail view):
   - A decision banner with `decision_rule`.
   - A `decision_reasons` list.
   - An approved amount vs requested amount.
   - Ratio cards (DTI / DSCR / LTV / runway / fraud probability) against the thresholds.
   - Breached policies, risk factors and covenants.
   - An AI-reviewer panel (`llm_advisory`).
   - An audit-trail timeline.
   - A footer with `decision_id`, `decided_at` (local time), `decided_by` and `source_document`.
4. **Decision history** (all roles): a table of `decided_at`, `memo.application_id`, `memo.decision`,
   `decision_rule`, `memo.approved_loan_amount` and `decided_by`. Filters for `application_id` and `decision`;
   server-side pagination. Clicking a row opens `/decisions/:decision_id`.

---

## 9. Backend facts you must not assume otherwise

- No update or delete endpoints exist. Decisions are immutable.
- No streaming or websockets. Every POST returns one JSON response.
- No PDF download endpoint. Only the filename is stored.
- No numeric "credit score" field. Explainability comes from `decision_rule`, `decision_reasons`,
  the ratios and the audit trail.
- Monetary values are plain numbers with no currency field. Pick one display currency in the frontend.
