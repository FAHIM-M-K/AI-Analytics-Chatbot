"""Controlled provider for the isolated development stack."""

import asyncio
import json
import os
import re

from fastapi import FastAPI, Response

from finlytics.glossary import BUSINESS_TERMS

app = FastAPI()

# Only return reports the offline demo can interpret unambiguously.
REPORT_EXAMPLES = {
    "show november 2026 hosting costs by vendor for engineering": ("posted_spend", 11, "vendor"),
    "show earned revenue by product for november 2026": ("earned_revenue", 11, "product"),
    "show october 2026 signed bookings by customer": ("bookings", 10, "customer"),
    "what was total earned revenue in november 2026": ("earned_revenue", 11, None),
    "what was total posted engineering vendor spend in november 2026": ("posted_spend", 11, None),
}


def report_plan(context, question):
    example = REPORT_EXAMPLES.get(question.strip(" ?."))
    if not example or example[0] not in {entry["metric"] for entry in context["metrics"]}:
        return {"kind": "unsupported"}
    metric, month, group = example
    filters = []
    if metric == "posted_spend":
        filters.append({"field": "department", "value": "Engineering"})
        if "hosting" in question:
            filters.append({"field": "category", "value": "Hosting"})
    return {
        "kind": "query",
        "metric": metric,
        "start": f"2026-{month:02d}-01",
        "end": f"2026-{month + 1:02d}-01",
        "group_by": [group] if group else [],
        "filters": filters,
    }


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
        action = report_plan(context, question)
    return {"choices": [{"message": {"content": json.dumps(action)}}]}
