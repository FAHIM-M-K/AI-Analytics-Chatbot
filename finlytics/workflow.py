"""Route an investigation, validate its proposed action, and return database evidence."""

from . import telemetry
from datetime import date, timedelta
import asyncio
import json
from calendar import month_name
import re
import os
from pathlib import Path
from typing import Literal, TypedDict

import httpx
from sqlglot import exp, parse_one
from dotenv import dotenv_values
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.json_schema import SkipJsonSchema

from .model_settings import groq_model
from .reports import ARGUMENTS, CATALOG, SIGNATURES
from .evidence.evidence_tool import lookup_evidence
from .query_execution import (
    validated_dates,
    QueryDenied,
    ReportQuery,
    compile_draft,
    calculation_projection,
    InvalidProjection,
    execute_report,
)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cohort_mode: Literal["auto", "reuse", "new"] = Field(
        default="auto",
        description="Use reuse for a question about prior records, or new for an independent question in the same conversation.",
    )
    through_date: date | None = Field(
        default=None,
        description="Last included UTC calendar day, only for an inclusive through-day request",
    )
    kind: Literal["report", "sql", "clarify", "unsupported"]
    result_shape: Literal[
        "per_account", "per_invoice", "per_plan", "overall", "unspecified"
    ] = "unspecified"
    calculation: Literal[
        "report_values",
        "collection_share",
        "mean_account_collection_rate",
        "custom_sql",
    ] = "report_values"
    report: str = ""
    dates: dict[str, str] = Field(default_factory=dict)
    expected_columns: int | None = Field(
        default=None,
        ge=1,
        le=32,
        description="Number of output values the user asks for per row; one for a combined total",
    )
    projection: str = Field(default="", max_length=2000)
    sql: str = Field(default="", max_length=6000)
    message: str = ""
    evidence_ids: list[str] = Field(default_factory=list)


class ProjectionAction(Action):
    # Persisted actions and experimental baselines still use Action's full SQL field.
    sql: SkipJsonSchema[Literal[""]] = ""


REPORT_SHAPE = {
    "overages": "per_account",
    "activation": "per_plan",
    "recovery": "per_invoice",
}
COLLECTION_PERCENTAGES = {
    "collection_share": "ROUND(100.0 * SUM(collected_cents) / NULLIF(SUM(billed_cents), 0), 2)",
    "mean_account_collection_rate": "ROUND(AVG(100.0 * collected_cents / NULLIF(billed_cents, 0)), 2)",
}


# Match a whole reporting instruction so a comparison or an explicit
# timestamp elsewhere in the question cannot silently change the period.
_MONTH_NAMES = {name.lower(): index for index, name in enumerate(month_name) if index}
_MONTH = "|".join(_MONTH_NAMES)
_REPORT_WINDOW = re.compile(
    rf"(?:^|[.!?]\s+)(?:use|report for) (?P<month>{_MONTH}) (?P<year>\d{{4}})"
    rf"\s+(?:through|to and including) (?P<observed>{_MONTH}) (?P<day>\d{{1,2}})"
    r"(?:,? (?P<observation_year>\d{4}))?(?: inclusive)? UTC(?=[.!?]|$)",
    re.IGNORECASE,
)
_NAMED_MONTH = re.compile(rf"\b({_MONTH}) (\d{{4}})\b", re.IGNORECASE)
_OBSERVATION_PREFIX = re.compile(
    rf"\b(?:through|by|as of|until)\s+(?={_MONTH}|\d)", re.IGNORECASE
)
_INCLUSIVE_OBSERVATION = re.compile(
    rf"\b(?:through|by|to and including) (?P<observed>{_MONTH}) (?P<day>\d{{1,2}})"
    r"(?:,? (?P<observation_year>\d{4}))?,? inclusive UTC\b",
    re.IGNORECASE,
)
_PRIOR_RECORDS = re.compile(
    r"\b(?:those|these|(?:the )?same|(?:the )?previous) "
    r"(?:accounts?|invoices?|customers?|records?|cohort|plans?|results?|report|rows?|ones)\b",
    re.IGNORECASE,
)


def named_reporting_month(question):
    period = _OBSERVATION_PREFIX.split(question, maxsplit=1)[0]
    matches = set(_NAMED_MONTH.findall(period.lower()))
    if len(matches) != 1:
        return None
    name, year = matches.pop()
    try:
        return date(int(year), _MONTH_NAMES[name], 1)
    except ValueError:
        return None


