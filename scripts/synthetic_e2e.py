"""Synthetic-only end-to-end checks for an isolated Aegis staging deployment."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

ROLE_NAMES = ("UNDERWRITER", "SENIOR_UNDERWRITER", "AUDITOR", "ADMIN")
SYNTHETIC_ID_RE = re.compile(r"^SYNTH-E2E-[A-Z0-9-]{4,48}$")
SYNTHETIC_PAN_RE = re.compile(r"^ZZZ[PC]X[0-9]{4}Z$")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b", re.IGNORECASE)
EMAIL_RE = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")
JWT_RE = re.compile(r"\b[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
SECRET_OR_URL_RE = re.compile(
    r"(?i)(?:postgres(?:ql)?://|https?://|authorization:\s*bearer|"
    r"(?:api[_-]?key|password|secret|access[_-]?key)\s*[:=])"
)
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


class SyntheticE2EError(RuntimeError):
    """A synthetic staging workflow violated an expected API contract."""


@dataclass(frozen=True)
class SyntheticCase:
    entity_kind: str
    applicant_id: str
    application: Mapping[str, Any]
    correction: Mapping[str, Any]
    confirm_request: Mapping[str, Any]
    pdf_bytes: bytes
    ownership_graph: Mapping[str, Any] | None = None
    finalization_disposition: str = "APPROVE"
    sensitive_markers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.entity_kind not in {"INDIVIDUAL", "CORPORATE"}:
            raise ValueError("Synthetic case entity_kind must be INDIVIDUAL or CORPORATE.")
        if not SYNTHETIC_ID_RE.fullmatch(self.applicant_id):
            raise ValueError("Applicant IDs must use the SYNTH-E2E synthetic namespace.")
        pan = self.application.get("pan")
        if not isinstance(pan, str) or not SYNTHETIC_PAN_RE.fullmatch(pan):
            raise ValueError("Case fixtures must use the reserved synthetic PAN format.")
        if self.application.get("applicant_id") != self.applicant_id:
            raise ValueError("Application applicant_id must match the synthetic case ID.")
        for field_name in ("applicant_name", "registered_entity_name"):
            name = self.application.get(field_name)
            if name is not None and (
                not isinstance(name, str) or not name.startswith("Synthetic ")
            ):
                raise ValueError("Fixture names must be fictional and start with 'Synthetic '.")
        for value in self.application.values():
            if isinstance(value, str) and EMAIL_RE.search(value) and not value.endswith("@example.test"):
                raise ValueError("Fixture emails must use the reserved example.test domain.")
        if not self.pdf_bytes.startswith(b"%PDF-"):
            raise ValueError("Synthetic evidence must be PDF bytes.")
        if self.entity_kind == "CORPORATE" and not self.ownership_graph:
            raise ValueError("Corporate fixtures require a synthetic ownership graph.")
        for node in (self.ownership_graph or {}).get("nodes", []):
            if not str(node.get("full_name", "")).startswith("Synthetic "):
                raise ValueError("Ownership graph names must be synthetic.")
            if node.get("pan") is not None and not SYNTHETIC_PAN_RE.fullmatch(str(node["pan"])):
                raise ValueError("Ownership graph PANs must use the reserved synthetic format.")


@dataclass(frozen=True)
class CaseRunResult:
    case_id: str
    document_id: str
    evaluation_id: str
    decision_id: str
    outbox_event_id: str


@dataclass(frozen=True)
class LockedCaseDrill:
    case_id: str
    result_id: str
    decision: str


@dataclass(frozen=True)
class SyntheticFailureDrills:
    infected_case: Mapping[str, Any]
    locked_cases: tuple[LockedCaseDrill, ...]
    tampered_case_id: str
    tampered_finalization: Mapping[str, Any]
    dead_letter_event_id: str
    induce_outbox_sink_failure: Callable[[], Awaitable[bool]]
    dispatch_once: Callable[[], Awaitable[None]]
    tamper_document: Callable[[], Awaitable[bool]]
    reconcile_retention: Callable[[], Awaitable[Mapping[str, Any]]]
    audit_probe: Callable[[str], Awaitable[Mapping[str, bool]]] | None = None
    dispatch_timeout_seconds: float = 10.0


CleanupCallback = Callable[
    [Sequence[str], Sequence[str], Sequence[CaseRunResult]], Awaitable[None]
]


def _replace_markers(value: Any, replacements: Mapping[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _replace_markers(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_markers(item, replacements) for item in value]
    if isinstance(value, str):
        return replacements.get(value, value)
    return value


def _response_json(response: httpx.Response, method: str, path: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise SyntheticE2EError(
            f"{method} {path} returned non-JSON HTTP {response.status_code}."
        ) from exc


class SyntheticE2ERunner:
    """Runs synthetic case journeys against an injected ASGI app or staging URL.

    The runner never reads .env files. A live run must provide role-specific bearer tokens
    explicitly and a cleanup callback; tests use an ASGI app and an in-memory cleanup hook.
    """

    def __init__(
        self,
        *,
        tokens: Mapping[str, str],
        app: Any | None = None,
        base_url: str | None = None,
        cleanup: CleanupCallback | None = None,
        audit_probe: Callable[[str], Awaitable[Mapping[str, bool]]] | None = None,
        dispatch_outbox: Callable[[], Awaitable[None]] | None = None,
        timeout_seconds: float = 15.0,
        outbox_dispatch_wait_seconds: float = 180.0,
    ) -> None:
        if (app is None) == (base_url is None):
            raise ValueError("Provide exactly one of app or base_url.")
        if set(tokens) != set(ROLE_NAMES) or any(not token for token in tokens.values()):
            raise ValueError(f"Provide one explicit bearer token for each role: {ROLE_NAMES}.")
        if base_url is not None:
            parsed = urlparse(base_url)
            if parsed.scheme != "https" or not parsed.hostname:
                raise ValueError("A staging base URL must use HTTPS.")
        if timeout_seconds <= 0 or timeout_seconds > 60:
            raise ValueError("HTTP timeout must be between 0 and 60 seconds.")
        if outbox_dispatch_wait_seconds < 0 or outbox_dispatch_wait_seconds > 300:
            raise ValueError("Outbox dispatch wait must be between 0 and 300 seconds.")
        self.tokens = dict(tokens)
        self.cleanup = cleanup
        self.audit_probe = audit_probe
        self.dispatch_outbox = dispatch_outbox
        self.outbox_dispatch_wait_seconds = outbox_dispatch_wait_seconds
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app) if app is not None else None,
            base_url=base_url or "http://synthetic-asgi",
            timeout=timeout_seconds,
            follow_redirects=False,
        )
        self._results: list[CaseRunResult] = []
        self._created_case_ids: list[str] = []
        self._created_document_ids: list[str] = []
        self._case_sensitive_markers: set[str] = set(tokens.values())

    async def __aenter__(self) -> SyntheticE2ERunner:
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        role: str,
        *,
        expected: int | Sequence[int] = 200,
        **kwargs: Any,
    ) -> httpx.Response:
        response = await self._client.request(
            method,
            path,
            headers={
                **kwargs.pop("headers", {}),
                "Authorization": f"Bearer {self.tokens[role]}",
                "X-Correlation-ID": "e2e-" + uuid.uuid4().hex.translate(
                    str.maketrans("0123456789", "abcdefghij")
                ),
            },
            **kwargs,
        )
        allowed = {expected} if isinstance(expected, int) else set(expected)
        if response.status_code not in allowed:
            raise SyntheticE2EError(
                f"{method} {path} returned HTTP {response.status_code}; expected {sorted(allowed)}."
            )
        return response

    async def verify_identities(self) -> None:
        user_ids: set[str] = set()
        for role in ROLE_NAMES:
            response = await self._request("GET", "/auth/me", role)
            identity = _response_json(response, "GET", "/auth/me")
            if (
                identity.get("role") != role
                or not identity.get("mfa_verified")
                or not isinstance(identity.get("user_id"), str)
                or not identity["user_id"].startswith("synthetic-e2e-")
                or not isinstance(identity.get("email"), str)
                or not identity["email"].endswith("@example.test")
            ):
                raise SyntheticE2EError(f"The {role} token is not a fresh synthetic identity.")
            if identity["user_id"] in user_ids:
                raise SyntheticE2EError("Synthetic workflow roles must use distinct identities.")
            user_ids.add(identity["user_id"])
            self._case_sensitive_markers.add(identity["email"])
            self._case_sensitive_markers.add(identity["user_id"])

    async def verify_readiness(self) -> Mapping[str, Any]:
        health = await self._client.get("/health")
        health_report = _response_json(health, "GET", "/health")
        if health.status_code != 200 or health_report.get("status") != "alive":
            raise SyntheticE2EError("Staging liveness probe did not return alive.")
        self._assert_telemetry_safe(health.text)
        response = await self._request("GET", "/ready", "AUDITOR")
        report = _response_json(response, "GET", "/ready")
        capabilities = report.get("workflow_capabilities", {})
        if response.status_code != 200 or report.get("status") != "ready":
            raise SyntheticE2EError("Staging readiness is not fully ready for synthetic E2E.")
        if not all(capabilities.get(key) is True for key in (
            "can_upload_documents", "can_evaluate_cases", "can_finalize_cases"
        )):
            raise SyntheticE2EError("Staging readiness does not enable all workflow capabilities.")
        self._assert_telemetry_safe(json.dumps(report, sort_keys=True))
        return report

    async def run_case(self, fixture: SyntheticCase) -> CaseRunResult:
        self._require_cleanup()
        self._case_sensitive_markers.update(fixture.sensitive_markers)
        self._collect_sensitive_markers(fixture.application)
        self._collect_sensitive_markers(fixture.ownership_graph or {})

        created = _response_json(
            await self._request(
                "POST", "/cases", "UNDERWRITER",
                json={"applicant_id": fixture.applicant_id},
            ),
            "POST",
            "/cases",
        )
        case_id = str(created["case_id"])
        self._results_case_id(case_id)
        self._created_case_ids.append(case_id)
        self._case_sensitive_markers.add(case_id)

        upload = await self._request(
            "POST",
            f"/cases/{case_id}/documents",
            "UNDERWRITER",
            files={"file": ("synthetic-statement.pdf", fixture.pdf_bytes, "application/pdf")},
        )
        document = _response_json(upload, "POST", f"/cases/{case_id}/documents")
        document_id = str(document["document_id"])
        self._results_document_id(document_id)
        self._created_document_ids.append(document_id)
        self._case_sensitive_markers.add(document_id)
        evidence = _response_json(
            await self._request(
                "GET",
                f"/cases/{case_id}/documents/{document_id}/evidence",
                "SENIOR_UNDERWRITER",
            ),
            "GET",
            "document evidence",
        )
        if (
            evidence.get("scan_status") != "CLEAN"
            or not evidence.get("tables")
            or not evidence.get("extracted_text_pages")
        ):
            raise SyntheticE2EError("Clean scan or structured synthetic evidence extraction failed.")
        stored_bytes = await self._request(
            "GET", f"/cases/{case_id}/documents/{document_id}/content", "AUDITOR"
        )
        if hashlib.sha256(stored_bytes.content).hexdigest() != evidence.get("document_sha256"):
            raise SyntheticE2EError("Verified document bytes do not match the stored SHA-256.")

        correction_body = _replace_markers(
            dict(fixture.correction),
            {"$CASE_ID": case_id, "$DOCUMENT_ID": document_id},
        )
        correction = _response_json(
            await self._request(
                "POST",
                f"/cases/{case_id}/documents/{document_id}/corrections",
                "UNDERWRITER",
                json=correction_body,
            ),
            "POST",
            f"/cases/{case_id}/documents/{document_id}/corrections",
        )
        correction_id = str(correction["correction_id"])

        confirm_body = _replace_markers(
            dict(fixture.confirm_request),
            {
                "$CASE_ID": case_id,
                "$DOCUMENT_ID": document_id,
                "$CORRECTION_ID": correction_id,
                "$APPLICANT_ID": fixture.applicant_id,
            },
        )
        snapshot = _response_json(
            await self._request(
                "POST", f"/cases/{case_id}/confirm", "UNDERWRITER", json=confirm_body
            ),
            "POST",
            f"/cases/{case_id}/confirm",
        )
        if snapshot.get("currency") != "INR" or not any(
            item.get("reconciliation_status") == "MATCHED_CORRECTION"
            for item in snapshot.get("evidence_reconciliation", [])
        ):
            raise SyntheticE2EError("Confirmation did not reconcile the cited synthetic correction.")

        self._expect_status(
            _response_json(
                await self._request(
                    "POST", f"/cases/{case_id}/verifications/kyc", "UNDERWRITER",
                    json={"idempotency_key": f"e2e-kyc-{case_id}"},
                ),
                "POST",
                "KYC",
            ),
            {"VERIFIED"},
            "KYC",
        )
        sanctions = _response_json(
            await self._request(
                "POST", f"/cases/{case_id}/verifications/sanctions-pep", "UNDERWRITER",
                json={"idempotency_key": f"e2e-screen-{case_id}"},
            ),
            "POST",
            "sanctions/PEP",
        )
        if not isinstance(sanctions, list) or not sanctions or any(
            result.get("status") != "CLEAR" for result in sanctions
        ):
            raise SyntheticE2EError("Synthetic sanctions/PEP checks did not clear.")
        self._expect_status(
            _response_json(
                await self._request(
                    "POST", f"/cases/{case_id}/verifications/fraud", "UNDERWRITER",
                    json={"idempotency_key": f"e2e-fraud-{case_id}"},
                ),
                "POST",
                "fraud",
            ),
            {"VERIFIED"},
            "fraud",
        )
        if fixture.entity_kind == "CORPORATE":
            self._expect_status(
                _response_json(
                    await self._request(
                        "POST", f"/cases/{case_id}/verifications/ubo", "UNDERWRITER",
                        json={
                            "idempotency_key": f"e2e-ubo-{case_id}",
                            "ownership_graph": _replace_markers(
                                dict(fixture.ownership_graph or {}),
                                {"$DOCUMENT_ID": document_id},
                            ),
                        },
                    ),
                    "POST",
                    "UBO",
                ),
                {"VERIFIED"},
                "UBO",
            )

        await self._resolve_case_reviews(case_id)
        evaluation = _response_json(
            await self._request(
                "POST", f"/cases/{case_id}/evaluate", "UNDERWRITER",
                headers={"Idempotency-Key": f"e2e-evaluation-{case_id}"},
            ),
            "POST",
            f"/cases/{case_id}/evaluate",
        )
        provenance = evaluation.get("provenance") or {}
        if (
            not evaluation.get("evaluation_id")
            or not re.fullmatch(r"[a-f0-9]{64}", str(provenance.get("rules_hash", "")))
            or not provenance.get("verification_results")
            or document_id not in provenance.get("document_checksums", {})
        ):
            raise SyntheticE2EError("Evaluation is missing policy or evidence provenance.")
        evaluated_case = _response_json(
            await self._request("GET", f"/cases/{case_id}", "AUDITOR"),
            "GET",
            f"/cases/{case_id}",
        )
        if evaluated_case.get("state") != "EVALUATED":
            raise SyntheticE2EError("Case did not transition to EVALUATED.")

        decision = _response_json(
            await self._request(
                "POST",
                f"/cases/{case_id}/finalize",
                "UNDERWRITER",
                headers={"Idempotency-Key": f"e2e-finalize-{case_id}"},
                json={
                    "evaluation_id": evaluation["evaluation_id"],
                    "disposition": fixture.finalization_disposition,
                    "reviewer_notes": "Synthetic E2E finalization.",
                    "idempotency_key": f"e2e-finalize-{case_id}",
                },
            ),
            "POST",
            f"/cases/{case_id}/finalize",
        )
        if decision.get("evaluation_id") != evaluation["evaluation_id"] or not decision.get("decision_id"):
            raise SyntheticE2EError("Finalization did not return the matching decision record.")
        finalized_case = _response_json(
            await self._request("GET", f"/cases/{case_id}", "AUDITOR"),
            "GET",
            f"/cases/{case_id}",
        )
        if finalized_case.get("state") != "FINALIZED":
            raise SyntheticE2EError("Case did not transition to FINALIZED.")
        persisted_decision = _response_json(
            await self._request("GET", f"/decisions/{decision['decision_id']}", "AUDITOR"),
            "GET",
            f"/decisions/{decision['decision_id']}",
        )
        if (
            persisted_decision.get("decision_id") != decision["decision_id"]
            or persisted_decision.get("case_id") != case_id
        ):
            raise SyntheticE2EError("Finalized decision was not readable from the decision ledger.")

        if self.dispatch_outbox is not None:
            await self.dispatch_outbox()
        deadline = asyncio.get_running_loop().time() + self.outbox_dispatch_wait_seconds
        finalized = None
        while True:
            outbox = _response_json(
                await self._request(
                    "GET", "/admin/outbox", "ADMIN",
                    params={"aggregate_id": case_id, "limit": 100},
                ),
                "GET",
                "/admin/outbox",
            )
            finalized = next(
                (
                    event for event in outbox
                    if event.get("event_type") == "CASE_FINALIZED"
                    and event.get("status") == "DELIVERED"
                ),
                None,
            )
            if finalized is not None or asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(1)
        if finalized is None:
            raise SyntheticE2EError("CASE_FINALIZED was not dispatched to DELIVERED.")
        self._assert_telemetry_safe(
            json.dumps(finalized.get("payload_json", {}), sort_keys=True)
        )

        result = CaseRunResult(
            case_id=case_id,
            document_id=document_id,
            evaluation_id=str(evaluation["evaluation_id"]),
            decision_id=str(decision["decision_id"]),
            outbox_event_id=str(finalized["event_id"]),
        )
        self._results.append(result)
        if self.audit_probe is not None:
            audit = await self.audit_probe(case_id)
            if audit.get("decision_record") is not True or audit.get("case_finalized_audit") is not True:
                raise SyntheticE2EError("Decision or append-only finalization audit was not persisted.")
        return result

    async def _resolve_case_reviews(self, case_id: str) -> None:
        items = _response_json(
            await self._request(
                "GET", "/review-queue", "AUDITOR", params={"status": "OPEN", "limit": 500}
            ),
            "GET",
            "/review-queue",
        )
        for item in items:
            if item.get("case_id") != case_id:
                continue
            item_id = str(item["review_item_id"])
            await self._request("POST", f"/review-queue/{item_id}/claim", "UNDERWRITER")
            await self._request(
                "POST",
                f"/review-queue/{item_id}/resolve",
                "SENIOR_UNDERWRITER",
                json={
                    "resolution_disposition": "APPROVED_WITH_EVIDENCE",
                    "resolution_notes": "Synthetic evidence reviewed by a distinct senior reviewer.",
                },
            )

    async def run_failure_drills(self, drills: SyntheticFailureDrills) -> None:
        self._require_cleanup()
        applicant_id = str(drills.infected_case["applicant_id"])
        if not SYNTHETIC_ID_RE.fullmatch(applicant_id):
            raise ValueError("Infected-upload drill must use a SYNTH-E2E synthetic applicant ID.")
        self._created_case_ids.extend(
            [*(drill.case_id for drill in drills.locked_cases), drills.tampered_case_id]
        )
        infected_case = _response_json(await self._request(
            "POST",
            "/cases",
            "UNDERWRITER",
            json={"applicant_id": applicant_id},
        ), "POST", "/cases")
        infected_case_id = str(infected_case["case_id"])
        self._created_case_ids.append(infected_case_id)
        infected = await self._request(
            "POST",
            f"/cases/{infected_case_id}/documents",
            "UNDERWRITER",
            expected=range(400, 500),
            files={"file": ("eicar-synthetic.pdf", self._eicar_pdf(), "application/pdf")},
        )
        infected_body = infected.text.lower()
        if "clean" in infected_body or "parsed" in infected_body:
            raise SyntheticE2EError("Infected upload was not rejected before extraction.")

        for drill in drills.locked_cases:
            reopen = await self._request(
                "POST", f"/cases/{drill.case_id}/reopen", "UNDERWRITER", expected=409
            )
            if reopen.status_code != 409:
                raise SyntheticE2EError("A protected verification lock was reopened.")
            triage = await self._request(
                "POST",
                f"/cases/{drill.case_id}/verifications/{drill.result_id}/triage",
                "ADMIN",
                expected=(403, 409),
                json={"decision": drill.decision, "rationale": "Synthetic non-overridable lock drill."},
            )
            if triage.status_code not in {403, 409}:
                raise SyntheticE2EError("An ADMIN overrode a protected verification lock.")

        if not await drills.tamper_document():
            raise SyntheticE2EError("Tampered checksum fixture was not altered.")
        evaluation = await self._request(
            "POST",
            f"/cases/{drills.tampered_case_id}/evaluate",
            "UNDERWRITER",
            expected=409,
            headers={"Idempotency-Key": f"e2e-tamper-{drills.tampered_case_id}"},
        )
        finalization = await self._request(
            "POST",
            f"/cases/{drills.tampered_case_id}/finalize",
            "SENIOR_UNDERWRITER",
            expected=409,
            json=dict(drills.tampered_finalization),
        )
        if evaluation.status_code != 409 or finalization.status_code != 409:
            raise SyntheticE2EError("Tampered evidence passed an evaluation/finalization gate.")

        if not await drills.induce_outbox_sink_failure():
            raise SyntheticE2EError("Outbox sink failure was not induced.")
        events = _response_json(
            await self._request(
                "GET", "/admin/outbox", "ADMIN", params={"status": "DEAD_LETTER", "limit": 500}
            ),
            "GET",
            "/admin/outbox",
        )
        if not any(event.get("event_id") == drills.dead_letter_event_id for event in events):
            raise SyntheticE2EError("The outbox failure drill did not produce a dead-letter event.")
        replayed = _response_json(
            await self._request(
                "POST", f"/admin/outbox/{drills.dead_letter_event_id}/replay", "ADMIN"
            ),
            "POST",
            "outbox replay",
        )
        if replayed.get("status") != "PENDING" or replayed.get("attempt_count") != 0:
            raise SyntheticE2EError("MFA ADMIN replay did not reset the dead-letter event.")
        await drills.dispatch_once()
        deadline = asyncio.get_running_loop().time() + drills.dispatch_timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            current = _response_json(
                await self._request(
                    "GET",
                    "/admin/outbox",
                    "ADMIN",
                    params={"aggregate_id": str(replayed.get("aggregate_id")), "limit": 100},
                ),
                "GET",
                "/admin/outbox",
            )
            event = next(
                (item for item in current if item.get("event_id") == drills.dead_letter_event_id),
                None,
            )
            if event and event.get("status") == "DELIVERED":
                break
            await asyncio.sleep(0.1)
        else:
            raise SyntheticE2EError("Replayed outbox event was not delivered.")

        retention = await drills.reconcile_retention()
        if not all(retention.get(key) is True for key in (
            "expired_artifacts_deleted",
            "orphan_objects_deleted",
            "decisions_preserved",
            "security_audit_events_preserved",
        )):
            raise SyntheticE2EError("Retention drill did not preserve the ledger and remove expired artifacts.")

    async def verify_telemetry(self) -> None:
        unauthenticated = await self._client.get("/metrics")
        if unauthenticated.status_code != 401:
            raise SyntheticE2EError("Unauthenticated metrics access was not rejected.")
        underwriter = await self._request("GET", "/metrics", "UNDERWRITER", expected=403)
        if underwriter.status_code != 403:
            raise SyntheticE2EError("UNDERWRITER metrics access was not rejected.")
        for role in ("ADMIN", "AUDITOR"):
            metrics = await self._request("GET", "/metrics", role)
            if not metrics.headers.get("content-type", "").startswith("text/plain; version=0.0.4"):
                raise SyntheticE2EError("Prometheus metrics endpoint has an invalid content type.")
            self._assert_telemetry_safe(metrics.text)
            summary = await self._request("GET", "/admin/ops/summary", role)
            self._assert_telemetry_safe(summary.text)

    async def run(
        self,
        cases: Sequence[SyntheticCase],
        *,
        drills: SyntheticFailureDrills | None = None,
    ) -> list[CaseRunResult]:
        if not cases:
            raise ValueError("At least one synthetic case fixture is required.")
        if self.cleanup is None:
            raise ValueError("A cleanup callback is required before any mutating E2E requests.")
        try:
            await self.verify_identities()
            await self.verify_readiness()
            for case in cases:
                await self.run_case(case)
            if drills is not None:
                await self.run_failure_drills(drills)
            await self.verify_telemetry()
            return list(self._results)
        finally:
            await self.cleanup(
                tuple(self._created_case_ids),
                tuple(self._created_document_ids),
                tuple(self._results),
            )

    def _assert_telemetry_safe(self, text: str) -> None:
        if (
            PAN_RE.search(text)
            or EMAIL_RE.search(text)
            or JWT_RE.search(text)
            or SECRET_OR_URL_RE.search(text)
        ):
            raise SyntheticE2EError("Telemetry output contained a PII/token-shaped value.")
        if any(marker and marker in text for marker in self._case_sensitive_markers):
            raise SyntheticE2EError("Telemetry output contained a synthetic identity or bearer token.")

    def _collect_sensitive_markers(self, value: Any) -> None:
        if isinstance(value, Mapping):
            for item in value.values():
                self._collect_sensitive_markers(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                self._collect_sensitive_markers(item)
        elif isinstance(value, str) and (
            value.startswith("Synthetic ")
            or SYNTHETIC_ID_RE.fullmatch(value)
            or SYNTHETIC_PAN_RE.fullmatch(value)
        ):
            self._case_sensitive_markers.add(value)

    def _require_cleanup(self) -> None:
        if self.cleanup is None:
            raise ValueError("A cleanup callback is required before any mutating E2E requests.")

    @staticmethod
    def _expect_status(result: Mapping[str, Any], allowed: set[str], label: str) -> None:
        if result.get("status") not in allowed:
            raise SyntheticE2EError(f"Synthetic {label} result was not an allowed clear status.")

    def _results_case_id(self, case_id: str) -> None:
        if not case_id:
            raise SyntheticE2EError("Case creation returned no case_id.")

    def _results_document_id(self, document_id: str) -> None:
        if not document_id:
            raise SyntheticE2EError("Document upload returned no document_id.")

    @staticmethod
    def _eicar_pdf() -> bytes:
        from io import BytesIO

        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        writer.add_metadata({"/Subject": EICAR.decode("ascii")})
        buffer = BytesIO()
        writer.write(buffer)
        return buffer.getvalue()


def _load_cases(path: Path) -> list[SyntheticCase]:
    raw_cases = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw_cases, list):
        raise ValueError("Fixture JSON must contain a list of synthetic cases.")
    return [
        SyntheticCase(
            entity_kind=item["entity_kind"],
            applicant_id=item["applicant_id"],
            application=item["application"],
            correction=item["correction"],
            confirm_request=item["confirm_request"],
            pdf_bytes=Path(item["pdf_path"]).read_bytes(),
            ownership_graph=item.get("ownership_graph"),
            finalization_disposition=item.get("finalization_disposition", "APPROVE"),
            sensitive_markers=tuple(item.get("sensitive_markers", [])),
        )
        for item in raw_cases
    ]


async def _destroy_staging_infra(
    case_ids: Sequence[str],
    document_ids: Sequence[str],
    results: Sequence[CaseRunResult],
) -> None:
    del case_ids, document_ids, results
    if os.environ.get("AEGIS_E2E_DESTROY_STAGING") != "I_CONFIRM_DISPOSABLE_STAGING":
        raise SyntheticE2EError(
            "Set AEGIS_E2E_DESTROY_STAGING=I_CONFIRM_DISPOSABLE_STAGING to tear down staging."
        )
    process = await asyncio.create_subprocess_exec(
        "terraform",
        "-chdir=infra",
        "destroy",
        "-auto-approve",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    status = await process.wait()
    if status != 0:
        raise SyntheticE2EError("Terraform staging teardown failed; inspect local Terraform output.")


async def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="HTTPS URL of the isolated staging API.")
    parser.add_argument("--fixtures", required=True, type=Path, help="JSON file containing synthetic case fixtures.")
    parser.add_argument(
        "--confirm-isolated-staging",
        choices=("I_CONFIRM_ISOLATED_STAGING",),
        required=True,
        help="Explicitly confirm the HTTPS target is disposable staging, never production.",
    )
    args = parser.parse_args()
    tokens = {
        role: os.environ.get(f"AEGIS_E2E_TOKEN_{role}", "")
        for role in ROLE_NAMES
    }
    try:
        if os.environ.get("AEGIS_E2E_DESTROY_STAGING") != "I_CONFIRM_DISPOSABLE_STAGING":
            raise SyntheticE2EError(
                "Live runs require AEGIS_E2E_DESTROY_STAGING=I_CONFIRM_DISPOSABLE_STAGING."
            )
        cases = _load_cases(args.fixtures)
        async with SyntheticE2ERunner(
            base_url=args.base_url,
            tokens=tokens,
            cleanup=_destroy_staging_infra,
        ) as runner:
            results = await runner.run(cases)
        print(json.dumps({"status": "passed", "case_count": len(results)}))
        return 0
    except (SyntheticE2EError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"synthetic E2E failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
