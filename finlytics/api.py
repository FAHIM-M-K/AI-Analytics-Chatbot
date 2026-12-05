import time
from . import telemetry
from .cache import CacheEntry, REVISION, reserve_read
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import uuid4

import jwt
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2AuthorizationCodeBearer
from jwt.exceptions import PyJWKClientConnectionError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from .contracts import (Activation, ActivationDates, ActivationResult, Overage, OverageDates,
                        Recovery, RecoveryDates, Report, CatalogEntry)

from .access import employee_connection
from .investigations import register_routes
from .reports import ARGS, CATALOG
from .sql_draft import DraftResponse, DraftUnavailable, PromptContext, Question, prepare_context, generate_draft

logger = logging.getLogger("uvicorn.error")


def create_app(report_url=None, audit_url=None, issuer=None, key_client=None, pool_size=4, job_url=None):
    telemetry.configure()
    issuer = issuer or os.environ["OIDC_ISSUER"]
    oidc = issuer + "/protocol/openid-connect"
    keys = key_client or jwt.PyJWKClient(oidc + "/certs", timeout=3)
    oauth = OAuth2AuthorizationCodeBearer(authorizationUrl=oidc + "/auth", tokenUrl=oidc + "/token")
    options = dict(pool_size=pool_size, max_overflow=0, pool_timeout=3, pool_pre_ping=True,
                   connect_args={"connect_timeout": 3, "options": "-c statement_timeout=5000"})
    db = create_engine(report_url or os.environ["REPORT_DATABASE_URL"], **options)
    audit = create_engine(audit_url or os.environ["AUDIT_DATABASE_URL"], **options)
    jobs = create_engine(job_url or os.environ["JOB_DATABASE_URL"], **options)

    @asynccontextmanager
    async def lifespan(app):
        yield
        db.dispose()
        audit.dispose()
        jobs.dispose()

    app = FastAPI(title="Finlytics reports", version="1", lifespan=lifespan,
                  swagger_ui_init_oauth={"clientId": "finlytics-docs", "usePkceWithAuthorizationCodeGrant": True})

    def identify(request: Request, token: str = Depends(oauth)):
        try:
            key = keys.get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=["RS256"], audience="finlytics-api",
                                issuer=issuer, options={"require": ["exp", "iss", "aud", "sub"]})
            if claims.get("typ") != "Bearer":
                raise jwt.InvalidTokenError()
        except PyJWKClientConnectionError:
            raise HTTPException(503, "Identity provider unavailable") from None
        except jwt.PyJWTError:
            raise HTTPException(401, "Invalid access token", headers={"WWW-Authenticate": "Bearer"}) from None
        request.state.token_expiry = claims["exp"]
        request.state.subject = claims["sub"]
        return {"issuer": issuer, "subject": claims["sub"]}

    register_routes(app, db, jobs, identify)

    def write_audit(record):
        with audit.begin() as conn:
            conn.execute(text("INSERT INTO app.report_access(request_id,issuer,subject,report_id,status) "
                              "VALUES (:request_id,:issuer,:subject,:report_id,:status)"), record)

    @app.exception_handler(SQLAlchemyError)
    async def db_error(request, exc):
        return JSONResponse({"detail": "Database unavailable"}, status_code=503)

    @app.middleware("http")
    async def record_request(request, call_next):
        rid = str(uuid4())
        request.state.request_id = rid
        started = time.monotonic()
        with telemetry.tracer.start_as_current_span("http.request"):
            response = await call_next(request)
        telemetry.latency.record(time.monotonic()-started, {"method":request.method})
        for name, engine in (("report",db),("audit",audit),("jobs",jobs)):
            telemetry.pool_use.set(engine.pool.checkedout()/engine.pool.size(), {"pool":name})
        path = request.url.path
        analysis_paths = {"/v1/analysis/context", "/v1/analysis/draft"}
        investigation_path = path == "/v1/investigations" or path.startswith("/v1/investigations/")
        if path == "/v1/reports" or path.startswith("/v1/reports/") or path in analysis_paths or investigation_path:
            name = "catalog" if path == "/v1/reports" else path.split("/")[-1]
            subject = getattr(request.state, "subject", None)
            record = dict(request_id=rid, issuer=issuer if subject else None, subject=subject,
                          report_id="investigation" if investigation_path else
                          name if name in ARGS or name == "catalog" or path in analysis_paths else "unknown", status=response.status_code)
            try:
                await run_in_threadpool(write_audit, record)
            except SQLAlchemyError:
                response = JSONResponse({"detail": "Audit unavailable"}, status_code=503)
            logger.info(json.dumps(dict(request_id=rid, report_id=record["report_id"], status=response.status_code)))
        response.headers["X-Request-ID"] = rid
        return response

    @app.get("/ready")
    def ready():
        for engine in (db, audit, jobs):
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        return {"ready": True}

    @app.post("/v1/analysis/context", response_model=PromptContext)
    def question_context(body: Question, employee=Depends(identify)):
        return prepare_context(db, employee, body.question)

    @app.post("/v1/analysis/draft", response_model=DraftResponse)
    def question_draft(body: Question, employee=Depends(identify)):
        context = prepare_context(db, employee, body.question)
        try:
            proposal = generate_draft(context)
        except DraftUnavailable as error:
            raise HTTPException(503, str(error)) from None
        return DraftResponse(
            proposal=proposal,
            prompt_version=context.prompt_version,
            catalog_revision=context.evidence[0].catalog_revision if context.evidence else None,
            supplied_evidence_ids=[record.evidence_id for record in context.evidence],
        )

    @app.get("/v1/reports", response_model=list[CatalogEntry])
    def list_reports(principal=Depends(identify)):
        with employee_connection(db, principal) as conn:
            # PostgreSQL filters these rows using the current employee's department.
            return conn.execute(text(
                "SELECT report_id, title FROM reporting.report_catalog ORDER BY report_id"
            )).mappings().all()

    def fetch(name, dates, principal, request):
        with employee_connection(db, principal) as conn:
            allowed = conn.scalar(text(
                "SELECT EXISTS (SELECT FROM reporting.report_catalog WHERE report_id = :name)"
            ), {"name": name})
            if not allowed:
                raise HTTPException(403, "Report access denied")
            query = text(f"SELECT * FROM reporting.{name}({ARGS[name]})")
            revision = tuple(conn.execute(text(REVISION)).one())
            entry = CacheEntry("report", revision, CATALOG["version"], CATALOG["dataset"],
                               principal, conn.scalar(text("SELECT reporting.employee_team()")), name, dates.model_dump(mode="json"))
            rows = entry.read()
            if rows is None:
                reserve_read(conn)
                with telemetry.tracer.start_as_current_span("sql.report"):
                    rows = [dict(row) for row in conn.execute(query, dates.model_dump()).mappings()]
                entry.save(rows)
        if name == "activation":
            for row in rows:
                row["activation_percent"] = round(Activation(**row).raw_percent, 2)
        return dict(report_id=name, rows=rows, cutoff=dates.cutoff, metric_version=CATALOG["version"],
                    dataset_revision=CATALOG["dataset"], units=CATALOG["metrics"][name]["units"],
                    request_id=request.state.request_id)

    @app.get("/v1/reports/recovery", response_model=Report[Recovery])
    def recovery(request: Request, dates: Annotated[RecoveryDates, Query()], principal=Depends(identify)):
        return fetch("recovery", dates, principal, request)

    @app.get("/v1/reports/overages", response_model=Report[Overage])
    def overages(request: Request, dates: Annotated[OverageDates, Query()], principal=Depends(identify)):
        return fetch("overages", dates, principal, request)

    @app.get("/v1/reports/activation", response_model=Report[ActivationResult])
    def activation(request: Request, dates: Annotated[ActivationDates, Query()], principal=Depends(identify)):
        return fetch("activation", dates, principal, request)

    return app