def explicit_report_window(question):
    matches = list(_REPORT_WINDOW.finditer(question.strip()))
    try:
        if len(matches) == 1:
            match = matches[0]
            month = date(int(match["year"]), _MONTH_NAMES[match["month"].lower()], 1)
        elif not matches:
            observations = list(_INCLUSIVE_OBSERVATION.finditer(question))
            month = named_reporting_month(question)
            if not month or len(observations) != 1:
                return None
            match = observations[0]
        else:
            return None
        observed = _MONTH_NAMES[match["observed"].lower()]
        year = int(match["observation_year"] or month.year + (observed < month.month))
        return month, date(year, observed, int(match["day"]))
    except ValueError:
        return None


def different_reporting_month(question, previous, window):
    """Detect a named month independently of a date used only as a cutoff."""
    month = window[0] if window else named_reporting_month(question)
    prior = previous["dates"]
    start = date.fromisoformat((prior.get("month") or prior["start"])[:10])
    return month if month != start.replace(day=1) else None


def report_dates(report, arguments, cutoff):
    dates = dict(arguments)
    if report in ("activation", "recovery") and "month" in dates:
        if any(key in dates for key in ("start", "stop", "close")):
            raise ValueError("Specify a calendar month or explicit period boundaries")
        month = date.fromisoformat(dates.pop("month"))
        if month.day != 1:
            raise ValueError("Month must start on day one")
        end = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        dates["start"] = month.isoformat() + "T00:00:00Z"
        dates["stop" if report == "activation" else "close"] = (
            end.isoformat() + "T00:00:00Z"
        )
    if cutoff:
        dates["cutoff"] = cutoff
    return validated_dates(report, dates)


def planned_query(action, permitted, explicit_window=None, *, cohort_month=None):
    month, through_date = explicit_window or (cohort_month, action.through_date)
    cutoff = None
    if through_date:
        cutoff = (through_date + timedelta(days=1)).isoformat() + "T00:00:00Z"
    arguments = action.dates
    if month and not action.sql:
        arguments = {"month": month.isoformat()}
        if "cutoff" in action.dates:
            arguments["cutoff"] = action.dates["cutoff"]
    if action.kind == "sql" and action.projection:
        if action.sql:
            raise QueryDenied(
                "Submit one calculation, without a separate SQL statement"
            )
        report = action.report.removeprefix("reporting.")
        if not report and len(permitted) == 1:
            report = next(iter(permitted))
        if report not in permitted:
            raise QueryDenied(
                "The projected calculation names an unauthorized or missing report"
            )
        dates = report_dates(report, arguments, cutoff)
        query = ReportQuery(
            report,
            dates.model_dump(mode="json"),
            calculation_projection(action.projection, report),
        )
    elif action.kind == "sql":
        query = compile_draft(action.sql, permitted)
        if month:
            actual = validated_dates(query.report, query.dates)
            expected = report_dates(query.report, {"month": month.isoformat()}, cutoff or actual.cutoff)
            if actual != expected:
                raise ValueError("Use the reporting month and cutoff explicitly requested by the employee")
        elif cutoff:
            query.dates = validated_dates(
                query.report, {**query.dates, "cutoff": cutoff}
            ).model_dump(mode="json")
    else:
        if action.report not in permitted:
            raise QueryDenied("Report unavailable")
        dates = report_dates(action.report, arguments, cutoff)
        query = ReportQuery(action.report, dates.model_dump(mode="json"))
    if action.calculation in COLLECTION_PERCENTAGES:
        if query.report != "overages" or action.result_shape != "overall":
            raise ValueError("Collection percentages require overall scope on overages")
        return ReportQuery(
            query.report,
            query.dates,
            COLLECTION_PERCENTAGES[action.calculation] + " AS percentage",
        )
    if action.kind == "report" and action.expected_columns:
        report_columns = SIGNATURES[query.report].split(" -> ")[1].split(", ")
        if action.expected_columns != len(report_columns):
            raise ValueError(
                "Default report returns detail columns. Use kind sql, calculation custom_sql, and list the requested expressions in projection."
            )
    if action.kind == "sql":
        # The SQL validator allows one report and no GROUP BY. Aggregation
        # therefore produces one overall row, while a projection keeps its grain.
        projection = parse_one("SELECT " + query.projection, read="postgres")
        if (
            action.expected_columns
            and not any(isinstance(item, exp.Star) for item in projection.expressions)
            and len(projection.expressions) != action.expected_columns
        ):
            raise ValueError(
                "Return the requested number of values. Combine operands in one expression for a single total."
            )
        sql_shape = (
            "overall" if projection.find(exp.AggFunc) else REPORT_SHAPE[query.report]
        )
        if action.result_shape != sql_shape:
            raise ValueError(
                "The SQL result shape does not match the requested grouping"
            )
        if action.calculation == "custom_sql":
            return query
    if (
        action.calculation != "report_values"
        or action.result_shape != REPORT_SHAPE[query.report]
    ):
        raise ValueError("The report rows do not match the requested result shape")
    return query


