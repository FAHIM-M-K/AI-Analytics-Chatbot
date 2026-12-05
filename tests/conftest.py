"""Integration tests against a migrated, disposable PostgreSQL database named *_test."""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine, make_url, text

from finlytics.api import create_app

ISS = "https://identity.example.test/realms/finlytics"
START = "2026-10-01T00:00:00Z"
CLOSE = "2026-11-01T00:00:00Z"
END = "2026-11-08T00:00:00Z"
DATES = {
    "recovery": dict(start=START, close=CLOSE, cutoff=END),
    "overages": dict(month="2026-10-01", cutoff=END),
    "activation": dict(start=START, stop=CLOSE, cutoff=END),
}


@pytest.fixture(scope="session")
def service():
    url = make_url(os.environ["TEST_DATABASE_URL"])
    assert url.database.endswith("_test"), "Use a disposable *_test database"
    owner = create_engine(url)
    prefix = uuid4().hex[:10]
    with owner.begin() as c:
        reader, writer, jobs = [f"t_{prefix}_{s}" for s in ("read", "audit", "jobs")]
        password = uuid4().hex
        for login, role in (
            (reader, "fin_report_api"),
            (writer, "fin_audit_writer"),
            (jobs, "fin_job_store"),
        ):
            c.connection.driver_connection.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
                    sql.Identifier(login), sql.Literal(password), sql.Identifier(role)
                )
            )
        for user, team in (
            ("a", "payments"),
            ("b", "payments"),
            ("f", "finance"),
            ("p", "product"),
        ):
            c.execute(
                text("INSERT INTO app.employee VALUES (:iss,:sub,:team)"),
                dict(iss=ISS, sub=prefix + user, team=team),
            )
        for suffix in ("a", "b"):
            aid = prefix + suffix
            c.execute(
                text(
                    "INSERT INTO ingestion.account VALUES (:a, '2026-10-01','2026-10-01')"
                ),
                {"a": aid},
            )
            for stmt in (
                "INSERT INTO ingestion.subscription_term VALUES (:a,'2026-10-01','Basic',1,6000,1,'2026-10-01','2026-10-01')",
                "INSERT INTO ingestion.daily_usage VALUES (:a,'2026-10-02','sandbox',3,'2026-10-02','2026-10-03')",
                "INSERT INTO ingestion.invoice VALUES (:a,:a,'2026-10-01','2026-10-01','2026-10-02','2026-10-01')",
                "INSERT INTO ingestion.invoice_line(invoice_id,kind,service_month,quantity,unit_cents,received_at) "
                "VALUES (:a,'base','2026-10-01',1,6000,'2026-10-01')",
            ):
                c.execute(text(stmt), {"a": aid})
        c.execute(
            text(
                "INSERT INTO ingestion.payment_attempt VALUES (:a,:a,'2026-11-02','succeeded',NULL,6000,'2026-11-02')"
            ),
            {"a": prefix + "a"},
        )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())
    )

    def replica():
        return create_app(
            url.set(username=reader, password=password),
            url.set(username=writer, password=password),
            ISS,
            keys,
            pool_size=1,
            job_url=url.set(username=jobs, password=password),
        )

    with TestClient(replica()) as client:

        def get(
            user,
            name=None,
            dates=None,
            *,
            analysis=None,
            investigation=None,
            request_key=None,
            body=None,
            **claims,
        ):
            payload = dict(
                iss=ISS,
                sub=prefix + user,
                aud="finlytics-api",
                typ="Bearer",
                exp=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            token = jwt.encode(payload | claims, key, algorithm="RS256")
            if investigation is not None:
                headers = {"Authorization": "Bearer " + token}
                if body is None:
                    return client.get(
                        "/v1/investigations/" + investigation, headers=headers
                    )
                headers["Idempotency-Key"] = request_key
                return client.post("/v1/investigations", json=body, headers=headers)
            if analysis:
                return client.post(
                    "/v1/analysis/" + analysis,
                    json=body,
                    headers={"Authorization": "Bearer " + token},
                )
            path = "/v1/reports" if name is None else "/v1/reports/" + name
            return client.get(
                path,
                params=DATES.get(name) if dates is None else dates,
                headers={"Authorization": "Bearer " + token},
            )

        get.replica = replica
        get.sign = lambda user: jwt.encode(
            dict(
                iss=ISS,
                sub=prefix + user,
                aud="finlytics-api",
                typ="Bearer",
                exp=datetime.now(timezone.utc) + timedelta(minutes=5),
            ),
            key,
            algorithm="RS256",
        )
        get.jobs_url = url.set(username=jobs, password=password)
        get.reader_url = url.set(username=reader, password=password)
        yield get, owner, prefix
    with owner.begin() as c:
        for login in (reader, writer, jobs):
            c.connection.driver_connection.execute(
                sql.SQL("DROP ROLE {}").format(sql.Identifier(login))
            )
    owner.dispose()
