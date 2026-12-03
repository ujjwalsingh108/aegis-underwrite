"""Beneficial ownership graph resolution and fail-closed registry verification."""

import asyncio
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx

from src.common.config import AppSettings
from src.common.ubo_schemas import OwnershipGraph, OwnershipNode
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.sanctions_pep import screening_adapter
from src.engine.verification_adapters import UBOAdapter

_INDIVIDUAL_PAN = re.compile(r"^[A-Z]{3}P[A-Z][0-9]{4}[A-Z]$")
_THRESHOLDS = {
    "COMPANY": 10.0,
    "PARTNERSHIP_OR_LLP": 10.0,
    "TRUST": 10.0,
    "AOP": 15.0,
    "BOI": 15.0,
    "ARTIFICIAL_JURIDICAL_PERSON": 15.0,
}
_OWNER_TTL = timedelta(days=90)


@dataclass(frozen=True)
class GraphResolution:
    status: VerificationStatus
    reason_codes: tuple[str, ...]
    threshold_pct: float | None
    owners: tuple[dict[str, Any], ...]
    max_chain_depth: int


@dataclass(frozen=True)
class UBOAssessment:
    result: VerificationResult
    owners: tuple[dict[str, Any], ...]


def _normalized_name(value: str) -> str:
    return " ".join(
        re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", value).casefold())
    )


def _age(dob: date, today: date) -> int:
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def _pan_mask(pan: str) -> str:
    return f"XXXXX{pan[5:9]}{pan[9]}"


def _invalid_person_reason(node: OwnershipNode, today: date) -> str | None:
    if node.node_type != "INDIVIDUAL":
        return "UBO_NOT_NATURAL_PERSON"
    if not node.pan or not _INDIVIDUAL_PAN.fullmatch(node.pan):
        return "UBO_NOT_NATURAL_PERSON"
    if node.date_of_birth is None or _age(node.date_of_birth, today) < 18:
        return "UBO_INVALID_OR_UNDERAGE"
    if not node.nationality or not node.nationality.strip():
        return "UBO_MISSING_NATIONALITY"
    return None


