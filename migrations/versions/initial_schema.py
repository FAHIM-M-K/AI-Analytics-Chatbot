"""Initial sales and spending schema, including reporting and access controls."""

from pathlib import Path

from alembic import op

# Retain the original head ID so already-upgraded databases remain valid.
revision = "evidence_access"
down_revision = None


def upgrade():
    directory = Path(__file__).parents[1] / "sql"
    for filename in ("schema.sql", "reporting.sql", "security.sql"):
        script = (directory / filename).read_text(encoding="utf-8")
        if op.get_context().as_sql:
            op.get_context().impl.static_output(script)
        else:
            op.get_bind().exec_driver_sql(script)


def downgrade():
    raise RuntimeError("Restore the matching database backup to roll back")
