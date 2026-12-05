import asyncio
from uuid import uuid4

import pytest

from finlytics import evidence_tool


@pytest.mark.parametrize("cancel", [False, True])
def test_catalog_lookup_stops_on_timeout_or_cancellation(monkeypatch, cancel):
    async def scenario():
        started = asyncio.Event()
        finished = asyncio.Event()

        async def wait_for_retrieval(*args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                finished.set()

        monkeypatch.setattr(evidence_tool.asyncio, "to_thread", wait_for_retrieval)
        task = asyncio.create_task(
            evidence_tool.lookup_evidence(
                None, {}, uuid4(), "Which report?", timeout=5 if cancel else 0.2
            )
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
        assert finished.is_set()

    asyncio.run(scenario())