def resolve_ownership_graph(
    graph: OwnershipGraph, decoded_entity_type: str, *, today: date | None = None,
) -> GraphResolution:
    """Resolve effective percentages from each directly-owned entity up to the case root."""
    nodes = {node.node_id: node for node in graph.nodes}
    incoming = defaultdict(list)
    declared_totals: dict[str, float] = defaultdict(float)
    for edge in graph.edges:
        incoming[edge.owned_entity_node_id].append(edge)
        declared_totals[edge.owned_entity_node_id] += edge.ownership_pct
    if any(total > 100.0 + 1e-8 for total in declared_totals.values()):
        return GraphResolution(
            VerificationStatus.FAILED, ("OWNERSHIP_EXCEEDS_100_PCT",), None, (), 0
        )

    def check_cycle(entity_id: str, path: frozenset[str]) -> bool:
        if entity_id in path:
            return True
        next_path = path | {entity_id}
        return any(
            nodes[edge.owner_node_id].node_type == "ENTITY"
            and check_cycle(edge.owner_node_id, next_path)
            for edge in incoming.get(entity_id, [])
        )

    if any(
        check_cycle(node.node_id, frozenset())
        for node in graph.nodes if node.node_type == "ENTITY"
    ):
        return GraphResolution(
            VerificationStatus.FAILED, ("CIRCULAR_OWNERSHIP_CYCLE",), None, (), 0
        )

    threshold = _THRESHOLDS.get(decoded_entity_type)
    if threshold is None:
        return GraphResolution(
            VerificationStatus.FAILED, ("UNKNOWN_DECODED_ENTITY_TYPE",), None, (), 0
        )

    reached_entities: set[str] = set()
    person_stakes: dict[str, float] = defaultdict(float)
    person_depth: dict[str, int] = {}
    person_control: set[str] = set()

    def resolve(entity_id: str, multiplier: float, depth: int, control: bool) -> None:
        reached_entities.add(entity_id)
        for edge in incoming.get(entity_id, []):
            owner = nodes[edge.owner_node_id]
            effective = multiplier * edge.ownership_pct / 100.0
            owner_control = control or edge.has_effective_control or owner.has_effective_control
            if owner.node_type == "INDIVIDUAL":
                person_stakes[owner.node_id] += effective * 100.0
                person_depth[owner.node_id] = max(person_depth.get(owner.node_id, 0), depth + 1)
                if owner_control:
                    person_control.add(owner.node_id)
            else:
                resolve(owner.node_id, effective, depth + 1, owner_control)

    resolve(graph.root_entity_id, 1.0, 0, False)
    if any(value > 100.0 + 1e-8 for value in person_stakes.values()):
        return GraphResolution(
            VerificationStatus.FAILED, ("OWNERSHIP_EXCEEDS_100_PCT",), threshold, (), 0
        )

    reason_codes = {
        "UNEXPLAINED_OWNERSHIP_GAP"
        for entity_id in reached_entities
        if declared_totals[entity_id] < 100.0 - 1e-8
    }
    trust_entity = decoded_entity_type == "TRUST"
    selected = {
        node_id for node_id, percentage in person_stakes.items()
        if percentage > threshold
        or node_id in person_control
        or trust_entity and bool(
            {"SETTLOR", "TRUSTEE"} & set(nodes[node_id].trust_roles)
        )
    }
    today = today or date.today()
    max_depth = max(person_depth.values(), default=0)

    if not selected:
        smo_candidates = [
            node_id for node_id in person_stakes if nodes[node_id].is_smo
        ]
        if not smo_candidates:
            return GraphResolution(
                VerificationStatus.FAILED,
                tuple(sorted(reason_codes | {"MISSING_UBO_OR_SMO"})),
                threshold, (), max_depth,
            )
        selected = {smo_candidates[0]}
        reason_codes.add("SMO_FALLBACK_APPLIED")

    owners: list[dict[str, Any]] = []
    for node_id in sorted(selected):
        node = nodes[node_id]
        invalid_reason = _invalid_person_reason(node, today)
        if invalid_reason:
            return GraphResolution(
                VerificationStatus.FAILED, (invalid_reason,), threshold, (), max_depth
            )
        if node_id in person_control or trust_entity and (
            {"SETTLOR", "TRUSTEE"} & set(node.trust_roles)
        ):
            ownership_type = "CONTROL"
        elif node.is_smo and "SMO_FALLBACK_APPLIED" in reason_codes:
            ownership_type = "SMO"
        elif person_depth[node_id] == 1:
            ownership_type = "DIRECT"
        else:
            ownership_type = "INDIRECT"
        assert node.pan is not None and node.date_of_birth is not None
        owners.append({
            "owner_id": str(uuid5(NAMESPACE_URL, f"{graph.root_entity_id}:{node_id}")),
            "node_id": node_id,
            "full_name": node.full_name.strip(),
            "pan_masked": _pan_mask(node.pan),
            "pan_sha256": hashlib.sha256(node.pan.upper().encode("ascii")).hexdigest(),
            "dob": node.date_of_birth,
            "nationality": node.nationality.strip().upper() if node.nationality else "",
            "ownership_type": ownership_type,
            "effective_ownership_pct": round(
                person_stakes[node_id] if ownership_type != "SMO" else 0.0, 3
            ),
            "chain_depth": person_depth[node_id],
            "watchlist_status": "PENDING",
            "_pan": node.pan,
        })

    status = (
        VerificationStatus.NEEDS_REVIEW if reason_codes
        else VerificationStatus.VERIFIED
    )
    return GraphResolution(status, tuple(sorted(reason_codes)), threshold, tuple(owners), max_depth)


