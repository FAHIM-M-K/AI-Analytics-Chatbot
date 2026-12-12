"""Restore the local release database into a temporary sibling database."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from deployment.stack import COMPOSE, database


def main():
    target = f"finlytics_restore_{uuid4().hex}"
    db_exec = COMPOSE + ["exec", "-T", "db"]
    backup_started = database("SELECT clock_timestamp()")
    with TemporaryDirectory() as directory:
        archive = Path(directory) / "finlytics.dump"
        with archive.open("wb") as backup:
            subprocess.run(db_exec + ["pg_dump", "-U", "finlytics", "-Fc", "finlytics"],
                           stdout=backup, check=True)
        subprocess.run(db_exec + ["createdb", "-U", "finlytics", target], check=True)
        try:
            start = monotonic()
            with archive.open("rb") as backup:
                subprocess.run(db_exec + ["pg_restore", "-U", "finlytics", "--exit-on-error", "-d", target],
                               stdin=backup, check=True)
            seconds = monotonic() - start
            restore_query = """
                SELECT version_num, EXISTS (
                    SELECT FROM app.investigation AS i
                    JOIN app.investigation_audit AS a ON a.investigation_id = i.id
                    WHERE i.state = 'succeeded' AND i.answer->>'status' = 'answered'
                )
                FROM alembic_version
            """
            revision, has_answer = subprocess.check_output(
                db_exec + ["psql", "-XAt", "-U", "finlytics", "-d", target, "-c", restore_query],
                text=True,
            ).strip().split("|")
            assert revision == database("SELECT version_num FROM alembic_version"), revision
            if has_answer != "t":
                raise RuntimeError("Restore has no answered investigation with an audit entry. Run the release smoke test first.")
            print(f"Restored {revision} and an audited answer in {seconds:.2f}s. Backup started {backup_started}.")
        finally:
            subprocess.run(db_exec + ["dropdb", "-U", "finlytics", target], check=True)


if __name__ == "__main__":
    main()
