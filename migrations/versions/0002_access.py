from pathlib import Path

from alembic import op

revision = "0002_access"
down_revision = "0001_billing"
SQL = Path(__file__).resolve().parents[1] / "sql"


def upgrade():
    # Execute literal SQL so Alembic does not interpret PostgreSQL syntax as binds.
    for name in ("0002_access.sql", "0002_reports.sql"):
        op.get_bind().exec_driver_sql((SQL / name).read_text(encoding="utf-8"))


def downgrade():
    for report, signature in (("activation", "timestamptz,timestamptz,timestamptz"),
                              ("overages", "date,timestamptz"),
                              ("recovery", "timestamptz,timestamptz,timestamptz")):
        op.execute(f"DROP FUNCTION reporting.{report}({signature})")
    for table in ("invoice_line", "payment_attempt", "invoice", "daily_usage", "subscription_term"):
        op.execute(f"DROP POLICY report_scope ON ingestion.{table}")
        op.execute(f"ALTER TABLE ingestion.{table} DISABLE ROW LEVEL SECURITY")
    op.execute("DROP FUNCTION reporting.assigned(text), reporting.employee_team()")
    op.execute("DROP TABLE app.report_access, app.assignment, app.employee")
    for role in ("fin_report_api", "fin_audit_writer", "fin_report_owner"):
        op.execute(f"DROP OWNED BY {role}")
        op.execute(f"DROP ROLE {role}")
