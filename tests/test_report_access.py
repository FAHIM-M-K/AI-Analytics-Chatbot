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
        reader, writer, jobs = [f"t_{prefix}_{s}" for s in ("read", "audit", "jobs")]
        password = uuid4().hex
        for login, role in ((reader, "fin_report_api"), (writer, "fin_audit_writer"), (jobs, "fin_job_store")):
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
                     ISS, keys, pool_size=1, job_url=url.set(username=jobs,password=password))
    with TestClient(app) as client:
        def get(user, name=None, dates=None, *, analysis=None, investigation=None, request_key=None, body=None, **claims):
            payload = dict(iss=ISS, sub=prefix+user, aud="finlytics-api", typ="Bearer",
                           exp=datetime.now(timezone.utc)+timedelta(minutes=5))
            token = jwt.encode(payload | claims, key, algorithm="RS256")
            if investigation is not None:
                headers = {"Authorization": "Bearer " + token}
                if body is None:
                    return client.get("/v1/investigations/" + investigation, headers=headers)
                headers["Idempotency-Key"] = request_key
                return client.post("/v1/investigations", json=body, headers=headers)
            if analysis:
                return client.post("/v1/analysis/" + analysis, json=body,
                                   headers={"Authorization": "Bearer " + token})
            path = "/v1/reports" if name is None else "/v1/reports/" + name
            return client.get(path, params=DATES.get(name) if dates is None else dates,
                              headers={"Authorization": "Bearer "+token})
        get.reader_url = url.set(username=reader, password=password)
        yield get, owner, prefix
    with owner.begin() as c:
        for login in (reader, writer, jobs):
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

def test_investigation_ownership_replay_and_department_transfer(service):
    get, owner, prefix = service
    body = {"question": "Show October billed overages through November 7"}
    def submit(question):
        return get("f", investigation="", request_key="october", body=question)
    first = submit(body)
    assert first.status_code == 202
    job_id = first.json()["id"]
    assert submit(body).json()["id"] == job_id
    assert submit({"question":"Another question"}).status_code == 409
    assert get("p", investigation=job_id).status_code == 404
    with owner.begin() as conn:
        conn.execute(text("""UPDATE app.investigation SET state='completed',
                          answer='{"status":"answered","rows":[]}' WHERE id=:id"""), {"id":job_id})
        conn.execute(text("UPDATE app.employee SET team='product' WHERE issuer=:issuer AND subject=:subject"),
                     {"issuer": ISS, "subject": prefix+"f"})
    try:
        assert get("f", investigation=job_id).status_code == 403
        assert get("f", investigation="", request_key="follow",
                   body={**body, "parent_id":job_id}).status_code == 403
        assert get("f", investigation="", request_key="product",
                   body={"question":"Show Product activation"}).status_code == 202
    finally:
        with owner.begin() as conn:
            conn.execute(text("UPDATE app.employee SET team='finance' WHERE issuer=:issuer AND subject=:subject"),
                         {"issuer": ISS,"subject": prefix+"f"})

@pytest.mark.parametrize("additional_payment", [False, True])
def test_worker_followup_reuses_original_invoices(service, additional_payment, monkeypatch):
    import asyncio
    import sys
    from finlytics import index_evidence, sql_draft
    from finlytics.workflow import Action, investigation_graph

    get, owner, prefix = service
    vectors = lambda texts: [[1.0] + [0.0] * 383 for _ in texts]
    monkeypatch.setattr(index_evidence, "encode", vectors)
    monkeypatch.setattr(sql_draft, "encode", vectors)
    index_evidence.publish(owner)
    if additional_payment:
        with owner.begin() as conn:
            conn.execute(text("INSERT INTO ingestion.payment_attempt VALUES "
                              "(:id,:account,'2026-11-07','succeeded',NULL,6000,'2026-11-07')"),
                         {"id":prefix+"extra", "account":prefix+"b"})
    reader = create_engine(get.reader_url)
    dsn = get.reader_url.set(drivername="postgresql").render_as_string(hide_password=False)
    job = dict(id=uuid4(),issuer=ISS,subject=prefix+"a",department="payments",
               question="Show October invoices unpaid at close.")
    async def run():
        async def planner(messages):
            return Action(kind="report",result_shape="per_invoice",report="recovery",dates={**DATES["recovery"], "cutoff":CLOSE},
                          evidence_ids=["recovery.interface"])
        graph = investigation_graph(reader,dsn,job,None,planner)
        original = (await graph.ainvoke({}))["answer"]
        async def followup(messages):
            return Action(kind="report",result_shape="per_invoice",report="recovery",dates=DATES["recovery"],evidence_ids=["recovery.interface"])
        next_job = {**job,"id":uuid4(),"question":"What had we recovered on those invoices through November 7?"}
        graph = investigation_graph(reader,dsn,next_job,dict(question=job["question"],answer=original),followup)
        answer = (await graph.ainvoke({}))["answer"]
        assert set(answer["cohort"]) == set(original["cohort"]) == {prefix+"a",prefix+"b"}
        assert sum(row["recovered_cents"] for row in answer["rows"]) == (12000 if additional_payment else 6000)
        assert answer["original_cutoff"] == original["original_cutoff"]
    try:
        factory = asyncio.SelectorEventLoop if sys.platform=="win32" else None
        with asyncio.Runner(loop_factory=factory) as runner:
            runner.run(run())
    finally:
        reader.dispose()

def test_unknown_employee_has_no_mcp_evidence(service, monkeypatch):
    import asyncio
    from finlytics.evidence_tool import lookup_evidence
    from finlytics import sql_draft

    get, _, _ = service
    reader = create_engine(get.reader_url)
    monkeypatch.setattr(sql_draft, "encode", lambda texts: [[1.0] + [0.0] * 383 for _ in texts])
    try:
        result = asyncio.run(lookup_evidence(reader, {"issuer": ISS, "subject": "absent"},
                                            uuid4(), "Show recovery"))
        assert result.evidence == []
    finally:
        reader.dispose()

def test_collection_calculations_have_distinct_meanings(service):
    from finlytics.workflow import Action, planned_query

    _, owner, _ = service
    dates = {"month": "2026-10-01", "cutoff": END}
    with owner.connect() as conn:
        for calculation, expected in [("collection_share", 10), ("mean_account_collection_rate", 50)]:
            action = Action(kind="report", report="overages", dates=dates,
                            result_shape="overall", calculation=calculation)
            query = planned_query(action, {"overages"})
            for pairs, target in [("(100,100),(900,0)", expected), ("(0,0)", None)]:
                value = conn.scalar(text(f"SELECT {query.projection} FROM (VALUES {pairs}) AS x(billed_cents,collected_cents)"))
                assert value == target
    with pytest.raises(ValueError, match="shape"):
        planned_query(Action(kind="report", report="overages", dates=dates,
                             result_shape="overall"), {"overages"})
