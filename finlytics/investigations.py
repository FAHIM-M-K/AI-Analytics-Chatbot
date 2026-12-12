import asyncio
import json
import time
from starlette.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from .telemetry import carrier, tracer
from .job_queue import admit
from uuid import UUID, uuid4

from fastapi import Depends, Header, HTTPException, Request, Response
from sqlalchemy import text

from .access import employee_connection
from .contracts import Question


from pydantic import AwareDatetime
from datetime import datetime


class InvestigationRequest(Question):
    parent_id: UUID | None = None
    refresh_cutoff: AwareDatetime | None = None


def permissions(db, employee):
    with employee_connection(db, employee) as conn:
        team = conn.scalar(text("SELECT reporting.employee_team()"))
        reports = list(
            conn.scalars(
                text(
                    "SELECT report_id FROM reporting.report_catalog ORDER BY report_id"
                )
            )
        )
    return team, reports


def check_scope(job, scope):
    team, reports = scope
    if team != job["department"] or not set(job["required_reports"]).issubset(reports):
        raise HTTPException(403, "Access to this investigation has changed")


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


class ClarificationReply(Question):
    prompt_version: int


def record_mutation(conn, job_id, team, outcome):
    conn.execute(text("""
        INSERT INTO app.investigation_audit (investigation_id, department, outcome)
        VALUES (:id, :team, :outcome)
    """), {"id": job_id, "team": team, "outcome": outcome})


def register_routes(app, db, store, identify):
    @app.get("/v1/investigations")
    def history(employee=Depends(identify)):
        team, reports = permissions(db, employee)
        with store.connect() as conn:
            rows = conn.execute(
                text("""
                    SELECT id, question, state, created_at FROM app.investigation
                    WHERE issuer=:issuer AND subject=:subject AND department=:team
                        AND required_reports <@ CAST(:reports AS text[])
                    ORDER BY created_at DESC, id DESC LIMIT 30
                """),
                {**employee, "team": team, "reports": reports},
            ).mappings()
            return [dict(row) for row in rows]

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
        values = {
            **employee,
            "id": uuid4(),
            "key": idempotency_key,
            "traceparent": carrier(),
            "cutoff": body.refresh_cutoff,
            "question": body.question,
            "parent": body.parent_id,
            "team": scope[0],
            "reports": scope[1],
        }
        with store.begin() as conn:
            admit(conn, employee, idempotency_key)
            if body.parent_id:
                parent = owned_job(conn, employee, body.parent_id)
                check_scope(parent, scope)
                if body.refresh_cutoff:
                    answer = parent["answer"] or {}
                    if answer.get(
                        "status"
                    ) != "answered" or body.refresh_cutoff <= datetime.fromisoformat(
                        answer["dates"]["cutoff"]
                    ):
                        raise HTTPException(
                            409,
                            "Refresh requires an answered report and a later cutoff",
                        )
                if parent["state"] not in ("succeeded", "failed", "cancelled", "expired"):
                    raise HTTPException(409, "Parent investigation must complete first")
            conn.execute(
                text("""
                INSERT INTO app.investigation(id,issuer,subject,department,required_reports,
                                              request_key,question,parent_id,traceparent,refresh_cutoff)
                VALUES (:id,:issuer,:subject,:team,:reports,:key,:question,:parent,:traceparent,:cutoff)
                ON CONFLICT (issuer,subject,request_key) DO NOTHING
            """),
                values,
            )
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
            ):
                raise HTTPException(
                    409, "Key already used for a different investigation"
                )
            if job["id"] == values["id"]:
                record_mutation(conn, job["id"], scope[0], "accepted")
        request.state.mutation_committed = True
        location = request.url_for("investigation_status", job_id=str(job["id"])).path
        tracer.start_span(
            "investigation.accepted", attributes={"investigation.id": str(job["id"])}
        ).end()
        response.headers["Location"] = location
        return {"id": job["id"], "status_url": location}

    @app.get("/v1/investigations/{job_id}")
    def investigation_status(job_id: UUID, employee=Depends(identify)):
        with store.connect() as conn:
            job = owned_job(conn, employee, job_id)
        check_scope(job, permissions(db, employee))
        return {
            "id": job_id,
            "state": job["state"],
            "answer": job["answer"],
            "question": job["question"],
            "created_at": job["created_at"],
            "parent_id": job["parent_id"],
            "clarifications": job["clarifications"],
            "prompt_version": job["event_number"],
        }

    @app.post("/v1/investigations/{job_id}/cancel")
    def cancel(job_id: UUID, request: Request, employee=Depends(identify)):
        with store.begin() as conn:
            job = owned_job(conn, employee, job_id)
            check_scope(job, permissions(db, employee))
            updated = conn.scalar(
                text("""
                UPDATE app.investigation SET state='cancelled',lease_id=NULL,
                    lease_until=NULL,answer=NULL,checkpoint=NULL
                WHERE id=:id AND state IN ('queued','running','awaiting_clarification')
                RETURNING state
            """),
                {"id": job_id},
            )
            if (
                updated is None
                and owned_job(conn, employee, job_id)["state"] != "cancelled"
            ):
                raise HTTPException(409, "Investigation already finished")
            if updated is not None:
                record_mutation(conn, job_id, job["department"], "cancelled")
        request.state.mutation_committed = True
        return {"id": job_id, "state": "cancelled"}

    @app.post("/v1/investigations/{job_id}/clarify", status_code=202)
    def clarify(job_id: UUID, body: ClarificationReply, request: Request, employee=Depends(identify)):
        with store.begin() as conn:
            job = owned_job(conn, employee, job_id)
            check_scope(job, permissions(db, employee))
            admit(conn, employee)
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
                    "exchange": json.dumps(
                        {
                            "prompt": (job["answer"] or {}).get("message"),
                            "reply": body.question,
                        }
                    ),
                },
            )
            if updated is None:
                raise HTTPException(409, "Investigation cannot accept clarification")
            record_mutation(conn, job_id, job["department"], "clarified")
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
                job = owned_job(conn, employee, job_id)
                check_scope(job, permissions(db, employee))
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
                if len(rows) < 32 and state in (
                    "failed",
                    "cancelled",
                    "expired",
                    "succeeded",
                    "awaiting_clarification",
                ):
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
