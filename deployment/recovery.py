"""Rehearse a PostgreSQL restore beside an isolated Finlytics release."""

import argparse
from functools import partial
from tempfile import TemporaryFile
from time import monotonic
from uuid import uuid4

from .stack import run_compose

SNAPSHOT = """
SELECT version_num FROM public.alembic_version;
SELECT cutoff, last_month FROM app.dataset;
SELECT count(*), sum(amount) FROM ingestion.revenue_entries;
SELECT count(*), sum(amount) FROM ingestion.expense_entries;
SELECT count(*), md5(string_agg(md5(id::text || answer::text), '' ORDER BY id))
FROM app.investigation WHERE state = 'succeeded';
"""


def read_access(query, database, audience):
    return query(
        database,
        f"""
        BEGIN;
        SELECT set_config('fin.issuer', issuer, true) IS NOT NULL,
               set_config('fin.subject', subject, true) IS NOT NULL
        FROM app.analytics_identity WHERE audience = '{audience}'
        ORDER BY issuer, subject LIMIT 1;
        SET LOCAL ROLE fin_report_api;
        SELECT evidence_id FROM reporting.evidence ORDER BY evidence_id;
        ROLLBACK;
        """,
    ).splitlines()


def rehearse(postgres, source="finlytics", username="finlytics"):
    """Restore within the same cluster so the existing database roles are available."""
    target = f"finlytics_restore_{uuid4().hex[:12]}"
    login = ("--username", username)

    def query(database, statement):
        return postgres(
            "psql",
            *login,
            "--dbname",
            database,
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
            capture_output=True,
            text=True,
        ).stdout.strip()

    expected = query(source, SNAPSHOT)
    finance = read_access(query, source, "finance")
    sales = read_access(query, source, "sales")
    if (
        expected.splitlines()[-1].split("|")[0] == "0"
        or "pipeline-review-v1.manager-review" not in finance
        or "pipeline-review-v1.manager-review" in sales
        or "pipeline-review-v1.handoff" not in sales
    ):
        raise RuntimeError("Expected completed investigations and demo evidence grants before backup")

    with TemporaryFile() as archive:
        postgres("pg_dump", *login, "--format=custom", source, stdout=archive)
        archive.seek(0)
        postgres("createdb", *login, "--template=template0", target)
        try:
            started = monotonic()
            postgres(
                "pg_restore",
                *login,
                "--single-transaction",
                "--dbname",
                target,
                stdin=archive,
            )
            if query(target, SNAPSHOT) != expected or any(
                read_access(query, target, audience) != visible
                for audience, visible in (("finance", finance), ("sales", sales))
            ):
                raise RuntimeError("Restored totals, saved investigations or evidence access differ")
            print(f"Restore verified in {monotonic() - started:.1f}s")
        finally:
            postgres("dropdb", *login, target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="finlytics")
    args = parser.parse_args()

    rehearse(partial(run_compose, args.project, "exec", "-T", "db"))
