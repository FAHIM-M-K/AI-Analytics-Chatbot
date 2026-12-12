"""Run with python -m finlytics.worker from the project root."""

from datetime import datetime, timezone
from sqlalchemy import text
from . import telemetry
import asyncio
import signal
import random
from email.utils import parsedate_to_datetime
from math import isfinite
from functools import partial
from pathlib import Path
from fastapi import HTTPException
import logging
import os
import sys
import httpx
from .job_queue import (
    ClaimLost,
    ProviderBusy,
    ProviderRequestTooLarge,
    change,
    claim,
    finish,
    heartbeat,
    progress,
    reserve_model_call,
)

from dotenv import load_dotenv
from sqlalchemy import create_engine, make_url

from .investigations import owned_job, permissions, check_scope
from .query_execution import QueryDenied
from .workflow import choose_action, investigation_graph

logger = logging.getLogger(__name__)


def mark_healthy():
    path = os.getenv("WORKER_HEARTBEAT_FILE")
    if path:
        Path(path).touch()


def retry_after(response):
    value = response.headers.get("retry-after")
    default = 10 if response.status_code in (429, 503) else 0
    if not value:
        return default
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return default
    return max(0, seconds) if isfinite(seconds) else default


async def process(store, db, dsn, job):
    identity = {key: job[key] for key in ("issuer", "subject")}
    try:
        if job["attempts"] > 3:
            raise QueryDenied("Retry limit reached")
        scope = permissions(db, identity)
        check_scope(job, scope)
        parent = None
        if job["parent_id"]:
            with store.connect() as conn:
                parent = owned_job(conn, identity, job["parent_id"])
            check_scope(parent, scope)

        def stage(name, action=None):
            check_scope(job, permissions(db, identity))
            progress(store, job, name, action)

        planner = partial(
            choose_action, reserve=partial(reserve_model_call, store),
            endpoint=os.getenv("INVESTIGATION_MODEL_URL"),
        )
        graph = investigation_graph(db, dsn, job, parent, planner, stage)
        async with asyncio.timeout(210):
            state = await graph.ainvoke({})
        check_scope(job, permissions(db, identity))
        answer = state["answer"]
        status = (
            "awaiting_clarification" if answer["status"] == "clarify" else "succeeded"
        )
        with telemetry.tracer.start_as_current_span("result.publish"):
            finish(store, job, status, answer)
    except HTTPException as error:
        if error.status_code == 503 and job["attempts"] < 3:
            change(
                store,
                job,
                "state='queued', available_at=now()+interval '2 seconds', lease_id=NULL, lease_until=NULL",
            )
            return
        status = "busy" if error.status_code == 503 else "denied"
        finish(store, job, "failed", {"status": status, "message": str(error.detail)})
    except QueryDenied as error:
        finish(store, job, "failed", {"status": "denied", "message": str(error)})
    except ClaimLost:
        return
    except ProviderBusy:
        change(
            store,
            job,
            "state='queued', attempts=attempts-1, "
            "available_at=date_trunc('minute', clock_timestamp())+interval '1 minute' "
            "+:jitter * interval '1 second', lease_id=NULL, lease_until=NULL",
            {"jitter": random.uniform(0.1, 1)},
        )
    except ProviderRequestTooLarge:
        finish(store, job, "failed", {
            "status": "provider_error", "message": "Question and context exceed the model budget"
        })
    except (httpx.HTTPError, TimeoutError) as error:
        transient = not isinstance(
            error, httpx.HTTPStatusError
        ) or error.response.status_code in (429, 500, 502, 503, 504)
        if transient and job["attempts"] < 3:
            backoff = random.uniform(1, 2 ** job["attempts"])
            if isinstance(error, httpx.HTTPStatusError):
                backoff = max(backoff, retry_after(error.response))
            change(
                store,
                job,
                "state='queued', available_at=now()+:delay * interval '1 second', lease_id=NULL, lease_until=NULL",
                {"delay": backoff},
            )
            return
        logger.warning(
            "Model request for %s failed (%s)", job["id"], type(error).__name__
        )
        finish(
            store,
            job,
            "failed",
            {"status": "provider_error", "message": "Model service unavailable"},
        )
    except Exception as error:
        logger.warning("Investigation %s failed (%s)", job["id"], type(error).__name__)
        finish(store, job, "failed", {"message": "Investigation could not complete"})


async def supervise(store, db, dsn, job):
    context = telemetry.propagator.extract(
        {"traceparent": job.get("traceparent") or ""}
    )
    seconds = (datetime.now(timezone.utc) - job["available_at"]).total_seconds()
    telemetry.queue_wait.record(max(0, seconds))
    with telemetry.tracer.start_as_current_span(
        "worker.attempt",
        context=context,
        attributes={
            "investigation.id": str(job["id"]),
            "queue.wait_seconds": max(0, seconds),
        },
    ):
        usage = []
        token = telemetry.run_usage.set(usage)
        try:
            await _supervise(store, db, dsn, job)
        finally:
            telemetry.run_tokens.record(sum(usage))
            telemetry.run_usage.reset(token)


async def _supervise(store, db, dsn, job):
    work = asyncio.create_task(process(store, db, dsn, job))
    try:
        while not work.done():
            done, _ = await asyncio.wait({work}, timeout=8)
            if not done:
                await asyncio.to_thread(heartbeat, store, job)
                mark_healthy()
        await work
    except ClaimLost:
        pass
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def run():
    load_dotenv(".local/api.env")
    telemetry.configure()
    db = create_engine(
        os.environ["REPORT_DATABASE_URL"], pool_size=2, max_overflow=0, pool_timeout=3
    )
    store = create_engine(
        os.environ["JOB_DATABASE_URL"], pool_size=2, max_overflow=0, pool_timeout=3
    )
    dsn = (
        make_url(os.environ["REPORT_DATABASE_URL"])
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop(*_):
        loop.call_soon_threadsafe(stopping.set)

    previous = {
        sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        while not stopping.is_set():
            with store.connect() as conn:
                age = conn.scalar(
                    text(
                        "SELECT extract(epoch FROM now()-min(created_at)) FROM app.investigation WHERE state='queued'"
                    )
                )
                telemetry.oldest.set(float(age or 0))
            job = claim(store)
            mark_healthy()
            if job:
                await supervise(store, db, dsn, job)
            else:
                await asyncio.sleep(1)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        db.dispose()
        store.dispose()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(run())
