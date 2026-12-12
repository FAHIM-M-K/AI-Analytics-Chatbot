import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from conftest import DATES, ISS, run_async
from finlytics import worker
from finlytics.job_queue import ClaimLost, claim, finish, progress
from finlytics.workflow import Action

def change_team(owner, identity, team):
    with owner.begin() as conn:
        conn.execute(text("""
            UPDATE app.employee SET team=:team WHERE issuer=:issuer AND subject=:subject
        """), {**identity, "team": team})


def test_history_requires_current_owner_and_department(service):
    get, owner, prefix = service
    identity = {"issuer": ISS, "subject": prefix + "a"}
    headers = {"Authorization": "Bearer " + get.sign("a"), "Idempotency-Key": "history-test"}
    other = {"Authorization": "Bearer " + get.sign("b")}
    with TestClient(get.replica()) as client:
        created = client.post("/v1/investigations", headers=headers, json={"question": "Show payment recovery."})
        assert created.status_code == 202
        path = created.headers["location"]
        listed = client.get("/v1/investigations", headers=headers)
        assert listed.headers["Cache-Control"] == "no-store"
        assert created.json()["id"] in {job["id"] for job in listed.json()}
        assert client.get(path, headers=other).status_code == 404
        change_team(owner, identity, "finance")
        try:
            assert client.get("/v1/investigations", headers=headers).json() == []
            assert client.get(path, headers=headers).status_code == 403
        finally:
            change_team(owner, identity, "payments")
            assert client.post(path + "/cancel", headers=headers).status_code == 200


def test_replica_retry_and_worker_lease_recovery(service, worker_engines, published_evidence, monkeypatch):
    get, owner, _ = service
    store, reader = worker_engines
    headers = {
        "Authorization": "Bearer " + get.sign("f"),
        "Idempotency-Key": "recovery-test",
    }
    body = {"question": "Show billed overages for October 2026 through November 7"}

    def submit(client):
        return client.post("/v1/investigations", headers=headers, json=body)

    async def must_reuse_checkpoint(*args, **kwargs):
        pytest.fail("Recovering a saved plan should use no model call")

    monkeypatch.setattr(worker, "choose_action", must_reuse_checkpoint)
    with TestClient(get.replica()) as first, TestClient(get.replica()) as second:
        with ThreadPoolExecutor(max_workers=2) as callers:
            replies = list(callers.map(submit, (first, second)))
        assert [response.status_code for response in replies] == [202, 202]
        assert replies[0].json()["id"] == replies[1].json()["id"]
        with owner.connect() as connection:
            assert connection.scalar(text("""
                SELECT count(*) FROM app.investigation_audit
                WHERE investigation_id=:id AND outcome='accepted'
            """), {"id": replies[0].json()["id"]}) == 1
        path = replies[0].headers["location"]
        conflicting = second.post(
            "/v1/investigations",
            headers=headers,
            json={"question": "Show a different report"},
        )
        assert conflicting.status_code == 409

        stale = claim(store)
        assert stale is not None
        assert str(stale["id"]) == replies[0].json()["id"]
        action = Action(
            kind="report",
            report="overages",
            result_shape="per_account",
            dates=DATES["overages"],
            evidence_ids=["overages.interface"],
        )
        progress(store, stale, "query_running", action)
        with owner.begin() as connection:
            connection.execute(
                text(
                    "UPDATE app.investigation SET lease_until=now()-interval '1 second' WHERE id=:id"
                ),
                {"id": stale["id"]},
            )

        recovered = claim(store)
        assert recovered["id"] == stale["id"]
        assert recovered["attempts"] == 2
        assert recovered["checkpoint"]["report"] == "overages"
        with pytest.raises(ClaimLost):
            finish(store, stale, "succeeded", {})

        run_async(worker.supervise(store, reader, get.dsn, recovered))
        result = second.get(path, headers=headers).json()
        assert result["state"] == "succeeded", result
        assert result["answer"]["status"] == "answered"
        events = first.get(
            path + "/events", headers={**headers, "Last-Event-ID": "1"}
        )
        assert events.status_code == 200
        assert "id: 1\n" not in events.text
        assert events.text.count("data: succeeded") == 1


