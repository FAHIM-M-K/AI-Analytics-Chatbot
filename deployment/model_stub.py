"""Controlled model endpoint for load tests. Run only on the isolated test network."""
import asyncio
import json
import os

from fastapi import FastAPI, Response

app = FastAPI()


@app.post("/chat/completions")
async def complete(body: dict):
    await asyncio.sleep(float(os.getenv("MODEL_DELAY_SECONDS", "0.75")))
    if os.getenv("MODEL_FAIL") == "1":
        return Response(status_code=503, headers={"Retry-After": "1"})
    request = json.loads(body["messages"][-1]["content"])
    contract, = request["report_contracts"]
    report = contract["report"]
    window = request.get("explicit_window", {})
    action = {
        "kind": "report",
        "report": report,
        "result_shape": contract["result_shape"],
        "dates": {
            "month": window.get("cohort_month", "2026-10-01"),
            "cutoff": "2026-11-10T00:00:00Z",
        },
        "evidence_ids": [contract["evidence_id"]],
    }
    question = request["question"]
    if question.startswith("Clarify this") and not request.get("clarifications"):
        action = {"kind": "clarify", "message": "Which month should I use?"}
    return {"choices": [{"message": {"tool_calls": [{
        "function": {"name": "propose_action", "arguments": json.dumps(action)},
    }]}}]}
