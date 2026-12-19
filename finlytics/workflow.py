"""Ground questions in the reviewed metric registry and execute scoped plans."""

import asyncio
import json
import re
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from . import telemetry
from .contracts import Filter, Plan
from .evidence.context import CatalogContext, lookup_evidence
from .gateway import InvalidModelReply, choose_action
from .glossary import BUSINESS_TERMS
from .evidence.policy import SECTION_REFERENCE, PolicyUnavailable, answer_policy, preview_clause
from .query_execution import (
    ClarificationNeeded,
    QueryDenied,
    execute,
    validate_report_fields,
)

PROMPT = (Path(__file__).parent / "prompts" / "investigation_v2.txt").read_text(encoding="utf-8").strip()
BUDGET_CATEGORIES = re.compile(r"\b(hosting|consulting|marketing|software)\b", re.IGNORECASE)


CASH_PAYMENT = re.compile(
    r"\b(?:cash\s+(?:(?:actually|was)\s+)*(?:paid|left|disbursed)|cash\s+outflows?|"
    r"(?:payments?|money)\s+(?:actually\s+)?(?:left|sent).*\bbank\b)\b",
    re.IGNORECASE,
)


def outcome(status, message):
    return {"status": status, "message": message}


def requested_budget_category(question):
    categories = {match.casefold() for match in BUDGET_CATEGORIES.findall(question)}
    if len(categories) != 1 or re.search(
        r"\b(?:exclude|excluding|except|without|other than|instead of|not)\b",
        question,
        re.IGNORECASE,
    ):
        return None
    category = categories.pop()
    # Marketing can refer to either a department or a cost category.
    if category != "marketing" and re.search(rf"\b{category}\s+budget\b", question, re.IGNORECASE):
        return category.title()
    return None


def planning_messages(catalog, question, previous=None, clarifications=None, *, has_cohort=False):
    context = {
        "question": question,
        "metrics": [entry.model_dump(mode="json") for entry in catalog.evidence],
        "business_terms": list(BUSINESS_TERMS),
        "previous_plan": previous,
        "has_customer_selection": has_cohort,
        "finance_procedure_available": catalog.finance_procedure,
        "knowledge_documents": catalog.knowledge_documents,
        "clarifications": clarifications or [],
        "last_complete_month": catalog.last_complete_month,
        "default_cutoff": catalog.default_cutoff,
    }
    return [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": json.dumps(context, default=str)},
    ]


class State(TypedDict, total=False):
    action: Plan
    answer: dict
    catalog: CatalogContext


async def choose_report_plan(planner, messages, reports):
    for attempt in range(2):
        try:
            action = await planner(messages)
            if action.kind == "query":
                validate_report_fields(action, reports)
            return action
        except (InvalidModelReply, QueryDenied) as error:
            if attempt:
                if isinstance(error, QueryDenied):
                    return Plan(kind="unsupported", message=str(error))
                raise
            context = json.loads(messages[-1]["content"])
            context["validation_feedback"] = str(error)
            messages = [*messages[:-1], {"role": "user", "content": json.dumps(context)}]


async def plan_question(planner, catalog, question, previous=None, clarifications=None, *, cohort=None):
    # A clarification changes the current request but retains the original question in context.
    current = clarifications[-1]["reply"] if clarifications else question
    if CASH_PAYMENT.search(current):
        return Plan(kind="unsupported")
    if SECTION_REFERENCE.search(current):
        for key, title in catalog.knowledge_documents.items():
            if title.casefold() in current.casefold():
                return Plan(kind="policy", policy_document=key)
    action = await choose_report_plan(
        planner,
        planning_messages(catalog, question, previous, clarifications, has_cohort=bool(cohort)),
        [entry.metric for entry in catalog.evidence],
    )
    if action.kind != "query":
        return action
    changes = customer_selection(action, current)
    if action.metric == "budget_variance" and (category := requested_budget_category(current)):
        changes["filters"] = [item for item in action.filters if item.field != "category"] + [
            Filter(field="category", value=category)
        ]
    return Plan.model_validate({**action.model_dump(), **changes}) if changes else action


