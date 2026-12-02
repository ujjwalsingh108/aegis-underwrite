"""Sanctions/PEP screening adapters. The local sample list is for testing only."""

import asyncio
import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx

from src.common.config import AppSettings
from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationResult,
    VerificationReviewStatus,
    VerificationStatus,
    VerificationType,
)
from src.engine.verification_adapters import SanctionsPEPAdapter


@dataclass(frozen=True)
class WatchlistEntry:
    name: str
    category: str
    aliases: tuple[str, ...] = ()
    date_of_birth: str = ""
    nationality: str = ""
    identifier: str = ""


# Synthetic fixtures, not a sanctions or PEP data source; never permitted outside local/test.
_WATCHLIST = {
    VerificationType.SANCTIONS: (
        WatchlistEntry(
            "Test Sanctioned Person", "sanctions", ("Sanctioned Test Alias",),
            "1970-01-02", "IN", "TESTSANCTION123",
        ),
    ),
    VerificationType.PEP: (
        WatchlistEntry("Test Public Office Holder", "public_office", nationality="IN"),
        WatchlistEntry("Test Senior Official", "senior_official", nationality="IN"),
        WatchlistEntry("Test Judiciary Official", "judiciary", nationality="IN"),
        WatchlistEntry("Test State Enterprise Head", "state_owned_enterprise", nationality="IN"),
        WatchlistEntry("Test Close Associate", "close_associate", nationality="IN"),
    ),
}


def _name(value: str) -> str:
    text = unicodedata.normalize("NFKD", value).casefold()
    return " ".join(sorted(set(re.findall(r"[a-z0-9]+", text))))


class ScreeningAdapter(SanctionsPEPAdapter):
    result_ttl = timedelta(days=30)
    configured = True

    def __init__(self, verification_type: VerificationType, config: AppSettings) -> None:
        super().__init__(verification_type)
        self.config = config
        self.timeout_seconds = config.sanctions_timeout_seconds

    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        attributes = request.requested_attributes
        name = attributes.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A screening subject name is required.")
        return dict(attributes)

    async def authenticate(self) -> None:
        return None

    def normalize_response(
        self, request: VerificationRequest, provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        score = provider_response.get("score")
        if not isinstance(score, (int, float)) or not 0 <= score <= 1:
            raise ValueError("Invalid screening score.")
        status = (
            VerificationStatus.MATCH
            if score >= self.config.sanctions_match_threshold
            else VerificationStatus.POTENTIAL_MATCH
            if score >= self.config.sanctions_potential_match_threshold
            else VerificationStatus.CLEAR
        )
        return VerificationResult(
            verification_result_id=f"screen-{uuid5(NAMESPACE_URL, request.verification_request_id)}",
            case_id=request.case_id,
            verification_request_id=request.verification_request_id,
            verification_type=request.verification_type,
            provider_id=self.provider_id,
            adapter_version=self.adapter_version,
            status=status,
            provider_correlation_id=(
                str(provider_response["correlation_id"])
                if provider_response.get("correlation_id") else None
            ),
            checked_at=checked_at,
            expires_at=checked_at + self.result_ttl,
            review_status=(
                VerificationReviewStatus.NEEDS_REVIEW
                if status == VerificationStatus.POTENTIAL_MATCH
                else VerificationReviewStatus.NOT_REQUIRED
            ),
            match_details={"score": score},
            normalization_metadata={
                "watchlist_version": provider_response.get("watchlist_version"),
                "list_published_at": provider_response.get("list_published_at"),
                "watchlist_source": provider_response.get("watchlist_source"),
                "dataset": provider_response.get("dataset"),
            },
            source_trust_level=SourceTrustLevel.UNTRUSTED,
        )

    async def verify(self, request: VerificationRequest) -> VerificationResult:
        if request.verification_type != self.verification_type:
            raise ValueError("Screening request type does not match adapter.")
        trust = (
            SourceTrustLevel.SYSTEM_DETERMINISTIC
            if self.provider_id == "local-watchlist-screener-v1"
            else SourceTrustLevel.SERVER_NORMALIZED
        )
        checked_at = datetime.now(timezone.utc)
        try:
            normalized = self.normalize_request(request)
            await self.authenticate()
            response = await asyncio.wait_for(
                self.execute(normalized, request.idempotency_key),
                timeout=self.timeout_seconds * 3 + 1,
            )
            result = self.normalize_response(request, response, checked_at)
            return result.model_copy(update={"source_trust_level": trust})
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, RuntimeError):
            return VerificationResult(
                verification_result_id=f"screen-{uuid5(NAMESPACE_URL, request.verification_request_id)}",
                case_id=request.case_id,
                verification_request_id=request.verification_request_id,
                verification_type=request.verification_type,
                provider_id=self.provider_id,
                adapter_version=self.adapter_version,
                status=VerificationStatus.UNAVAILABLE,
                checked_at=checked_at,
                expires_at=checked_at + timedelta(minutes=5),
                source_trust_level=trust,
                normalization_metadata={
                    "watchlist_source": (
                        "SYNTHETIC_TEST_FIXTURE"
                        if self.provider_id == "local-watchlist-screener-v1"
                        else "OPENSANCTIONS_API"
                    )
                },
                error_code="SCREENING_UNAVAILABLE",
            )


