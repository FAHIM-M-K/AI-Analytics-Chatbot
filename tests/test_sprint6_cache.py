"""Warm exact projections, permission changes, and bounded Redis outage behavior."""

import asyncio
from contextlib import ExitStack
import sys

import psycopg
import pytest
from sqlalchemy import text

from conftest import ISS, DATES
from finlytics import cache
from finlytics.query_execution import QueryDenied, ReportQuery, execute_report
from finlytics.reports import CATALOG


def test_warm_calculations_and_scope(service, monkeypatch):
    get, owner, prefix = service
    account = prefix + "a"
    with owner.begin() as conn:
        conn.execute(
            text("""INSERT INTO ingestion.invoice_line(invoice_id,kind,service_month,quantity,unit_cents,received_at)
            VALUES (:id,'overage','2026-10-01',1,10000,'2026-10-01')"""),
            {"id": account},
        )
    original = psycopg.AsyncConnection.execute
    queries = []

    async def count(self, sql, *args, **kwargs):
        if isinstance(sql, str) and sql.startswith("SELECT SUM("):
            queries.append(sql)
        return await original(self, sql, *args, **kwargs)

    monkeypatch.setattr(psycopg.AsyncConnection, "execute", count)

    async def exercise():
        dsn = get.reader_url.set(drivername="postgresql").render_as_string(
            hide_password=False
        )

        async def value(column, subject="f"):
            query = ReportQuery(
                "overages",
                {**DATES["overages"], "cutoff": "2026-11-01T00:00:00Z"},
                f"SUM({column}) AS cents",
            )
            result = await execute_report(
                dsn, {"issuer": ISS, "subject": prefix + subject}, "finance", query
            )
            return result["rows"][0]["cents"]

        for order in [
            ("billed_cents", "collected_cents"),
            ("collected_cents", "billed_cents"),
        ]:
            monkeypatch.setitem(CATALOG, "version", order[0])
            for _ in range(2):
                for column in order:
                    assert await value(column) == (
                        10000 if column == "billed_cents" else 0
                    )
            with pytest.raises(QueryDenied):
                await value("billed_cents", "p")
        assert len(queries) == 4

    try:
        if sys.platform == "win32":
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(exercise())
        else:
            asyncio.run(exercise())
    finally:
        with owner.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM ingestion.invoice_line WHERE invoice_id=:id AND kind='overage' AND unit_cents=10000"
                ),
                {"id": account},
            )


def test_unavailable_cache_limits_database_work(service, monkeypatch):
    get, owner, _ = service
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1")
    cache.client.cache_clear()
    try:
        assert get("f", "overages").status_code == 200
        with ExitStack() as stack:
            for slot in range(cache.SLOTS):
                conn = stack.enter_context(owner.begin())
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(610006,:slot)"), {"slot": slot}
                )
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=4) as callers:
                results = list(
                    callers.map(lambda _: get("f", "overages").status_code, range(4))
                )
            assert results == [503] * 4
    finally:
        cache.client.cache_clear()


def test_simultaneous_misses_share_one_fill():
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4

    lookup = str(uuid4())
    barrier = threading.Barrier(4)

    def read():
        entry = cache.CacheEntry("test", lookup)
        barrier.wait(timeout=3)
        found = entry.read()
        if found is None:
            time.sleep(0.05)
            entry.save({"value": 7})
            return "computed"
        assert found == {"value": 7}
        return "reused"

    with ThreadPoolExecutor(max_workers=4) as callers:
        outcomes = list(callers.map(lambda _: read(), range(4)))
    assert outcomes.count("computed") == 1


def test_slow_report_is_visible_in_sql_span(service, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from finlytics import telemetry

    get, _, _ = service
    provider = TracerProvider()
    spans = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer("test"))

    def delay_report(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT * FROM reporting.overages("):
            cursor.execute("SELECT pg_sleep(0.08)")

    event.listen(Engine, "before_cursor_execute", delay_report)
    try:
        dates = {**DATES["overages"], "cutoff": "2026-11-15T05:30:00Z"}
        assert get("f", "overages", dates).status_code == 200
        (sql_span,) = [
            span for span in spans.get_finished_spans() if span.name == "sql.report"
        ]
        assert sql_span.end_time - sql_span.start_time >= 80_000_000
    finally:
        event.remove(Engine, "before_cursor_execute", delay_report)
        provider.shutdown()
