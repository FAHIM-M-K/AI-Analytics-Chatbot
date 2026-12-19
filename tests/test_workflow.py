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


def test_budget_category_requires_an_explicit_single_budget_scope():
    assert requested_budget_category("How much of our Engineering hosting budget did we use?") == "Hosting"
    assert requested_budget_category("Compare Hosting and Consulting budgets") is None
    assert requested_budget_category("Show the Engineering budget excluding the hosting budget") is None
    assert requested_budget_category("Show the Marketing department budget") is None
    assert requested_budget_category("Show the Marketing budget") is None
