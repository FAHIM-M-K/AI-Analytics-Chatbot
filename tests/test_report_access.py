"""Integration tests against a migrated, disposable PostgreSQL database named *_test."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.exc import ProgrammingError

from finlytics.api import create_app

ISS = "https://identity.example.test/realms/finlytics"
START = "2026-10-01T00:00:00Z"
CLOSE = "2026-11-01T00:00:00Z"
END = "2026-11-08T00:00:00Z"
DATES = {"recovery": dict(start=START, close=CLOSE, cutoff=END),
         "overages": dict(month="2026-10-01", cutoff=END),
         "activation": dict(start=START, stop=CLOSE, cutoff=END)}


@pytest.fixture(scope="module")
def service():
    url = make_url(os.environ["TEST_DATABASE_URL"])
    assert url.database.endswith("_test"), "Use a disposable *_test database"
    owner = create_engine(url)
    prefix = uuid4().hex[:10]
    with owner.begin() as c:
        reader, writer = [f"t_{prefix}_{s}" for s in ("read", "audit")]
        password = uuid4().hex
        for login, role in ((reader, "fin_report_api"), (writer, "fin_audit_writer")):
            c.connection.driver_connection.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
                sql.Identifier(login), sql.Literal(password), sql.Identifier(role)))
        for user, team in (("a", "payments"), ("b", "payments"), ("f", "finance"), ("p", "product")):
            c.execute(text("INSERT INTO app.employee VALUES (:iss,:sub,:team)"),
                      dict(iss=ISS, sub=prefix+user, team=team))
        for suffix in ("a", "b"):
            aid = prefix+suffix
            c.execute(text("INSERT INTO ingestion.account VALUES (:a, '2026-10-01','2026-10-01')"), {"a": aid})
            for stmt in (
                "INSERT INTO ingestion.subscription_term VALUES (:a,'2026-10-01','Basic',1,6000,1,'2026-10-01','2026-10-01')",
                "INSERT INTO ingestion.daily_usage VALUES (:a,'2026-10-02','sandbox',3,'2026-10-02','2026-10-03')",
                "INSERT INTO ingestion.invoice VALUES (:a,:a,'2026-10-01','2026-10-01','2026-10-02','2026-10-01')",
                "INSERT INTO ingestion.invoice_line(invoice_id,kind,service_month,quantity,unit_cents,received_at) "
                "VALUES (:a,'base','2026-10-01',1,6000,'2026-10-01')"):
                c.execute(text(stmt), {"a": aid})
        c.execute(text("INSERT INTO ingestion.payment_attempt VALUES (:a,:a,'2026-11-02','succeeded',NULL,6000,'2026-11-02')"),
                  {"a": prefix+"a"})
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = SimpleNamespace(get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key()))
    app = create_app(url.set(username=reader,password=password), url.set(username=writer,password=password),
                     ISS, keys, pool_size=1)
    with TestClient(app) as client:
        def get(user, name=None, dates=None, *, analysis=None, body=None, **claims):
            payload = dict(iss=ISS, sub=prefix+user, aud="finlytics-api", typ="Bearer",
                           exp=datetime.now(timezone.utc)+timedelta(minutes=5))
            token = jwt.encode(payload | claims, key, algorithm="RS256")
            if analysis:
                return client.post("/v1/analysis/" + analysis, json=body,
                                   headers={"Authorization": "Bearer " + token})
            path = "/v1/reports" if name is None else "/v1/reports/" + name
            return client.get(path, params=DATES.get(name) if dates is None else dates,
                              headers={"Authorization": "Bearer "+token})
        yield get, owner, prefix
    with owner.begin() as c:
        for login in (reader, writer):
            c.connection.driver_connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login)))
    owner.dispose()


def test_report_results_and_connection_reuse(service):
    get, owner, prefix = service
    for name, user in (("activation","p"), ("overages","f"), ("recovery","a"), ("recovery","b")):
        response = get(user,name)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["dataset_revision"] == "finlytics_v1"
        query = Path(f"reporting/sql/{name}.sql").read_text()
        with owner.connect() as c:
            expected = [dict(r) for r in c.execute(text(query), DATES[name]).mappings()]
            assert c.scalar(text("SELECT status FROM app.report_access WHERE request_id=:rid"),
                            {"rid":result["request_id"]}) == 200
        rows = result["rows"]
        if name == "activation":
            for row in rows:
                assert float(row.pop("activation_percent")) == round(100*row["activated"]/row["eligible"],2)
        assert rows == expected and rows
    coworkers = [get(user, "recovery").json()["rows"] for user in ("a", "b")]
    assert coworkers[0] == coworkers[1]
    balances = {r["invoice_id"]: r["recovered_cents"] for r in coworkers[0]}
    assert balances[prefix+"a"] == 6000 and balances[prefix+"b"] == 0
    at_close = get("a","recovery", DATES["recovery"] | {"cutoff": CLOSE}).json()["rows"]
    assert next(r["recovered_cents"] for r in at_close if r["invoice_id"] == prefix+"a") == 0


def test_catalog_on_reused_connection(service):
    get, _, _ = service
    for user, expected in (("p", ["activation"]), ("f", ["overages"]), ("a", ["recovery"]),
                           ("unknown", []), ("p", ["activation"])):
        response = get(user)
        assert response.status_code == 200
        assert [row["report_id"] for row in response.json()] == expected
    assert get("p", exp=1).status_code == 401


def test_denial_and_revocation(service):
    get, owner, prefix = service
    assert get("p","recovery").status_code == 403
    assert get("p","activation", aud="different-api").status_code == 401
    assert get("p","activation", exp=1).status_code == 401
    assert get("a","recovery", DATES["recovery"] | {"cutoff":START}).status_code == 422
    assert get("b","recovery").status_code == 200
    with owner.begin() as c:
        c.execute(text("DELETE FROM app.employee WHERE issuer=:iss AND subject=:sub"),
                  dict(iss=ISS,sub=prefix+"b"))
    assert get("b","recovery").status_code == 403
    assert get("b").json() == []


def test_database_enforces_capability_without_api(service):
    _, owner, prefix = service
    for statement in ("SELECT * FROM ingestion.invoice", "SELECT * FROM app.employee",
                      "SELECT * FROM reporting.recovery(now(), now(), now())"):
        with pytest.raises(ProgrammingError) as denied, owner.begin() as conn:
            conn.exec_driver_sql("SET LOCAL ROLE fin_report_api")
            conn.execute(text("SELECT set_config('fin.issuer', :iss, true), set_config('fin.subject', :sub, true)"),
                         {"iss": ISS, "sub": prefix+"p"})
            conn.exec_driver_sql(statement)
        assert denied.value.orig.sqlstate == "42501"

def test_evidence_publication_and_prompt_isolation(service, monkeypatch):
    from finlytics import sql_draft, index_evidence

    get, owner, _ = service

    def fixed_vectors(texts):
        return [[1.0] + [0.0] * 383 for _ in texts]

    monkeypatch.setattr(index_evidence, "encode", fixed_vectors)
    monkeypatch.setattr(sql_draft, "encode", fixed_vectors)
    initial = index_evidence.publish(owner)
    assert initial["records"] == 18
    assert index_evidence.publish(owner)["embedded"] == 0
    for user, report in (("f", "overages"), ("p", "activation"), ("a", "recovery")):
        response = get(user, analysis="context", body={"question": "reporting.recovery latest_outcome"})
        assert response.status_code == 200, response.text
        context = response.json()
        assert context["evidence"]
        assert all(row["evidence_id"].startswith(report + ".") for row in context["evidence"])
        if user == "p":
            # The user message repeats the search text. Check actual source records separately.
            assert "payment_attempt" not in str(context["evidence"])
    unknown = get("unknown", analysis="draft", body={"question": "Which invoices were recovered?"})
    assert unknown.json()["proposal"] == {"status":"unsupported", "sql":"", "evidence_ids":[]}
    assert unknown.json()["supplied_evidence_ids"] == []
    original = list(index_evidence.reviewed_records())
    revised = original[:-1]
    new_text = revised[0]["content"] + " Revised definition."
    revised[0] = {**revised[0], "content": new_text, "hash": index_evidence.fingerprint(new_text)}
    monkeypatch.setattr(index_evidence, "reviewed_records", lambda: revised)
    updated = index_evidence.publish(owner)
    assert updated["revision"] != initial["revision"]
    assert updated["embedded"] == 1
    with owner.connect() as connection:
        revisions = connection.scalars(text("SELECT DISTINCT catalog_revision FROM reporting.evidence")).all()
        assert revisions == [updated["revision"]]
        assert not connection.scalar(text("SELECT EXISTS (SELECT FROM reporting.evidence WHERE evidence_id=:id)"),
                                     {"id": original[-1]["id"]})


def test_last_included_day_changes_finance_result(service):
    _, owner, prefix = service
    account = prefix + "b"
    with owner.connect() as connection:
        # Only this disposable test transaction sees the extra overage charge and payment.
        connection.execute(text("""
            INSERT INTO ingestion.invoice_line(invoice_id,kind,service_month,quantity,unit_cents,received_at)
            VALUES (:account,'overage','2026-10-01',2,50,'2026-10-01')
        """), {"account": account})
        connection.execute(text("""
            INSERT INTO ingestion.payment_attempt VALUES
            (:account,:account,'2026-11-07 12:00+00','succeeded',NULL,6100,'2026-11-07 12:00+00')
        """), {"account": account})
        connection.execute(text("SELECT set_config('fin.issuer',:iss,true),set_config('fin.subject',:sub,true)"),
                           {"iss":ISS, "sub":prefix+"f"})
        query = text("""SELECT collected_cents FROM reporting.overages('2026-10-01',:cutoff)
                        WHERE account_id=:account""")
        assert connection.scalar(query, {"account": account, "cutoff":"2026-11-07 00:00+00"}) == 0
        assert connection.scalar(query, {"account": account, "cutoff":"2026-11-08 00:00+00"}) == 100
