from pathlib import Path

from alembic import op

revision = "0001_billing"
down_revision = None


def upgrade():
    sql = Path(__file__).resolve().parents[1] / "sql" / "0001_billing.sql"
    op.execute(sql.read_text(encoding="utf-8"))


def downgrade():
    for table in ("payment_attempt", "invoice_line", "invoice", "daily_usage",
                  "subscription_term", "account"):
        op.execute(f"DROP TABLE ingestion.{table}")
    for schema in ("app", "reporting", "ingestion"):
        op.execute(f"DROP SCHEMA {schema}")
