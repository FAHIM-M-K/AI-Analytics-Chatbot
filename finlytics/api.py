import json
import logging
import os
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import OAuth2AuthorizationCodeBearer
from fastapi.staticfiles import StaticFiles
from jwt.exceptions import PyJWKClientConnectionError
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from . import admission, telemetry
from .access import employee_connection, permissions
from .contracts import CatalogEntry, Plan, Question
from .evidence.context import read_catalog
from .evidence.policy_document import DOCUMENTS
from .gateway import InvalidModelReply, choose_action, groq_model, model_client
from .glossary import BUSINESS_TERMS
from .investigations import register_routes
from .job_queue import ProviderBusy, ProviderRequestTooLarge, reserve_model_call
from .evidence.policy import (
    POLICIES_ROUTE,
    PolicyUnavailable,
    policy_pdf,
    preview_clause,
)
from .query_execution import ClarificationNeeded, QueryDenied, execute
from .reports import CATALOG
from .workflow import plan_question

logger = logging.getLogger("uvicorn.error")


def audit_category(path):
    if not path.startswith("/v1/"):
        return None
    section, _, action = path.removeprefix("/v1/").partition("/")
    if section in ("investigations", "conversations"):
        return "investigation"
    if section == "policies" and action:
        return "policy"
    if section == "reports":
        return (
            action
            if action in {"catalog", "query", "draft", "context"}
            else ("unknown" if action else "catalog")
        )
    if section == "analysis" and action in {"draft", "context"}:
        return action
    return None


