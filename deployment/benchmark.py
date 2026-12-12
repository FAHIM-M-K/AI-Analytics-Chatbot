"""Run the controlled Compose benchmark and capture load, queue and query evidence."""
import csv
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from deployment.stack import BASE_URL, COMPOSE, database, wait_for_gateway

OUTPUT = Path(".local/sprint8-load")
TOKENS = OUTPUT / "tokens.json"
QUEUE = """
SELECT now(), count(*) FILTER (WHERE state='queued'), count(*) FILTER (WHERE state='running'),
       count(*) FILTER (WHERE state='succeeded'), count(*) FILTER (WHERE state='failed'),
       coalesce(extract(epoch FROM now()-min(created_at) FILTER (WHERE state='queued')),0)
FROM app.investigation;
"""


def configure(apis, workers, model_fails=False):
    subprocess.run(COMPOSE + [
        "up", "-d", "--wait", "--no-build", "--scale", f"api={apis}", "--scale", f"worker={workers}",
    ], env={**os.environ, "MODEL_FAIL": str(int(model_fails)), "FINLYTICS_TELEMETRY": "1"}, check=True)
    wait_for_gateway()


def exercise(name, workload, users):
    print(f"Running {name} with {users} concurrent users", flush=True)
    subprocess.run([sys.executable, "-m", "deployment.smoke", "--tokens", str(TOKENS)], check=True)
    args = [
        sys.executable, "-m", "locust", "-f", "deployment/locustfile.py", "--headless",
        "--host", BASE_URL, "-u", str(users), "-r", "4", "-t", "30s",
        "--stop-timeout", "65", "--exit-code-on-error", "0", "--csv", str(OUTPUT / name),
    ]
    env = {**os.environ, "LOAD_WORKLOAD": workload, "LOAD_TOKEN_FILE": str(TOKENS)}
    try:
        with subprocess.Popen(args, env=env) as process, (
            OUTPUT / f"{name}-queue.csv"
        ).open("w", encoding="utf-8", newline="") as queue:
            writer = csv.writer(queue)
            writer.writerow(["timestamp", "queued", "running", "succeeded", "failed", "oldest_queued_seconds"])
            while process.poll() is None:
                writer.writerow(database(QUEUE).split("|"))
                time.sleep(3)
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, args)
    finally:
        TOKENS.unlink(missing_ok=True)


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    docker = subprocess.check_output(["docker", "info", "--format", "{{.NCPU}} CPUs, {{.MemTotal}} bytes RAM"], text=True).strip()
    fixtures = database("SELECT (SELECT count(*) FROM ingestion.account), (SELECT count(*) FROM ingestion.daily_usage)")
    metadata = {"host": platform.platform(), "docker_engine": docker, "accounts_usage_rows": fixtures,
                "load_duration_seconds": 30, "stub_delay_seconds": os.getenv("MODEL_DELAY_SECONDS", "0.75"),
                "acceptance_p95_ms_target": 500, "unexpected_error_rate_target": 0.01}
    (OUTPUT / "environment.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    query_plan = database("""
        BEGIN READ ONLY;
        SELECT set_config('fin.issuer',issuer,true), set_config('fin.subject',subject,true)
        FROM app.employee WHERE team='finance' LIMIT 1;
        SET LOCAL ROLE fin_report_api;
        EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM reporting.overages('2026-10-01','2026-11-10T00:00:00Z');
        ROLLBACK;
    """)
    (OUTPUT / "overages-query-plan.txt").write_text(query_plan, encoding="utf-8")
    try:
        configure(1, 1)
        exercise("baseline-readers", "readers", 12)
        exercise("baseline-investigations", "investigations", 8)
        configure(1, 2)
        exercise("two-workers", "investigations", 8)
        exercise("one-api-streams", "streams", 8)
        configure(2, 2)
        exercise("two-api-readers", "readers", 12)
        exercise("two-api-investigations", "investigations", 8)
        exercise("two-api-streams", "streams", 8)
        configure(2, 2, model_fails=True)
        exercise("provider-outage", "mixed", 4)
        configure(2, 2)
        subprocess.run(COMPOSE + ["stop", "redis"], check=True)
        exercise("cache-outage", "mixed", 4)
    finally:
        try:
            with (OUTPUT / "telemetry.log").open("w", encoding="utf-8") as telemetry_log:
                subprocess.run(COMPOSE + ["logs", "--no-color", "api", "worker"], stdout=telemetry_log)
        finally:
            configure(1, 1)


if __name__ == "__main__":
    main()
