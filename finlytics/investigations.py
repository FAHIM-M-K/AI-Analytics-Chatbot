from uuid import UUID, uuid4

from fastapi import Depends, Header, HTTPException, Request, Response
from sqlalchemy import text

from .access import employee_connection
from .sql_draft import Question


class InvestigationRequest(Question):
    parent_id: UUID | None = None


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


def register_routes(app, db, store, identify):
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
        values = {
            **employee,
            "id": uuid4(),
            "key": idempotency_key,
            "question": body.question,
            "parent": body.parent_id,
            "team": scope[0],
            "reports": scope[1],
        }
        with store.begin() as conn:
            if body.parent_id:
                parent = owned_job(conn, employee, body.parent_id)
                check_scope(parent, scope)
                if parent["state"] != "completed":
                    raise HTTPException(409, "Parent investigation must complete first")
            conn.execute(
                text("""
                INSERT INTO app.investigation(id,issuer,subject,department,required_reports,
                                              request_key,question,parent_id)
                VALUES (:id,:issuer,:subject,:team,:reports,:key,:question,:parent)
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
            if (job["question"], job["parent_id"]) != (body.question, body.parent_id):
                raise HTTPException(
                    409, "Key already used for a different investigation"
                )
        location = request.url_for("investigation_status", job_id=str(job["id"])).path
        response.headers["Location"] = location
        return {"id": job["id"], "status_url": location}

    @app.get("/v1/investigations/{job_id}")
    def investigation_status(job_id: UUID, employee=Depends(identify)):
        with store.connect() as conn:
            job = owned_job(conn, employee, job_id)
        check_scope(job, permissions(db, employee))
        return {"id": job_id, "state": job["state"], "answer": job["answer"]}
