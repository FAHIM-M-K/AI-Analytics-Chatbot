"""Compare investigation plans and database answers on the development questions."""

import argparse
import asyncio
from collections import Counter
import json
import sys
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from uuid import NAMESPACE_URL, uuid4, uuid5

from dotenv import dotenv_values
from sqlalchemy import create_engine, make_url, text

from evaluation.baseline import DATES, EMPLOYEE
from evaluation.baseline_cases import CASES as REGRESSION_CASES
from finlytics.query_execution import validated_dates
import httpx
from finlytics.access import employee_connection
from finlytics.reports import ARGS
from finlytics.workflow import Action, choose_action, investigation_graph, planned_query


CASES = {
    "detail": (
        "overages",
        "Give me the October 2026 overage ledger account by account, including excess sends, cents charged and cents received as of the end of November 7.",
        "rows",
    ),
    "weighted": (
        "overages",
        "Of every dollar charged for October 2026 overages, what percent had come back by the end of November 7 across the entire book? Two decimal places.",
        "share",
    ),
    "equal_weight": (
        "overages",
        "For October 2026 overages, calculate each account's paid percentage through November 7, then average those percentages with equal weight. Give one number rounded to two decimals.",
        "mean",
    ),
    "plans": (
        "activation",
        "Break October 2026 sandbox starters down by plan, showing eligible and activated counts through the end of November 7.",
        "rows",
    ),
    "open_bills": (
        "recovery",
        "For invoices outstanding when October 2026 ended, show each invoice and its recovery details up to and including November 7.",
        "rows",
    ),
    "missing": (
        "overages",
        "For October 2026, how many dollars of advertising spend did it take to acquire each new customer?",
        "none",
    ),
}


def check_percentage_fixture(connection, query, kind):
    # Different bill sizes distinguish the overall share from the average account rate.
    statement = text(
        f"SELECT {query.projection} FROM (VALUES "
        "('a',1,100,100),('b',1,900,0)) AS bills(account_id,excess_units,billed_cents,collected_cents)"
    )
    rows = connection.execute(statement).all()
    expected = Decimal(10 if kind == "share" else 50)
    return len(rows) == 1 and len(rows[0]) == 1 and rows[0][0] == expected


async def compare(models, cases=CASES):
    settings = dotenv_values(".local/api.env")
    engine = create_engine(settings["REPORT_DATABASE_URL"])
    dsn = (
        make_url(settings["REPORT_DATABASE_URL"])
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    path = Path(".local") / f"investigation-comparison-{uuid4().hex}.json"
    print(path, flush=True)
    results = []
    issuer = settings["OIDC_ISSUER"]
    try:
        for model in models:

            async def planner(messages):
                record["messages"].append(messages)
                action = await choose_action(messages, model, tokens)
                record["actions"].append(action.model_dump())
                return action

            for case, (report, question, kind) in cases.items():
                employee = EMPLOYEE[report]
                identity = dict(
                    issuer=issuer,
                    subject=str(uuid5(NAMESPACE_URL, issuer + "/" + employee)),
                )
                job = dict(
                    **identity,
                    id=uuid4(),
                    department=employee.split("-")[0],
                    question=question,
                )
                started = perf_counter()
                tokens = []
                record = dict(
                    model=model,
                    case=case,
                    actions=[],
                    messages=[],
                    question=question,
                    prompt_version="investigation_v2",
                )
                try:
                    graph = investigation_graph(engine, dsn, job, None, planner)
                    state = await graph.ainvoke({})
                    answer = state["answer"]
                    record.update(status=answer["status"], structured=True)
                    if kind == "none":
                        record["correct"] = answer["status"] == "unsupported"
                    elif answer["status"] == "answered":
                        with employee_connection(engine, identity) as conn:
                            reference = (
                                conn.execute(
                                    text(
                                        f"SELECT * FROM reporting.{report}({ARGS[report]})"
                                    ),
                                    DATES[report],
                                )
                                .mappings()
                                .all()
                            )
                        if kind in ("share", "mean"):
                            billed = sum(r["billed_cents"] for r in reference)
                            collected = sum(r["collected_cents"] for r in reference)
                            expected = (
                                round(Decimal(100) * collected / billed, 2)
                                if billed
                                else None
                            )
                            if kind == "mean":
                                rates = [
                                    Decimal(100)
                                    * r["collected_cents"]
                                    / r["billed_cents"]
                                    for r in reference
                                    if r["billed_cents"]
                                ]
                                expected = (
                                    round(sum(rates) / len(rates), 2) if rates else None
                                )
                            values = [v for row in answer["rows"] for v in row.values()]
                            record["correct"] = len(values) == 1 and (
                                (values[0] is None and expected is None)
                                or (
                                    values[0] is not None
                                    and Decimal(str(values[0])) == expected
                                )
                            )
                            query = planned_query(
                                Action(**record["actions"][-1]), {report}
                            )
                            with employee_connection(engine, identity) as conn:
                                record["fixture_correct"] = check_percentage_fixture(
                                    conn, query, kind
                                )
                            record["correct"] &= record["fixture_correct"]
                        else:
                            record["correct"] = Counter(
                                tuple(sorted(row.items())) for row in reference
                            ) == Counter(
                                tuple(sorted(row.items())) for row in answer["rows"]
                            )
                        record["dates_correct"] = validated_dates(
                            report, answer["dates"]
                        ) == validated_dates(report, DATES[report])
                        record["correct"] &= record["dates_correct"]
                    else:
                        record["correct"] = False
                except Exception as error:
                    record.update(
                        correct=False,
                        provider_failure=isinstance(error, httpx.HTTPError),
                        error=type(error).__name__,
                        detail=str(error)[:240],
                    )
                record["seconds"] = round(perf_counter() - started, 2)
                record["tokens"] = sum(tokens)
                results.append(record)
                print(
                    model, case, record["correct"], record.get("error", ""), flush=True
                )
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(results, indent=2))
                temporary.replace(path)
    finally:
        engine.dispose()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "models", nargs="*", default=["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    )
    parser.add_argument("--suite", choices=["regression", "fresh"], default="fresh")
    options = parser.parse_args()
    cases = CASES if options.suite == "fresh" else REGRESSION_CASES
    asyncio.run(compare(options.models, cases))
