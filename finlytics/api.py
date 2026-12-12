import asyncio
import time
from functools import partial
from . import telemetry
from .cache import CacheEntry, REVISION, reserve_read
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import jwt
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import OAuth2AuthorizationCodeBearer
from fastapi.staticfiles import StaticFiles
from jwt.exceptions import PyJWKClientConnectionError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from .contracts import (Activation, ActivationDates, ActivationResult, Overage, OverageDates,
                        Question, Recovery, RecoveryDates, Report, CatalogEntry)
from .model_settings import groq_model

from .access import employee_connection
from .evidence.context import PromptContext, prepare_context
from .investigations import register_routes
from .job_queue import ProviderBusy, ProviderRequestTooLarge, reserve_model_call
from .reports import ARGUMENTS, CATALOG
from .sql_draft import DraftResponse, DraftUnavailable, generate_draft

logger = logging.getLogger("uvicorn.error")


def create_app(report_url=None, audit_url=None, issuer=None, key_client=None, pool_size=4, job_url=None):
    telemetry.configure()
    issuer = issuer or os.environ["OIDC_ISSUER"]
    oidc = issuer + "/protocol/openid-connect"
    jwks_url = os.getenv("OIDC_JWKS_URL", oidc + "/certs")
    keys = key_client or jwt.PyJWKClient(jwks_url, timeout=3)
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

    web_dist = Path(os.getenv("FINLYTICS_WEB_DIR", Path(__file__).resolve().parents[1] / "frontend" / "dist"))
    assets_dir = web_dist / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/", include_in_schema=False)
    def home():
        index = web_dist / "index.html"
        if not index.is_file():
            raise HTTPException(503, "Frontend bundle not built. Run npm run build in frontend/.")
        return FileResponse(index)

    @app.get("/v1/auth/config")
    def auth_config():
        return {
            "issuer": issuer,
            "client_id": os.getenv("OIDC_WEB_CLIENT", "finlytics-web"),
            "model": groq_model(),
        }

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
                          name if name in ARGUMENTS or name == "catalog" or path in analysis_paths else "unknown", status=response.status_code)
            try:
                await run_in_threadpool(write_audit, record)
            except SQLAlchemyError:
                logger.warning("Request audit unavailable for %s", rid)
                if not getattr(request.state, "mutation_committed", False):
                    response = JSONResponse({"detail": "Audit unavailable"}, status_code=503)
            logger.info(json.dumps(dict(request_id=rid, report_id=record["report_id"], status=response.status_code)))
        response.headers["X-Request-ID"] = rid
        if path == "/":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                f"base-uri 'none'; connect-src 'self' {issuer.rstrip('/')}/"
            )
            response.headers["Referrer-Policy"] = "no-referrer"
        elif investigation_path:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/live")
    def live():
        return {"alive": True}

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
    async def question_draft(body: Question, employee=Depends(identify)):
        try:
            async with asyncio.timeout(20):
                context = await run_in_threadpool(prepare_context, db, employee, body.question)
                proposal = await generate_draft(context, partial(reserve_model_call, jobs))
        except ProviderBusy:
            raise HTTPException(429, "Model budget exhausted", headers={"Retry-After": "60"}) from None
        except ProviderRequestTooLarge:
            raise HTTPException(422, "Question and context exceed the model budget") from None
        except TimeoutError:
            raise HTTPException(504, "Draft timed out") from None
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
            parameters = ", ".join(f":{field}" for field in ARGUMENTS[name])
            query = text(f"SELECT * FROM reporting.{name}({parameters})")
            revision = tuple(conn.execute(text(REVISION)).one())
            entry = CacheEntry("report", revision, CATALOG["version"], CATALOG["dataset"],
                               principal, conn.scalar(text("SELECT reporting.employee_team()")), name, dates.model_dump())
            rows = entry.read()
            if rows is None:
                try:
                    reserve_read(conn)
                    with telemetry.tracer.start_as_current_span("sql.report"):
                        rows = [dict(row) for row in conn.execute(query, dates.model_dump()).mappings()]
                    entry.save(rows)
                finally:
                    entry.release()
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
