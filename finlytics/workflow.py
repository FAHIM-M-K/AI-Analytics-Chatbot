"""Route an investigation, validate its proposed action, and return database evidence."""

from . import telemetry
import asyncio
import json
import os
from pathlib import Path
from typing import Literal, TypedDict

import httpx
from sqlglot import exp, parse_one
from dotenv import dotenv_values
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .model_settings import groq_model
from .reports import CATALOG, SIGNATURES
from .evidence_tool import lookup_evidence
from .query_execution import (
    ARGUMENTS,
    validated_dates,
    QueryDenied,
    ReportQuery,
    compile_draft,
    execute_report,
)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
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
    sql: str = Field(default="", max_length=6000)
    message: str = ""
    evidence_ids: list[str] = Field(default_factory=list)


REPORT_SHAPE = {
    "overages": "per_account",
    "activation": "per_plan",
    "recovery": "per_invoice",
}
COLLECTION_PERCENTAGES = {
    "collection_share": "ROUND(100.0 * SUM(collected_cents) / NULLIF(SUM(billed_cents), 0), 2)",
    "mean_account_collection_rate": "ROUND(AVG(100.0 * collected_cents / NULLIF(billed_cents, 0)), 2)",
}


def planned_query(action, permitted):
    if action.kind == "sql":
        query = compile_draft(action.sql, permitted)
    else:
        if action.report not in permitted:
            raise QueryDenied("Report unavailable")
        dates = validated_dates(action.report, action.dates)
        query = ReportQuery(action.report, dates.model_dump(mode="json"))
    if action.calculation in COLLECTION_PERCENTAGES:
        if query.report != "overages" or action.result_shape != "overall":
            raise ValueError("Collection percentages require overall scope on overages")
        return ReportQuery(
            query.report,
            query.dates,
            COLLECTION_PERCENTAGES[action.calculation] + " AS percentage",
        )
    if action.kind == "sql":
        # The SQL validator allows one report and no GROUP BY. Aggregation
        # therefore produces one overall row, while a projection keeps its grain.
        projection = parse_one("SELECT " + query.projection, read="postgres")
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


async def choose_action(messages, model=None, usage=None, reserve=None):
    key = os.getenv("GROQ_API_KEY") or dotenv_values(".env").get("GROQ_API_KEY")
    tool = {
        "type": "function",
        "function": {
            "name": "propose_action",
            "description": "Propose the next investigation action",
            "parameters": Action.model_json_schema(),
        },
    }
    payload = {
        "model": model or groq_model(),
        "messages": messages,
        "tools": [tool],
        "tool_choice": "required",
        "temperature": 0,
        "max_completion_tokens": 2200,
    }
    async with httpx.AsyncClient(timeout=45) as client:
        for attempt in range(2):
            if reserve:
                await asyncio.to_thread(reserve, messages)
            response = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": "Bearer " + key},
                json=payload,
            )
            if response.status_code == 429:
                telemetry.throttled.add(1)
                telemetry.tracer.start_span("provider.throttled").end()
            if attempt or response.status_code not in (429, 503):
                break
            try:
                delay = float(response.headers.get("retry-after", "10"))
            except ValueError:
                break
            if not 0 <= delay <= 60:
                break
            with telemetry.tracer.start_as_current_span(
                "provider.retry_wait",
                attributes={
                    "http.status_code": response.status_code,
                    "retry.seconds": delay,
                },
            ):
                await asyncio.sleep(delay)
        response.raise_for_status()
    completion = response.json()
    used = completion.get("usage", {}).get("total_tokens", 0)
    telemetry.tokens.record(used)
    if telemetry.run_usage.get() is not None:
        telemetry.run_usage.get().append(used)
    telemetry.trace.get_current_span().set_attribute("model.tokens", used)
    if usage is not None:
        usage.append(completion.get("usage", {}).get("total_tokens", 0))
    calls = completion["choices"][0]["message"]["tool_calls"]
    if len(calls) != 1 or calls[0]["function"]["name"] != "propose_action":
        raise ValueError("Expected a single investigation action")
    return Action.model_validate_json(calls[0]["function"]["arguments"])


class State(TypedDict, total=False):
    context: dict
    action: Action
    answer: dict
    retry: str


def investigation_graph(db, dsn, job, parent, planner=choose_action, on_progress=None):
    identity = {key: job[key] for key in ("issuer", "subject")}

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
            saved = parent["answer"]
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
        if parent:
            data["previous_question"] = parent["question"]
            data["previous_result"] = {
                k: v
                for k, v in parent["answer"].items()
                if k in ("report", "dates", "message", "status")
            }
            checkpoint = parent["answer"].get("checkpoint")
            if checkpoint:
                data["previous_result"].update(
                    report=checkpoint["report"], dates=checkpoint["dates"]
                )
        if state.get("retry"):
            data["correction"] = state["retry"]
        if job.get("clarifications"):
            data["clarifications"] = job["clarifications"]
        instructions = (
            Path(__file__).with_name("prompts") / "investigation_v2.txt"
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
        previous = None
        if parent:
            saved = parent["answer"]
            previous = (
                saved if saved["status"] == "answered" else saved.get("checkpoint")
            )
        if action.kind in ("clarify", "unsupported"):
            answer = {"status": action.kind, "message": action.message}
            if previous:
                answer["checkpoint"] = {
                    key: previous[key]
                    for key in ("report", "dates", "cohort", "original_cutoff")
                }
            return {"answer": answer}
        records = state["context"]["evidence"]
        ids = {r["evidence_id"] for r in records}
        reports = {key.split(".")[0] for key in ids if key.endswith(".interface")}
        if not action.evidence_ids or not set(action.evidence_ids) <= ids:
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
                    previous = None
            else:
                query = planned_query(action, reports)
        except QueryDenied:
            raise
        except (ValidationError, ValueError) as error:
            if state.get("retry"):
                raise QueryDenied("Invalid report parameters or result shape")
            return {"retry": str(error)[:400]}
        if on_progress:
            await asyncio.to_thread(on_progress, "query_running", action)
        answer = await execute_report(dsn, identity, job["department"], query, previous)
        answer["evidence_ids"] = action.evidence_ids
        answer["catalog_revision"] = records[0]["catalog_revision"]
        answer["prompt_version"] = "investigation_v2"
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
