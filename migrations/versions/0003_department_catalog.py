"""Grant department-wide report access and filter the catalog in PostgreSQL."""
from alembic import op

revision = "0003_department_catalog"
down_revision = "0002_access"


def usage_policy(condition):
    for table in ("daily_usage", "subscription_term"):
        op.execute(f"ALTER POLICY report_scope ON ingestion.{table} USING ({condition})")


def upgrade():
    op.execute("""
        CREATE TABLE reporting.report_catalog (
            report_id text PRIMARY KEY,
            title text NOT NULL,
            department text NOT NULL CHECK (department IN ('product', 'finance', 'payments'))
        )
    """)
    op.execute("""
        INSERT INTO reporting.report_catalog VALUES
            ('activation', 'Customer activation by plan', 'product'),
            ('overages', 'Usage overages and collections', 'finance'),
            ('recovery', 'Recovery of unpaid invoices', 'payments')
    """)
    op.execute("ALTER TABLE reporting.report_catalog ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY department_reports ON reporting.report_catalog
        FOR SELECT TO fin_report_api USING (department = reporting.employee_team())
    """)
    op.execute("GRANT SELECT ON reporting.report_catalog TO fin_report_api")
    op.execute("""
        ALTER POLICY report_scope ON ingestion.invoice
        USING (reporting.employee_team() IN ('finance', 'payments'))
    """)
    usage_policy("reporting.employee_team() IN ('product', 'finance')")
    # Child rows still inherit visibility from their invoice. Keep legacy mappings
    # for rollback only. No active policy consults them.
    op.execute("REVOKE SELECT ON app.assignment FROM fin_report_owner")
    op.execute("ALTER TABLE app.assignment RENAME TO retired_assignment")
    op.execute("DROP FUNCTION reporting.assigned(text)")


def downgrade():
    op.execute("ALTER TABLE app.retired_assignment RENAME TO assignment")
    op.execute("GRANT SELECT ON app.assignment TO fin_report_owner")
    op.execute("""
        CREATE FUNCTION reporting.assigned(target text) RETURNS boolean
        LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
            SELECT EXISTS (
                SELECT FROM app.assignment WHERE account_id = target
                AND issuer = current_setting('fin.issuer', true)
                AND subject = current_setting('fin.subject', true)
            )
        $$
    """)
    op.execute("ALTER FUNCTION reporting.assigned(text) OWNER TO fin_report_owner")
    op.execute("REVOKE ALL ON FUNCTION reporting.assigned(text) FROM PUBLIC")
    op.execute("ALTER POLICY report_scope ON ingestion.invoice USING (reporting.assigned(account_id))")
    usage_policy("reporting.employee_team() = 'product' OR reporting.assigned(account_id)")
    op.execute("DROP TABLE reporting.report_catalog")