def test_local_capacity_deferrals_preserve_worker_attempts(service, worker_engines, monkeypatch):
    get, owner, _ = service
    store, reader = worker_engines
    headers = {"Authorization": "Bearer " + get.sign("f"), "Idempotency-Key": "budget-test"}

    class Workflow:
        async def ainvoke(self, _):
            if calls < 4:
                raise worker.ProviderBusy()
            return {"answer": {"status": "unsupported"}}

    monkeypatch.setattr(worker, "investigation_graph", lambda *args: Workflow())
    with TestClient(get.replica()) as client:
        accepted = client.post("/v1/investigations", headers=headers, json={"question": "Show overages."})
        assert accepted.status_code == 202
        path = accepted.headers["location"]
        for calls in range(1, 5):
            job = claim(store)
            assert str(job["id"]) == accepted.json()["id"]
            assert job["attempts"] == 1
            asyncio.run(worker.process(store, reader, "", job))
            if calls < 4:
                assert client.get(path, headers=headers).json()["state"] == "queued"
                with owner.begin() as connection:
                    connection.execute(text("""
                        UPDATE app.investigation SET available_at=now() WHERE id=:id
                    """), {"id": job["id"]})
        assert client.get(path, headers=headers).json()["state"] == "succeeded"


def test_retrieval_rechecks_department_after_embedding(service, worker_engines, published_evidence, monkeypatch):
    from finlytics.evidence import context

    _, owner, prefix = service
    _, reader = worker_engines
    identity = {"issuer": ISS, "subject": prefix + "f"}

    def encode(questions):
        assert reader.pool.checkedout() == 0
        change_team(owner, identity, "payments")
        return [[1.0] + [0.0] * 383]

    monkeypatch.setattr(context, "encode", encode)
    try:
        result = context.prepare_context(reader, identity, "Find permissions after embedding " + prefix)
        assert result.evidence
        assert all(record.evidence_id.startswith("recovery.") for record in result.evidence)
    finally:
        change_team(owner, identity, "finance")


def test_old_clarification_cannot_answer_next_prompt(service):
    get, owner, _ = service
    headers = {"Authorization": "Bearer " + get.sign("f"), "Idempotency-Key": "clarification-test"}

    with TestClient(get.replica()) as client:
        accepted = client.post("/v1/investigations", headers=headers, json={"question": "Show overages."})
        assert accepted.status_code == 202
        path = accepted.headers["location"]
        job_id = accepted.json()["id"]

        def show_prompt():
            with owner.begin() as connection:
                connection.execute(text("""
                    UPDATE app.investigation SET state='awaiting_clarification',
                        answer='{"status":"clarify","message":"Which month?"}'
                    WHERE id=:id
                """), {"id": job_id})

        show_prompt()
        version = client.get(path, headers=headers).json()["prompt_version"]
        reply = {"question": "October 2026", "prompt_version": version}
        assert client.post(path + "/clarify", headers=headers, json=reply).status_code == 202
        show_prompt()
        assert client.post(path + "/clarify", headers=headers, json=reply).status_code == 409
        reopened = client.get(path, headers=headers).json()
        assert reopened["state"] == "awaiting_clarification"
        assert len(reopened["clarifications"]) == 1


def test_request_audit_failure_preserves_committed_submission(service, monkeypatch):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError

    from finlytics import api

    get, _, _ = service

    def make_engine(*args, **kwargs):
        engine = create_engine(*args, **kwargs)

        @event.listens_for(engine, "before_cursor_execute")
        def fail_request_audit(conn, cursor, statement, params, context, executemany):
            if statement.startswith("INSERT INTO app.report_access"):
                raise OperationalError(statement, None, RuntimeError("audit unavailable"))

        return engine

    monkeypatch.setattr(api, "create_engine", make_engine)
    headers = {"Authorization": "Bearer " + get.sign("f"), "Idempotency-Key": "audit-failure-test"}
    body = {"question": "Show overages when the request log is unavailable."}
    with TestClient(get.replica()) as client:
        first = client.post("/v1/investigations", headers=headers, json=body)
        replay = client.post("/v1/investigations", headers=headers, json=body)
        assert first.status_code == replay.status_code == 202
        assert first.json()["id"] == replay.json()["id"]
        assert client.post(first.headers["location"] + "/cancel", headers=headers).status_code == 200
