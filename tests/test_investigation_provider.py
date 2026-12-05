import asyncio

import httpx
import pytest
from pydantic import ValidationError

from finlytics import workflow


def test_provider_honors_a_short_retry_after(monkeypatch):
    attempts = []

    def respond(request):
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "propose_action",
                                        "arguments": '{"kind":"clarify","message":"Which month?"}',
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(workflow.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    assert asyncio.run(workflow.choose_action([])).kind == "clarify"
    assert len(attempts) == 2


def test_malformed_tool_arguments_are_rejected():
    with pytest.raises(ValidationError):
        workflow.Action.model_validate({"kind": "report", "dates": 123})
