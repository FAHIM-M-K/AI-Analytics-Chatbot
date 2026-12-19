import asyncio
import json
import time
from datetime import datetime
from uuid import UUID, uuid4

from fastapi import Depends, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from .access import check_scope, permissions
from .contracts import Question
from .job_queue import TERMINAL_STATES, enqueue, owned_job, record_mutation
from .telemetry import carrier, tracer


class InvestigationRequest(Question):
    parent_id: UUID | None = None
    thread_id: UUID | None = None
    refresh_cutoff: AwareDatetime | None = None


class ClarificationReply(Question):
    prompt_version: int


# Filter by the current employee and effective report permissions.
VISIBLE_JOBS = """issuer=:issuer AND subject=:subject AND department=:team
    AND access_scope=:access_scope AND required_reports <@ CAST(:reports AS text[])"""


JOB_DETAIL = """id, question, state, answer, parent_id, clarifications,
    event_number AS prompt_version, created_at"""


def scoped_parameters(employee, scope):
    team, reports, access_scope = scope
    return {**employee, "team": team, "reports": reports, "access_scope": access_scope}


def register_routes(app, db, store, identify):
    def list_visible(employee, statement, **parameters):
        params = scoped_parameters(employee, permissions(db, employee))
        with store.connect() as conn:
            rows = conn.execute(text(statement), params | parameters).mappings()
            return [dict(row) for row in rows]

    def require_visible_job(conn, employee, job_id):
        job = owned_job(conn, employee, job_id)
        check_scope(job, permissions(db, employee))
        return job

    @app.get("/v1/conversations")
    def list_conversations(employee=Depends(identify)):
        return list_visible(
            employee,
            f"""
            SELECT thread_id AS id,
                (array_agg(question ORDER BY created_at, id))[1] AS title,
                (array_agg(state ORDER BY created_at DESC, id DESC))[1] AS state,
                (array_agg(id ORDER BY created_at DESC, id DESC))[1] AS latest_id,
                max(created_at) AS created_at
            FROM app.investigation WHERE {VISIBLE_JOBS}
            GROUP BY thread_id ORDER BY max(created_at) DESC, thread_id DESC LIMIT 30
        """,
        )

    @app.get("/v1/conversations/{thread_id}")
    def get_conversation(thread_id: UUID, employee=Depends(identify)):
        rows = list_visible(
            employee,
            f"""
            SELECT thread_id, {JOB_DETAIL}
            FROM app.investigation WHERE {VISIBLE_JOBS} AND thread_id=:thread_id
            ORDER BY created_at, id
        """,
            thread_id=thread_id,
        )
        if not rows:
            raise HTTPException(404, "Conversation not found")
        return rows

    @app.get("/v1/investigations")
    def history(employee=Depends(identify)):
        return list_visible(
            employee,
            f"""
            SELECT id, question, state, created_at FROM app.investigation
            WHERE {VISIBLE_JOBS} ORDER BY created_at DESC, id DESC LIMIT 30
        """,
        )

    @app.post("/v1/investigations", status_code=202)
    def submit(
        body: InvestigationRequest,
        response: Response,
        request: Request,
        idempotency_key: str = Header(min_length=1, max_length=128),
        employee=Depends(identify),
    ):
        scope = permissions(db, employee)
        if not scope[1]:
            raise HTTPException(403, "No reports available")
        if body.refresh_cutoff and not body.parent_id:
            raise HTTPException(422, "A refresh needs a prior investigation")
        job_id = uuid4()
        values = {
            **scoped_parameters(employee, scope),
            "id": job_id,
            "thread_id": job_id,
            "key": idempotency_key,
            "traceparent": carrier(),
            "cutoff": body.refresh_cutoff,
            "question": body.question,
            "parent": body.parent_id,
        }
        with store.begin() as conn:
            if body.parent_id:
                parent = owned_job(conn, employee, body.parent_id)
                check_scope(parent, scope)
                values["thread_id"] = parent["thread_id"]
                if body.refresh_cutoff:
                    answer = parent["answer"] or {}
                    if answer.get("status") != "answered" or body.refresh_cutoff <= datetime.fromisoformat(
                        answer.get("dates", {}).get("cutoff", "9999-12-31T00:00:00+00:00")
                    ):
                        raise HTTPException(
                            409,
                            "Refresh requires an answered report and a later cutoff",
                        )
                if parent["state"] not in TERMINAL_STATES:
                    raise HTTPException(409, "Parent investigation must complete first")
            elif body.thread_id:
                existing_thread = conn.scalar(
                    text(f"""
                        SELECT 1 FROM app.investigation
                        WHERE {VISIBLE_JOBS} AND thread_id=:thread_id
                        LIMIT 1
                    """),
                    {**values, "thread_id": body.thread_id},
                )
                if not existing_thread:
                    raise HTTPException(404, "Conversation not found")
                values["thread_id"] = body.thread_id
            job = (
                conn.execute(
                    text("""
                INSERT INTO app.investigation(id,thread_id,issuer,subject,department,required_reports,
                     request_key,question,parent_id,traceparent,refresh_cutoff,access_scope)
                VALUES (:id,:thread_id,:issuer,:subject,:team,:reports,:key,:question,:parent,:traceparent,:cutoff,:access_scope)
                ON CONFLICT (issuer,subject,request_key) DO NOTHING RETURNING *
            """),
                    values,
                )
                .mappings()
                .one_or_none()
            )
            if job is None:
                job = (
                    conn.execute(
                        text("""
                    SELECT * FROM app.investigation
                    WHERE issuer=:issuer AND subject=:subject AND request_key=:key
                """),
                        values,
                    )
                    .mappings()
                    .one()
                )
            check_scope(job, scope)
            if (job["question"], job["parent_id"], job["refresh_cutoff"]) != (
                body.question,
                body.parent_id,
                body.refresh_cutoff,
            ) or (body.thread_id is not None and job["thread_id"] != body.thread_id):
                raise HTTPException(409, "Key already used for a different investigation")
            if job["id"] == values["id"]:
                enqueue(conn, employee, job, "accepted")
        request.state.mutation_committed = True
        location = request.url_for("investigation_status", job_id=str(job["id"])).path
        tracer.start_span("investigation.accepted", attributes={"investigation.id": str(job["id"])}).end()
        response.headers["Location"] = location
        return {"id": job["id"], "thread_id": job["thread_id"], "status_url": location}

    @app.get("/v1/investigations/{job_id}")
    def investigation_status(job_id: UUID, employee=Depends(identify)):
        with store.connect() as conn:
            job = require_visible_job(conn, employee, job_id)
        return {
            key: job[key]
            for key in ("id", "state", "answer", "question", "created_at", "parent_id", "clarifications")
        } | {"prompt_version": job["event_number"]}

    @app.post("/v1/investigations/{job_id}/cancel")
    def cancel(job_id: UUID, request: Request, employee=Depends(identify)):
        with store.begin() as conn:
            job = require_visible_job(conn, employee, job_id)
            updated = conn.scalar(
                text("""
                UPDATE app.investigation SET state='cancelled',lease_id=NULL,
                    lease_until=NULL,answer=NULL
                WHERE id=:id AND state IN ('queued','running','awaiting_clarification')
                RETURNING state
            """),
                {"id": job_id},
            )
            if updated is None and owned_job(conn, employee, job_id)["state"] != "cancelled":
                raise HTTPException(409, "Investigation already finished")
            if updated is not None:
                record_mutation(conn, job_id, job["department"], "cancelled")
        request.state.mutation_committed = True
        return {"id": job_id, "state": "cancelled"}

    @app.post("/v1/investigations/{job_id}/clarify", status_code=202)
    def clarify(
        job_id: UUID,
        body: ClarificationReply,
        request: Request,
        employee=Depends(identify),
    ):
        with store.begin() as conn:
            job = require_visible_job(conn, employee, job_id)
            exchange = {"prompt": (job["answer"] or {}).get("message"), "reply": body.question}
            updated = conn.scalar(
                text("""
                UPDATE app.investigation SET state='queued', attempts=0, answer=NULL,
                    available_at=now(), clarifications=clarifications || CAST(:exchange AS jsonb)
                WHERE id=:id AND state='awaiting_clarification' AND deadline > now()
                    AND event_number=:observed AND jsonb_array_length(clarifications)<3 RETURNING state
            """),
                {
                    "id": job_id,
                    "observed": body.prompt_version,
                    "exchange": json.dumps(exchange),
                },
            )
            if updated is None:
                raise HTTPException(409, "Investigation cannot accept clarification")
            enqueue(conn, employee, job, "clarified")
        request.state.mutation_committed = True
        return {"id": job_id, "state": updated}

    @app.get("/v1/investigations/{job_id}/events")
    async def events(
        job_id: UUID,
        request: Request,
        last_event_id: int = Header(default=0, ge=0),
        employee=Depends(identify),
    ):
        def read_events(after):
            with store.connect() as conn:
                job = require_visible_job(conn, employee, job_id)
                return conn.execute(
                    text("""
                    SELECT number,stage FROM app.investigation_event
                    WHERE investigation_id=:id AND number>:after ORDER BY number LIMIT 32
                """),
                    {"id": job_id, "after": after},
                ).all(), job["state"]

        first = await run_in_threadpool(read_events, last_event_id)

        async def stream():
            after = last_event_id
            batch = first
            idle = 0
            while time.time() < request.state.token_expiry:
                rows, state = batch
                for number, stage in rows:
                    yield f"id: {number}\nevent: progress\ndata: {stage}\n\n"
                    after = number
                if len(rows) < 32 and state in (*TERMINAL_STATES, "awaiting_clarification"):
                    return
                idle += 1
                if idle % 10 == 0:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(1)
                try:
                    batch = await run_in_threadpool(read_events, after)
                except HTTPException:
                    return

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
