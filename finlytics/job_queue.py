"""Short database transactions for claiming, recovering and finishing investigations."""

import json
import os
from datetime import UTC, datetime
from functools import partial
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from . import admission
from .telemetry import (
    admission_lock_wait,
    completion_duration,
    completions,
    span,
    throttled,
    retries,
)

ACTIVE_CLAIM = """id=:id AND state='running' AND lease_id=:lease
                   AND lease_until > clock_timestamp() AND deadline > clock_timestamp()"""


TERMINAL_STATES = ("succeeded", "failed", "cancelled", "expired")
MAX_PROVIDER_CALLS = 3  # Also enforced by app.provider_attempt.number.


class ClaimLost(Exception):
    pass


class ProviderBusy(Exception):
    pass


class ProviderRequestTooLarge(Exception):
    pass


class ProviderAttemptsExhausted(Exception):
    pass


def admit(conn, job_id):
    # Serialize only submission transactions. All API replicas share this lock.
    started = monotonic()
    try:
        conn.execute(text("SELECT pg_advisory_xact_lock(5190501)"))
    finally:
        admission_lock_wait.record(monotonic() - started)
    active = conn.scalar(
        text("""SELECT count(*) FROM app.investigation
        WHERE state IN ('queued','running') AND deadline > now() AND id <> :id"""),
        {"id": job_id},
    )
    if active >= int(os.getenv("MAX_ACTIVE_JOBS", "100")):
        raise HTTPException(503, "Investigation queue full", headers={"Retry-After": "5"})


def reserve_model_call(store, payloads, *, job=None):
    # Count the entire payload including the schema and reserve the requested output.
    tokens = len(json.dumps(payloads, ensure_ascii=False).encode()) + sum(
        payload.get("max_completion_tokens", 0) for payload in payloads
    )
    token_limit = int(os.getenv("MODEL_TOKENS_PER_MINUTE", "60000"))
    if tokens > token_limit:
        raise ProviderRequestTooLarge()
    with store.begin() as conn:
        if job:
            active = conn.scalar(
                text(f"SELECT 1 FROM app.investigation WHERE {ACTIVE_CLAIM} FOR UPDATE"),
                {"id": job["id"], "lease": job["lease_id"]},
            )
            if not active:
                raise ClaimLost()
            attempt = conn.scalar(
                text("""
                SELECT coalesce(max(number), 0) + 1 FROM app.provider_attempt
                WHERE investigation_id = :id
            """),
                {"id": job["id"]},
            )
            if attempt > MAX_PROVIDER_CALLS:
                raise ProviderAttemptsExhausted()
        conn.execute(text("DELETE FROM app.provider_budget WHERE minute < now()-interval '2 minutes'"))
        accepted = conn.scalar(
            text("""
            INSERT INTO app.provider_budget AS b (minute,requests,tokens)
            SELECT date_trunc('minute',now()),1,:tokens WHERE :tokens <= :limit AND :rpm >= 1
            ON CONFLICT (minute) DO UPDATE SET requests=b.requests+1,tokens=b.tokens+:tokens
            WHERE b.requests < :rpm AND b.tokens+:tokens <= :limit RETURNING requests
        """),
            {
                "tokens": tokens,
                "limit": token_limit,
                "rpm": int(os.getenv("MODEL_REQUESTS_PER_MINUTE", "15")),
            },
        )
        if accepted is None:
            throttled.add(1, {"source": "budget"})
            raise ProviderBusy()
        if job:
            conn.execute(
                text("INSERT INTO app.provider_attempt (investigation_id, number) VALUES (:id, :attempt)"),
                {"id": job["id"], "attempt": attempt},
            )
            return partial(record_provider_usage, store, job["id"], attempt)


def record_provider_usage(store, job_id, attempt, usage):
    if not isinstance(usage, dict):
        return
    with store.begin() as conn:
        conn.execute(
            text("""
            UPDATE app.provider_attempt SET input_tokens = :input, output_tokens = :output
            WHERE investigation_id = :id AND number = :attempt
        """),
            {
                "id": job_id,
                "attempt": attempt,
                "input": usage.get("prompt_tokens"),
                "output": usage.get("completion_tokens"),
            },
        )


