"""Run with python -m finlytics.worker from the project root."""

import asyncio
import json
import logging
import os
import sys
import httpx
from uuid import uuid4

from dotenv import load_dotenv
from sqlalchemy import create_engine, make_url, text

from .investigations import owned_job, permissions, check_scope
from .query_execution import QueryDenied
from .workflow import investigation_graph

logger = logging.getLogger(__name__)


def claim(store):
    with store.begin() as conn:
        row = (
            conn.execute(
                text("""
            WITH next_job AS (
                SELECT id FROM app.investigation
                WHERE state='queued' OR (state='running' AND lease_until < now())
                ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1
            )
            UPDATE app.investigation j SET state='running', attempts=attempts+1,
                lease_until=now()+interval '4 minutes', lease_id=:lease
            FROM next_job WHERE j.id=next_job.id RETURNING j.*
        """),
                {"lease": uuid4()},
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None


def finish(store, job, state, answer):
    with store.begin() as conn:
        conn.execute(
            text("""
            UPDATE app.investigation SET state=:state, answer=CAST(:answer AS jsonb), lease_until=NULL
            WHERE id=:id AND lease_id=:lease
        """),
            dict(
                id=job["id"],
                lease=job["lease_id"],
                state=state,
                answer=json.dumps(answer),
            ),
        )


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
        graph = investigation_graph(db, dsn, job, parent)
        async with asyncio.timeout(210):
            state = await graph.ainvoke({})
        finish(store, job, "completed", state["answer"])
    except QueryDenied as error:
        finish(store, job, "failed", {"status": "denied", "message": str(error)})
    except httpx.HTTPError as error:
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


async def run():
    load_dotenv(".local/api.env")
    db = create_engine(os.environ["REPORT_DATABASE_URL"])
    store = create_engine(os.environ["JOB_DATABASE_URL"])
    dsn = (
        make_url(os.environ["REPORT_DATABASE_URL"])
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    try:
        while True:
            job = claim(store)
            if job:
                await process(store, db, dsn, job)
            else:
                await asyncio.sleep(1)
    finally:
        db.dispose()
        store.dispose()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(run())
