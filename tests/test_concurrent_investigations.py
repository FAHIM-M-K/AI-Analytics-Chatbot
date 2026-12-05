"""Exercise two independent API apps through a loopback TCP reverse proxy."""

import asyncio
import contextlib
import itertools
import multiprocessing
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from sqlalchemy import create_engine, text

from finlytics.job_queue import ClaimLost, claim, finish, heartbeat, progress
from finlytics.workflow import Action
from conftest import ISS


@contextlib.contextmanager
def api_replica(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.025)
            assert server.started
            yield listener.getsockname()[1]
        finally:
            server.should_exit = True
            thread.join(5)


@contextlib.asynccontextmanager
async def proxy(ports):
    backends = itertools.cycle(ports)

    async def forward(client, downstream):
        upstream, backend = await asyncio.open_connection("127.0.0.1", next(backends))

        async def copy(reader, writer):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()

        pipes = [
            asyncio.create_task(copy(client, backend)),
            asyncio.create_task(copy(upstream, downstream)),
        ]
        try:
            await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in pipes:
                task.cancel()
            await asyncio.gather(*pipes, return_exceptions=True)
            backend.close()
            downstream.close()

    server = await asyncio.start_server(forward, "127.0.0.1", 0)
    async with server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"


def pause_before_publish(url, pipe):
    store = create_engine(url)
    job = claim(store)
    action = Action(
        kind="report",
        report="overages",
        result_shape="per_account",
        dates={"month": "2026-10-01", "cutoff": "2026-11-08T00:00:00Z"},
        evidence_ids=["overages.interface"],
    )
    progress(store, job, "query_running", action)
    pipe.send(job)
    pipe.recv()  # Test kills this process while it still owns the lease.


