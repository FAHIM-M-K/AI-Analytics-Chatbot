import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from finlytics.contracts import Plan
from finlytics.evidence.context import CatalogContext, MetricEvidence
from finlytics.gateway import choose_action
from finlytics.glossary import BUSINESS_TERMS
from finlytics.query_execution import QueryDenied, compile_plan
from finlytics.workflow import PROMPT, choose_report_plan, investigation_graph, requested_budget_category


def test_examples_conform_to_the_planner_contract():
    plans = [
        Plan.model_validate_json(line.removeprefix("Plan: "))
        for line in PROMPT.splitlines()
        if line.startswith("Plan: ")
    ]
    assert {plan.kind for plan in plans} == {
        "clarify", "query", "policy", "invoice_review", "definition", "unsupported",
    }
    budget = next(plan for plan in plans if plan.metric == "budget_variance")
    assert {item.field for item in budget.filters} == {"department", "category"}
    assert budget.cutoff is None and not budget.group_by
    assert any(plan.policy_document == "pipeline-review" for plan in plans)
    assert any(plan.invoice_ref and plan.policy_vendor for plan in plans)
    assert any(plan.term in BUSINESS_TERMS for plan in plans)
    assert any(plan.selection == "inherit" for plan in plans)


def test_plan_rejects_invalid_dates_and_unavailable_fields():
    data = {
        "kind": "query",
        "metric": "posted_spend",
        "start": "2026-11-01",
        "end": "2026-12-01",
    }
    with pytest.raises(ValidationError, match="inclusive month start"):
        Plan.model_validate(data | {"start": "2026-11-12"})
    with pytest.raises(QueryDenied, match="unavailable for your role"):
        compile_plan(None, Plan.model_validate(data), ["bookings"])
    with pytest.raises(QueryDenied, match="fields are unavailable"):
        plan = Plan.model_validate(data | {"group_by": ["customer"]})
        compile_plan(None, plan, ["posted_spend"])


def test_planner_corrects_a_provider_rejection_and_an_invalid_dimension():
    plan = {
        "kind": "query",
        "metric": "bookings",
        "start": "2026-08-01",
        "end": "2026-09-01",
    }

    async def check(first_reply, feedback):
        requests = []
        replies = iter(
            (
                first_reply,
                httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(plan)}}]}),
            )
        )

        def respond(request):
            requests.append(json.loads(request.content))
            return next(replies)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

            async def planner(messages):
                return await choose_action(messages, client=client)

            corrected = await choose_report_plan(
                planner,
                [{"role": "user", "content": '{"question":"August bookings"}'}],
                ["bookings"],
            )
        assert corrected == Plan.model_validate(plan)
        assert len(requests) == 2 and feedback in requests[1]["messages"][-1]["content"]

    asyncio.run(
        check(
            httpx.Response(400, json={"error": {"code": "json_validate_failed"}}),
            "schema",
        )
    )
    invalid = json.dumps({**plan, "filters": [{"field": "month", "value": "2026-08-01"}]})
    asyncio.run(
        check(
            httpx.Response(200, json={"choices": [{"message": {"content": invalid}}]}),
            "month",
        )
    )


def test_cash_payment_question_does_not_run_posted_spend(monkeypatch):
    async def catalog(*_):
        return CatalogContext(
            evidence=[
                MetricEvidence(
                    id="posted_spend.definition",
                    metric="posted_spend",
                    title="Posted spend",
                    definition="Posted supplier costs.",
                    dimensions=("vendor",),
                )
            ],
            scope="scope",
            last_complete_month=None,
            default_cutoff=None,
        )

    async def planner(_):
        pytest.fail("A cash payment question must not call the model")

    def unexpected_sql(*_, **__):
        pytest.fail("A cash payment question must not run an expense report")

    monkeypatch.setattr("finlytics.workflow.lookup_evidence", catalog)
    monkeypatch.setattr("finlytics.workflow.execute", unexpected_sql)
    job = {
        "id": "job",
        "question": "How much cash actually left our bank accounts for supplier payments?",
        "access_scope": "scope",
    }
    state = asyncio.run(investigation_graph(None, {}, job, None, planner).ainvoke({}))
    assert state["answer"]["status"] == "unsupported"


