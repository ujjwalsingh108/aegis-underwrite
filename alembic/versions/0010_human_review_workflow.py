"""Persist human review queue and exception workflow.

Revision ID: 0010_human_review_workflow
Revises: 0009_document_evidence_persistence
"""

from alembic import op

revision = "0010_human_review_workflow"
down_revision = "0009_document_evidence_persistence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE review_queue_items (
            review_item_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
            snapshot_id TEXT,
            item_type VARCHAR NOT NULL,
            priority VARCHAR NOT NULL,
            status VARCHAR NOT NULL,
            reason_codes_json JSONB NOT NULL,
            evidence_refs_json JSONB NOT NULL,
            assigned_to_user_id VARCHAR,
            sla_due_at TIMESTAMPTZ NOT NULL,
            resolution_disposition VARCHAR,
            resolution_notes TEXT,
            resolved_by_user_id VARCHAR,
            resolved_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL,
            source_key VARCHAR NOT NULL,
            initiated_by_user_id VARCHAR,
            CONSTRAINT uq_review_queue_case_source UNIQUE (case_id, source_key)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_review_queue_status_priority_sla "
        "ON review_queue_items (status, priority, sla_due_at)"
    )
    op.execute(
        "CREATE INDEX ix_review_queue_case_id ON review_queue_items (case_id)"
    )
    op.execute(
        "CREATE INDEX ix_review_queue_assigned_user "
        "ON review_queue_items (assigned_to_user_id)"
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM review_queue_items) THEN
                RAISE EXCEPTION 'Cannot downgrade while review queue items exist';
            END IF;
        END $$
        """
    )
    op.execute("DROP INDEX ix_review_queue_assigned_user")
    op.execute("DROP INDEX ix_review_queue_case_id")
    op.execute("DROP INDEX ix_review_queue_status_priority_sla")
    op.execute("DROP TABLE review_queue_items")
