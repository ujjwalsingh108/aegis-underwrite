"""Server-rendered reviewer console page."""

import secrets

from fastapi.responses import HTMLResponse

_CONSOLE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Aegis Reviewer Console</title>
<style nonce="__CSP_NONCE__">
body{font:15px system-ui,sans-serif;margin:0;background:#f4f6fa;color:#172033}
header{background:#14233b;color:white;padding:16px 24px;display:flex;justify-content:space-between}
main{max-width:1180px;margin:20px auto;padding:0 16px}
section,article{background:white;border:1px solid #dce2ec;border-radius:8px;padding:16px;margin:12px 0}
input,textarea,button,select{font:inherit;padding:8px;margin:4px 2px}
input,textarea{border:1px solid #9ca9bb;border-radius:4px;max-width:100%}
button{cursor:pointer;border:0;border-radius:4px;background:#1f5ea8;color:white}
button.secondary{background:#45546b}button.danger{background:#9e3434}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}.hidden{display:none}
.banner{padding:10px;background:#fff2cf;border-left:4px solid #c08000;white-space:pre-wrap}
.items article{display:flex;gap:12px;align-items:center;justify-content:space-between}
iframe{width:100%;height:420px;border:1px solid #ccd3df}
pre{white-space:pre-wrap;overflow:auto;background:#f5f7fb;padding:10px;max-height:420px}
label{display:block;font-weight:600;margin-top:8px}
</style>
</head>
<body>
<header><strong>Aegis Reviewer Console</strong><span id="identity">Signed out</span></header>
<main>
<div id="banner" class="banner">Sign in with your operator Bearer token. The console stores it only in the server-side BFF session.</div>
<section id="login">
<label for="operator-token">Operator token</label>
<input id="operator-token" type="password" autocomplete="off" size="64">
<button id="login-button">Sign in</button>
</section>
<div id="workbench" class="hidden">
<section><button id="logout" class="secondary">Sign out</button> <button id="refresh-queue">Refresh review queue</button></section>
<section>
<h2>Case workbench</h2>
<label for="applicant-id">Applicant ID</label>
<input id="applicant-id" value="APP-REVIEW-001">
<button id="create-case">Create case</button>
<label for="case-id">Case ID</label>
<input id="case-id" size="42">
<label for="upload">Upload document (PDF, PNG or JPEG)</label>
<input id="upload" type="file" accept=".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg">
<button id="upload-document">Upload</button>
<pre id="document-summary">No document loaded.</pre>
<div class="grid">
<article><h3>Original document</h3><iframe id="original" title="Original source document"></iframe></article>
<article><h3>Extraction, tables and corrections</h3><pre id="evidence">No evidence loaded.</pre></article>
</div>
<label>Correction field path</label><input id="field-path" placeholder="monthly_net_salary">
<label>Target page</label><input id="page-number" type="number" min="1" value="1">
<label>Original value (optional)</label><input id="original-value">
<label>Corrected value</label><input id="corrected-value">
<label>Correction rationale</label><input id="correction-reason" size="64">
<button id="correct">Append correction (fresh MFA required)</button>
<label for="confirm-json">Confirmed INR snapshot JSON</label>
<textarea id="confirm-json" rows="8" cols="100" placeholder='{"currency":"INR","application":{...},"income_evidence":{...}}'></textarea>
<button id="confirm">Confirm snapshot</button>
<div>
<button data-check="kyc">Run KYC</button>
<button data-check="sanctions-pep">Run sanctions/PEP</button>
<button data-check="fraud">Run fraud check</button>
<button id="evaluate" class="danger">Evaluate (fail-closed)</button>
</div>
<label for="evaluation-id">Evaluation ID</label>
<input id="evaluation-id" readonly size="42">
<label for="finalization-disposition">Final disposition</label>
<select id="finalization-disposition">
<option value="APPROVE">Approve</option>
<option value="CONDITIONAL_APPROVAL">Conditional approval</option>
<option value="REJECT">Reject</option>
<option value="FRAUD_REJECT">Fraud reject</option>
</select>
<label for="reviewer-notes">Reviewer notes</label>
<textarea id="reviewer-notes" rows="3" cols="80"></textarea>
<label for="finalization-conditions">Conditions (one per line)</label>
<textarea id="finalization-conditions" rows="3" cols="80"></textarea>
<button id="finalize" class="danger">Finalize reviewed evaluation</button>
<pre id="final-decision">No finalized decision.</pre>
</section>
<section><h2>Prioritized review queue</h2><div id="queue" class="items"></div></section>
</div>
</main>
<script nonce="__CSP_NONCE__">
(() => {
  let csrf = "";
  let finalizationKey = "";
  const $ = (id) => document.getElementById(id);
  const banner = (message) => { $("banner").textContent = message; };
  const caseId = () => $("case-id").value.trim();
  const call = async (path, method="GET", body=null, extraHeaders={}) => {
    const headers = {};
    Object.assign(headers, extraHeaders);
    const options = {method, credentials:"same-origin", headers};
    if (method !== "GET") headers["X-CSRF-Token"] = csrf;
    if (body instanceof FormData) options.body = body;
    else if (body !== null) { headers["Content-Type"]="application/json"; options.body=JSON.stringify(body); }
    const response = await fetch(path, options);
    const type = response.headers.get("content-type") || "";
    const value = type.includes("application/json") ? await response.json() : await response.text();
    if (!response.ok) throw new Error("HTTP " + response.status + ": " + JSON.stringify(value));
    return value;
  };
  const action = async (fn) => { try { await fn(); } catch (error) { banner(String(error)); } };
  const setSession = (session) => {
    csrf = session.csrf_token;
    $("identity").textContent = session.display_name + " · " + session.role;
    $("login").classList.add("hidden");
    $("workbench").classList.remove("hidden");
  };
  $("login-button").onclick = () => action(async () => {
    const token = $("operator-token").value.trim();
    $("operator-token").value = "";
    const response = await fetch("/bff/session/login", {
      method:"POST", credentials:"same-origin",
      headers:{"Authorization":"Bearer " + token}
    });
    const value = await response.json();
    if (!response.ok) throw new Error("HTTP " + response.status + ": " + JSON.stringify(value));
    setSession(value);
    banner("Authenticated BFF session established. Browser cookie is HttpOnly; upstream token is not returned.");
    await loadQueue();
  });
  $("logout").onclick = () => action(async () => {
    await call("/bff/session/logout", "POST", {});
    csrf = ""; $("workbench").classList.add("hidden"); $("login").classList.remove("hidden");
    $("identity").textContent = "Signed out"; banner("Signed out.");
  });
  $("create-case").onclick = () => action(async () => {
    const value = await call("/bff/api/cases", "POST", {applicant_id:$("applicant-id").value.trim()});
    $("case-id").value = value.case_id; finalizationKey = "";
    $("evaluation-id").value = "";
    $("final-decision").textContent = "No finalized decision.";
    banner("Case created: " + value.case_id);
  });
  $("upload-document").onclick = () => action(async () => {
    if (!caseId() || !$("upload").files.length) throw new Error("Select a case and document first.");
    const form = new FormData(); form.append("file", $("upload").files[0]);
    const result = await call("/bff/api/cases/" + encodeURIComponent(caseId()) + "/documents", "POST", form);
    $("document-summary").textContent = JSON.stringify(result, null, 2);
    await loadEvidence(result.document_id);
    banner("Upload complete. Evidence read confirms the document passed clean/checksum gates.");
  });
  async function loadEvidence(id) {
    const value = await call("/bff/api/cases/" + encodeURIComponent(caseId()) + "/documents/" + encodeURIComponent(id) + "/evidence");
    $("evidence").textContent = JSON.stringify(value, null, 2);
    $("document-summary").textContent = "Scan status: " + value.scan_status + "\nSHA-256: " + value.document_sha256;
    $("original").src = "/bff/api/cases/" + encodeURIComponent(caseId()) + "/documents/" + encodeURIComponent(id) + "/content?inline=true";
  }
  $("correct").onclick = () => action(async () => {
    const evidence = JSON.parse($("evidence").textContent);
    const documentId = evidence.document_id;
    const body = {
      field_path:$("field-path").value.trim(),
      target_page_number:Number($("page-number").value),
      original_value:$("original-value").value || null,
      corrected_value:$("corrected-value").value,
      correction_reason:$("correction-reason").value.trim()
    };
    const value = await call("/bff/api/cases/" + encodeURIComponent(caseId()) + "/documents/" + encodeURIComponent(documentId) + "/corrections", "POST", body);
    await loadEvidence(documentId); banner("Correction appended: " + value.correction_id);
  });
  $("confirm").onclick = () => action(async () => {
    const value = await call("/bff/api/cases/" + encodeURIComponent(caseId()) + "/confirm", "POST", JSON.parse($("confirm-json").value));
    const badges = value.evidence_reconciliation.map((entry) => entry.reconciliation_status + " · " + entry.document_id + " · page " + entry.page_number).join("\n");
    banner("Snapshot confirmed. Evidence reconciliation:\n" + (badges || "No cited document references."));
  });
  document.querySelectorAll("[data-check]").forEach((button) => button.onclick = () => action(async () => {
    const type = button.dataset.check;
    const suffix = type === "sanctions-pep" ? "sanctions-pep" : type;
    const value = await call("/bff/api/cases/" + encodeURIComponent(caseId()) + "/verifications/" + suffix, "POST", {idempotency_key:crypto.randomUUID()});
    banner(type + " result: " + JSON.stringify(value)); await loadQueue();
  }));
  $("evaluate").onclick = () => action(async () => {
    const evaluation = await call("/bff/api/cases/" + encodeURIComponent(caseId()) + "/evaluate", "POST", {});
    $("evaluation-id").value = evaluation.evaluation_id;
    finalizationKey = "";
    banner("Evaluation ready for human review: " + evaluation.evaluation_id);
  });
  ["finalization-disposition", "reviewer-notes", "finalization-conditions"].forEach((id) => {
    $(id).addEventListener("input", () => { finalizationKey = ""; });
    $(id).addEventListener("change", () => { finalizationKey = ""; });
  });
  $("finalize").onclick = () => action(async () => {
    if (!caseId()) throw new Error("Select a case before finalizing.");
    if (!$("evaluation-id").value) throw new Error("Evaluate the confirmed case first.");
    if (!$("reviewer-notes").value.trim()) throw new Error("Reviewer notes are required.");
    if (!finalizationKey) finalizationKey = crypto.randomUUID();
    const body = {
      evaluation_id:$("evaluation-id").value,
      disposition:$("finalization-disposition").value,
      reviewer_notes:$("reviewer-notes").value.trim(),
      conditions:$("finalization-conditions").value.split(/\r?\n/).map((value) => value.trim()).filter(Boolean)
    };
    const record = await call(
      "/bff/api/cases/" + encodeURIComponent(caseId()) + "/finalize",
      "POST",
      body,
      {"Idempotency-Key":finalizationKey}
    );
    $("final-decision").textContent = JSON.stringify(record, null, 2);
    banner("Finalized decision " + record.decision_id + " · " + body.disposition);
  });
  async function loadQueue() {
    const items = await call("/bff/api/review-queue?limit=100");
    const target = $("queue"); target.replaceChildren();
    for (const item of items) {
      const card = document.createElement("article");
      const details = document.createElement("span");
      const overdue = new Date(item.sla_due_at) < new Date();
      details.textContent = item.status + " · " + item.priority + " · " + item.item_type + " · " + item.case_id + " · SLA " + (overdue ? "OVERDUE " : "") + item.sla_due_at + " · " + item.reason_codes.join(", ");
      const claim = document.createElement("button"); claim.textContent = "Claim";
      claim.onclick = () => action(async () => { await call("/bff/api/review-queue/" + encodeURIComponent(item.review_item_id) + "/claim", "POST", {}); await loadQueue(); });
      const resolve = document.createElement("button"); resolve.textContent = "Resolve";
      resolve.onclick = () => action(async () => {
        const notes = window.prompt("Resolution notes (MFA required):");
        if (!notes) return;
        await call("/bff/api/review-queue/" + encodeURIComponent(item.review_item_id) + "/resolve", "POST", {resolution_disposition:"CORRECTED_AND_RESUBMITTED", resolution_notes:notes});
        await loadQueue();
      });
      card.append(details, claim, resolve); target.append(card);
    }
    if (!items.length) target.textContent = "No open review items.";
  }
  $("refresh-queue").onclick = () => action(loadQueue);
  call("/bff/session").then(setSession).then(loadQueue).catch(() => {});
})();
</script>
</body>
</html>"""


def reviewer_console_page() -> HTMLResponse:
    nonce = secrets.token_urlsafe(18)
    return HTMLResponse(
        _CONSOLE_HTML.replace("__CSP_NONCE__", nonce),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'self'; connect-src 'self'; frame-src 'self'; img-src 'self' data:; "
                f"style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'"
            ),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )
