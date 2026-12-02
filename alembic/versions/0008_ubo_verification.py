"""Persist resolved beneficial owners and UBO triage decisions.

Revision ID: 0008_ubo_verification
Revises: 0007_fraud_assessment
"""

from alembic import op

revision = "0008_ubo_verification"
down_revision = "0007_fraud_assessment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE case_beneficial_owners (
            owner_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
            verification_result_id TEXT NOT NULL,
            full_name TEXT NOT NULL,
            pan_masked VARCHAR NOT NULL,
            pan_sha256 VARCHAR NOT NULL,
            dob DATE NOT NULL,
            nationality VARCHAR NOT NULL,
            ownership_type VARCHAR NOT NULL CHECK
                (ownership_type IN ('DIRECT', 'INDIRECT', 'CONTROL', 'SMO')),
            effective_ownership_pct NUMERIC(6,3) NOT NULL,
            chain_depth INTEGER NOT NULL CHECK (chain_depth >= 0),
            watchlist_status VARCHAR NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT ck_beneficial_owner_ownership_pct
                CHECK (effective_ownership_pct >= 0 AND effective_ownership_pct <= 100),
            CONSTRAINT fk_beneficial_owner_result
                FOREIGN KEY (case_id, verification_result_id)
                REFERENCES verification_results(case_id, verification_result_id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX ix_case_beneficial_owners_case_id ON case_beneficial_owners (case_id)")
    op.execute(
        "CREATE INDEX ix_case_beneficial_owners_result_id "
        "ON case_beneficial_owners (verification_result_id)"
    )
    op.execute(
        """
        ALTER TABLE verification_triage_records
            DROP CONSTRAINT verification_triage_records_decision_check,
            ADD CONSTRAINT verification_triage_records_decision_check CHECK
                (decision IN ('CLEAR_FALSE_POSITIVE','CONFIRM_PEP_EDD','CONFIRM_MATCH',
                              'CONFIRM_FRAUD','CONFIRM_SMO_OR_GAP','REJECT_UBO'))
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM case_beneficial_owners)
               OR EXISTS (SELECT 1 FROM verification_triage_records
                          WHERE decision IN ('CONFIRM_SMO_OR_GAP', 'REJECT_UBO')) THEN
                RAISE EXCEPTION 'Cannot downgrade while UBO ownership records or triage exist';
            END IF;
        END $$
        """
    )
    op.execute(
        """
        ALTER TABLE verification_triage_records
            DROP CONSTRAINT verification_triage_records_decision_check,
            ADD CONSTRAINT verification_triage_records_decision_check CHECK
                (decision IN ('CLEAR_FALSE_POSITIVE','CONFIRM_PEP_EDD','CONFIRM_MATCH','CONFIRM_FRAUD'))
        """
    )
    op.execute("DROP INDEX ix_case_beneficial_owners_result_id")
    op.execute("DROP INDEX ix_case_beneficial_owners_case_id")
    op.execute("DROP TABLE case_beneficial_owners")
