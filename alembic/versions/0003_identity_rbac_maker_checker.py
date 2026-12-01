"""Add individual identities and durable maker-checker controls.

Revision ID: 0003_identity_rbac_maker_checker
Revises: 0002_verification_persistence
"""

from alembic import op

revision = "0003_identity_rbac_maker_checker"
down_revision = "0002_verification_persistence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE users (
            user_id TEXT PRIMARY KEY,
            external_subject TEXT NOT NULL UNIQUE,
            email TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN
                ('ADMIN', 'UNDERWRITER', 'SENIOR_UNDERWRITER', 'CHECKER', 'AUDITOR')),
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            mfa_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute("CREATE INDEX ix_users_role_active ON users (role, is_active)")
    op.execute(
        """
        CREATE TABLE revoked_tokens (
            jti TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
            expires_at TIMESTAMPTZ NOT NULL,
            revoked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute("CREATE INDEX ix_revoked_tokens_expiry ON revoked_tokens (expires_at)")
    op.execute(
        """
        CREATE TABLE maker_checker_requests (
            request_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES application_cases(case_id) ON DELETE CASCADE,
            action_type TEXT NOT NULL CHECK (action_type IN
                ('INCOME_EVIDENCE_OVERRIDE', 'POLICY_EXCEPTION_OVERRIDE')),
            payload_json JSONB NOT NULL,
            status TEXT NOT NULL CHECK (status IN
                ('PENDING', 'APPROVED', 'REJECTED', 'EXPIRED')),
            maker_user_id TEXT NOT NULL REFERENCES users(user_id),
            maker_reason TEXT NOT NULL CHECK (length(trim(maker_reason)) > 0),
            checker_user_id TEXT REFERENCES users(user_id),
            checker_reason TEXT,
            created_at TIMESTAMPTZ NOT NULL,
            decided_at TIMESTAMPTZ,
            expires_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT ck_maker_checker_distinct_users
                CHECK (checker_user_id IS NULL OR checker_user_id <> maker_user_id),
            CONSTRAINT ck_maker_checker_expiry CHECK (expires_at > created_at),
            CONSTRAINT ck_maker_checker_decision_shape CHECK (
                (status = 'PENDING' AND checker_user_id IS NULL AND decided_at IS NULL)
                OR
                (status <> 'PENDING' AND decided_at IS NOT NULL)
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_maker_checker_case_created "
        "ON maker_checker_requests (case_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_maker_checker_pending_expiry "
        "ON maker_checker_requests (expires_at) WHERE status = 'PENDING'"
    )
    op.execute(
        """
        CREATE TABLE security_audit_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            actor_user_id TEXT NOT NULL REFERENCES users(user_id),
            actor_role TEXT NOT NULL CHECK (actor_role IN
                ('ADMIN', 'UNDERWRITER', 'SENIOR_UNDERWRITER', 'CHECKER', 'AUDITOR')),
            case_id TEXT REFERENCES application_cases(case_id) ON DELETE SET NULL,
            target_id TEXT,
            outcome TEXT NOT NULL,
            mfa_verified BOOLEAN NOT NULL,
            request_id TEXT,
            metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_security_audit_events_actor_created "
        "ON security_audit_events (actor_user_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_security_audit_events_case_created "
        "ON security_audit_events (case_id, created_at DESC)"
    )
    op.execute(
        """
        CREATE FUNCTION reject_security_audit_mutation() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'security_audit_events is append-only';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_security_audit_append_only
        BEFORE UPDATE OR DELETE ON security_audit_events
        FOR EACH ROW EXECUTE FUNCTION reject_security_audit_mutation()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_security_audit_append_only ON security_audit_events")
    op.execute("DROP FUNCTION reject_security_audit_mutation()")
    op.execute("DROP TABLE security_audit_events")
    op.execute("DROP TABLE maker_checker_requests")
    op.execute("DROP TABLE revoked_tokens")
    op.execute("DROP TABLE users")
