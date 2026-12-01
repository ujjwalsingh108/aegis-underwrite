"""Capture the existing seven-table decision/case ledger without dropping data.

Revision ID: 0001_baseline
Revises:
"""

from alembic import op

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


_BASELINE_SQL = (
    """
    CREATE TABLE IF NOT EXISTS decisions (
        decision_id TEXT PRIMARY KEY,
        application_id TEXT NOT NULL,
        decision TEXT NOT NULL,
        decided_at TIMESTAMPTZ NOT NULL,
        decided_by TEXT NOT NULL,
        request_id TEXT,
        record JSONB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_decisions_decided_at "
    "ON decisions (decided_at DESC, decision_id DESC)",
    "CREATE INDEX IF NOT EXISTS ix_decisions_application "
    "ON decisions (application_id, decided_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_decisions_decision "
    "ON decisions (decision, decided_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS document_extractions (
        document_id TEXT PRIMARY KEY,
        uploaded_by TEXT NOT NULL,
        filename TEXT NOT NULL,
        content_type TEXT NOT NULL,
        object_key TEXT NOT NULL,
        extracted_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        candidates JSONB NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN ('PENDING_CONFIRMATION', 'CONFIRMED')),
        decision_id TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_document_extractions_expiry "
    "ON document_extractions (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS application_cases (
        case_id TEXT PRIMARY KEY,
        applicant_id TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        state TEXT NOT NULL CHECK (state IN
            ('DRAFT', 'EVIDENCE_UPLOADED', 'CONFIRMED', 'EVALUATED', 'FINALIZED')),
        active_snapshot_id TEXT,
        final_decision_id TEXT UNIQUE REFERENCES decisions(decision_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_documents (
        case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
        document_id TEXT NOT NULL UNIQUE
            REFERENCES document_extractions(document_id) ON DELETE CASCADE,
        linked_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (case_id, document_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_input_snapshots (
        snapshot_id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
        confirmed_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        snapshot JSONB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_case_input_snapshots_expiry "
    "ON case_input_snapshots (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS case_evaluations (
        snapshot_id TEXT PRIMARY KEY
            REFERENCES case_input_snapshots(snapshot_id) ON DELETE CASCADE,
        evaluation_id TEXT NOT NULL UNIQUE,
        evaluation JSONB NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_protected_rejections (
        case_id TEXT PRIMARY KEY REFERENCES application_cases(case_id) ON DELETE CASCADE
    )
    """,
)


def upgrade() -> None:
    for statement in _BASELINE_SQL:
        op.execute(statement)


def downgrade() -> None:
    # This is an adoption/baseline migration. Its downgrade must never remove legacy data.
    pass
