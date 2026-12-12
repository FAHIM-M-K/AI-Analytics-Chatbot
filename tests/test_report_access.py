"""Integration tests against a migrated, disposable PostgreSQL database named *_test."""

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from conftest import ISS, START, CLOSE, END, DATES, run_async


def test_report_results_and_connection_reuse(service):
    get, owner, prefix = service
    for name, user in (
        ("activation", "p"),
        ("overages", "f"),
        ("recovery", "a"),
        ("recovery", "b"),
    ):
        response = get(user, name)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["dataset_revision"] == "finlytics_v1"
        query = Path(f"reporting/sql/{name}.sql").read_text()
        with owner.connect() as c:
            expected = [dict(r) for r in c.execute(text(query), DATES[name]).mappings()]
            audit = text("SELECT status FROM app.report_access WHERE request_id=:rid")
            assert c.scalar(audit, {"rid": result["request_id"]}) == 200
        rows = result["rows"]
        if name == "activation":
            for row in rows:
                assert float(row.pop("activation_percent")) == round(
                    100 * row["activated"] / row["eligible"], 2
                )
        assert rows == expected and rows
        if name == "recovery":
            balances = {r["invoice_id"]: r["recovered_cents"] for r in rows}
            assert balances[prefix + "a"] == 6000 and balances[prefix + "b"] == 0
    at_close = get("a", "recovery", DATES["recovery"] | {"cutoff": CLOSE}).json()[
        "rows"
    ]
    assert (
        next(r["recovered_cents"] for r in at_close if r["invoice_id"] == prefix + "a")
        == 0
    )


def test_denial_and_revocation(service):
    get, owner, prefix = service
    for user, expected in (("p", ["activation"]), ("f", ["overages"]), ("unknown", [])):
        assert [report["report_id"] for report in get(user).json()] == expected
    assert get("p", "recovery").status_code == 403
    assert get("p", "activation", aud="different-api").status_code == 401
    assert get("p", "activation", exp=1).status_code == 401
    assert (
        get("a", "recovery", DATES["recovery"] | {"cutoff": START}).status_code == 422
    )
    assert get("b", "recovery").status_code == 200
    identity = {"iss": ISS, "sub": prefix + "b"}
    with owner.begin() as c:
        c.execute(text("DELETE FROM app.employee WHERE issuer=:iss AND subject=:sub"), identity)
    try:
        assert get("b", "recovery").status_code == 403
        assert get("b").json() == []
    finally:
        with owner.begin() as c:
            c.execute(text("INSERT INTO app.employee VALUES (:iss,:sub,'payments')"), identity)


def test_database_enforces_capability_without_api(service):
    _, owner, prefix = service
    for statement in (
        "SELECT * FROM ingestion.invoice",
        "SELECT * FROM app.employee",
        "SELECT * FROM reporting.recovery(now(), now(), now())",
    ):
        with pytest.raises(ProgrammingError) as denied, owner.begin() as conn:
            conn.exec_driver_sql("SET LOCAL ROLE fin_report_api")
            conn.execute(
                text(
                    "SELECT set_config('fin.issuer', :iss, true), set_config('fin.subject', :sub, true)"
                ),
                {"iss": ISS, "sub": prefix + "p"},
            )
            conn.exec_driver_sql(statement)
        assert denied.value.orig.sqlstate == "42501"


def test_retrieval_only_returns_authorized_evidence(service, published_evidence):
    get, _, _ = service
    for user, report in (("f", "overages"), ("p", "activation"), ("a", "recovery")):
        response = get(
            user,
            analysis="context",
            body={"question": "reporting.recovery latest_outcome"},
        )
        assert response.status_code == 200, response.text
        context = response.json()
        assert context["evidence"]
        assert all(
            row["evidence_id"].startswith(report + ".") for row in context["evidence"]
        )
        if user == "p":
            # The user message repeats the search text. Check actual source records separately.
            assert "payment_attempt" not in str(context["evidence"])
    unknown = get(
        "unknown", analysis="draft", body={"question": "Which invoices were recovered?"}
    )
    assert unknown.json()["proposal"] == {
        "status": "unsupported",
        "sql": "",
        "evidence_ids": [],
    }
    assert unknown.json()["supplied_evidence_ids"] == []


def test_followup_and_refresh_preserve_invoice_cohort(service, published_evidence, worker_engines):
    from datetime import datetime
    from finlytics.workflow import Action, investigation_graph

    get, _, prefix = service
    _, reader = worker_engines

    def ask(question, cutoff, parent=None, refresh=False, mode="auto"):
        job = dict(id=uuid4(), issuer=ISS, subject=prefix + "a", department="payments", question=question)
        if refresh:
            job["refresh_cutoff"] = datetime.fromisoformat(cutoff)

        async def planner(messages):
            assert not refresh, "A refresh should reuse the original calculation"
            return Action(
                kind="report", report="recovery", result_shape="per_invoice", cohort_mode=mode,
                dates={**DATES["recovery"], "cutoff": cutoff}, evidence_ids=["recovery.interface"],
            )

        graph = investigation_graph(reader, get.dsn, job, parent, planner)
        return run_async(graph.ainvoke({}))["answer"]

    question = "Show October invoices unpaid at close."
    original = ask(question, CLOSE)
    parent = {"question": question, "answer": original}
    followup = ask("What had we recovered on those invoices through November 7?", END, parent)
    refreshed = ask("Refresh the cutoff.", END, parent, refresh=True)
    independent = ask("What did we recover overall?", END, parent, mode="new")
    assert independent["original_cutoff"] == independent["dates"]["cutoff"]
    september = ask("Show September 2026 invoices through October 7 inclusive UTC.", END, parent, mode="reuse")
    assert september["dates"]["start"].startswith("2026-09-01")
    assert september["dates"]["cutoff"].startswith("2026-10-08")
    assert september["cohort"] == []
    assert refreshed["rows"] == followup["rows"]
    assert original["dates"]["cutoff"] != refreshed["dates"]["cutoff"]
    assert set(followup["cohort"]) == set(original["cohort"]) == {prefix + "a", prefix + "b"}
    assert sum(row["recovered_cents"] for row in followup["rows"]) == 6000
    assert followup["original_cutoff"] == original["original_cutoff"]


def test_collection_calculations_have_distinct_meanings(service):
    from finlytics.workflow import Action, planned_query

    _, owner, _ = service
    dates = {"month": "2026-10-01", "cutoff": END}
    with owner.connect() as conn:
        for calculation, expected in [
            ("collection_share", 10),
            ("mean_account_collection_rate", 50),
        ]:
            action = Action(
                kind="report",
                report="overages",
                dates=dates,
                result_shape="overall",
                calculation=calculation,
            )
            query = planned_query(action, {"overages"})
            for pairs, target in [("(100,100),(900,0)", expected), ("(0,0)", None)]:
                value = conn.scalar(
                    text(
                        f"SELECT {query.projection} FROM (VALUES {pairs}) AS x(billed_cents,collected_cents)"
                    )
                )
                assert value == target
    with pytest.raises(ValueError, match="shape"):
        planned_query(
            Action(
                kind="report", report="overages", dates=dates, result_shape="overall"
            ),
            {"overages"},
        )
