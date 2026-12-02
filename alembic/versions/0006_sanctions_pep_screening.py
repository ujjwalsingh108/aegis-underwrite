"""Add sanctions protections and compliance triage.

Revision ID: 0006_sanctions_pep_screening
Revises: 0005_kyc_entity_metadata
"""

from alembic import op

revision = "0006_sanctions_pep_screening"
down_revision = "0005_kyc_entity_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE case_protected_rejections
            ADD COLUMN protection_type VARCHAR NOT NULL DEFAULT 'FRAUD',
            ADD COLUMN reason_code VARCHAR,
            ADD CONSTRAINT ck_case_protection_type
                CHECK (protection_type IN ('FRAUD', 'SANCTIONS_MATCH'))
        """
    )
    op.execute(
        """
        ALTER TABLE verification_results
            DROP CONSTRAINT verification_results_review_status_check,
            ADD CONSTRAINT verification_results_review_status_check CHECK
                (review_status IN ('NOT_REQUIRED', 'PENDING', 'NEEDS_REVIEW', 'CONFIRMED',
                                   'REJECTED', 'CLEARED_BY_COMPLIANCE'))
        """
    )
    op.execute(
        """
        CREATE TABLE verification_triage_records (
            triage_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
            verification_result_id TEXT NOT NULL,
            decision TEXT NOT NULL CHECK
                (decision IN ('CLEAR_FALSE_POSITIVE', 'CONFIRM_PEP_EDD', 'CONFIRM_MATCH')),
            rationale TEXT NOT NULL CHECK (length(trim(rationale)) > 0),
            reviewer_user_id TEXT NOT NULL,
            reviewer_role TEXT NOT NULL CHECK (reviewer_role IN ('SENIOR_UNDERWRITER', 'ADMIN')),
            mfa_verified BOOLEAN NOT NULL CHECK (mfa_verified),
            created_at TIMESTAMPTZ NOT NULL,
            FOREIGN KEY (case_id, verification_result_id)
                REFERENCES verification_results(case_id, verification_result_id) ON DELETE CASCADE
        )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM verification_triage_records)
               OR EXISTS (SELECT 1 FROM verification_results
                          WHERE review_status IN ('NEEDS_REVIEW', 'CLEARED_BY_COMPLIANCE'))
               OR EXISTS (SELECT 1 FROM case_protected_rejections
                          WHERE protection_type = 'SANCTIONS_MATCH') THEN
                RAISE EXCEPTION 'Cannot downgrade while sanctions or triage records exist';
            END IF;
        END $$
        """
    )
    op.execute("DROP TABLE verification_triage_records")
    op.execute(
        """
        ALTER TABLE verification_results
            DROP CONSTRAINT verification_results_review_status_check,
            ADD CONSTRAINT verification_results_review_status_check CHECK
                (review_status IN ('NOT_REQUIRED', 'PENDING', 'CONFIRMED', 'REJECTED'))
        """
    )
    op.execute(
        """
        ALTER TABLE case_protected_rejections DROP CONSTRAINT ck_case_protection_type,
            DROP COLUMN reason_code, DROP COLUMN protection_type
        """
    )
