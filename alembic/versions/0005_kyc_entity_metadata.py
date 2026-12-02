"""Persist deterministic Indian KYC classification on application cases.

Revision ID: 0005_kyc_entity_metadata
Revises: 0004_document_security_quarantine
"""

from alembic import op

revision = "0005_kyc_entity_metadata"
down_revision = "0004_document_security_quarantine"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE application_cases
            ADD COLUMN decoded_entity_type VARCHAR,
            ADD COLUMN ubo_required BOOLEAN NOT NULL DEFAULT TRUE
        """
    )
    op.execute(
        """
        ALTER TABLE verification_results
            DROP CONSTRAINT verification_results_source_trust_level_check,
            ADD CONSTRAINT ck_verification_result_source_trust_level
                CHECK (source_trust_level IN
                    ('UNTRUSTED', 'SERVER_NORMALIZED', 'SYSTEM_DETERMINISTIC'))
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE verification_results
            DROP CONSTRAINT ck_verification_result_source_trust_level,
            ADD CONSTRAINT verification_results_source_trust_level_check
                CHECK (source_trust_level IN ('UNTRUSTED', 'SERVER_NORMALIZED'))
        """
    )
    op.execute(
        """
        ALTER TABLE application_cases
            DROP COLUMN ubo_required,
            DROP COLUMN decoded_entity_type
        """
    )
