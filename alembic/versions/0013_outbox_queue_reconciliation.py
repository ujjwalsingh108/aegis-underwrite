"""Add transactional outbox and system audit actor support.

Revision ID: 0013_outbox_queue_reconciliation
Revises: 0012_atomic_finalization_ledger
"""

from alembic import op

revision = "0013_outbox_queue_reconciliation"
down_revision = "0012_atomic_finalization_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE outbox_events (
            event_id VARCHAR(64) PRIMARY KEY,
            aggregate_type VARCHAR(64) NOT NULL,
            aggregate_id VARCHAR(128) NOT NULL,
            event_type VARCHAR(64) NOT NULL,
            idempotency_key VARCHAR(160) NOT NULL UNIQUE,
            payload_json JSONB NOT NULL,
            status VARCHAR(32) NOT NULL CHECK (
                status IN ('PENDING', 'PROCESSING', 'DELIVERED', 'FAILED_RETRYABLE', 'DEAD_LETTER')
            ),
            attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
            max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
            next_attempt_at TIMESTAMPTZ NOT NULL,
            last_error_code VARCHAR(128),
            created_at TIMESTAMPTZ NOT NULL,
            delivered_at TIMESTAMPTZ
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_outbox_events_status_next_attempt "
        "ON outbox_events (status, next_attempt_at)"
    )
    op.execute(
        "CREATE INDEX ix_outbox_events_aggregate "
        "ON outbox_events (aggregate_type, aggregate_id)"
    )
    op.execute("ALTER TABLE security_audit_events ALTER COLUMN actor_user_id DROP NOT NULL")
    op.execute(
        "ALTER TABLE security_audit_events "
        "DROP CONSTRAINT security_audit_events_actor_role_check"
    )
    op.execute(
        """
        ALTER TABLE security_audit_events
        ADD CONSTRAINT ck_security_audit_actor
        CHECK (
            (actor_role IN ('ADMIN', 'UNDERWRITER', 'SENIOR_UNDERWRITER', 'CHECKER', 'AUDITOR')
                AND actor_user_id IS NOT NULL)
            OR (actor_role = 'SYSTEM' AND actor_user_id IS NULL)
        )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM security_audit_events WHERE actor_role = 'SYSTEM'
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade while system audit events exist';
            END IF;
        END $$
        """
    )
    op.execute("DROP TABLE outbox_events")
    op.execute("ALTER TABLE security_audit_events DROP CONSTRAINT ck_security_audit_actor")
    op.execute("ALTER TABLE security_audit_events ALTER COLUMN actor_user_id SET NOT NULL")
    op.execute(
        """
        ALTER TABLE security_audit_events
        ADD CONSTRAINT security_audit_events_actor_role_check
        CHECK (actor_role IN ('ADMIN', 'UNDERWRITER', 'SENIOR_UNDERWRITER', 'CHECKER', 'AUDITOR'))
        """
    )
