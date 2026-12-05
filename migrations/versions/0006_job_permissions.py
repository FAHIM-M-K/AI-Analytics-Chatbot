"""Give job persistence its own database role, separate from the audit writer."""
from alembic import op

revision = "0006_job_permissions"
down_revision = "0005_investigations"


def upgrade():
    op.execute("REVOKE SELECT, INSERT, UPDATE ON app.investigation FROM fin_audit_writer")
    # Roles are shared across databases in a PostgreSQL cluster.
    op.execute("""
        DO $$ BEGIN
            CREATE ROLE fin_job_store NOLOGIN;
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute("GRANT USAGE ON SCHEMA app TO fin_job_store")
    op.execute("GRANT SELECT, INSERT, UPDATE ON app.investigation TO fin_job_store")


def downgrade():
    op.execute("REVOKE SELECT, INSERT, UPDATE ON app.investigation FROM fin_job_store")
    op.execute("REVOKE USAGE ON SCHEMA app FROM fin_job_store")
    op.execute("GRANT SELECT, INSERT, UPDATE ON app.investigation TO fin_audit_writer")