def claim(store):
    with store.begin() as conn:
        conn.execute(
            text("""UPDATE app.investigation SET state='expired', answer=NULL,
            lease_id=NULL, lease_until=NULL
            WHERE state IN ('queued','running','awaiting_clarification') AND deadline <= now()""")
        )
        conn.execute(
            text("""UPDATE app.investigation SET state='failed', lease_id=NULL,
            lease_until=NULL WHERE state='running' AND lease_until <= now() AND attempts >= 3""")
        )
        row = (
            conn.execute(
                text("""
            WITH candidate AS (SELECT id FROM app.investigation WHERE deadline > now()
                AND ((state='queued' AND available_at <= now()) OR
                     (state='running' AND lease_until <= now()))
                ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
            UPDATE app.investigation j SET state='running', attempts=attempts+1,
                lease_until=clock_timestamp()+interval '30 seconds', lease_id=:lease
            FROM candidate WHERE j.id=candidate.id RETURNING j.*
        """),
                {"lease": uuid4()},
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None


def change(store, job, assignment="", params=None, stage=None):
    values = {"id": job["id"], "lease": job["lease_id"], **(params or {})}
    with store.begin() as conn:
        if stage:
            assignment = ", ".join(filter(None, (assignment, "event_number=event_number+1")))
        number = conn.scalar(
            text(f"UPDATE app.investigation SET {assignment} WHERE {ACTIVE_CLAIM} RETURNING event_number"),
            values,
        )
        if number is None:
            raise ClaimLost()
        if "answer" in values:
            answer = json.loads(values["answer"])
            record_mutation(conn, job["id"], job["department"], answer.get("status", values["state"]), answer)
        if stage:
            conn.execute(
                text("INSERT INTO app.investigation_event VALUES (:id,:number,:stage)"),
                {"id": job["id"], "number": number, "stage": stage},
            )


def requeue(store, job, delay=0, reason=None, *, budget=False):
    # A budget wait does not consume an execution attempt.
    available = "date_trunc('minute', clock_timestamp()) + interval '1 minute'" if budget else "now()"
    attempts = ", attempts=attempts-1" if budget else ""
    change(
        store,
        job,
        f"state='queued', available_at={available}+:delay*interval '1 second', "
        f"checkpoint=CAST(:checkpoint AS jsonb), lease_id=NULL, lease_until=NULL{attempts}",
        {"delay": delay, "checkpoint": json.dumps(job["checkpoint"]) if job.get("checkpoint") else None},
    )
    if reason:
        retries.add(1, {"reason": reason})


def heartbeat(store, job):
    change(store, job, "lease_until=clock_timestamp()+interval '30 seconds'")


def progress(store, job, stage):
    change(store, job, stage=stage)


@span("result.publish")
def finish(store, job, state, answer):
    if state == "awaiting_clarification":
        # A reply reuses this job's provider budget, even after a planner retry.
        with store.connect() as conn:
            calls = conn.scalar(
                text("SELECT count(*) FROM app.provider_attempt WHERE investigation_id=:id"),
                {"id": job["id"]},
            )
        if calls >= MAX_PROVIDER_CALLS or len(job.get("clarifications", [])) >= 3:
            state = "failed"
            answer = {
                "status": "clarification_limit",
                "message": "Please start a new question with the metric, date range and filters. "
                           + (answer.get("message") or ""),
            }
    change(
        store,
        job,
        "state=:state, answer=CAST(:answer AS jsonb), checkpoint=NULL, lease_until=NULL, lease_id=NULL",
        {"state": state, "answer": json.dumps(answer)},
    )
    labels = {"state": state}
    completions.add(1, labels)
    completion_duration.record(max(0, (datetime.now(UTC) - job["created_at"]).total_seconds()), labels)


def owned_job(conn, employee, job_id):
    row = (
        conn.execute(
            text("""
        SELECT * FROM app.investigation WHERE id=:id AND issuer=:issuer AND subject=:subject
    """),
            {**employee, "id": job_id},
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "Investigation not found")
    return row


def record_mutation(conn, job_id, team, outcome, answer=None):
    answer = answer or {}
    conn.execute(
        text("""
        INSERT INTO app.investigation_audit
            (investigation_id,department,outcome,evidence_ids,catalog_revision)
        VALUES (:id,:team,:outcome,CAST(:ids AS jsonb),:catalog)
    """),
        {
            "id": job_id,
            "team": team,
            "outcome": outcome,
            "ids": json.dumps(answer.get("evidence_ids", [])),
            "catalog": answer.get("catalog_revision"),
        },
    )


def enqueue(conn, employee, job, outcome):
    admission.charge(employee)
    admit(conn, job["id"])
    record_mutation(conn, job["id"], job["department"], outcome)
