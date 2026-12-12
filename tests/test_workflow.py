import asyncio
from datetime import date
import json

import httpx
import pytest

from finlytics import workflow
from finlytics.workflow import Action, planned_query
from finlytics.query_execution import QueryDenied, compile_draft


def test_projection_keeps_dates_and_permissions_separate():
    action = Action(
        kind="sql",
        report="overages",
        dates={"month": "2026-07-01"},
        through_date="2026-08-07",
        calculation="custom_sql",
        result_shape="overall",
        projection="SUM(billed_cents) AS total",
    )
    query = planned_query(action, {"overages"})
    assert query.projection == "SUM(billed_cents) AS total"
    assert query.dates["cutoff"] == "2026-08-08T00:00:00Z"
    for value in (
        "SUM(unknown_column)",
        "COUNT(*) FROM reporting.overages",
        "COUNT(*) LIMIT 1",
    ):
        with pytest.raises(QueryDenied):
            planned_query(action.model_copy(update={"projection": value}), {"overages"})
    with pytest.raises(QueryDenied):
        planned_query(action, {"activation"})
    with pytest.raises(ValueError, match="requested number"):
        planned_query(action.model_copy(update={"expected_columns": 2}), {"overages"})


def test_explicit_cohort_and_cutoff_override_conflicting_structured_dates():
    window = workflow.explicit_report_window(
        "Count plan groups. Use December 2026 through January 9 inclusive UTC."
    )
    action = Action(
        kind="sql",
        report="activation",
        calculation="custom_sql",
        result_shape="overall",
        projection="COUNT(*) AS plan_count",
        dates={"start": "2026-12-01", "stop": "2027-01-10", "cutoff": "2027-01-11"},
    )
    result = planned_query(action, {"activation"}, window)
    assert result.dates == {
        "start": "2026-12-01T00:00:00Z",
        "stop": "2027-01-01T00:00:00Z",
        "cutoff": "2027-01-10T00:00:00Z",
    }
    assert (
        workflow.explicit_report_window(
            "Compare December 2026 and January 2027 through January 9 UTC."
        )
        is None
    )


def test_model_fallback_and_throttling(monkeypatch):
    requests = []
    message = {"content": '{"kind":"clarify","message":"Which month?"}'}
    responses = iter([
        httpx.Response(400, json={"error": {"code": "tool_use_failed"}}),
        httpx.Response(200, json={"choices": [{"message": message}]}),
        httpx.Response(429, headers={"Retry-After": "12"}),
    ])

    def respond(request):
        requests.append(json.loads(request.content))
        return next(responses)

    client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport))
    monkeypatch.setenv("GROQ_API_KEY", "stub")
    reservations = []
    action = asyncio.run(workflow.choose_action([], reserve=reservations.append))
    assert action.kind == "clarify"
    assert reservations == [request["messages"] for request in requests]
    assert requests[0]["tools"]
    assert requests[1]["response_format"]["type"] == "json_schema"
    with pytest.raises(httpx.HTTPStatusError) as error:
        asyncio.run(workflow.choose_action([]))
    assert error.value.response.headers["Retry-After"] == "12"
    assert len(requests) == 3


def test_draft_does_not_call_provider_when_budget_is_full(monkeypatch):
    from finlytics.evidence.context import PromptContext, build_prompt
    from finlytics.evidence.retrieval import Evidence
    from finlytics.job_queue import ProviderBusy
    from finlytics.sql_draft import generate_draft

    evidence = Evidence(evidence_id="overages.definition", content="Overage charges", catalog_revision="test")
    context: PromptContext = build_prompt("Show overage charges", [evidence])

    def reserve(messages):
        assert messages == context.messages
        raise ProviderBusy()

    monkeypatch.setenv("GROQ_API_KEY", "stub")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: pytest.fail("Provider accessed"))
    with pytest.raises(ProviderBusy):
        asyncio.run(generate_draft(context, reserve))


@pytest.mark.parametrize("report", ["overages", "recovery", "activation"])
def test_full_sql_matches_requested_month_and_cutoff(report):
    window = (date(2026, 10, 1), date(2026, 11, 9))
    period = "'2026-10-01'" if report == "overages" else "'2026-10-01T00:00:00Z', '2026-11-01T00:00:00Z'"
    sql = f"SELECT * FROM reporting.{report}({period}, '2026-11-10T00:00:00Z')"
    action = Action(kind="sql", sql=sql, result_shape=workflow.REPORT_SHAPE[report])
    assert planned_query(action, {report}, window).report == report
    for wrong_sql in (sql.replace("11-10", "11-09"), sql.replace("10-01", "09-01")):
        with pytest.raises(ValueError, match="explicitly requested"):
            planned_query(action.model_copy(update={"sql": wrong_sql}), {report}, window)


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM reporting.recovery",
        "SELECT * FROM ingestion.invoice",
        "SELECT * FROM reporting.recovery('2026-10-01','2026-11-01','2026-11-08')",
        "SELECT * FROM reporting.overages('2026-10-01','2026-11-08'); SELECT 3",
        "SELECT * FROM reporting.overages('2026-10-01','2026-11-08') JOIN ingestion.invoice ON true",
    ],
)
def test_query_outside_finance_contract_is_denied(statement):
    with pytest.raises(QueryDenied):
        compile_draft(statement, {"overages"})
