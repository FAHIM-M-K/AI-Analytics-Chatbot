"""Compile the typed plan and execute it against scoped reporting functions."""

import json
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from . import telemetry
from .access import employee_connection, require_scope
from .cache import REVISION, CacheEntry, reserve_read
from .reports import CATALOG, COMPONENTS


class QueryDenied(ValueError):
    pass


class ClarificationNeeded(QueryDenied):
    pass


def resolve_name(conn, field, value):
    rows = conn.execute(
        text("""
            SELECT id, name FROM reporting.entity_names(:field, :value)
            ORDER BY lower(name)=lower(:value) DESC, name LIMIT 5
        """),
        {"field": field, "value": value},
    ).all()
    if not rows:
        raise ClarificationNeeded(f"Which {field} did you mean? I found no visible match for {value}.")
    if len(rows) == 1 or rows[0].name.casefold() == value.casefold():
        return rows[0]
    options = ", ".join(row.name for row in rows)
    raise ClarificationNeeded(f"Which {field} did you mean? Matches include {options}.")


def validate_report_fields(plan, reports):
    if plan.kind != "query" or plan.metric not in reports:
        raise QueryDenied("This metric is unavailable for your role")
    _, _, dimensions = CATALOG[plan.metric]
    invalid = set(plan.group_by).difference(dimensions) | {
        item.field for item in plan.filters if item.field not in dimensions or item.field == "month"
    }
    if invalid:
        raise QueryDenied(
            f"These fields are unavailable for {plan.metric}: {', '.join(sorted(invalid))}. "
            f"Allowed dimensions: {', '.join(dimensions)}. Use start and end for dates."
        )
    return dimensions


def next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def compile_plan(conn, plan, reports, cohort=None):
    dimensions = validate_report_fields(plan, reports)
    if plan.selection == "inherit" and (not cohort or "customer" not in dimensions):
        raise ClarificationNeeded("Which customers should I use for this report?")
    window = conn.execute(text("SELECT * FROM reporting.dataset_window()")).mappings().one_or_none()
    if not window:
        raise QueryDenied("The analytics dataset is unavailable")
    end = next_month(window["last_month"])
    if plan.start < window["first_month"] or plan.end > end:
        raise QueryDenied(f"Data covers {window['first_month']:%B %Y} through {window['last_month']:%B %Y}")
    if plan.metric == "open_pipeline" and "month" not in plan.group_by and plan.end > next_month(plan.start):
        raise ClarificationNeeded("Which month-end should I use, or should I show each month separately?")
    cutoff = min(plan.cutoff or window["cutoff"], window["cutoff"])
    values = dict(
        metric=plan.metric,
        start=plan.start,
        end=plan.end,
        cutoff=cutoff,
        limit=plan.limit + 1,
    )
    groups = list(plan.group_by)
    if "invoice" in groups and "vendor" not in groups:
        groups.append("vendor")
    selected = ", ".join(groups)
    predicates = []
    for index, item in enumerate(plan.filters):
        key = f"filter_{index}"
        values[key] = (
            resolve_name(conn, item.field, item.value).name
            if item.field in ("customer", "vendor")
            else item.value
        )
        predicates.append(f"lower({item.field})=lower(:{key})")
    if plan.selection == "inherit":
        values["cohort"] = cohort
        predicates.append("customer_id=ANY(CAST(:cohort AS integer[]))")
    where = " WHERE " + " AND ".join(predicates) if predicates else ""
    order = {
        "largest": f"amount DESC, {selected}",
        "smallest": f"amount ASC, {selected}",
        "chronological": ", ".join(dict.fromkeys(("month", *groups))),
    }[plan.order]
    grouping = f" GROUP BY {selected} ORDER BY {order} LIMIT :limit" if groups else ""
    projection = f"{selected}, " if groups else ""
    # Customer names are unique. Keep the ID alongside each ranked group so
    # follow-ups refer only to the customers actually returned by the limit.
    if "customer" in groups:
        projection += "MIN(customer_id) AS _customer_id, "
    components = "".join(
        f", SUM(component_{column}) AS {label}"
        for column, label in zip(("one", "two"), COMPONENTS.get(plan.metric, ()))
    )
    source = f"FROM reporting.investigation_facts(:metric,:start,:end,:cutoff){where}"
    statement = f"SELECT {projection}SUM(amount) AS amount{components} {source}{grouping}"
    if not selected:
        del values["limit"]
    return statement, values, source


