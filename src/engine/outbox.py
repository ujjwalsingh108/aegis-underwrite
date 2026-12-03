"""Transactional outbox contracts and delivery worker."""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Protocol

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from src.common.config import AppSettings, settings
from src.common.telemetry import metrics_registry

logger = logging.getLogger(__name__)

OUTBOX_PAYLOAD_KEYS = frozenset({
    "case_id", "snapshot_id", "evaluation_id", "decision_id", "result_id",
    "status", "disposition", "policy_version", "verification_type", "occurred_at",
    "request_id", "correlation_id",
})
_METRIC_EVENT_TYPES = {
    "CASE_EVALUATED", "CASE_FINALIZED", "FRAUD_LOCK_TRIGGERED", "SANCTIONS_LOCK_TRIGGERED",
}


def _metric_event_type(event_type: str) -> str:
    return event_type if event_type in _METRIC_EVENT_TYPES else "other"


class OutboxStatus(str, Enum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    DELIVERED = "DELIVERED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    DEAD_LETTER = "DEAD_LETTER"


class OutboxEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    aggregate_type: str = Field(..., min_length=1, max_length=64)
    aggregate_id: str = Field(..., min_length=1, max_length=128)
    event_type: str = Field(..., min_length=1, max_length=64)
    idempotency_key: str = Field(..., min_length=1, max_length=160)
    payload_json: dict[str, Any]
    status: OutboxStatus = OutboxStatus.PENDING
    attempt_count: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=5, ge=1)
    next_attempt_at: AwareDatetime
    last_error_code: str | None = Field(default=None, max_length=128)
    created_at: AwareDatetime
    delivered_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_minimized_payload(self) -> "OutboxEvent":
        if set(self.payload_json) - OUTBOX_PAYLOAD_KEYS or not all(
            isinstance(value, str) for value in self.payload_json.values()
        ):
            raise ValueError("Outbox payload contains data outside the minimized field allowlist.")
        return self


class OutboxSink(Protocol):
    async def deliver(self, event: OutboxEvent) -> None: ...


class OutboxRepository(Protocol):
    async def claim_due_outbox_events(
        self, now: datetime, limit: int, lease_seconds: int = 60
    ) -> list[OutboxEvent]: ...

    async def mark_outbox_event_delivered(
        self, event_id: str, delivered_at: datetime
    ) -> None: ...

    async def record_outbox_event_failure(
        self, event_id: str, error_code: str, failed_at: datetime
    ) -> OutboxEvent: ...


class LoggingOutboxSink:
    """Default sink when downstream delivery is not configured."""

    async def deliver(self, event: OutboxEvent) -> None:
        logger.info(
            "outbox_event_observed",
            extra={
                "event_id": event.event_id,
                "aggregate_id": event.aggregate_id,
                "event_type": event.event_type,
            },
        )


class WebhookOutboxSink:
    def __init__(self, url: str, *, timeout_seconds: float = 5.0):
        if not url.startswith("https://"):
            raise ValueError("Outbox webhooks must use HTTPS.")
        if timeout_seconds <= 0 or timeout_seconds > 30:
            raise ValueError("Outbox webhook timeout must be between 0 and 30 seconds.")
        self._url = url
        self._timeout_seconds = timeout_seconds

    async def deliver(self, event: OutboxEvent) -> None:
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            response = await client.post(
                self._url,
                headers={"X-Idempotency-Key": event.idempotency_key},
                json={
                    "event_id": event.event_id,
                    "aggregate_type": event.aggregate_type,
                    "aggregate_id": event.aggregate_id,
                    "event_type": event.event_type,
                    "payload": event.payload_json,
                    "created_at": event.created_at.isoformat(),
                },
            )
            response.raise_for_status()


def create_outbox_sink(cfg: AppSettings | None = None) -> OutboxSink:
    cfg = cfg or settings
    if cfg.outbox_webhook_url is None:
        return LoggingOutboxSink()
    return WebhookOutboxSink(cfg.outbox_webhook_url.get_secret_value())


