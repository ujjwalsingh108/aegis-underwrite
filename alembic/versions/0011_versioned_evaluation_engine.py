"""Persist versioned, idempotent case evaluations.

Revision ID: 0011_versioned_evaluation_engine
Revises: 0010_human_review_workflow
"""

from alembic import op

revision = "0011_versioned_evaluation_engine"
down_revision = "0010_human_review_workflow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE case_evaluations ADD COLUMN case_id TEXT"
    )
    op.execute(
        """
        UPDATE case_evaluations AS evaluations
        SET case_id = snapshots.case_id
        FROM case_input_snapshots AS snapshots
        WHERE evaluations.snapshot_id = snapshots.snapshot_id
        """
    )
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM case_evaluations WHERE case_id IS NULL) THEN
                RAISE EXCEPTION 'Cannot backfill case_evaluations.case_id from snapshots';
            END IF;
        END $$
        """
    )
    op.execute(
        """
        ALTER TABLE case_evaluations
            ALTER COLUMN case_id SET NOT NULL,
            ADD CONSTRAINT fk_case_evaluations_case
                FOREIGN KEY (case_id) REFERENCES application_cases(case_id) ON DELETE CASCADE,
            ADD COLUMN policy_version VARCHAR(64) NOT NULL DEFAULT 'legacy-unversioned',
            ADD COLUMN rules_hash VARCHAR(64) NOT NULL DEFAULT '',
            ADD COLUMN idempotency_key VARCHAR(128)
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_case_evaluations_idempotency "
        "ON case_evaluations (case_id, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL"
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM case_evaluations
                WHERE policy_version <> 'legacy-unversioned'
                   OR rules_hash <> ''
                   OR idempotency_key IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade while versioned evaluations exist';
            END IF;
        END $$
        """
    )
    op.execute("DROP INDEX uq_case_evaluations_idempotency")
    op.execute(
        """
        ALTER TABLE case_evaluations
            DROP CONSTRAINT fk_case_evaluations_case,
            DROP COLUMN idempotency_key,
            DROP COLUMN rules_hash,
            DROP COLUMN policy_version,
            DROP COLUMN case_id
        """
    )
