"""Persist atomic finalization metadata and enforce append-only decisions.

Revision ID: 0012_atomic_finalization_ledger
Revises: 0011_versioned_evaluation_engine
"""

from alembic import op

revision = "0012_atomic_finalization_ledger"
down_revision = "0011_versioned_evaluation_engine"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE decisions
            ADD COLUMN case_id VARCHAR,
            ADD COLUMN snapshot_id VARCHAR,
            ADD COLUMN evaluation_id VARCHAR,
            ADD COLUMN policy_version VARCHAR(64) NOT NULL DEFAULT 'legacy-unversioned',
            ADD COLUMN rules_hash VARCHAR(64) NOT NULL DEFAULT '',
            ADD COLUMN verification_result_ids_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN finalized_by_user_id VARCHAR,
            ADD COLUMN idempotency_key VARCHAR(128)
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_decisions_case_idempotency "
        "ON decisions (case_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_decisions_evaluation_id "
        "ON decisions (evaluation_id) WHERE evaluation_id IS NOT NULL"
    )
    op.execute(
        """
        CREATE FUNCTION prevent_decision_mutation() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Finalized decision records are append-only';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_decisions_append_only
        BEFORE UPDATE OR DELETE ON decisions
        FOR EACH ROW EXECUTE FUNCTION prevent_decision_mutation()
        """
    )
    op.execute(
        """
        ALTER TABLE document_extractions
            DROP CONSTRAINT document_extractions_status_check,
            ADD CONSTRAINT ck_document_extraction_status
                CHECK (status IN ('PENDING_CONFIRMATION', 'CONFIRMED', 'FINALIZED'))
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM decisions
                WHERE case_id IS NOT NULL
                   OR snapshot_id IS NOT NULL
                   OR evaluation_id IS NOT NULL
                   OR idempotency_key IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade while finalized decision provenance exists';
            END IF;
        END $$
        """
    )
    op.execute("DROP TRIGGER trg_decisions_append_only ON decisions")
    op.execute("DROP FUNCTION prevent_decision_mutation()")
    op.execute("DROP INDEX uq_decisions_evaluation_id")
    op.execute("DROP INDEX uq_decisions_case_idempotency")
    op.execute(
        """
        ALTER TABLE decisions
            DROP COLUMN idempotency_key,
            DROP COLUMN finalized_by_user_id,
            DROP COLUMN verification_result_ids_json,
            DROP COLUMN rules_hash,
            DROP COLUMN policy_version,
            DROP COLUMN evaluation_id,
            DROP COLUMN snapshot_id,
            DROP COLUMN case_id
        """
    )
    op.execute(
        """
        ALTER TABLE document_extractions
            DROP CONSTRAINT ck_document_extraction_status,
            ADD CONSTRAINT document_extractions_status_check
                CHECK (status IN ('PENDING_CONFIRMATION', 'CONFIRMED'))
        """
    )
