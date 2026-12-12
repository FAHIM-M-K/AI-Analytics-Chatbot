"""Compile a small analytical SELECT language into a parameterized report query."""

import asyncio
import json
from .cache import CacheEntry, REVISION, SLOTS, tracer
from fastapi import HTTPException
import re
from dataclasses import dataclass

import psycopg
from fastapi.encoders import jsonable_encoder
from psycopg.rows import dict_row
from sqlglot import exp, parse
from sqlglot.errors import ParseError

from .contracts import ActivationDates, OverageDates, RecoveryDates
from .reports import ARGUMENTS, CATALOG, SIGNATURES

DATE_MODELS = {
    "activation": ActivationDates,
    "overages": OverageDates,
    "recovery": RecoveryDates,
}
COHORT_KEY = {"recovery": "invoice_id", "overages": "account_id"}
MAX_ROWS = 1000


class QueryDenied(ValueError):
    pass


@dataclass
class ReportQuery:
    report: str
    dates: dict
    projection: str = "*"


def validated_dates(report, arguments):
    # PostgreSQL accepts a UTC offset written as +00. Normalize it for Pydantic.
    values = dict(arguments)
    for key in ARGUMENTS[report]:
        value = values.get(key)
        if isinstance(value, str) and re.fullmatch(
            r".+[T ]\d\d:\d\d:\d\d[+-]\d\d", value
        ):
            values[key] = value + ":00"
    return DATE_MODELS[report].model_validate(values)


class InvalidProjection(QueryDenied):
    """A rejected projection may be rewritten without changing report permissions."""


def compile_draft(source, permitted):
    """Accept one projection over one documented report. Reject all other AST shapes."""
    try:
        statements = parse(source, read="postgres")
    except ParseError as error:
        raise QueryDenied("Invalid SQL syntax") from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise QueryDenied("Expected one SELECT")
    query = statements[0]
    if any(
        value and key not in {"expressions", "from_"}
        for key, value in query.args.items()
    ):
        raise QueryDenied("Unsupported SELECT clause")
    relation = query.find(exp.From)
    table = relation.this if relation else None
    if (
        not isinstance(table, exp.Table)
        or table.db != "reporting"
        or any(value and key not in {"this", "db"} for key, value in table.args.items())
    ):
        raise QueryDenied("Expected one qualified report")
    fn = table.this
    if not isinstance(fn, exp.Anonymous) or fn.name.lower() not in permitted:
        raise QueryDenied("Report outside the permitted catalog")
    report = fn.name.lower()
    names = ARGUMENTS[report]
    arguments = {}
    for name, arg in zip(names, fn.expressions, strict=True):
        expected_type = "DATE" if name == "month" else "TIMESTAMPTZ"
        if type(arg) is exp.Cast and arg.to.sql(dialect="postgres") == expected_type:
            arg = arg.this
        if not isinstance(arg, exp.Literal) or not arg.is_string:
            raise QueryDenied("Expected literal date arguments")
        arguments[name] = arg.this
    dates = validated_dates(report, arguments)
    return ReportQuery(
        report, dates.model_dump(mode="json"), checked_projection(query, report)
    )


def checked_projection(query, report):
    columns = SIGNATURES[report].split(" -> ")[1].split(", ")
    allowed = (
        exp.Column,
        exp.Identifier,
        exp.Star,
        exp.Alias,
        exp.Round,
        exp.Sum,
        exp.Nullif,
        exp.Div,
        exp.Mul,
        exp.Literal,
        exp.Paren,
        exp.Count,
        exp.Add,
        exp.Sub,
    )
    for projection in query.expressions:
        for node in projection.walk():
            if (
                isinstance(node, exp.Distinct)
                and isinstance(node.parent, exp.Count)
                and not node.comments
            ):
                if len(node.expressions) == 1 and isinstance(
                    node.expressions[0], exp.Column
                ):
                    continue
            if type(node) not in allowed or node.comments:
                raise InvalidProjection("Unsupported expression")
            if isinstance(node, exp.Column) and (
                node.table or node.name not in columns
            ):
                raise InvalidProjection("Unknown column")
            if isinstance(node, exp.Identifier) and not node.name.isidentifier():
                raise InvalidProjection("Invalid identifier")
            if isinstance(node, exp.Literal) and (
                node.is_string or not node.this.replace(".", "", 1).isdigit()
            ):
                raise InvalidProjection("Expected numeric constant")
    if not query.expressions:
        raise InvalidProjection("Missing projection")
    return ", ".join(
        expr.sql(dialect="postgres", comments=False) for expr in query.expressions
    )