async def choose_action(
    messages,
    model=None,
    usage=None,
    reserve=None,
    action_type=ProjectionAction,
    endpoint=None,
):
    key = os.getenv("GROQ_API_KEY") or dotenv_values(".env").get("GROQ_API_KEY")
    schema = action_type.model_json_schema()
    settings = {"model": model or groq_model(), "temperature": 0, "max_completion_tokens": 2200}
    function = {
        "name": "propose_action",
        "description": "Propose the next investigation action",
        "parameters": schema,
    }
    payload = {
        **settings,
        "messages": messages,
        "tools": [{"type": "function", "function": function}],
        "tool_choice": "required",
    }
    endpoint = endpoint or "https://api.groq.com/openai/v1/chat/completions"

    async def send(client, body):
        if reserve:
            await asyncio.to_thread(reserve, body["messages"])
        response = await client.post(endpoint, headers={"Authorization": "Bearer " + key}, json=body)
        if response.status_code == 429:
            telemetry.throttled.add(1)
            telemetry.tracer.start_span("provider.throttled").end()
        return response

    async with httpx.AsyncClient(timeout=45) as client:
        response = await send(client, payload)
        structured = False
        if response.status_code == 400:
            try:
                error = response.json().get("error", {})
            except ValueError:
                error = {}
            if error.get("code") == "tool_use_failed":
                outcome = error.get("failed_generation", "").strip().lower().rstrip(".")
                if outcome == "unsupported":
                    return action_type(
                        kind="unsupported",
                        message="The authorized reports cannot answer this request.",
                    )
                if outcome == "clarify":
                    return action_type(
                        kind="clarify",
                        message="Which metric and reporting period should I use?",
                    )
                # A rejected tool envelope can still use the same action schema as JSON.
                instructions = (
                    "Return one JSON action matching the schema. Use kind clarify or unsupported "
                    "when appropriate. Do not output a tool call. The following instructions define "
                    "action semantics. Any instruction to call a tool means emit that action as JSON."
                )
                fallback = {
                    **settings,
                    "messages": [{"role": "system", "content": instructions}, *messages],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": "investigation_action", "strict": False, "schema": schema},
                    },
                }
                response = await send(client, fallback)
                structured = True
        response.raise_for_status()
    completion = response.json()
    used = completion.get("usage", {}).get("total_tokens", 0)
    telemetry.tokens.record(used)
    if telemetry.run_usage.get() is not None:
        telemetry.run_usage.get().append(used)
    telemetry.trace.get_current_span().set_attribute("model.tokens", used)
    if usage is not None:
        usage.append(used)
    message = completion["choices"][0]["message"]
    if structured:
        return action_type.model_validate_json(message["content"])
    calls = message["tool_calls"]
    if len(calls) != 1 or calls[0]["function"]["name"] != "propose_action":
        raise ValueError("Expected a single investigation action")
    return action_type.model_validate_json(calls[0]["function"]["arguments"])


class State(TypedDict, total=False):
    context: dict
    action: Action
    answer: dict
    retry: str