def test_bare_sales_clarifies_without_provider_or_sql(monkeypatch):
    from evaluation.run import CASES, check_answer
    from finlytics.evidence.context import metric_evidence

    async def lookup(*_):
        return CatalogContext(
            evidence=[metric_evidence("bookings"), metric_evidence("earned_revenue")],
            scope="finance", last_complete_month=None, default_cutoff=None,
        )

    def unexpected(*args, **kwargs):
        pytest.fail("Ambiguous sales must be clarified before model or report execution")

    monkeypatch.setattr("finlytics.workflow.lookup_evidence", lookup)
    monkeypatch.setattr("finlytics.workflow.execute", unexpected)
    case = next(c for c in CASES if c["id"] == "ambiguous-sales")
    for question in [case["question"], "What were sales in March 2026?", "Show our Q2 2025 sales",
                     "Sales figures last month?", "TOTAL SALES"]:
        job = {"id": "job", "access_scope": "finance", "question": question}
        state = asyncio.run(investigation_graph(None, {}, job, None, unexpected).ainvoke({}))
        check_answer(case, {"state": "awaiting_clarification", "answer": state["answer"]})


def test_sales_choice_and_scope_reach_planner():
    from finlytics.evidence.context import metric_evidence
    from finlytics.workflow import plan_question

    catalog = CatalogContext(
        evidence=[metric_evidence("bookings"), metric_evidence("earned_revenue")],
        scope="finance", last_complete_month=None, default_cutoff=None,
    )
    calls = []

    async def planner(messages):
        calls.append(json.loads(messages[-1]["content"]))
        return Plan(kind="query", metric="bookings", start="2026-03-01", end="2026-04-01")

    question = "March 2026 sales"
    reply = [{"prompt": "Which measure?", "reply": "Signed bookings"}]
    choice = asyncio.run(plan_question(planner, catalog, question, clarifications=reply))
    assert choice.metric == "bookings" and calls[-1]["clarifications"] == reply
    asyncio.run(plan_question(planner, catalog, question, previous=choice.model_dump(mode="json")))
    asyncio.run(plan_question(planner, catalog, "Show sales bookings for March 2026"))
    asyncio.run(plan_question(planner, catalog, "Show sales team expenses"))
    catalog.evidence = [metric_evidence("bookings")]
    asyncio.run(plan_question(planner, catalog, question))
    assert len(calls) == 5


def test_policy_search_uses_clarified_section(monkeypatch):
    from finlytics.evidence.context import metric_evidence
    from finlytics.evidence.policy import SECTION_REFERENCE

    async def lookup(*_):
        return CatalogContext(
            evidence=[metric_evidence("open_pipeline")], scope="sales",
            last_complete_month=None, default_cutoff=None,
            knowledge_documents={"pipeline-review": "Pipeline Review and Deal Handoff"},
        )

    def answer(db, identity, plan, question, scope):
        assert plan.policy_document == "pipeline-review"
        assert SECTION_REFERENCE.search(question)[1] == "1.3"
        assert "signed agreement" in question
        return {"status": "answered"}

    monkeypatch.setattr("finlytics.workflow.lookup_evidence", lookup)
    monkeypatch.setattr("finlytics.workflow.answer_policy", answer)
    job = {
        "id": "job", "access_scope": "sales", "question": "Does section 1.2 cover a signed agreement?",
        "clarifications": [{"reply": "I meant section 1.3 of Pipeline Review and Deal Handoff."}],
    }
    state = asyncio.run(investigation_graph(None, {}, job, None).ainvoke({}))
    assert state["answer"]["status"] == "answered"


