"""Extend fraud verification and index forensic lookups.

Revision ID: 0007_fraud_assessment
Revises: 0006_sanctions_pep_screening
"""

from alembic import op

revision = "0007_fraud_assessment"
down_revision = "0006_sanctions_pep_screening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX ix_document_extractions_sha256_checksum ON document_extractions (sha256_checksum)")
    op.execute("CREATE INDEX ix_application_cases_applicant_created ON application_cases (applicant_id, created_at)")
    op.execute(
        """
        ALTER TABLE verification_results DROP CONSTRAINT ck_verification_result_type_status,
            ADD CONSTRAINT ck_verification_result_type_status CHECK (
                (verification_type = 'KYC' AND status IN
                    ('PENDING','VERIFIED','FAILED','NEEDS_REVIEW','UNAVAILABLE','ERROR','EXPIRED'))
                OR (verification_type IN ('SANCTIONS','PEP') AND status IN
                    ('PENDING','CLEAR','MATCH','POTENTIAL_MATCH','NEEDS_REVIEW','UNAVAILABLE','ERROR','EXPIRED'))
                OR (verification_type = 'FRAUD' AND status IN
                    ('PENDING','CLEAR','MATCH','POTENTIAL_MATCH','VERIFIED','FAILED','NEEDS_REVIEW','UNAVAILABLE','ERROR','EXPIRED'))
                OR (verification_type = 'UBO' AND status IN
                    ('PENDING','VERIFIED','FAILED','NEEDS_REVIEW','UNAVAILABLE','ERROR','EXPIRED'))
            ),
            DROP CONSTRAINT verification_results_review_status_check,
            ADD CONSTRAINT verification_results_review_status_check CHECK
                (review_status IN ('NOT_REQUIRED','PENDING','NEEDS_REVIEW','CONFIRMED',
                                   'CONFIRMED_FRAUD','REJECTED','CLEARED_BY_COMPLIANCE'))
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


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM verification_results
                       WHERE (verification_type = 'FRAUD' AND status = 'VERIFIED')
                          OR review_status = 'CONFIRMED_FRAUD')
               OR EXISTS (SELECT 1 FROM verification_triage_records WHERE decision = 'CONFIRM_FRAUD') THEN
                RAISE EXCEPTION 'Cannot downgrade while Phase 6 fraud results or triage exist';
            END IF;
        END $$
        """
    )
    op.execute(
        """
        ALTER TABLE verification_triage_records
            DROP CONSTRAINT verification_triage_records_decision_check,
            ADD CONSTRAINT verification_triage_records_decision_check CHECK
                (decision IN ('CLEAR_FALSE_POSITIVE','CONFIRM_PEP_EDD','CONFIRM_MATCH'))
        """
    )
    op.execute(
        """
        ALTER TABLE verification_results DROP CONSTRAINT ck_verification_result_type_status,
            ADD CONSTRAINT ck_verification_result_type_status CHECK (
                (verification_type = 'KYC' AND status IN
                    ('PENDING','VERIFIED','FAILED','NEEDS_REVIEW','UNAVAILABLE','ERROR','EXPIRED'))
                OR (verification_type IN ('SANCTIONS','PEP') AND status IN
                    ('PENDING','CLEAR','MATCH','POTENTIAL_MATCH','NEEDS_REVIEW','UNAVAILABLE','ERROR','EXPIRED'))
                OR (verification_type = 'FRAUD' AND status IN
                    ('PENDING','CLEAR','MATCH','POTENTIAL_MATCH','FAILED','NEEDS_REVIEW','UNAVAILABLE','ERROR','EXPIRED'))
                OR (verification_type = 'UBO' AND status IN
                    ('PENDING','VERIFIED','FAILED','NEEDS_REVIEW','UNAVAILABLE','ERROR','EXPIRED'))
            ),
            DROP CONSTRAINT verification_results_review_status_check,
            ADD CONSTRAINT verification_results_review_status_check CHECK
                (review_status IN ('NOT_REQUIRED','PENDING','NEEDS_REVIEW','CONFIRMED',
                                   'REJECTED','CLEARED_BY_COMPLIANCE'))
        """
    )
    op.execute("DROP INDEX ix_application_cases_applicant_created")
    op.execute("DROP INDEX ix_document_extractions_sha256_checksum")
