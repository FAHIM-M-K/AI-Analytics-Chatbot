"""Run with python -m finlytics.worker from the project root."""

import asyncio
import logging
import os
import random
import signal
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from math import isfinite
from pathlib import Path
from time import time

import httpx
from dotenv import load_dotenv
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from . import telemetry
from .gateway import InvalidModelReply, choose_action, model_client
from .access import check_scope, permissions
from .job_queue import (
    ClaimLost,
    ProviderAttemptsExhausted,
    ProviderBusy,
    ProviderRequestTooLarge,
    claim,
    finish,
    heartbeat,
    owned_job,
    progress,
    requeue,
    reserve_model_call,
)
from .query_execution import QueryDenied
from .workflow import investigation_graph

logger = logging.getLogger(__name__)


def mark_healthy():
    telemetry.worker_heartbeat.set(time())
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


async def process(store, db, job, client=None):
    identity = {key: job[key] for key in ("issuer", "subject")}

    def fail(status, message):
        finish(store, job, "failed", {"status": status, "message": message})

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

        def stage(name):
            check_scope(job, permissions(db, identity))
            progress(store, job, name)

        planner = partial(
            choose_action,
            reserve=partial(reserve_model_call, store, job=job),
            client=client,
        )
        graph = investigation_graph(db, identity, job, parent, planner, stage)
        async with asyncio.timeout(210):
            state = await graph.ainvoke({})
        check_scope(job, permissions(db, identity))
        answer = state["answer"]
        status = "awaiting_clarification" if answer["status"] == "clarify" else "succeeded"
        finish(store, job, status, answer)
    except HTTPException as error:
        if error.status_code == 503 and job["attempts"] < 3:
            requeue(store, job, delay=2, reason="resource_busy")
            return
        status = "busy" if error.status_code == 503 else "denied"
        fail(status, str(error.detail))
    except QueryDenied as error:
        fail("denied", str(error))
    except ClaimLost:
        return
    except ProviderBusy:
        requeue(store, job, random.uniform(0.1, 1), "provider_budget", budget=True)
    except ProviderRequestTooLarge:
        fail("provider_error", "Question and context exceed the model budget")
    except (InvalidModelReply, ProviderAttemptsExhausted) as error:
        logger.warning(
            "Investigation %s could not obtain a plan (%s)",
            job["id"],
            type(error).__name__,
        )
        message = (
            "The provider returned a plan that failed validation."
            if isinstance(error, InvalidModelReply)
            else "The investigation reached its model attempt limit."
        )
        fail("provider_error", message)
    except (httpx.HTTPError, TimeoutError) as error:
        transient = not isinstance(error, httpx.HTTPStatusError) or error.response.status_code in (
            429,
            500,
            502,
            503,
            504,
        )
        if transient and job["attempts"] < 3:
            backoff = random.uniform(1, 2 ** job["attempts"])
            if isinstance(error, httpx.HTTPStatusError):
                backoff = max(backoff, retry_after(error.response))
            logger.warning(
                "Retrying investigation %s after %s (HTTP %s) in %.1fs",
                job["id"], type(error).__name__,
                error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None,
                backoff,
            )
            requeue(store, job, delay=backoff, reason="transient_error")
            return
        logger.warning(
            "Model request for %s failed (%s, HTTP %s)",
            job["id"],
            type(error).__name__,
            error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None,
        )
        fail("provider_error", "Model service unavailable")
    except DBAPIError as error:
        sqlstate = getattr(error.orig, "sqlstate", None)
        logger.warning("Investigation %s failed (database SQLSTATE %s)", job["id"], sqlstate)
        message = (
            "The database canceled the report. Try a shorter reporting period."
            if sqlstate == "57014"
            else "The database could not complete the investigation."
        )
        fail("database_error", message)
    except Exception as error:
        logger.warning("Investigation %s failed (%s)", job["id"], type(error).__name__)
        finish(store, job, "failed", {"message": "Investigation could not complete"})


async def supervise(store, db, job, client, stopping):
    context = telemetry.propagator.extract({"traceparent": job.get("traceparent") or ""})
    seconds = (datetime.now(timezone.utc) - job["available_at"]).total_seconds()
    telemetry.queue_wait.record(max(0, seconds))
    with telemetry.span(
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
            await _supervise(store, db, job, client, stopping)
        finally:
            telemetry.run_tokens.record(sum(usage))
            telemetry.run_usage.reset(token)


async def _supervise(store, db, job, client, stopping):
    work = asyncio.create_task(process(store, db, job, client))
    loop = asyncio.get_running_loop()
    shutdown_deadline = None
    try:
        while not work.done():
            if stopping.is_set():
                shutdown_deadline = shutdown_deadline or loop.time() + 25
                if loop.time() >= shutdown_deadline:
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
                    await asyncio.to_thread(requeue, store, job)
                    return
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
    db = create_engine(os.environ["REPORT_DATABASE_URL"], pool_size=2, max_overflow=0, pool_timeout=3)
    store = create_engine(os.environ["JOB_DATABASE_URL"], pool_size=2, max_overflow=0, pool_timeout=3)
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop(*_):
        loop.call_soon_threadsafe(stopping.set)

    previous = {sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        async with model_client() as client:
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
                    await supervise(store, db, job, client, stopping)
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