def test_budget_category_requires_an_explicit_single_budget_scope():
    assert requested_budget_category("How much of our Engineering hosting budget did we use?") == "Hosting"
    assert requested_budget_category("Compare Hosting and Consulting budgets") is None
    assert requested_budget_category("Show the Engineering budget excluding the hosting budget") is None
    assert requested_budget_category("Show the Marketing department budget") is None
    assert requested_budget_category("Show the Marketing budget") is None


def test_explicit_budget_request_compiles_without_model(monkeypatch):
    from datetime import date, datetime, UTC
    from pathlib import Path
    from unittest.mock import MagicMock
    from finlytics import workflow
    from finlytics.evidence.context import metric_evidence

    case = next(c for c in json.loads(Path("evaluation/cases.json").read_text(encoding="utf-8"))
                if c["id"] == "hosting-budget-revision")
    cutoff = datetime(2026, 12, 6, tzinfo=UTC)
    catalog = CatalogContext(
        evidence=[metric_evidence("budget_variance")], scope="engineering",
        last_complete_month=date(2026, 11, 1), default_cutoff=cutoff, finance_procedure=True,
    )

    async def lookup(*_):
        return catalog

    async def planner(_):
        pytest.fail("A fully specified budget request must not depend on model output")

    def execute(db, identity, plan, scope, **kwargs):
        assert scope == catalog.scope
        conn = MagicMock()
        conn.execute.return_value.mappings.return_value.one_or_none.return_value = {
            "first_month": date(2026, 1, 1), "last_month": catalog.last_complete_month,
            "cutoff": cutoff,
        }
        sql, parameters, _ = compile_plan(conn, plan, ["budget_variance"])
        assert parameters == {
            "metric": "budget_variance", "start": date(2026, 11, 1), "end": date(2026, 12, 1),
            "cutoff": cutoff, "filter_0": "Engineering", "filter_1": "Hosting",
        }
        assert "SUM(component_one) AS actual" in sql and "SUM(component_two) AS budget" in sql
        assert "lower(department)=lower(:filter_0)" in sql
        assert "lower(category)=lower(:filter_1)" in sql
        return {"status": "answered", "report": plan.metric, "evidence_ids": ["budget_variance.definition"]}

    def clause(db, identity, topic, scope):
        assert topic == "budgets" and scope == catalog.scope
        return {"id": case["citation"], "excerpt": "Use the latest approved revision at cutoff."}

    monkeypatch.setattr(workflow, "lookup_evidence", lookup)
    monkeypatch.setattr(workflow, "execute", execute)
    monkeypatch.setattr(workflow, "preview_clause", clause)
    job = {"id": "job", "access_scope": catalog.scope, "question": case["question"]}
    result = asyncio.run(investigation_graph(None, {}, job, None, planner).ainvoke({}))
    assert result["answer"]["report"] == "budget_variance"
    assert case["citation"] in result["answer"]["evidence_ids"]


def test_budget_routing_generalizes_and_cannot_bypass_catalog():
    from datetime import date
    from finlytics.evidence.context import metric_evidence
    from finlytics.workflow import explicit_budget_plan

    catalog = CatalogContext(
        evidence=[metric_evidence("budget_variance")], scope="finance",
        last_complete_month=None, default_cutoff=None, finance_procedure=True,
    )
    for question, start, end, dept, category in [
        ("Calculate Delivery's consulting budget variance for April 2026.",
         date(2026, 4, 1), date(2026, 5, 1), "Delivery", "Consulting"),
        ("Show December 2025 Finance software budget variance.",
         date(2025, 12, 1), date(2026, 1, 1), "Finance", "Software"),
        ("In June 2026, how much over or under Marketing's marketing budget did we finish?",
         date(2026, 6, 1), date(2026, 7, 1), "Marketing", "Marketing"),
    ]:
        plan = explicit_budget_plan(question, catalog)
        assert plan.start == start and plan.end == end and plan.cutoff is None
        assert {f.field: f.value for f in plan.filters} == {"department": dept, "category": category}
        assert explicit_budget_plan(question, catalog.model_copy(update={"evidence": []})) is None
        assert explicit_budget_plan(question, catalog.model_copy(update={"finance_procedure": False})) is None
    for question in [
        "Show Engineering hosting budget variance for June 2026 excluding credits.",
        "Show Engineering hosting budget variance for June 2026 as a percentage.",
        "Show Engineering hosting budget variance for June 2026 compared with May.",
        "Show the hosting budget variance for June 2026.",
        "Show Engineering hosting budget variance.",
    ]:
        assert explicit_budget_plan(question, catalog) is None