def investigation_graph(db, identity, job, parent, planner=choose_action, on_progress=None):
    prior_answer = (parent or {}).get("answer") or {}
    saved = prior_answer.get("plan")
    cohort = prior_answer.get("cohort") or []
    replies = job.get("clarifications", [])
    question = replies[-1]["reply"] if replies else job["question"]

    async def progress(name):
        if on_progress:
            await asyncio.to_thread(on_progress, name)

    async def retrieve(_):
        await progress("retrieving")
        with telemetry.span("evidence.catalog"):
            catalog = await lookup_evidence(db, identity, job["id"])
        if catalog.scope != job["access_scope"] or not catalog.evidence:
            raise QueryDenied("Access to this investigation has changed")
        await progress("context_retrieved")
        return {"catalog": catalog}

    async def plan(state):
        if job.get("refresh_cutoff") and saved:
            action = Plan.model_validate({**saved, "cutoff": job["refresh_cutoff"]})
        else:
            action = await plan_question(
                planner, state["catalog"], job["question"], saved, replies, cohort=cohort
            )
        return {"action": action}

    async def answer(state):
        catalog = state["catalog"]
        action = state["action"]
        try:
            result = await run_action(action, catalog)
        except ClarificationNeeded as error:
            result = outcome("clarify", str(error))
        except (PolicyUnavailable, QueryDenied) as error:
            result = outcome("unsupported", str(error))
        return {"answer": result}

    async def run_action(action, catalog):
        if action.kind == "definition":
            title, definition = BUSINESS_TERMS[action.term]
            return dict(
                status="answered",
                report="definition",
                summary=title,
                message=definition,
                rows=[],
            )
        scope = job["access_scope"]
        if action.kind in ("policy", "invoice_review"):
            allowed = (
                action.policy_document in catalog.knowledge_documents
                if action.kind == "policy" and action.policy_document
                else catalog.finance_procedure
            )
            if not allowed:
                return outcome("unsupported", "The requested procedure is unavailable.")
            await progress("checking_policy")
            return await asyncio.to_thread(answer_policy, db, identity, action, job["question"], scope)
        if action.kind == "clarify":
            return outcome("clarify", action.message or "Which metric and month should I use?")
        if CASH_PAYMENT.search(question):
            return outcome(
                "unsupported", "Posted vendor spend records expenses. Cash payments require a payment ledger."
            )
        if action.kind != "query":
            return outcome(action.kind, "The available reports cannot answer that question.")

        await progress("query_running")
        result = await asyncio.to_thread(execute, db, identity, action, scope, cohort=cohort)
        if (
            result["status"] == "answered"
            and action.metric == "budget_variance"
            and catalog.finance_procedure
        ):
            try:
                clause = await asyncio.to_thread(preview_clause, db, identity, "budgets", scope)
            except PolicyUnavailable:
                clause = None
            if clause:
                result.update(citations=[clause], message=clause["excerpt"])
                result["evidence_ids"] = [*result["evidence_ids"], clause["id"]]
        return result

    graph = StateGraph(State)
    graph.add_sequence([retrieve, plan, answer])
    graph.add_edge(START, "retrieve")
    graph.add_edge("answer", END)
    return graph.compile()


def customer_selection(action, question):
    """Apply explicit selection references before SQL runs."""
    if re.search(r"\ball (?:clients|customers|accounts)\b", question, re.IGNORECASE):
        return {
            "selection": "all",
            "filters": [item for item in action.filters if item.field != "customer"],
        }
    if re.search(
        r"\b(?:those|these|same) (?:clients?|customers?|accounts?)\b",
        question,
        re.IGNORECASE,
    ):
        return {"selection": "inherit"}
    return {}