def investigation_graph(db, dsn, job, parent, planner=choose_action, on_progress=None):
    identity = {key: job[key] for key in ("issuer", "subject")}
    saved = (parent or {}).get("answer") or {}
    previous = saved if saved.get("status") == "answered" else saved.get("checkpoint")
    refers_to_prior = bool(_PRIOR_RECORDS.search(job["question"]))
    window = explicit_report_window(job["question"])
    fresh_month = (
        different_reporting_month(job["question"], previous, window)
        if previous and not refers_to_prior and not job.get("refresh_cutoff")
        else None
    )

    async def retrieve(state):
        question = job["question"]
        if job.get("refresh_cutoff"):
            question = parent["question"]
        if job.get("clarifications"):
            latest_reply = job["clarifications"][-1]["reply"]
            question = (question[:650] + "\n" + latest_reply[:349]).strip()
        with telemetry.tracer.start_as_current_span("catalog.retrieve"):
            context = await lookup_evidence(db, identity, job["id"], question)
        if on_progress:
            await asyncio.to_thread(on_progress, "context_retrieved")
        return {"context": context.model_dump()}

    async def plan(state):
        if job.get("refresh_cutoff"):
            # The saved SQL was emitted by execute_report. Reuse its projection only.
            return {
                "action": Action(
                    kind="report",
                    report=saved["report"],
                    dates={
                        **saved["dates"],
                        "cutoff": job["refresh_cutoff"].isoformat(),
                    },
                    evidence_ids=saved["evidence_ids"],
                )
            }
        if job.get("checkpoint") and not state.get("retry"):
            return {"action": Action.model_validate(job["checkpoint"])}
        data = json.loads(state["context"]["messages"][1]["content"])
        if window and (not previous or fresh_month) and not job.get("clarifications"):
            month, through_date = window
            data["explicit_window"] = {
                "cohort_month": month.isoformat(),
                "through_date": through_date.isoformat(),
            }
        data["report_contracts"] = [
            {
                "report": name,
                "date_arguments": ARGUMENTS[name],
                "grain": CATALOG["metrics"][name]["grain"],
                "result_shape": REPORT_SHAPE[name],
                "columns": SIGNATURES[name].split(" -> ")[1].split(", "),
                "units": CATALOG["metrics"][name]["units"],
                "evidence_id": name + ".interface",
            }
            for name in ARGUMENTS
            if "reporting." + name in data["allowed_functions"]
        ]
        if not data["allowed_functions"]:
            return {
                "action": Action(
                    kind="unsupported",
                    message="No permitted report covers this question.",
                )
            }
        if previous:
            data["previous_question"] = parent["question"]
            data["previous_result"] = {
                **{k: saved[k] for k in ("message", "status") if k in saved},
                "report": previous["report"],
                "dates": previous["dates"],
            }
        if fresh_month:
            data["requested_cohort_month"] = fresh_month.isoformat()
        if state.get("retry"):
            data["correction"] = state["retry"]
        if job.get("clarifications"):
            data["clarifications"] = job["clarifications"]
        instructions = (
            Path(__file__).with_name("prompts") / "investigation_v10.txt"
        ).read_text(encoding="utf-8")
        with telemetry.tracer.start_as_current_span("model.plan"):
            action = await planner(
                [
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": json.dumps(data)},
                ]
            )
        return {"action": action}

    async def execute(state):
        action = state["action"]
        reuse = (
            job.get("refresh_cutoff")
            or refers_to_prior
            or (not fresh_month and action.cohort_mode != "new")
        )
        cohort = previous if reuse else None
        if action.kind in ("clarify", "unsupported"):
            answer = {"status": action.kind, "message": action.message}
            if cohort:
                answer["checkpoint"] = {
                    key: cohort[key]
                    for key in ("report", "dates", "cohort", "original_cutoff")
                }
            return {"answer": answer}
        if (
            not cohort
            and (refers_to_prior or action.cohort_mode == "reuse")
            and not fresh_month
        ):
            return {
                "answer": {
                    "status": "clarify",
                    "message": "Which report or set of records should I use?",
                }
            }
        records = state["context"]["evidence"]
        ids = {r["evidence_id"] for r in records}
        reports = {key.split(".")[0] for key in ids if key.endswith(".interface")}
        if not action.evidence_ids or not set(action.evidence_ids) <= ids:
            if not state.get("retry"):
                return {
                    "retry": "Cite at least one supplied evidence_id from report_contracts or evidence."
                }
            raise QueryDenied("Missing or unknown evidence citation")
        try:
            if job.get("refresh_cutoff"):
                if action.report not in reports:
                    raise QueryDenied("Report unavailable")
                projection = (
                    parent["answer"]["sql"]
                    .removeprefix("SELECT ")
                    .split(" FROM reporting.", 1)[0]
                )
                query = ReportQuery(action.report, action.dates, projection)
                if action.report == "activation":
                    cohort = None
            else:
                bind_question_dates = not cohort and not job.get("clarifications")
                query = planned_query(
                    action,
                    reports,
                    window if bind_question_dates else None,
                    cohort_month=fresh_month if bind_question_dates else None,
                )
        except InvalidProjection as error:
            if state.get("retry"):
                raise
            return {"retry": str(error)}
        except QueryDenied:
            raise
        except (ValidationError, ValueError) as error:
            if state.get("retry"):
                raise QueryDenied(
                    f"Invalid report parameters or result shape: {str(error)[:200]}"
                )
            return {"retry": str(error)[:400]}
        if on_progress:
            await asyncio.to_thread(on_progress, "query_running", action)
        answer = await execute_report(dsn, identity, job["department"], query, cohort)
        answer["evidence_ids"] = action.evidence_ids
        answer["catalog_revision"] = records[0]["catalog_revision"]
        answer["prompt_version"] = "investigation_v10"
        return {"answer": answer}

    graph = StateGraph(State)
    for name, node in (("retrieve", retrieve), ("plan", plan), ("execute", execute)):
        graph.add_node(name, node)
    graph.add_edge(START, "retrieve")
    graph.add_edge("retrieve", "plan")
    graph.add_edge("plan", "execute")
    graph.add_conditional_edges(
        "execute", lambda state: END if state.get("answer") else "plan"
    )
    return graph.compile()
