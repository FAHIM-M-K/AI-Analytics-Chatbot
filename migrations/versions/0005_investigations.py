"""Store investigation requests, worker leases and completed answers."""

from alembic import op

revision = "0005_investigations"
down_revision = "0004_retrieval"


def upgrade():
    op.execute("""
        CREATE TABLE app.investigation (
            id uuid PRIMARY KEY, issuer text NOT NULL, subject text NOT NULL,
            department text NOT NULL, required_reports text[] NOT NULL,
            request_key text NOT NULL, question text NOT NULL,
            parent_id uuid REFERENCES app.investigation(id),
            state text NOT NULL DEFAULT 'queued'
                CHECK (state IN ('queued','running','completed','failed')),
            created_at timestamptz NOT NULL DEFAULT now(),
            lease_until timestamptz, lease_id uuid, attempts integer NOT NULL DEFAULT 0,
            answer jsonb,
            UNIQUE (issuer, subject, request_key)
        )
    """)
    op.execute(
        "CREATE INDEX investigation_queue ON app.investigation(created_at) WHERE state IN ('queued','running')"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON app.investigation TO fin_audit_writer")


def downgrade():
    op.execute("DROP TABLE app.investigation")
