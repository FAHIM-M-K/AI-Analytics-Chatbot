"""Ground questions in the reviewed metric registry and execute scoped plans."""

import asyncio
import json
import re
from calendar import month_name
from datetime import date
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
    next_month,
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


# Only route fully specified, single-period budget requests. Anything outside
# this grammar (multiple periods, exclusions, ratios, etc.) goes to the planner.
_MONTHS = {name.casefold(): number for number, name in enumerate(month_name) if name}
_SALES_PERIOD = rf"(?:(?:{'|'.join(_MONTHS)}|q[1-4])(?: 20\d{{2}})?|20\d{{2}}|(?:last|this) (?:month|quarter|year))"
_BARE_SALES = re.compile(
    r"(?:please )?(?:(?:can|could|would) you )?"
    r"(?:(?:(?:show|give|tell|get)(?: me| us)?|what (?:was|were|are|is)|how much were) )?"
    rf"(?:(?:the|our|my) )?(?:{_SALES_PERIOD} )?(?:total )?sales"
    rf"(?: numbers?| figures?| total| amount)?(?:(?: for| in| during)? {_SALES_PERIOD})?[?.!]?"
)
_PERIOD = rf"(?P<month>{'|'.join(_MONTHS)})\s+(?P<year>20\d{{2}})"
_BUDGET_SCOPE = (
    r"(?P<department>engineering|sales|marketing|delivery|procurement|finance)"
    r"(?:['’]s)?\s+(?P<category>hosting|consulting|marketing|software)\s+budget"
)
_BUDGET_REQUESTS = (
    rf"(?:at|in|for)\s+{_PERIOD}(?:\s+close)?[,]?\s+"
    rf"(?:show\s+)?how (?:far|much) (?:above or below|over or under)\s+(?:our\s+)?(?:approved\s+)?"
    rf"{_BUDGET_SCOPE}\s+(?:did we (?:land|finish|spend)|we (?:landed|finished|spent))[.?]?",
    rf"(?:show|calculate|report)\s+(?:the\s+)?{_BUDGET_SCOPE}\s+variance\s+"
    rf"(?:for|in)\s+{_PERIOD}[.?]?",
    rf"(?:show|calculate|report)\s+(?:the\s+)?{_PERIOD}\s+{_BUDGET_SCOPE}\s+variance[.?]?",
)
_BUDGET_EVIDENCE = (
    r"(?:\s+(?:show|include) actual spend and (?:approved )?budget[,]?)?"
    r"(?:\s+(?:and\s+)?cite (?:the\s+)?"
    r"(?:budget revision rule|rule for selecting the budget revision))?[.?]?"
)


def explicit_budget_plan(question, catalog):
    """Compile clear budget requests without asking the model to infer known values."""
    if not catalog.finance_procedure or "budget_variance" not in {e.metric for e in catalog.evidence}:
        return None
    question = " ".join(question.casefold().split())
    for pattern in _BUDGET_REQUESTS:
        match = re.fullmatch(pattern + _BUDGET_EVIDENCE, question)
        if match:
            start = date(int(match["year"]), _MONTHS[match["month"]], 1)
            return Plan(
                kind="query", metric="budget_variance", start=start, end=next_month(start),
                filters=[
                    Filter(field="department", value=match["department"].title()),
                    Filter(field="category", value=match["category"].title()),
                ],
            )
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


async def choose_report_plan(planner, messages, reports, *, checkpoint=None):
    feedback = (checkpoint or {}).get("validation_feedback")
    for attempt in range(int(bool(feedback)), 2):
        if feedback:
            context = json.loads(messages[-1]["content"])
            context["validation_feedback"] = feedback
            messages = [*messages[:-1], {"role": "user", "content": json.dumps(context)}]
        try:
            action = await planner(messages)
            if action.kind == "query":
                dimensions = validate_report_fields(action, reports)
                if action.selection == "inherit" and "customer" not in dimensions:
                    raise QueryDenied("This report has no customer dimension. Use selection 'new'.")
            return action
        except (InvalidModelReply, QueryDenied) as error:
            if attempt:
                if isinstance(error, QueryDenied):
                    return Plan(kind="unsupported", message=str(error))
                raise
            feedback = str(error)
            if checkpoint is not None:
                checkpoint["validation_feedback"] = feedback


async def plan_question(planner, catalog, question, previous=None, clarifications=None, *, cohort=None, checkpoint=None):
    # A clarification changes the current request but retains the original question in context.
    current = clarifications[-1]["reply"] if clarifications else question
    if CASH_PAYMENT.search(current):
        return Plan(kind="unsupported")
    # The glossary has two sales measures. Leave qualified requests and
    # contextual turns to the planner so a user's choice is never discarded.
    if (
        not (previous or clarifications or cohort)
        and _BARE_SALES.fullmatch(" ".join(current.casefold().split()))
        and {"bookings", "earned_revenue"} <= {entry.metric for entry in catalog.evidence}
    ):
        return Plan(kind="clarify", message="Do you mean signed bookings or earned revenue?")
    if not clarifications and (explicit := explicit_budget_plan(question, catalog)):
        return explicit
    if SECTION_REFERENCE.search(current):
        for key, title in catalog.knowledge_documents.items():
            if title.casefold() in current.casefold():
                return Plan(kind="policy", policy_document=key)
    action = await choose_report_plan(
        planner,
        planning_messages(catalog, question, previous, clarifications, has_cohort=bool(cohort)),
        [entry.metric for entry in catalog.evidence],
        checkpoint=checkpoint,
    )
    if action.kind != "query":
        return action
    changes = customer_selection(action, current)
    # A clarification such as "November" must not drop an explicit hosting budget.
    budget_request = " ".join([question, *(item["reply"] for item in clarifications or [])])
    if action.metric == "budget_variance" and (category := requested_budget_category(budget_request)):
        filters = changes.get("filters", action.filters)
        changes["filters"] = [item for item in filters if item.field != "category"] + [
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
        job["checkpoint"] = job.get("checkpoint") or {}
        if job.get("refresh_cutoff") and saved:
            action = Plan.model_validate({**saved, "cutoff": job["refresh_cutoff"]})
        elif job["checkpoint"].get("plan"):
            # Recover the already generated plan after a transient execution failure.
            # The current catalog and SQL execution still enforce permissions.
            action = Plan.model_validate(job["checkpoint"]["plan"])
            if action.kind == "query":
                validate_report_fields(action, [entry.metric for entry in state["catalog"].evidence])
        else:
            # Retain only validation feedback on a requeue. Rebuild the authorized
            # catalog on every attempt, including retries after provider throttling.
            action = await plan_question(
                planner, state["catalog"], job["question"], saved, replies,
                cohort=cohort, checkpoint=job["checkpoint"],
            )
        job["checkpoint"] = {"plan": action.model_dump(mode="json")}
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
            # Keep the original subject but give the latest correction priority
            # for explicit section references and the encoder's input window.
            policy_question = " ".join([*(reply["reply"] for reply in reversed(replies)), job["question"]])
            return await asyncio.to_thread(answer_policy, db, identity, action, policy_question, scope)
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