def calculation_projection(expression, report):
    try:
        statements = parse("SELECT " + expression, read="postgres")
    except ParseError as error:
        raise InvalidProjection("Invalid calculation") from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise InvalidProjection("Expected a calculation")
    query = statements[0]
    if any(value for key, value in query.args.items() if key != "expressions"):
        raise InvalidProjection("Only a projection is allowed")
    return checked_projection(query, report)


async def execute_report(dsn, identity, team, query, parent=None):
    report = query.report
    names = ARGUMENTS[report]
    dates = DATE_MODELS[report].model_validate(query.dates).model_dump()
    args = [dates[key] for key in names]
    source = f"reporting.{report}({', '.join('%s' for _ in args)})"
    cohort_key = COHORT_KEY.get(report)
    if parent:
        if report != parent["report"] or not cohort_key:
            raise QueryDenied("Follow-up requires the original record-level report")
        prior_dates = validated_dates(report, parent["dates"]).model_dump()
        for key in names:
            if key != "cutoff" and dates[key] != prior_dates[key]:
                raise QueryDenied("Follow-up changed the original reporting period")
        source += f" WHERE {cohort_key} = ANY(%s)"
        args.append(parent["cohort"])
    statement = f"SELECT {query.projection} FROM {source} LIMIT {MAX_ROWS + 1}"
    entry = None
    try:
        async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as conn:
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            await conn.execute("SET LOCAL statement_timeout='3s'")
            await conn.execute(
                "SELECT set_config('fin.issuer',%s,true),set_config('fin.subject',%s,true)",
                (identity["issuer"], identity["subject"]),
            )
            permitted = await conn.execute(
                "SELECT 1 FROM reporting.report_catalog WHERE department=%s AND report_id=%s",
                (team, report),
            )
            if not await permitted.fetchone():
                raise QueryDenied("Permission changed")
            version = await (await conn.execute(REVISION)).fetchone()
            entry = CacheEntry(
                "investigation-report",
                version,
                CATALOG["version"],
                CATALOG["dataset"],
                identity,
                team,
                statement,
                args,
                parent and parent["original_cutoff"],
            )
            cached = await asyncio.to_thread(entry.read)
            if cached is not None:
                return cached
            for slot in range(SLOTS):
                reserved = await (
                    await conn.execute(
                        "SELECT pg_try_advisory_xact_lock(610006,%s) AS ok", (slot,)
                    )
                ).fetchone()
                if reserved["ok"]:
                    break
            else:
                raise HTTPException(503, "Report read capacity reached")
            with tracer.start_as_current_span("sql.report"):
                rows = await (await conn.execute(statement, args)).fetchall()
            cohort = []
            if cohort_key:
                records = await (
                    await conn.execute(
                        f"SELECT {cohort_key} FROM {source} LIMIT {MAX_ROWS + 1}", args
                    )
                ).fetchall()
                cohort = [row[cohort_key] for row in records]
            if len(rows) > MAX_ROWS or len(cohort) > MAX_ROWS:
                raise QueryDenied("Result too large. Narrow the reporting period.")
        answer = jsonable_encoder(
            dict(
                status="answered",
                report=report,
                rows=rows,
                sql=statement,
                parameters=args,
                dates=dates,
                cohort=cohort,
                metric_version=CATALOG["version"],
                dataset=CATALOG["dataset"],
                original_cutoff=parent["original_cutoff"] if parent else dates["cutoff"],
            )
        )
        if len(json.dumps(answer).encode()) > 256000:
            raise QueryDenied("Result exceeds the response size limit")
        await asyncio.to_thread(entry.save, answer)
        return answer
    finally:
        if entry is not None and entry.locked:
            await asyncio.to_thread(entry.release)