def create_app(
    report_url=None,
    audit_url=None,
    issuer=None,
    key_client=None,
    pool_size=4,
    job_url=None,
):
    telemetry.configure()
    issuer = issuer or os.environ["OIDC_ISSUER"]
    oidc = issuer + "/protocol/openid-connect"
    jwks_url = os.getenv("OIDC_JWKS_URL", oidc + "/certs")
    keys = key_client or jwt.PyJWKClient(jwks_url, timeout=3)
    oauth = OAuth2AuthorizationCodeBearer(authorizationUrl=oidc + "/auth", tokenUrl=oidc + "/token")
    options = dict(
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=3,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3, "options": "-c statement_timeout=5000"},
    )
    db = create_engine(report_url or os.environ["REPORT_DATABASE_URL"], **options)
    audit = create_engine(audit_url or os.environ["AUDIT_DATABASE_URL"], **options)
    jobs = create_engine(job_url or os.environ["JOB_DATABASE_URL"], **options)

    pools = {"report": db, "audit": audit, "jobs": jobs}

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with model_client() as client:
                app.state.model_client = client
                yield
        finally:
            for engine in pools.values():
                engine.dispose()

    app = FastAPI(
        title="Finlytics reports",
        version="1",
        lifespan=lifespan,
        swagger_ui_init_oauth={
            "clientId": "finlytics-docs",
            "usePkceWithAuthorizationCodeGrant": True,
        },
    )

    def identify(request: Request, token: str = Depends(oauth)):
        try:
            key = keys.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience="finlytics-api",
                issuer=issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
            if claims.get("typ") != "Bearer":
                raise jwt.InvalidTokenError()
        except PyJWKClientConnectionError:
            raise HTTPException(503, "Identity provider unavailable") from None
        except jwt.PyJWTError:
            raise HTTPException(401, "Invalid access token", headers={"WWW-Authenticate": "Bearer"}) from None
        request.state.token_expiry = claims["exp"]
        request.state.subject = claims["sub"]
        return {"issuer": issuer, "subject": claims["sub"]}

    def known_document(document_id: str):
        if document_id not in DOCUMENTS:
            raise HTTPException(404, "Unknown policy")
        return document_id

    register_routes(app, db, jobs, identify)

    web_dist = Path(
        os.getenv(
            "FINLYTICS_WEB_DIR",
            Path(__file__).resolve().parents[1] / "frontend" / "dist",
        )
    )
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
            conn.execute(
                text(
                    "INSERT INTO app.report_access(request_id,issuer,subject,report_id,status) "
                    "VALUES (:request_id,:issuer,:subject,:report_id,:status)"
                ),
                record,
            )

    @app.exception_handler(SQLAlchemyError)
    async def db_error(request, exc):
        return JSONResponse({"detail": "Database unavailable"}, status_code=503)

    @app.exception_handler(PolicyUnavailable)
    async def policy_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.middleware("http")
    async def record_request(request, call_next):
        rid = str(uuid4())
        request.state.request_id = rid
        started = time.monotonic()
        with telemetry.span("http.request"):
            response = await call_next(request)
        elapsed = time.monotonic() - started
        telemetry.latency.record(elapsed, {"method": request.method})
        path = request.url.path
        if request.method == "POST" and path == "/v1/investigations":
            telemetry.submission_duration.record(elapsed, {"status": response.status_code})
        for name, engine in pools.items():
            telemetry.pool_use.set(engine.pool.checkedout() / engine.pool.size(), {"pool": name})
        category = audit_category(path)
        if category:
            subject = getattr(request.state, "subject", None)
            record = dict(
                request_id=rid,
                issuer=issuer if subject else None,
                subject=subject,
                report_id=category,
                status=response.status_code,
            )
            try:
                await run_in_threadpool(write_audit, record)
            except SQLAlchemyError:
                logger.warning("Request audit unavailable for %s", rid)
                if not getattr(request.state, "mutation_committed", False):
                    response = JSONResponse({"detail": "Audit unavailable"}, status_code=503)
            logger.info(
                json.dumps(
                    dict(
                        request_id=rid,
                        report_id=category,
                        status=response.status_code,
                    )
                )
            )
        response.headers["X-Request-ID"] = rid
        if path == "/":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                f"base-uri 'none'; connect-src 'self' {issuer.rstrip('/')}/"
            )
            response.headers["Referrer-Policy"] = "no-referrer"
        elif category in ("investigation", "policy"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/live")
    def live():
        return {"alive": True}

    @app.get("/ready")
    def ready():
        for engine, statement in (
            (db, "SELECT evidence_id FROM reporting.evidence LIMIT 0"),
            (audit, "SELECT has_table_privilege('app.report_access', 'INSERT')"),
            (jobs, "SELECT id FROM app.investigation LIMIT 0"),
        ):
            with engine.connect() as conn:
                result = conn.execute(text(statement))
                if engine is audit and not result.scalar():
                    raise HTTPException(503, "Audit storage is unavailable")
        return {"ready": True}

    @app.post("/v1/analysis/context")
    def question_context(body: Question, employee=Depends(identify)):
        admission.charge(employee)
        catalog = read_catalog(db, employee)
        if not catalog.scope:
            raise HTTPException(403, "Missing analytics access")
        return {"evidence": catalog.evidence}

    @app.get(POLICIES_ROUTE + "/{document_id}")
    def download_policy(document_id=Depends(known_document), employee=Depends(identify)):
        with employee_connection(db, employee) as conn:
            pdf = policy_pdf(conn, document_id)
        return Response(
            pdf,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{DOCUMENTS[document_id].filename}"'},
        )

    @app.get(POLICIES_ROUTE + "/{document_id}/clauses/{topic}")
    def policy_clause(topic: str, document_id=Depends(known_document), employee=Depends(identify)):
        clause = preview_clause(db, employee, topic, document_id=document_id)
        if not clause:
            raise HTTPException(403, "Policy clause unavailable")
        return clause

    @app.get("/v1/glossary")
    def business_glossary(employee=Depends(identify)):
        _, _, scope = permissions(db, employee)
        if not scope:
            raise HTTPException(403, "Missing analytics access")
        return [
            {"id": key, "term": title, "definition": definition}
            for key, (title, definition) in BUSINESS_TERMS.items()
        ]

    @app.post("/v1/analysis/draft")
    async def question_draft(body: Question, employee=Depends(identify)):
        await run_in_threadpool(admission.charge, employee)
        catalog = await run_in_threadpool(read_catalog, db, employee)
        if not catalog.scope or not catalog.evidence:
            raise HTTPException(403, "Missing analytics access")
        try:
            planner = partial(
                choose_action,
                reserve=partial(reserve_model_call, jobs),
                client=app.state.model_client,
            )
            plan = await plan_question(planner, catalog, body.question)
            if plan.kind != "query":
                return {"status": plan.kind}
            return await run_in_threadpool(execute, db, employee, plan, catalog.scope, preview=True)
        except ProviderBusy:
            raise HTTPException(429, "Model budget exhausted", headers={"Retry-After": "60"}) from None
        except ClarificationNeeded as error:
            return {"status": "clarify", "message": str(error)}
        except (ProviderRequestTooLarge, QueryDenied) as error:
            raise HTTPException(422, str(error)) from None
        except (httpx.HTTPError, InvalidModelReply, ValidationError):
            raise HTTPException(503, "Model unavailable") from None

    @app.get("/v1/reports", response_model=list[CatalogEntry])
    def list_reports(employee=Depends(identify)):
        _, reports, _ = permissions(db, employee)
        return [CatalogEntry(report_id=metric, title=CATALOG[metric][0]) for metric in reports]

    @app.post("/v1/reports/query")
    def query(body: Plan, employee=Depends(identify)):
        admission.charge(employee)
        try:
            return execute(db, employee, body)
        except QueryDenied as error:
            raise HTTPException(422, str(error)) from None

    return app
