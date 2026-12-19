"""Essential API, worker and database permission checks."""

import asyncio
import os
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import jwt
import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine, make_url, text

from deployment.setup import SERVICE_ROLES, configure_service_roles, connect_demo_identities, seed, subject
from finlytics import admission, worker
from finlytics.api import create_app
from finlytics.contracts import Plan
from finlytics.evidence import policy
from finlytics.job_queue import ClaimLost, claim, finish

ISSUER = "https://identity.example.test/realms/finlytics"


@pytest.fixture(scope="module")
def database():
    value = os.getenv("DATABASE_URL")
    if not value:
        pytest.skip("DATABASE_URL for a disposable _test database is required")
    url = make_url(value)
    if not (url.database or "").endswith("_test"):
        pytest.fail("Integration tests require a _test database")
    command.upgrade(Config("alembic.ini"), "head")
    engine = create_engine(url)
    try:
        yield engine
    finally:
        engine.dispose()


class Chat:
    def __init__(self, client, jobs, reader, headers):
        self.client, self.jobs, self.reader, self.headers = client, jobs, reader, headers

    def request(self, method, path, user, *, status=200, **kwargs):
        headers = self.headers(user) if isinstance(user, str) else user
        response = self.client.request(method, path, headers=headers, **kwargs)
        assert response.status_code == status, response.text
        return response

    def get(self, path, user, **kwargs):
        return self.request("GET", path, user, **kwargs)

    def post(self, path, user, **kwargs):
        return self.request("POST", path, user, **kwargs)

    def submit(self, user, question, **fields):
        return self.post("/v1/investigations", user, status=202, json={"question": question, **fields}).json()

    def report(self, metric, *, user="finance", status=200, **fields):
        body = dict(kind="query", metric=metric, start="2026-11-01", end="2026-12-01")
        return self.post("/v1/reports/query", user, status=status, json=body | fields).json()


@contextmanager
def service_urls(admin):
    suffix = uuid4().hex[:10]
    roles = {f"{username}_{suffix}": role for username, role in SERVICE_ROLES.items()}
    password = uuid4().hex
    with admin.begin() as conn:
        configure_service_roles(conn, password, roles)
    try:
        yield tuple(admin.url.set(username=login, password=password) for login in roles)
    finally:
        with admin.begin() as conn:
            for login in roles:
                conn.connection.driver_connection.execute(
                    sql.SQL("DROP ROLE {}").format(sql.Identifier(login))
                )


@pytest.fixture(scope="module")
def chat(database):
    admin = database
    with ExitStack() as resources:
        if not os.getenv("ADMISSION_REDIS_URL"):
            resources.enter_context(patch.object(admission, "charge"))
        with admin.begin() as conn:
            seed(conn, "fixture")
            connect_demo_identities(conn, ISSUER)

        report_url, job_url, audit_url = resources.enter_context(service_urls(admin))
        reader = create_engine(report_url)
        jobs = create_engine(job_url)
        resources.callback(reader.dispose)
        resources.callback(jobs.dispose)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key_client = SimpleNamespace(get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key()))
        app = create_app(report_url, audit_url, ISSUER, key_client, job_url=job_url)

        def headers(username):
            token = jwt.encode(
                {
                    "iss": ISSUER,
                    "aud": "finlytics-api",
                    "sub": subject(username),
                    "typ": "Bearer",
                    "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
                },
                key,
                algorithm="RS256",
            )
            return {"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())}

        client = resources.enter_context(TestClient(app))
        yield Chat(client, jobs, reader, headers)


def test_report_permissions(chat, database):
    assert chat.client.get("/v1/glossary").status_code == 401
    for user, amount in (("finance", 12000), ("engineering", 11000)):
        assert float(chat.report("posted_spend", user=user)["rows"][0]["amount"]) == amount
    chat.report("earned_revenue", user="engineering", status=422)
    for user, customer in (("sales_east", "Elm Bank"), ("sales_west", "Birch Mutual")):
        rows = chat.report("earned_revenue", user=user, group_by=["customer"])["rows"]
        assert [row["customer"] for row in rows] == [customer]
    with database.connect() as conn:
        assert not conn.scalar(
            text("SELECT has_table_privilege(:login, 'ingestion.expense_entries', 'SELECT')"),
            {"login": chat.reader.url.username},
        )


def test_investigation_lifecycle(chat, database):
    headers = chat.headers("engineering")
    question = "Show November 2026 posted spend"
    job = chat.submit(headers, question)
    assert chat.submit(headers, question)["id"] == job["id"]
    chat.get(job["status_url"], "finance", status=404)
    stale = claim(chat.jobs)
    with database.begin() as conn:
        conn.execute(text("UPDATE app.investigation SET lease_until=now() WHERE id=:id"),
                     {"id": stale["id"]})
    recovered = claim(chat.jobs)
    assert recovered["id"] == stale["id"] and recovered["attempts"] == 2
    with pytest.raises(ClaimLost):
        finish(chat.jobs, stale, "succeeded", {"status": "answered"})

    async def recorded_plan(*_, **__):
        return Plan(kind="query", metric="posted_spend", start="2026-11-01", end="2026-12-01")

    with patch.object(worker, "choose_action", recorded_plan):
        asyncio.run(worker.process(chat.jobs, chat.reader, recovered))
    result = chat.get(job["status_url"], headers).json()
    assert result["state"] == "succeeded", result
    assert float(result["answer"]["rows"][0]["amount"]) == 11000
    assert "data: succeeded" in chat.get(job["status_url"] + "/events", headers).text
    cancelled = chat.submit("engineering", "Cancel this investigation")
    assert chat.post(cancelled["status_url"] + "/cancel", "engineering").json()["state"] == "cancelled"


def test_policy_permissions(chat, database):
    vector = [1.0] + [0.0] * 383
    with patch.object(policy, "encode", lambda items: [vector for _ in items]):
        with database.begin() as conn:
            for document in ("hosting-variance", "pipeline-review"):
                policy.publish_policy(conn, policy.prepare_policy_index(document))
        hosting = f"{policy.POLICIES_ROUTE}/hosting-variance"
        pipeline = f"{policy.POLICIES_ROUTE}/pipeline-review"
        assert chat.get(hosting, "engineering").content.startswith(b"%PDF")
        chat.get(hosting, "sales_east", status=403)
        chat.get(pipeline + "/clauses/handoff", "sales_east")
        chat.get(pipeline + "/clauses/manager-review", "sales_east", status=403)
        chat.get(pipeline, "manager")