class LocalWatchlistSanctionsPEPAdapter(ScreeningAdapter):
    provider_id = "local-watchlist-screener-v1"

    async def authenticate(self) -> None:
        if self.config.environment not in ("development", "test"):
            raise RuntimeError("The test watchlist is prohibited in this environment.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str
    ) -> Mapping[str, object]:
        subject_names = [str(normalized_request["name"])]
        aliases = json.loads(str(normalized_request.get("aliases") or "[]"))
        if not isinstance(aliases, list) or not all(isinstance(item, str) for item in aliases):
            raise ValueError("Invalid screening aliases.")
        subject_names.extend(aliases)
        subject_id = str(normalized_request.get("id_number") or "").strip().upper()
        subject_dob = str(normalized_request.get("date_of_birth") or "").strip()
        subject_nationality = str(normalized_request.get("nationality") or "").strip().casefold()
        scores: list[float] = []
        for entry in _WATCHLIST[self.verification_type]:
            names = (entry.name, *entry.aliases)
            score = max(
                SequenceMatcher(None, _name(subject), _name(name)).ratio()
                for subject in subject_names for name in names
            )
            if entry.identifier and entry.identifier == subject_id and any(
                _name(subject) == _name(name) for subject in subject_names for name in names
            ):
                score = 1.0
            elif score >= self.config.sanctions_potential_match_threshold:
                if subject_dob and subject_dob == entry.date_of_birth:
                    score += 0.05
                if subject_nationality and subject_nationality == entry.nationality.casefold():
                    score += 0.05
                score = min(score, 1.0)
            scores.append(score)
        return {
            "score": max(scores, default=0.0),
            "watchlist_version": "synthetic-test-v1",
            "list_published_at": "2026-01-01",
            "watchlist_source": "SYNTHETIC_TEST_FIXTURE",
        }


class OpenSanctionsHTTPAdapter(ScreeningAdapter):
    provider_id = "opensanctions-yente"

    async def authenticate(self) -> None:
        if not self.config.opensanctions_base_url or not self.config.opensanctions_api_key:
            raise RuntimeError("OpenSanctions is not configured.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str
    ) -> Mapping[str, object]:
        base_url = self.config.opensanctions_base_url
        key = self.config.opensanctions_api_key
        if not base_url or not key:
            raise RuntimeError("OpenSanctions is not configured.")
        aliases = json.loads(str(normalized_request.get("aliases") or "[]"))
        if not isinstance(aliases, list) or not all(isinstance(item, str) for item in aliases):
            raise ValueError("Invalid screening aliases.")
        properties: dict[str, list[str]] = {"name": [str(normalized_request["name"]), *aliases]}
        for source, target in (
            ("date_of_birth", "birthDate"),
            ("nationality", "nationality"),
            ("id_number", "idNumber"),
        ):
            value = normalized_request.get(source)
            if isinstance(value, str) and value:
                properties[target] = [value]
        payload = {"queries": {"subject": {
            "schema": "Company" if normalized_request.get("entity_type") != "INDIVIDUAL" else "Person",
            "properties": properties,
        }}}
        dataset = "sanctions" if self.verification_type == VerificationType.SANCTIONS else "peps"
        correlation = hashlib.sha256(idempotency_key.encode()).hexdigest()
        headers = {"Authorization": f"ApiKey {key.get_secret_value()}", "X-Request-ID": correlation}
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            for attempt in range(3):
                response = await client.post(
                    f"{base_url.rstrip('/')}/match/{dataset}", json=payload, headers=headers
                )
                if (response.status_code == 429 or response.status_code >= 500) and attempt < 2:
                    await asyncio.sleep(0.1 * (attempt + 1))
                    continue
                response.raise_for_status()
                data: Any = response.json()
                results = data["responses"]["subject"]["results"]
                if not isinstance(results, list):
                    raise ValueError("Invalid screening response.")
                scores = [item["score"] for item in results]
                if any(not isinstance(score, (int, float)) or not 0 <= score <= 1 for score in scores):
                    raise ValueError("Invalid screening score.")
                subject_id = str(normalized_request.get("id_number") or "").strip().casefold()
                subject_names = {_name(name) for name in properties["name"]}
                exact_match = False
                for item in results:
                    candidate = item.get("properties", {})
                    if not isinstance(candidate, dict):
                        raise ValueError("Invalid screening candidate properties.")
                    names = candidate.get("name", [])
                    identifiers = candidate.get("idNumber", [])
                    if not isinstance(names, list) or not isinstance(identifiers, list):
                        raise ValueError("Invalid screening candidate attributes.")
                    if subject_id and any(
                        isinstance(value, str) and value.strip().casefold() == subject_id
                        for value in identifiers
                    ) and any(
                        isinstance(value, str) and _name(value) in subject_names for value in names
                    ):
                        exact_match = True
                return {
                    "score": 1.0 if exact_match else max(scores, default=0.0),
                    "watchlist_source": "OPENSANCTIONS_API",
                    "dataset": dataset,
                    "correlation_id": correlation,
                }
        raise RuntimeError("Screening retries exhausted.")


def screening_adapter(verification_type: VerificationType, config: AppSettings) -> ScreeningAdapter:
    if config.sanctions_provider_mode == "opensanctions":
        return OpenSanctionsHTTPAdapter(verification_type, config)
    return LocalWatchlistSanctionsPEPAdapter(verification_type, config)
