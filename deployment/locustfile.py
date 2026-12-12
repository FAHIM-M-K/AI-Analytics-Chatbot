"""Exercise authenticated report reads and asynchronous finance investigations."""
import itertools
import json
import os
import time
from pathlib import Path
from uuid import uuid4

from gevent import sleep, spawn
from locust import HttpUser, between, task

from deployment.smoke import QUESTIONS, WINDOW

WORKLOAD = os.getenv("LOAD_WORKLOAD", "investigations")
TOKEN_FILE = Path(os.getenv("LOAD_TOKEN_FILE", ".local/release-tokens.json"))
REPORT_DATES = {"month": "2026-10-01", "cutoff": "2026-11-10T00:00:00Z"}
roles = itertools.cycle(QUESTIONS)


class Employee(HttpUser):
    wait_time = between(0.3, 0.7)

    def on_start(self):
        self.role = "finance" if WORKLOAD == "readers" else next(roles)
        self.client.headers.update({"Authorization": "Bearer " + json.loads(TOKEN_FILE.read_text())[self.role]})

    @task
    def use_application(self):
        if WORKLOAD == "readers" or (WORKLOAD == "mixed" and self.role == "finance"):
            self.client.get("/v1/reports/overages", params=REPORT_DATES, name="read report")
        else:
            self.investigate()

    def investigate(self):
        key = str(uuid4())
        started = time.monotonic()
        question = f"{QUESTIONS[self.role]} {WINDOW}"
        with self.client.post(
            "/v1/investigations",
            headers={"Idempotency-Key": key},
            json={"question": question},
            name="accept investigation",
            catch_response=True,
        ) as accepted:
            if accepted.status_code in (429, 503) and "Retry-After" in accepted.headers:
                accepted.failure("admission backpressure")
                return
            if accepted.status_code != 202:
                accepted.failure(f"unexpected HTTP {accepted.status_code}")
                return
            path = accepted.json()["status_url"]
        stream = spawn(self.watch_events, path) if WORKLOAD == "streams" else None
        try:
            self.wait_for_result(path, started)
        finally:
            if stream is not None:
                stream.kill()

    def watch_events(self, path):
        with self.client.get(path + "/events", stream=True, timeout=(3, 20),
                             name="open progress stream", catch_response=True) as response:
            if not response.ok:
                response.failure(f"stream returned HTTP {response.status_code}")
                return
            for _ in response.iter_lines():
                pass

    def wait_for_result(self, path, started):
        failure = "job did not complete in 60 seconds"
        while time.monotonic() - started < 60:
            sleep(1)
            result = self.client.get(path, name="check progress")
            if not result.ok:
                failure = f"status returned HTTP {result.status_code}"
                break
            job = result.json()
            if job["state"] in ("running", "queued"):
                continue
            answer = job.get("answer") or {}
            if job["state"] == "succeeded" and answer.get("status") == "answered" and answer.get("evidence_ids"):
                failure = None
            else:
                failure = answer.get("status") or job["state"]
            break
        self.environment.events.request.fire(
            request_type="JOB", name="verified answer", response_time=(time.monotonic() - started) * 1000,
            response_length=0, exception=RuntimeError(failure) if failure else None,
        )
