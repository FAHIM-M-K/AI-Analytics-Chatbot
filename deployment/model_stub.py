"""Controlled provider for the isolated development stack."""

import asyncio
import json
import os
import re

from fastapi import FastAPI, Response

from finlytics.glossary import BUSINESS_TERMS

app = FastAPI()


def policy_plan(context, question):
    if "travel policy" in question:
        return {"kind": "unsupported"}
    if not ("approv" in question or "credit note" in question):
        return None
    if not context.get("finance_procedure_available"):
        return {"kind": "unsupported"}
    reference = re.search(r"\b(?:LC|V\d+)-\d+[A-Z]*\b", question, re.IGNORECASE)
    if reference:
        return {"kind": "invoice_review", "invoice_ref": reference.group()}
    topic = "holds" if any(word in question for word in ("hold", "held", "credit")) else "authority"
    return {"kind": "policy", "policy_topic": topic}


@app.post("/chat/completions")
async def complete(body: dict):
    await asyncio.sleep(float(os.getenv("MODEL_DELAY_SECONDS", "0.75")))
    if os.getenv("MODEL_FAIL") == "1":
        return Response(status_code=503, headers={"Retry-After": "1"})
    context = json.loads(body["messages"][-1]["content"])
    question = context["question"].casefold()
    phrase = question.removeprefix("what is ").removeprefix("define ").strip(" ?.")
    glossary = next((key for key in BUSINESS_TERMS if phrase == key.replace("_", " ")), None)
    policy = policy_plan(context, question)
    if glossary:
        action = {"kind": "definition", "term": glossary}
    elif policy:
        action = policy
    elif question.startswith("clarify this") and not context["clarifications"]:
        action = {"kind": "clarify"}
    else:
        available = {entry["metric"] for entry in context["metrics"]}
        metric = (
            "bookings"
            if "bookings" in question
            else "earned_revenue"
            if "revenue" in question
            else "posted_spend"
        )
        if metric not in available:
            action = {"kind": "unsupported"}
        else:
            action = {
                "kind": "query",
                "metric": metric,
                "start": "2026-11-01",
                "end": "2026-12-01",
                "group_by": ["vendor"] if "by vendor" in question else [],
                "filters": [{"field": "department", "value": "Engineering"}]
                if metric == "posted_spend" and "engineering" in question
                else [],
            }
    return {"choices": [{"message": {"content": json.dumps(action)}}]}