def test_replica_recovery_and_commands(service, monkeypatch):
    from finlytics import index_evidence, sql_draft, worker

    get, owner, prefix = service
    store = create_engine(get.jobs_url)
    reader = create_engine(get.reader_url)
    dsn = get.reader_url.set(drivername="postgresql").render_as_string(
        hide_password=False
    )

    def vectors(texts):
        return [[1.0] + [0.0] * 383 for _ in texts]

    monkeypatch.setattr(index_evidence, "encode", vectors)
    monkeypatch.setattr(sql_draft, "encode", vectors)
    index_evidence.publish(owner)

    async def exercise(base):
        auth = {"Authorization": "Bearer " + get.sign("f")}
        async with httpx.AsyncClient(
            base_url=base,
            headers=auth,
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=0),
            timeout=10,
        ) as client:

            async def submit(key):
                return await client.post(
                    "/v1/investigations",
                    headers={"Idempotency-Key": key},
                    json={
                        "question": "Show billed overages for October 2026 through November 7"
                    },
                )

            started = time.monotonic()
            replies = await asyncio.gather(*(submit("same") for _ in range(6)))
            assert all(r.status_code == 202 for r in replies)
            assert len({r.json()["id"] for r in replies}) == 1
            path = replies[0].headers["location"]
            ctx = multiprocessing.get_context("spawn")
            parent, child = ctx.Pipe()
            first = ctx.Process(
                target=pause_before_publish,
                args=(get.jobs_url.render_as_string(hide_password=False), child),
            )
            first.start()
            try:
                assert await asyncio.to_thread(parent.poll, 60)
                stale = parent.recv()
                assert str(stale["id"]) == path.split("/")[-1]
            finally:
                first.terminate()
                first.join(10)
                child.close()
                parent.close()
            async with client.stream("GET", path + "/events") as response:
                lines = response.aiter_lines()
                assert await anext(lines) == "id: 1"
            with owner.begin() as conn:
                conn.execute(
                    text("UPDATE app.investigation SET lease_until=now() WHERE id=:id"),
                    stale,
                )
            recovered = claim(store)
            assert (
                recovered["attempts"] == 2
                and recovered["checkpoint"]["report"] == "overages"
            )
            with pytest.raises(ClaimLost):
                finish(store, stale, "succeeded", {})
            await worker.supervise(store, reader, dsn, recovered)
            result = (await client.get(path)).json()
            assert result["state"] == "succeeded", result
            assert result["answer"]["status"] == "answered"
            replay = await client.get(path + "/events", headers={"Last-Event-ID": "1"})
            assert (
                "id: 1\n" not in replay.text
                and replay.text.count("data: succeeded") == 1
            )
            assert "data: query_running" in replay.text
            print(
                f"Six concurrent duplicate submissions and crash recovery: {time.monotonic() - started:.2f}s"
            )

            refresh = await client.post(
                "/v1/investigations",
                headers={"Idempotency-Key": "refresh-october"},
                json={
                    "parent_id": result["id"],
                    "question": "Refresh this report",
                    "refresh_cutoff": "2026-11-09T00:00:00Z",
                },
            )
            assert refresh.status_code == 202, refresh.text
            refreshed_job = claim(store)
            assert str(refreshed_job["id"]) == refresh.json()["id"] != result["id"]
            await worker.supervise(store, reader, dsn, refreshed_job)
            updated = (await client.get(refresh.headers["location"])).json()
            assert updated["state"] == "succeeded", updated
            assert updated["answer"]["dates"]["cutoff"].startswith("2026-11-09")
            assert (await client.get(path)).json() == result

            path = (await submit("clarification")).headers["location"]
            job = claim(store)
            finish(
                store,
                job,
                "awaiting_clarification",
                {"status": "clarify", "message": "Which month?"},
            )
            clarified = await client.post(
                path + "/clarify", json={"question": "Use October 2026"}
            )
            assert clarified.status_code == 202
            resumed = claim(store)
            assert (
                resumed["id"] == job["id"]
                and resumed["clarifications"][0]["reply"] == "Use October 2026"
            )

            async def publish():
                try:
                    await asyncio.to_thread(
                        finish, store, resumed, "succeeded", {"status": "answered"}
                    )
                except ClaimLost:
                    pass

            cancel, _ = await asyncio.gather(client.post(path + "/cancel"), publish())
            expected = "cancelled" if cancel.status_code == 200 else "succeeded"
            assert (await client.get(path)).json()["state"] == expected
            with pytest.raises(ClaimLost):
                heartbeat(store, resumed)

            # Exercise independent jobs with a predictable model response.
            queued = await asyncio.gather(
                *(
                    client.post(
                        "/v1/investigations",
                        headers={
                            "Idempotency-Key": f"load-{i}",
                            "Authorization": "Bearer " + get.sign(user),
                        },
                        json={
                            "question": {
                                "f": "Show October billed overages",
                                "a": "Show October unpaid invoices and payment recovery",
                                "p": "Show October sandbox activation by plan",
                            }[user]
                        },
                    )
                    for i, user in enumerate(["a", "f", "p", "f"])
                )
            )
            assert all(r.status_code == 202 for r in queued)

            async def clarify_model(*args, **kwargs):
                return Action(kind="clarify", message="Which cutoff should I use?")

            waits = []

            async def drain():
                processed = []
                for _ in range(2):
                    job = await asyncio.to_thread(claim, store)
                    assert job
                    from datetime import datetime, timezone

                    waits.append(
                        (datetime.now(timezone.utc) - job["created_at"]).total_seconds()
                    )
                    await worker.supervise(store, reader, dsn, job)
                    processed.append(str(job["id"]))
                return processed

            with monkeypatch.context() as model:
                model.setattr(worker, "choose_action", clarify_model)
                left, right = await asyncio.gather(drain(), drain())
            assert set(left + right) == {r.json()["id"] for r in queued}
            with store.connect() as conn:
                assert (
                    conn.scalar(
                        text(
                            "SELECT count(*) FROM app.investigation WHERE request_key LIKE 'load-%' AND state='awaiting_clarification'"
                        )
                    )
                    == 4
                )
            print(
                f"4 jobs, 3 users, 2 workers, 0 failures. Queue wait {min(waits):.3f} to {max(waits):.3f}s"
            )
            with monkeypatch.context() as limits:
                limits.setenv("JOBS_PER_USER_MINUTE", "1")
                assert (await submit("over-user-limit")).status_code == 429
                assert (await submit("same")).status_code == 202
                limits.setenv("JOBS_PER_USER_MINUTE", "100")
                limits.setenv("MAX_ACTIVE_JOBS", "0")
                assert (await submit("over-queue-limit")).status_code == 503
            path = (await submit("revoke")).headers["location"]
            async with client.stream("GET", path + "/events") as stream:
                lines = stream.aiter_lines()
                assert await anext(lines) == "id: 1"
                with owner.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE app.employee SET team='product' WHERE issuer=:i AND subject=:s"
                        ),
                        {"i": ISS, "s": prefix + "f"},
                    )
                assert [line async for line in lines] == [
                    "event: progress",
                    "data: queued",
                    "",
                ]
            assert (await client.get(path)).status_code == 403
            assert (await client.get(path + "/events")).status_code == 403

    async def run(ports):
        async with proxy(ports) as base:
            await exercise(base)

    try:
        with api_replica(get.replica()) as one, api_replica(get.replica()) as two:
            import sys

            if sys.platform == "win32":
                with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                    runner.run(run([one, two]))
            else:
                asyncio.run(run([one, two]))
    finally:
        with owner.begin() as conn:
            conn.execute(
                text(
                    "UPDATE app.employee SET team='finance' WHERE issuer=:i AND subject=:s"
                ),
                {"i": ISS, "s": prefix + "f"},
            )
        store.dispose()
        reader.dispose()


def test_worker_provider_budget(service, monkeypatch):
    from finlytics.job_queue import ProviderBusy, reserve_model_call

    get, _, _ = service
    store = create_engine(get.jobs_url)
    try:
        monkeypatch.setenv("MODEL_TOKENS_PER_MINUTE", "1")
        with pytest.raises(ProviderBusy):
            reserve_model_call(store, [])
        monkeypatch.setenv("MODEL_TOKENS_PER_MINUTE", "60000")
        monkeypatch.setenv("MODEL_REQUESTS_PER_MINUTE", "1")
        reserve_model_call(store, [])
        with pytest.raises(ProviderBusy):
            reserve_model_call(store, [])
    finally:
        store.dispose()