def test_clarifying_month_preserves_explicit_budget_category():
    from finlytics.evidence.context import metric_evidence
    from finlytics.workflow import plan_question

    catalog = CatalogContext(
        evidence=[metric_evidence("budget_variance")], scope="finance",
        last_complete_month=None, default_cutoff=None,
    )

    async def planner(_):
        return Plan(kind="query", metric="budget_variance", start="2026-11-01", end="2026-12-01")

    plan = asyncio.run(plan_question(
        planner, catalog, "Were we over our hosting budget?",
        clarifications=[{"prompt": "Which month?", "reply": "November 2026"}],
    ))
    assert [(item.field, item.value) for item in plan.filters] == [("category", "Hosting")]


def test_limited_customer_report_saves_only_displayed_customers(monkeypatch):
    from contextlib import nullcontext
    from datetime import date, datetime, UTC
    from unittest.mock import MagicMock
    from finlytics import query_execution as reports

    conn = MagicMock()
    window, version, result = MagicMock(), MagicMock(), MagicMock()
    window.mappings.return_value.one_or_none.return_value = {
        "first_month": date(2026, 1, 1), "last_month": date(2026, 11, 1),
        "cutoff": datetime(2026, 12, 1, tzinfo=UTC),
    }
    version.one.return_value = ("demo", 1)
    result.mappings.return_value = [
        {"customer": "Elm", "_customer_id": 7, "amount": 100},
        {"customer": "Birch", "_customer_id": 9, "amount": 50},
    ]
    conn.execute.side_effect = [window, version, result]
    monkeypatch.setattr(reports, "employee_connection", lambda *_: nullcontext(conn))
    monkeypatch.setattr(reports, "require_scope", lambda *_: ("Finance", ["bookings"], "demo"))
    monkeypatch.setattr(reports.CacheEntry, "read", lambda self: None)
    plan = Plan(kind="query", metric="bookings", start="2026-11-01", end="2026-12-01",
                group_by=["customer"], limit=1)
    answer = reports.execute(None, {}, plan)
    assert "MIN(customer_id)" in answer["sql"]
    assert answer["rows"] == [{"customer": "Elm", "amount": "100"}]
    assert answer["cohort"] == ["7"]


@pytest.mark.parametrize("calls, expected", [(2, "awaiting_clarification"), (3, "failed")])
def test_no_clarification_prompt_without_remaining_model_calls(monkeypatch, calls, expected):
    from datetime import datetime, UTC
    from unittest.mock import MagicMock
    from finlytics import job_queue

    store = MagicMock()
    store.connect.return_value.__enter__.return_value.scalar.return_value = calls
    change = MagicMock()
    monkeypatch.setattr(job_queue, "change", change)
    job = {"id": "demo", "created_at": datetime.now(UTC)}
    job_queue.finish(store, job, "awaiting_clarification", {"status": "clarify"})
    assert change.call_args.args[3]["state"] == expected