class OutboxDispatcher:
    def __init__(self, repository: OutboxRepository, sink: OutboxSink):
        self._repository = repository
        self._sink = sink

    async def dispatch_due(
        self, *, limit: int = 100, now: datetime | None = None
    ) -> dict[str, int]:
        if limit < 1 or limit > 1000:
            raise ValueError("Outbox batch size must be between 1 and 1000.")
        current_time = now or datetime.now(timezone.utc)
        if current_time.utcoffset() is None:
            raise ValueError("Outbox dispatch time must include a timezone.")
        events = await self._repository.claim_due_outbox_events(
            current_time, limit, lease_seconds=60
        )
        counts = {"claimed": len(events), "delivered": 0, "retryable": 0, "dead_lettered": 0}
        for event in events:
            event_type = _metric_event_type(event.event_type)
            metrics_registry.inc_counter(
                "aegis_outbox_events_total",
                {"event_type": event_type, "status": OutboxStatus.PROCESSING.value},
            )
            try:
                await self._sink.deliver(event)
            except Exception as exc:
                error_code = type(exc).__name__[:128] or "SINK_ERROR"
                logger.warning(
                    "outbox_delivery_failed",
                    extra={"event_id": event.event_id, "error_type": error_code},
                )
                updated = await self._repository.record_outbox_event_failure(
                    event.event_id, error_code, current_time
                )
                metrics_registry.inc_counter(
                    "aegis_outbox_events_total",
                    {"event_type": event_type, "status": updated.status.value},
                )
                key = (
                    "dead_lettered"
                    if updated.status == OutboxStatus.DEAD_LETTER
                    else "retryable"
                )
                counts[key] += 1
                if updated.status == OutboxStatus.DEAD_LETTER:
                    metrics_registry.inc_counter(
                        "aegis_outbox_dead_letter_total", {"event_type": event_type}
                    )
            else:
                await self._repository.mark_outbox_event_delivered(
                    event.event_id, current_time
                )
                metrics_registry.inc_counter(
                    "aegis_outbox_events_total",
                    {"event_type": event_type, "status": OutboxStatus.DELIVERED.value},
                )
                counts["delivered"] += 1
        return counts


class InMemoryOutboxStore:
    """Small concurrency-safe outbox implementation for unit tests."""

    def __init__(self, events: list[OutboxEvent] | None = None):
        self.events = {event.event_id: event for event in events or []}
        self.audit_events: list[Any] = []
        self._lock = asyncio.Lock()

    async def enqueue(self, event: OutboxEvent) -> OutboxEvent:
        async with self._lock:
            existing = next(
                (
                    item
                    for item in self.events.values()
                    if item.idempotency_key == event.idempotency_key
                ),
                None,
            )
            if existing is not None:
                return existing
            self.events[event.event_id] = event
            return event

    async def claim_due_outbox_events(
        self, now: datetime, limit: int, lease_seconds: int = 60
    ) -> list[OutboxEvent]:
        async with self._lock:
            for event in list(self.events.values()):
                if (
                    event.status == OutboxStatus.PROCESSING
                    and event.next_attempt_at <= now
                    and event.attempt_count >= event.max_attempts
                ):
                    self.events[event.event_id] = event.model_copy(update={
                        "status": OutboxStatus.DEAD_LETTER,
                        "last_error_code": event.last_error_code or "MAX_ATTEMPTS",
                    })
                    self._append_dead_letter_audit(event.event_id, now, "MAX_ATTEMPTS")
            due = sorted(
                (
                    event
                    for event in self.events.values()
                    if event.status in {
                        OutboxStatus.PENDING,
                        OutboxStatus.FAILED_RETRYABLE,
                        OutboxStatus.PROCESSING,
                    }
                    and event.next_attempt_at <= now
                    and event.attempt_count < event.max_attempts
                ),
                key=lambda event: (event.next_attempt_at, event.created_at),
            )[:limit]
            claimed = []
            for event in due:
                updated = event.model_copy(update={
                    "status": OutboxStatus.PROCESSING,
                    "attempt_count": event.attempt_count + 1,
                    "next_attempt_at": now + timedelta(seconds=lease_seconds),
                })
                self.events[event.event_id] = updated
                claimed.append(updated)
            return claimed

    async def mark_outbox_event_delivered(
        self, event_id: str, delivered_at: datetime
    ) -> None:
        async with self._lock:
            event = self.events[event_id]
            self.events[event_id] = event.model_copy(update={
                "status": OutboxStatus.DELIVERED,
                "delivered_at": delivered_at,
            })

    async def record_outbox_event_failure(
        self, event_id: str, error_code: str, failed_at: datetime
    ) -> OutboxEvent:
        async with self._lock:
            event = self.events[event_id]
            dead_letter = event.attempt_count >= event.max_attempts
            updated = event.model_copy(update={
                "status": (
                    OutboxStatus.DEAD_LETTER
                    if dead_letter
                    else OutboxStatus.FAILED_RETRYABLE
                ),
                "last_error_code": error_code,
                "next_attempt_at": (
                    failed_at
                    if dead_letter
                    else failed_at + timedelta(
                        seconds=min(3600, 2 ** event.attempt_count * 15)
                    )
                ),
            })
            self.events[event_id] = updated
            if dead_letter:
                self._append_dead_letter_audit(event_id, failed_at, error_code)
            return updated

    def _append_dead_letter_audit(
        self, event_id: str, occurred_at: datetime, error_code: str
    ) -> None:
        from src.common.identity_schemas import AuditActorRole, SecurityAuditEvent

        self.audit_events.append(SecurityAuditEvent(
            event_id=str(uuid.uuid4()),
            event_type="OUTBOX_EVENT_DEAD_LETTERED",
            actor_user_id=None,
            actor_role=AuditActorRole.SYSTEM,
            target_id=event_id,
            outcome="DEAD_LETTERED",
            mfa_verified=False,
            metadata={"error_code": error_code},
            created_at=occurred_at,
        ))