class OwnershipGraphAdapter(UBOAdapter):
    provider_id = "local-ubo-graph-v1"
    configured = True
    result_ttl = _OWNER_TTL

    def __init__(self, config: AppSettings) -> None:
        super().__init__()
        self.config = config
        self.timeout_seconds = config.ubo_timeout_seconds

    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        if request.verification_type != VerificationType.UBO:
            raise ValueError("UBO adapter requires a UBO request.")
        return dict(request.requested_attributes)

    async def authenticate(self) -> None:
        if self.config.environment not in {"development", "test"}:
            raise RuntimeError("Local ownership graph resolution is restricted to development/test.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str,
    ) -> Mapping[str, object]:
        return {}

    def normalize_response(
        self, request: VerificationRequest, provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        raise NotImplementedError("Use assess_graph to retain resolved owner records.")

    async def assess_graph(
        self,
        request: VerificationRequest,
        graph: OwnershipGraph | None,
        decoded_entity_type: str,
        *,
        required: bool,
    ) -> UBOAssessment:
        checked_at = datetime.now(timezone.utc)
        if not required:
            resolution = GraphResolution(
                VerificationStatus.VERIFIED,
                ("UBO_NOT_REQUIRED_FOR_ENTITY_CLASS",),
                None, (), 0,
            )
        else:
            try:
                if graph is None:
                    resolution = GraphResolution(
                        VerificationStatus.FAILED, ("MISSING_OWNERSHIP_GRAPH",), None, (), 0
                    )
                    return UBOAssessment(self._result(request, resolution, checked_at), ())
                await self.authenticate()
                resolution = resolve_ownership_graph(graph, decoded_entity_type)
            except RuntimeError:
                return self._unavailable(request, checked_at)
        result = self._result(request, resolution, checked_at)
        return UBOAssessment(result, resolution.owners)

    def _result(
        self, request: VerificationRequest, resolution: GraphResolution, checked_at: datetime,
        *, provider_id: str | None = None,
        trust: SourceTrustLevel = SourceTrustLevel.SYSTEM_DETERMINISTIC,
        external_details: Mapping[str, object] | None = None,
    ) -> VerificationResult:
        status = resolution.status
        details = dict(external_details or {})
        if "UBO_SANCTIONS_MATCH" in resolution.reason_codes:
            status = VerificationStatus.FAILED
        review_status = (
            VerificationReviewStatus.NEEDS_REVIEW
            if status == VerificationStatus.NEEDS_REVIEW
            else VerificationReviewStatus.NOT_REQUIRED
        )
        if status == VerificationStatus.FAILED and "UBO_SANCTIONS_MATCH" in resolution.reason_codes:
            review_status = VerificationReviewStatus.CONFIRMED
        return VerificationResult(
            verification_result_id=f"ubo-{uuid5(NAMESPACE_URL, request.verification_request_id)}",
            case_id=request.case_id,
            verification_request_id=request.verification_request_id,
            verification_type=VerificationType.UBO,
            provider_id=provider_id or self.provider_id,
            adapter_version=self.adapter_version,
            status=status,
            checked_at=checked_at,
            expires_at=checked_at + (timedelta(minutes=5) if status == VerificationStatus.UNAVAILABLE else self.result_ttl),
            review_status=review_status,
            evidence_refs=[],
            match_details={
                "reason_codes": list(resolution.reason_codes),
                "reason_code": resolution.reason_codes[0] if resolution.reason_codes else None,
                "threshold_pct": resolution.threshold_pct,
                "resolved_ubo_count": len(resolution.owners),
                **details,
            },
            normalization_metadata={
                "resolution_source": (
                    "LOCAL_PMLA_RULE_9_3" if trust == SourceTrustLevel.SYSTEM_DETERMINISTIC
                    else "EXTERNAL_CORPORATE_REGISTRY"
                ),
                "max_chain_depth": resolution.max_chain_depth,
            },
            source_trust_level=trust,
            error_code="UBO_PROVIDER_UNAVAILABLE" if status == VerificationStatus.UNAVAILABLE else None,
        )

    def _unavailable(self, request: VerificationRequest, checked_at: datetime) -> UBOAssessment:
        resolution = GraphResolution(
            VerificationStatus.UNAVAILABLE, ("UBO_PROVIDER_UNAVAILABLE",), None, (), 0
        )
        return UBOAssessment(
            self._result(
                request, resolution, checked_at,
                trust=(
                    SourceTrustLevel.SYSTEM_DETERMINISTIC
                    if self.provider_id == "local-ubo-graph-v1"
                    else SourceTrustLevel.SERVER_NORMALIZED
                )
            ),
            (),
        )

    def failed_assessment(
        self, request: VerificationRequest, reason_code: str,
    ) -> UBOAssessment:
        resolution = GraphResolution(
            VerificationStatus.FAILED, (reason_code,), None, (), 0
        )
        return UBOAssessment(
            self._result(request, resolution, datetime.now(timezone.utc)), ()
        )


class RestUBOAdapter(OwnershipGraphAdapter):
    provider_id = "corporate-registry-ubo-rest-v1"

    async def authenticate(self) -> None:
        if not self.config.ubo_provider_base_url or not self.config.ubo_provider_api_key:
            raise RuntimeError("External UBO provider is not configured.")
        if self.config.environment in {"staging", "production"} and self.config.ubo_provider_mode != "rest":
            raise RuntimeError("External UBO provider is required outside development/test.")

    async def assess_graph(
        self,
        request: VerificationRequest,
        graph: OwnershipGraph | None,
        decoded_entity_type: str,
        *,
        required: bool,
    ) -> UBOAssessment:
        checked_at = datetime.now(timezone.utc)
        if not required:
            checked_at = datetime.now(timezone.utc)
            resolution = GraphResolution(
                VerificationStatus.VERIFIED, ("UBO_NOT_REQUIRED_FOR_ENTITY_CLASS",), None, (), 0
            )
            result = self._result(
                request, resolution, checked_at, provider_id=self.provider_id,
                trust=SourceTrustLevel.SERVER_NORMALIZED,
            )
            return UBOAssessment(result, ())
        try:
            if graph is None:
                resolution = GraphResolution(
                    VerificationStatus.FAILED, ("MISSING_OWNERSHIP_GRAPH",), None, (), 0
                )
                return UBOAssessment(self._result(request, resolution, checked_at), ())
            resolution = resolve_ownership_graph(graph, decoded_entity_type)
            if resolution.status == VerificationStatus.FAILED:
                return UBOAssessment(self._result(request, resolution, checked_at), ())
            await self.authenticate()
            url = self.config.ubo_provider_base_url
            secret = self.config.ubo_provider_api_key
            if not url or not secret or not secret.get_secret_value().strip():
                raise RuntimeError("External UBO provider is not configured.")
            payload = {
                "case_id": request.case_id,
                "graph": graph.model_dump(mode="json"),
                "resolved_owners": [
                    {
                        "node_id": node["node_id"],
                        "full_name": node["full_name"],
                        "pan": next(item.pan for item in graph.nodes if item.node_id == node["node_id"]),
                        "date_of_birth": node["dob"].isoformat(),
                        "nationality": node["nationality"],
                        "effective_ownership_pct": node["effective_ownership_pct"],
                    }
                    for node in resolution.owners
                ],
            }
            correlation = hashlib.sha256(request.idempotency_key.encode()).hexdigest()
            headers = {
                "Authorization": f"Bearer {secret.get_secret_value()}",
                "X-Request-ID": correlation,
            }
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = None
                for attempt in range(3):
                    response = await client.post(url, json=payload, headers=headers)
                    if (response.status_code == 429 or response.status_code >= 500) and attempt < 2:
                        await asyncio.sleep(0.1 * (attempt + 1))
                        continue
                    response.raise_for_status()
                    break
            if response is None:
                raise RuntimeError("UBO provider did not respond.")
            data: Any = response.json()
            if not isinstance(data, dict) or data.get("status") not in {
                "VERIFIED", "NEEDS_REVIEW", "FAILED",
            }:
                raise ValueError("Invalid corporate registry response.")
            external_status = VerificationStatus(data["status"])
            codes = data.get("reason_codes", [])
            if not isinstance(codes, list) or not all(isinstance(code, str) for code in codes):
                raise ValueError("Invalid corporate registry response.")
            merged_status = (
                VerificationStatus.FAILED
                if external_status == VerificationStatus.FAILED
                else VerificationStatus.NEEDS_REVIEW
                if external_status == VerificationStatus.NEEDS_REVIEW
                or resolution.status == VerificationStatus.NEEDS_REVIEW
                else VerificationStatus.VERIFIED
            )
            resolution = GraphResolution(
                merged_status,
                tuple(sorted(set((*resolution.reason_codes, *codes)))),
                resolution.threshold_pct,
                resolution.owners, resolution.max_chain_depth,
            )
            result = self._result(
                request, resolution, checked_at, provider_id=self.provider_id,
                trust=SourceTrustLevel.SERVER_NORMALIZED,
                external_details={"provider_correlation_id": correlation},
            ).model_copy(update={"provider_correlation_id": correlation})
            return UBOAssessment(result, resolution.owners)
        except (httpx.HTTPError, TimeoutError, RuntimeError, ValueError, KeyError, TypeError):
            return self._unavailable(request, checked_at)


def ubo_adapter(config: AppSettings) -> OwnershipGraphAdapter:
    if config.ubo_provider_mode == "rest":
        return RestUBOAdapter(config)
    return OwnershipGraphAdapter(config)


async def screen_resolved_owners(
    request: VerificationRequest,
    owners: tuple[dict[str, Any], ...],
    config: AppSettings,
) -> tuple[VerificationStatus | None, str | None, tuple[dict[str, Any], ...]]:
    """Screen every resolved natural person using the configured sanctions/PEP adapters."""
    updated: list[dict[str, Any]] = []
    overall_status: VerificationStatus | None = None
    reason_code: str | None = None
    for owner in owners:
        pan = owner.get("_pan")
        if pan is None:
            # The API attaches the ephemeral PAN before screening; it is removed from persistence.
            raise ValueError("Resolved owner screening data is incomplete.")
        attrs = {
            "name": _normalized_name(owner["full_name"]),
            "date_of_birth": owner["dob"].isoformat(),
            "nationality": owner["nationality"],
            "id_number": pan,
            "entity_type": "INDIVIDUAL",
            "aliases": "[]",
        }
        statuses: list[VerificationStatus] = []
        for verification_type in (VerificationType.SANCTIONS, VerificationType.PEP):
            digest = hashlib.sha256(
                json.dumps(attrs, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            child_request = VerificationRequest(
                case_id=request.case_id,
                applicant_id=request.applicant_id,
                verification_type=verification_type,
                requested_attributes={
                    "snapshot_id": request.requested_attributes.get("snapshot_id", ""),
                    "context_sha256": digest,
                },
                requesting_service="ubo-owner-screening",
                requested_at=datetime.now(timezone.utc),
                idempotency_key=(
                    f"ubo-{hashlib.sha256(request.idempotency_key.encode()).hexdigest()[:16]}-"
                    f"{owner['node_id']}-{verification_type.value}"
                )[:128],
            )
            execution = child_request.model_copy(update={"requested_attributes": attrs})
            result = await screening_adapter(verification_type, config).verify(execution)
            statuses.append(result.status)
        if statuses[0] == VerificationStatus.MATCH:
            owner_status = "SANCTIONS_MATCH"
            overall_status = VerificationStatus.FAILED
            reason_code = "UBO_SANCTIONS_MATCH"
        elif statuses[0] == VerificationStatus.POTENTIAL_MATCH:
            owner_status = "SANCTIONS_POTENTIAL_MATCH"
            if overall_status != VerificationStatus.FAILED:
                overall_status = VerificationStatus.NEEDS_REVIEW
                reason_code = "UBO_SANCTIONS_POTENTIAL_MATCH"
        elif any(
            status in {VerificationStatus.MATCH, VerificationStatus.POTENTIAL_MATCH}
            for status in statuses[1:]
        ):
            owner_status = "PEP_REVIEW"
            if overall_status != VerificationStatus.FAILED:
                overall_status = VerificationStatus.NEEDS_REVIEW
                reason_code = "UBO_PEP_OR_WATCHLIST_REVIEW"
        elif any(status in {VerificationStatus.UNAVAILABLE, VerificationStatus.ERROR} for status in statuses):
            owner_status = "UNAVAILABLE"
            if overall_status not in {VerificationStatus.FAILED, VerificationStatus.NEEDS_REVIEW}:
                overall_status = VerificationStatus.UNAVAILABLE
                reason_code = "UBO_WATCHLIST_UNAVAILABLE"
        else:
            owner_status = "CLEAR"
        updated.append({**owner, "watchlist_status": owner_status})
    return overall_status, reason_code, tuple(updated)
