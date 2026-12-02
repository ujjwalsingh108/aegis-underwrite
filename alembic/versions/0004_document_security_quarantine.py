"""Add malware-scan and quarantine metadata to document extractions.

Revision ID: 0004_document_security_quarantine
Revises: 0003_identity_rbac_maker_checker
"""

from alembic import op

revision = "0004_document_security_quarantine"
down_revision = "0003_identity_rbac_maker_checker"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE document_extractions
            ADD COLUMN sha256_checksum TEXT,
            ADD COLUMN byte_size BIGINT,
            ADD COLUMN scan_status TEXT NOT NULL DEFAULT 'PENDING'
                CHECK (scan_status IN ('PENDING', 'CLEAN', 'INFECTED', 'SCAN_ERROR')),
            ADD COLUMN scanner_version TEXT,
            ADD COLUMN scan_threat_name TEXT,
            ADD COLUMN scanned_at TIMESTAMPTZ,
            ADD COLUMN quarantine_object_key TEXT,
            ADD CONSTRAINT ck_document_extraction_byte_size
                CHECK (byte_size IS NULL OR byte_size >= 0),
            ADD CONSTRAINT ck_document_extraction_sha256
                CHECK (sha256_checksum IS NULL OR sha256_checksum ~ '^[0-9a-f]{64}$')
        """
    )
    op.execute(
        "CREATE INDEX ix_document_extractions_scan_expiry "
        "ON document_extractions (scan_status, expires_at)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_document_extractions_scan_expiry")
    op.execute(
        """
        ALTER TABLE document_extractions
            DROP CONSTRAINT ck_document_extraction_sha256,
            DROP CONSTRAINT ck_document_extraction_byte_size,
            DROP COLUMN quarantine_object_key,
            DROP COLUMN scanned_at,
            DROP COLUMN scan_threat_name,
            DROP COLUMN scanner_version,
            DROP COLUMN scan_status,
            DROP COLUMN byte_size,
            DROP COLUMN sha256_checksum
        """
    )
