"""Persist structured document evidence and append-only reviewer corrections.

Revision ID: 0009_document_evidence_persistence
Revises: 0008_ubo_verification
"""

from alembic import op

revision = "0009_document_evidence_persistence"
down_revision = "0008_ubo_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE document_extractions
            ADD COLUMN extracted_text_pages_json JSONB,
            ADD COLUMN extraction_version VARCHAR
        """
    )
    op.execute(
        """
        CREATE TABLE document_extracted_tables (
            table_id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL REFERENCES document_extractions(document_id) ON DELETE CASCADE,
            document_sha256 VARCHAR NOT NULL,
            page_number INTEGER NOT NULL CHECK (page_number >= 1),
            table_index INTEGER NOT NULL CHECK (table_index >= 0),
            headers_json JSONB NOT NULL,
            rows_json JSONB NOT NULL,
            cell_provenance_json JSONB NOT NULL,
            extractor_version VARCHAR NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT uq_document_extracted_table_index UNIQUE (document_id, table_index)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_document_extracted_tables_document_page "
        "ON document_extracted_tables (document_id, page_number)"
    )
    op.execute(
        """
        CREATE TABLE document_field_corrections (
            correction_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
            document_id TEXT NOT NULL REFERENCES document_extractions(document_id) ON DELETE CASCADE,
            field_path VARCHAR NOT NULL,
            target_page_number INTEGER NOT NULL CHECK (target_page_number >= 1),
            target_cell_ref VARCHAR,
            bbox_json JSONB,
            original_value_json JSONB,
            corrected_value_json JSONB NOT NULL,
            correction_reason TEXT NOT NULL,
            reviewer_user_id VARCHAR NOT NULL,
            created_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_document_field_corrections_case_document "
        "ON document_field_corrections (case_id, document_id)"
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM document_extracted_tables)
               OR EXISTS (SELECT 1 FROM document_field_corrections) THEN
                RAISE EXCEPTION 'Cannot downgrade while persisted document evidence exists';
            END IF;
        END $$
        """
    )
    op.execute("DROP INDEX ix_document_field_corrections_case_document")
    op.execute("DROP TABLE document_field_corrections")
    op.execute("DROP INDEX ix_document_extracted_tables_document_page")
    op.execute("DROP TABLE document_extracted_tables")
    op.execute(
        """
        ALTER TABLE document_extractions
            DROP COLUMN extraction_version,
            DROP COLUMN extracted_text_pages_json
        """
    )
