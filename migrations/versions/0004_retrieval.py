"""Store versioned report evidence. Catalog visibility also controls evidence reads."""
from alembic import op

revision = "0004_retrieval"
down_revision = "0003_department_catalog"


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("""
        CREATE TABLE reporting.evidence (
            evidence_id text PRIMARY KEY,
            report_id text NOT NULL REFERENCES reporting.report_catalog,
            content text NOT NULL,
            content_hash text NOT NULL,
            catalog_revision text NOT NULL,
            embedding vector(384) NOT NULL,
            terms tsvector GENERATED ALWAYS AS
                (to_tsvector('english', content)) STORED
        )
    """)
    op.execute("ALTER TABLE reporting.evidence ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY visible_report_evidence ON reporting.evidence
        FOR SELECT TO fin_report_api USING (
            EXISTS (SELECT FROM reporting.report_catalog AS visible_report
                    WHERE visible_report.report_id = evidence.report_id)
        )
    """)
    op.execute("GRANT SELECT ON reporting.evidence TO fin_report_api")


def downgrade():
    op.execute("DROP TABLE reporting.evidence")
