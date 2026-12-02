"""Persist normalized verification requests, results, and transitions.

Revision ID: 0002_verification_persistence
Revises: 0001_baseline
"""

from alembic import op

revision = "0002_verification_persistence"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE verification_requests (
            verification_request_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
            applicant_id TEXT,
            entity_ref TEXT,
            verification_type TEXT NOT NULL CHECK
                (verification_type IN ('KYC', 'SANCTIONS', 'PEP', 'FRAUD', 'UBO')),
            jurisdiction TEXT NOT NULL DEFAULT 'IN',
            requested_attributes JSONB NOT NULL DEFAULT '{}'::jsonb,
            requesting_service TEXT NOT NULL,
            requested_at TIMESTAMPTZ NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            provider_routing_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            consent_reference TEXT,
            CONSTRAINT ck_verification_request_subject
                CHECK ((applicant_id IS NOT NULL) <> (entity_ref IS NOT NULL)),
            CONSTRAINT uq_verification_request_idempotency
                UNIQUE (case_id, verification_type, idempotency_key),
            CONSTRAINT uq_verification_request_case_id
                UNIQUE (case_id, verification_request_id)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX ix_verification_requests_case_type_requested
            ON verification_requests (case_id, verification_type, requested_at DESC)
        """
    )
    op.execute(
        """
        CREATE TABLE verification_results (
            result_sequence BIGSERIAL PRIMARY KEY,
            verification_result_id TEXT NOT NULL UNIQUE,
            case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
            verification_request_id TEXT NOT NULL,
            verification_type TEXT NOT NULL CHECK
                (verification_type IN ('KYC', 'SANCTIONS', 'PEP', 'FRAUD', 'UBO')),
            provider_id TEXT NOT NULL,
            adapter_version TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN
                ('PENDING', 'CLEAR', 'MATCH', 'POTENTIAL_MATCH', 'VERIFIED', 'FAILED',
                 'NEEDS_REVIEW', 'UNAVAILABLE', 'ERROR', 'EXPIRED')),
            provider_correlation_id TEXT,
            evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
            match_details JSONB NOT NULL DEFAULT '{}'::jsonb,
            checked_at TIMESTAMPTZ NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            review_status TEXT NOT NULL CHECK
                (review_status IN ('NOT_REQUIRED', 'PENDING', 'CONFIRMED', 'REJECTED')),
            normalization_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            error_code TEXT,
            source_trust_level TEXT NOT NULL CHECK
                (source_trust_level IN ('UNTRUSTED', 'SERVER_NORMALIZED')),
            CONSTRAINT ck_verification_result_expiry CHECK (expires_at > checked_at),
            CONSTRAINT ck_verification_result_type_status CHECK (
                (verification_type = 'KYC' AND status IN
                    ('PENDING', 'VERIFIED', 'FAILED', 'NEEDS_REVIEW', 'UNAVAILABLE', 'ERROR', 'EXPIRED'))
                OR
                (verification_type IN ('SANCTIONS', 'PEP') AND status IN
                    ('PENDING', 'CLEAR', 'MATCH', 'POTENTIAL_MATCH', 'NEEDS_REVIEW',
                     'UNAVAILABLE', 'ERROR', 'EXPIRED'))
                OR
                (verification_type = 'FRAUD' AND status IN
                    ('PENDING', 'CLEAR', 'MATCH', 'POTENTIAL_MATCH', 'FAILED',
                     'NEEDS_REVIEW', 'UNAVAILABLE', 'ERROR', 'EXPIRED'))
                OR
                (verification_type = 'UBO' AND status IN
                    ('PENDING', 'VERIFIED', 'FAILED', 'NEEDS_REVIEW', 'UNAVAILABLE', 'ERROR', 'EXPIRED'))
            ),
            CONSTRAINT fk_verification_result_request
                FOREIGN KEY (case_id, verification_request_id)
                REFERENCES verification_requests(case_id, verification_request_id)
                ON DELETE CASCADE,
            CONSTRAINT uq_verification_result_case_id
                UNIQUE (case_id, verification_result_id)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX ix_verification_results_case_type_checked
            ON verification_results (case_id, verification_type, checked_at DESC, result_sequence DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX ix_verification_results_expiry
            ON verification_results (expires_at)
        """
    )
    op.execute(
        """
        CREATE INDEX ix_verification_results_request
            ON verification_results (verification_request_id, result_sequence DESC)
        """
    )
    op.execute(
        """
        CREATE TABLE verification_history (
            history_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
            verification_request_id TEXT NOT NULL,
            verification_result_id TEXT,
            verification_type TEXT NOT NULL CHECK
                (verification_type IN ('KYC', 'SANCTIONS', 'PEP', 'FRAUD', 'UBO')),
            from_status TEXT NOT NULL CHECK (from_status IN
                ('NOT_STARTED', 'PENDING', 'CLEAR', 'MATCH', 'POTENTIAL_MATCH', 'VERIFIED',
                 'FAILED', 'NEEDS_REVIEW', 'UNAVAILABLE', 'ERROR', 'EXPIRED')),
            to_status TEXT NOT NULL CHECK (to_status IN
                ('NOT_STARTED', 'PENDING', 'CLEAR', 'MATCH', 'POTENTIAL_MATCH', 'VERIFIED',
                 'FAILED', 'NEEDS_REVIEW', 'UNAVAILABLE', 'ERROR', 'EXPIRED')),
            changed_at TIMESTAMPTZ NOT NULL,
            changed_by TEXT NOT NULL,
            error_code TEXT,
            CONSTRAINT fk_verification_history_request
                FOREIGN KEY (case_id, verification_request_id)
                REFERENCES verification_requests(case_id, verification_request_id)
                ON DELETE CASCADE,
            CONSTRAINT fk_verification_history_result
                FOREIGN KEY (case_id, verification_result_id)
                REFERENCES verification_results(case_id, verification_result_id)
                ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE INDEX ix_verification_history_case_changed
            ON verification_history (case_id, changed_at DESC, history_id DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE verification_history")
    op.execute("DROP TABLE verification_results")
    op.execute("DROP TABLE verification_requests")
