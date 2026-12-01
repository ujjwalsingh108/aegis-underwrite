"""Provider-independent adapter contracts; no live provider is configured in this phase."""

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

from src.common.verification_schemas import (
    SourceTrustLevel,
    VerificationRequest,
    VerificationResult,
    VerificationStatus,
    VerificationType,
)


class ProviderNotConfiguredError(RuntimeError):
    """Raised when an adapter has no explicitly configured provider."""


class VerificationAdapter(ABC):
    verification_type: VerificationType
    provider_id = "unconfigured"
    adapter_version = "1"
    timeout_seconds = 15.0
    result_ttl = timedelta(minutes=5)
    configured = False

    def __init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("Adapter timeout must be positive.")
        if self.result_ttl <= timedelta(0):
            raise ValueError("Verification result TTL must be positive.")

    @abstractmethod
    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        """Return a provider-safe request; credentials must never be embedded here."""

    @abstractmethod
    async def authenticate(self) -> None:
        """Perform provider authentication without logging credentials."""

    @abstractmethod
    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str
    ) -> Mapping[str, object]:
        """Execute a provider request and return its response for normalization."""

    @abstractmethod
    def normalize_response(
        self,
        request: VerificationRequest,
        provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        """Map only allow-listed provider fields into the normalized domain model."""

    def map_error(self, error: Exception) -> tuple[VerificationStatus, str]:
        """Map failures to safe domain outcomes without retaining exception text."""
        if isinstance(error, ProviderNotConfiguredError):
            return VerificationStatus.UNAVAILABLE, "PROVIDER_NOT_CONFIGURED"
        if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
            return VerificationStatus.ERROR, "PROVIDER_TIMEOUT"
        return VerificationStatus.ERROR, "PROVIDER_ERROR"

    async def verify(self, request: VerificationRequest) -> VerificationResult:
        if request.verification_type != self.verification_type:
            raise ValueError(
                f"{self.__class__.__name__} cannot process {request.verification_type.value}."
            )

        checked_at = datetime.now(timezone.utc)
        try:
            if not self.configured:
                raise ProviderNotConfiguredError(
                    f"No provider configured for {self.verification_type.value}."
                )
            normalized = self.normalize_request(request)
            await self.authenticate()
            provider_response = await asyncio.wait_for(
                self.execute(normalized, request.idempotency_key),
                timeout=self.timeout_seconds,
            )
            result = self.normalize_response(request, provider_response, checked_at)
            if result.case_id != request.case_id or (
                result.verification_request_id != request.verification_request_id
            ):
                raise ValueError("Adapter result is not bound to its verification request.")
            if result.verification_type != request.verification_type:
                raise ValueError("Adapter result type does not match its verification request.")
            return result.model_copy(update={"source_trust_level": SourceTrustLevel.SERVER_NORMALIZED})
        except Exception as exc:
            status, error_code = self.map_error(exc)
            return VerificationResult(
                case_id=request.case_id,
                verification_request_id=request.verification_request_id,
                verification_type=request.verification_type,
                provider_id=self.provider_id,
                adapter_version=self.adapter_version,
                status=status,
                checked_at=checked_at,
                expires_at=checked_at + self.result_ttl,
                error_code=error_code,
                normalization_metadata={"adapter_configured": self.configured},
                source_trust_level=SourceTrustLevel.SERVER_NORMALIZED,
            )


class KYCAdapter(VerificationAdapter):
    verification_type = VerificationType.KYC


class SanctionsPEPAdapter(VerificationAdapter):
    verification_type: VerificationType

    def __init__(self, verification_type: VerificationType) -> None:
        if verification_type not in {VerificationType.SANCTIONS, VerificationType.PEP}:
            raise ValueError("SanctionsPEPAdapter supports only SANCTIONS or PEP.")
        self.verification_type = verification_type
        super().__init__()


class FraudAdapter(VerificationAdapter):
    verification_type = VerificationType.FRAUD


class UBOAdapter(VerificationAdapter):
    verification_type = VerificationType.UBO


class UnconfiguredKYCAdapter(KYCAdapter):
    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        raise ProviderNotConfiguredError("KYC provider is not configured.")

    async def authenticate(self) -> None:
        raise ProviderNotConfiguredError("KYC provider is not configured.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str
    ) -> Mapping[str, object]:
        raise ProviderNotConfiguredError("KYC provider is not configured.")

    def normalize_response(
        self,
        request: VerificationRequest,
        provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        raise ProviderNotConfiguredError("KYC provider is not configured.")


class UnconfiguredSanctionsPEPAdapter(SanctionsPEPAdapter):
    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        raise ProviderNotConfiguredError("Sanctions/PEP provider is not configured.")

    async def authenticate(self) -> None:
        raise ProviderNotConfiguredError("Sanctions/PEP provider is not configured.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str
    ) -> Mapping[str, object]:
        raise ProviderNotConfiguredError("Sanctions/PEP provider is not configured.")

    def normalize_response(
        self,
        request: VerificationRequest,
        provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        raise ProviderNotConfiguredError("Sanctions/PEP provider is not configured.")


class UnconfiguredFraudAdapter(FraudAdapter):
    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        raise ProviderNotConfiguredError("Fraud provider is not configured.")

    async def authenticate(self) -> None:
        raise ProviderNotConfiguredError("Fraud provider is not configured.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str
    ) -> Mapping[str, object]:
        raise ProviderNotConfiguredError("Fraud provider is not configured.")

    def normalize_response(
        self,
        request: VerificationRequest,
        provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        raise ProviderNotConfiguredError("Fraud provider is not configured.")


class UnconfiguredUBOAdapter(UBOAdapter):
    def normalize_request(self, request: VerificationRequest) -> Mapping[str, object]:
        raise ProviderNotConfiguredError("UBO provider is not configured.")

    async def authenticate(self) -> None:
        raise ProviderNotConfiguredError("UBO provider is not configured.")

    async def execute(
        self, normalized_request: Mapping[str, object], idempotency_key: str
    ) -> Mapping[str, object]:
        raise ProviderNotConfiguredError("UBO provider is not configured.")

    def normalize_response(
        self,
        request: VerificationRequest,
        provider_response: Mapping[str, object],
        checked_at: datetime,
    ) -> VerificationResult:
        raise ProviderNotConfiguredError("UBO provider is not configured.")


def default_unconfigured_adapters() -> dict[VerificationType, VerificationAdapter]:
    """Return explicit unavailable adapters; this function never fabricates a clear result."""
    adapters: dict[VerificationType, VerificationAdapter] = {
        VerificationType.KYC: UnconfiguredKYCAdapter(),
        VerificationType.SANCTIONS: UnconfiguredSanctionsPEPAdapter(VerificationType.SANCTIONS),
        VerificationType.PEP: UnconfiguredSanctionsPEPAdapter(VerificationType.PEP),
        VerificationType.FRAUD: UnconfiguredFraudAdapter(),
        VerificationType.UBO: UnconfiguredUBOAdapter(),
    }
    return adapters