def test_controlled_demo_reports_match_ui_examples(monkeypatch):
    import re
    from pathlib import Path
    from deployment.model_stub import app
    from finlytics.evidence.context import metric_evidence
    from finlytics.workflow import plan_question

    composer = Path("frontend/src/components/Composer.tsx").read_text(encoding="utf-8")
    prompts = re.findall(r'prompt: "([^"]+)"', composer)
    expected = [
        ("posted_spend", 11, "vendor"),
        ("earned_revenue", 11, "product"),
        ("bookings", 10, "customer"),
    ]
    monkeypatch.setenv("MODEL_DELAY_SECONDS", "0")
    monkeypatch.setenv("GROQ_API_KEY", "controlled-test")

    async def check():
        catalog = CatalogContext(
            evidence=[metric_evidence(name) for name, _, _ in expected],
            scope="finance", last_complete_month=None, default_cutoff=None,
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            async def planner(messages):
                return await choose_action(messages, endpoint="http://stub/chat/completions", client=client)

            for prompt, (metric, month, group) in zip(prompts, expected, strict=True):
                plan = await plan_question(planner, catalog, prompt)
                assert plan.metric == metric and plan.group_by == [group]
                assert plan.start.month == month and plan.end.month == month + 1
                if metric == "posted_spend":
                    assert {f.value for f in plan.filters} == {"Engineering", "Hosting"}
            assert (await plan_question(planner, catalog, "Unrecognized request")).kind == "unsupported"

    asyncio.run(check())


def test_pipeline_retry_keeps_correction_when_provider_throttles(monkeypatch):
    from finlytics import job_queue
    from finlytics.evidence.context import metric_evidence
    from finlytics.workflow import plan_question

    catalog = CatalogContext(
        evidence=[metric_evidence("open_pipeline")], scope="sales",
        last_complete_month=None, default_cutoff=None,
    )
    calls = []
    question = "Show my pipeline by stage as of April 8, 2026 at 15:00 UTC."

    async def provider(messages):
        calls.append(json.loads(messages[-1]["content"]))
        if len(calls) == 2:
            raise httpx.HTTPStatusError(
                "throttled", request=httpx.Request("POST", "https://example.test"),
                response=httpx.Response(429),
            )
        return Plan(
            kind="query", metric="open_pipeline", start="2026-04-01", end="2026-05-01",
            cutoff="2026-04-08T15:00:00Z",
            group_by=["stage"] if "validation_feedback" in calls[-1] else ["vendor"],
        )

    job = {"checkpoint": {}}
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(plan_question(provider, catalog, question, checkpoint=job["checkpoint"]))
    saved = {}
    monkeypatch.setattr(job_queue, "change", lambda store, job, sql, values: saved.update(values))
    job_queue.requeue(None, job, delay=10)
    plan = asyncio.run(plan_question(provider, catalog, question, checkpoint=json.loads(saved["checkpoint"])))
    assert calls[1]["validation_feedback"] == calls[2]["validation_feedback"]
    assert plan.group_by == ["stage"] and len(calls) == 3


def test_execution_retry_reuses_validated_plan(monkeypatch):
    from fastapi import HTTPException
    from finlytics.evidence.context import metric_evidence
    from finlytics import workflow

    catalog = CatalogContext(
        evidence=[metric_evidence("budget_variance")], scope="engineering",
        last_complete_month=None, default_cutoff=None,
    )
    async def lookup(*_):
        return catalog

    model_calls = []
    async def planner(_):
        model_calls.append(1)
        return Plan(kind="query", metric="budget_variance", start="2026-11-01", end="2026-12-01")

    attempts = []
    def execute(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise HTTPException(503, "Report read capacity reached")
        return {"status": "answered", "report": "budget_variance"}

    monkeypatch.setattr(workflow, "lookup_evidence", lookup)
    monkeypatch.setattr(workflow, "execute", execute)
    job = {"id": "job", "access_scope": "engineering", "question": "Show November 2026 consulting budget variance"}
    with pytest.raises(HTTPException):
        asyncio.run(investigation_graph(None, {}, job, None, planner).ainvoke({}))

    # Simulate a fresh worker loading the persisted checkpoint.
    recovered = {**job, "checkpoint": json.loads(json.dumps(job["checkpoint"]))}
    answer = asyncio.run(investigation_graph(None, {}, recovered, None, planner).ainvoke({}))
    assert answer["answer"]["status"] == "answered"
    assert len(model_calls) == 1 and len(attempts) == 2
