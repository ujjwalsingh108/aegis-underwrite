"""Review queue item construction and SLA defaults."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from src.common.schemas import (
    ReviewEvidenceRef,
    ReviewItemType,
    ReviewPriority,
    ReviewQueueItem,
    ReviewQueueStatus,
)

_SLA_HOURS = {
    ReviewPriority.HIGH: 4,
    ReviewPriority.MEDIUM: 24,
    ReviewPriority.LOW: 72,
}
_FOUR_EYES_TYPES = {
    ReviewItemType.VERIFICATION_NEEDS_REVIEW,
    ReviewItemType.MAKER_CHECKER_APPROVAL,
}


def reviewer_satisfies_four_eyes(
    item_type: ReviewItemType,
    reviewer_user_id: str,
    case_creator_user_id: str,
    initiator_user_id: str | None,
) -> bool:
    if item_type not in _FOUR_EYES_TYPES:
        return True
    return reviewer_user_id not in {case_creator_user_id, initiator_user_id}


def build_review_queue_item(
    *,
    case_id: str,
    item_type: ReviewItemType,
    priority: ReviewPriority,
    source_key: str,
    reason_codes: list[str],
    evidence_refs: list[ReviewEvidenceRef] | None = None,
    snapshot_id: str | None = None,
    initiated_by_user_id: str | None = None,
    now: datetime | None = None,
) -> ReviewQueueItem:
    created_at = now or datetime.now(timezone.utc)
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("Review queue timestamps must be timezone-aware.")
    if not source_key.strip():
        raise ValueError("Review queue items require a source key.")
    return ReviewQueueItem(
        review_item_id=str(uuid4()),
        case_id=case_id,
        snapshot_id=snapshot_id,
        item_type=item_type,
        priority=priority,
        status=ReviewQueueStatus.OPEN,
        reason_codes=reason_codes,
        evidence_refs=evidence_refs or [],
        assigned_to_user_id=None,
        sla_due_at=created_at + timedelta(hours=_SLA_HOURS[priority]),
        resolution_disposition=None,
        resolution_notes=None,
        resolved_by_user_id=None,
        resolved_at=None,
        created_at=created_at,
        source_key=source_key,
        initiated_by_user_id=initiated_by_user_id,
    )