@telemetry.span("report.execute")
def execute(engine, identity, plan, expected_scope=None, preview=False, *, cohort=None):
    with employee_connection(engine, identity) as conn:
        conn.exec_driver_sql("SET LOCAL statement_timeout = '3s'")
        # These bounded reports should spend their time limit executing, not compiling.
        conn.exec_driver_sql("SET LOCAL jit = off")
        _, reports, scope = require_scope(conn, expected_scope)
        statement, values, source = compile_plan(conn, plan, reports, cohort)
        if preview:
            return {"sql": statement, "parameters": values}
        version = tuple(conn.execute(text(REVISION)).one())
        plan_data = plan.model_dump(mode="json")
        cache = CacheEntry("investigation-reports", identity, scope, version, statement, values)
        try:
            cached = cache.read()
            if cached is not None:
                return {**cached, "plan": plan_data}
            reserve_read(conn)
            with telemetry.span("report.sql"):
                records = [
                    row
                    for row in conn.execute(text(statement), values).mappings()
                    if row["amount"] is not None
                ]
            visible = records[: plan.limit]
            rows = [string_row(row) for row in visible]
            customer_ids = selected_customers(conn, plan, source, values, cohort, visible)
            title, definition, _ = CATALOG[plan.metric]
            summary = summarize(plan, title, records)
            if plan.metric == "product_comparison" and compares_two_months(plan, records):
                summary += largest_cost_change(conn, source, values, records)
            result = {
                "status": "answered",
                "report": plan.metric,
                "summary": summary,
                "rows": rows,
                "sql": statement,
                "units": "deals" if plan.metric == "lost_deals" else "USD",
                "cohort": [str(item) for item in customer_ids if item is not None],
                "dates": {
                    "start": plan.start.isoformat(),
                    "end": plan.end.isoformat(),
                    "cutoff": values["cutoff"].isoformat(),
                },
                "evidence_ids": [plan.metric + ".definition"],
                "definition": definition,
            }
            if plan.metric in (
                "product_comparison",
                "hosting_usage",
                "invoice_breakdown",
            ):
                result["message"] = definition
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 256 * 1024:
                raise QueryDenied("This result is too large. Narrow the dates, filters, or row limit.")
            cache.save(result)
            return {**result, "plan": plan_data}
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) == "57014":
                telemetry.sql_cancellations.add(1)
            raise
        finally:
            cache.release()


def string_row(row):
    return {
        key: str(value) if value is not None else None
        for key, value in row.items() if key != "_customer_id"
    }


def selected_customers(conn, plan, source, values, cohort, visible):
    if "customer" in plan.group_by:
        return list(dict.fromkeys(row["_customer_id"] for row in visible))
    if plan.selection == "inherit":
        return cohort
    if any(item.field == "customer" for item in plan.filters):
        ids = (
            conn.execute(
                text(f"SELECT DISTINCT customer_id {source} ORDER BY customer_id LIMIT 1001"), values
            )
            .scalars()
            .all()
        )
        return ids if len(ids) <= 1000 else []
    return []


def compares_two_months(plan, records):
    return len(records) == 2 and plan.group_by == ["month"] and plan.limit >= 2


def summarize(plan, title, records):
    period = f"{plan.start:%b %d, %Y} to {plan.end - timedelta(days=1):%b %d, %Y}"
    if not records:
        return f"No {title.lower()} records matched {period}."
    monthly_comparison = compares_two_months(plan, records)
    if monthly_comparison:
        earlier, later = sorted(records, key=lambda row: row["month"])
    if plan.metric == "product_comparison" and monthly_comparison:
        changes = (
            f"earned revenue {later['revenue'] - earlier['revenue']:+,.2f} USD",
            f"assigned costs {later['assigned_cost'] - earlier['assigned_cost']:+,.2f} USD",
            f"revenue after assigned costs {later['amount'] - earlier['amount']:+,.2f} USD",
        )
        return f"From {earlier['month']:%B %Y} to {later['month']:%B %Y}, " + ", ".join(changes) + "."
    if plan.metric == "hosting_usage" and monthly_comparison:
        blocks = later["blocks"] - earlier["blocks"]
        cost = later["amount"] - earlier["amount"]
        summary = f"Metered hosting changed by {blocks:+,.0f} blocks and {cost:+,.2f} USD from {earlier['month']:%B %Y} to {later['month']:%B %Y}."
        if earlier["blocks"] > 0 and later["blocks"] > 0:
            before = earlier["amount"] / earlier["blocks"]
            after = later["amount"] / later["blocks"]
            summary += f" Average posted cost per block moved from ${before:,.2f} to ${after:,.2f}."
        return summary
    if plan.group_by:
        summary = f"{title} for {period} by {', '.join(plan.group_by)}."
        if len(records) > plan.limit:
            summary += f" Showing the first {plan.limit} groups."
        return summary
    amount = records[0]["amount"]
    return (
        f"{title} was {amount:,} deals for {period}."
        if plan.metric == "lost_deals"
        else f"{title} was ${amount:,.2f} for {period}."
    )


def largest_cost_change(conn, source, values, records):
    earlier, later = sorted(row["month"] for row in records)
    driver = (
        conn.execute(
            text(f"""
            WITH changes AS (
                SELECT vendor, category,
                       coalesce(sum(component_two) FILTER (WHERE month = :later), 0)
                       - coalesce(sum(component_two) FILTER (WHERE month = :earlier), 0) AS change
                FROM (SELECT * {source}) facts
                WHERE vendor IS NOT NULL
                GROUP BY vendor, category
            )
            SELECT * FROM changes ORDER BY abs(change) DESC, vendor, category LIMIT 1
        """),
            {**values, "earlier": earlier, "later": later},
        )
        .mappings()
        .one_or_none()
    )
    if not driver or not driver["change"]:
        return ""
    return (
        f" The largest assigned cost change was {driver['vendor']} "
        f"({driver['category']}, {driver['change']:+,.2f} USD)."
    )
