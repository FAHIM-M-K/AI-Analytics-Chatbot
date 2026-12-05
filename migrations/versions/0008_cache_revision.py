"""Version cached snapshots and carry trace context through the queue."""

from alembic import op

revision = "0008_cache_revision"
down_revision = "0007_job_lifecycle"
TABLES = [
    "ingestion." + name
    for name in (
        "invoice",
        "invoice_line",
        "payment_attempt",
        "account",
        "daily_usage",
        "subscription_term",
    )
]
TABLES += ["reporting.report_catalog", "reporting.evidence"]


def upgrade():
    op.execute("""
        ALTER TABLE app.investigation ADD COLUMN traceparent text, ADD COLUMN refresh_cutoff timestamptz;
        CREATE TABLE reporting.cache_revision (namespace uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            revision bigint NOT NULL DEFAULT 1);
        INSERT INTO reporting.cache_revision DEFAULT VALUES;
        GRANT SELECT ON reporting.cache_revision TO fin_report_api;
        CREATE FUNCTION reporting.advance_cache_revision() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        BEGIN UPDATE reporting.cache_revision SET revision=revision+1; RETURN NULL; END $$;
        REVOKE ALL ON FUNCTION reporting.advance_cache_revision() FROM PUBLIC;
        CREATE TABLE app.investigation_audit (
            investigation_id uuid NOT NULL, recorded_at timestamptz NOT NULL DEFAULT now(),
            department text NOT NULL, outcome text NOT NULL, evidence_ids jsonb, catalog_revision text
        );
        GRANT INSERT ON app.investigation_audit TO fin_job_store;
    """)
    for table in TABLES:
        op.execute(
            f"CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision()"
        )


def downgrade():
    for table in TABLES:
        op.execute(f"DROP TRIGGER advance_cache_revision ON {table}")
    op.execute(
        "DROP FUNCTION reporting.advance_cache_revision(); DROP TABLE reporting.cache_revision, app.investigation_audit; ALTER TABLE app.investigation DROP COLUMN traceparent, DROP COLUMN refresh_cutoff"
    )
