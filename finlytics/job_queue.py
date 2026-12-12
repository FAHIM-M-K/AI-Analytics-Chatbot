"""Short database transactions for claiming, recovering and finishing investigations."""

import json
import os
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from .telemetry import admission_lock_wait

ACTIVE_CLAIM = """id=:id AND state='running' AND lease_id=:lease
                   AND lease_until > clock_timestamp() AND deadline > clock_timestamp()"""


class ClaimLost(Exception):
    pass


class ProviderBusy(Exception):
    pass


class ProviderRequestTooLarge(Exception):
    pass


def admit(conn, employee, request_key=None):
    # Serialize only submission transactions. All API replicas share this lock.
    started = monotonic()
    try:
        conn.execute(text("SELECT pg_advisory_xact_lock(5190501)"))
    finally:
        admission_lock_wait.record(monotonic() - started)
    if request_key is not None and conn.scalar(
        text("""
        SELECT EXISTS (SELECT FROM app.investigation
        WHERE issuer=:issuer AND subject=:subject AND request_key=:key)
    """),
        {**employee, "key": request_key},
    ):
        return
    recent = conn.scalar(
        text("""SELECT count(*) FROM app.investigation
        WHERE issuer=:issuer AND subject=:subject AND created_at > now()-interval '1 minute'
    """),
        employee,
    )
    if recent >= int(os.getenv("JOBS_PER_USER_MINUTE", "10")):
        raise HTTPException(
            429, "Submission limit reached", headers={"Retry-After": "60"}
        )
    active = conn.scalar(
        text("""SELECT count(*) FROM app.investigation
        WHERE state IN ('queued','running') AND deadline > now()""")
    )
    if active >= int(os.getenv("MAX_ACTIVE_JOBS", "100")):
        raise HTTPException(
            503, "Investigation queue full", headers={"Retry-After": "5"}
        )


def reserve_model_call(store, messages):
    # UTF-8 bytes conservatively bound message tokens. Include tool schema and output.
    tokens = len(json.dumps(messages, ensure_ascii=False).encode()) + 4000
    token_limit = int(os.getenv("MODEL_TOKENS_PER_MINUTE", "60000"))
    if tokens > token_limit:
        raise ProviderRequestTooLarge()
    with store.begin() as conn:
        conn.execute(
            text(
                "DELETE FROM app.provider_budget WHERE minute < now()-interval '2 minutes'"
            )
        )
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
            raise ProviderBusy()


def claim(store):
    with store.begin() as conn:
        conn.execute(
            text("""UPDATE app.investigation SET state='expired', answer=NULL,
            checkpoint=NULL, lease_id=NULL, lease_until=NULL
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


def change(store, job, assignment, params=None, stage=None):
    values = {"id": job["id"], "lease": job["lease_id"], **(params or {})}
    with store.begin() as conn:
        if stage:
            assignment += ", event_number=event_number+1"
        number = conn.scalar(
            text(
                f"UPDATE app.investigation SET {assignment} WHERE {ACTIVE_CLAIM} RETURNING event_number"
            ),
            values,
        )
        if number is None:
            raise ClaimLost()
        if "answer" in values:
            answer = json.loads(values["answer"])
            conn.execute(text("""INSERT INTO app.investigation_audit
                (investigation_id,department,outcome,evidence_ids,catalog_revision)
                VALUES (:id,:team,:outcome,CAST(:ids AS jsonb),:catalog)"""),
                {"id":job["id"],"team":job["department"],"outcome":answer.get("status",values["state"]),
                 "ids":json.dumps(answer.get("evidence_ids",[])), "catalog":answer.get("catalog_revision")})
        if stage:
            conn.execute(
                text("INSERT INTO app.investigation_event VALUES (:id,:number,:stage)"),
                {"id": job["id"], "number": number, "stage": stage},
            )


def heartbeat(store, job):
    change(store, job, "lease_until=clock_timestamp()+interval '30 seconds'")


def progress(store, job, stage, action=None):
    change(
        store,
        job,
        "checkpoint=COALESCE(CAST(:action AS jsonb),checkpoint)",
        {"action": action.model_dump_json() if action else None},
        stage,
    )


def finish(store, job, state, answer):
    change(
        store,
        job,
        "state=:state, answer=CAST(:answer AS jsonb), checkpoint=NULL, lease_until=NULL, lease_id=NULL",
        {"state": state, "answer": json.dumps(answer)},
    )
