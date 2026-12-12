"""Assemble permission-scoped evidence for both SQL drafts and investigations."""

import json
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy import text

from ..access import employee_connection
from ..cache import CacheEntry, REVISION, reserve_read
from ..reports import SIGNATURES
from .embeddings import encode
from .retrieval import Evidence, add_function_signatures, search

TEMPLATE = Path(__file__).resolve().parents[1] / "prompts" / "sql_draft_v2.txt"
# For byte-based tokenizers, UTF-8 bytes conservatively bound content tokens.
CONTENT_BYTE_LIMIT = 8000


class PromptContext(BaseModel):
    prompt_version: str = "sql_draft_v2"
    evidence: list[Evidence]
    ranked_ids: list[str] | None = None
    messages: list[dict[str, str]]


def build_prompt(question: str, evidence: list[Evidence]) -> PromptContext:
    instructions = TEMPLATE.read_text(encoding="utf-8").strip()
    selected = []

    def user_message(records):
        allowed_functions = [
            signature.split("(")[0]
            for report, signature in SIGNATURES.items()
            if any(r.evidence_id == f"{report}.interface" for r in records)
        ]
        return json.dumps(
            {
                "question": question,
                "allowed_functions": allowed_functions,
                "evidence": [r.model_dump() for r in records],
            },
            ensure_ascii=False,
        )

    for record in evidence:
        candidate = user_message([*selected, record])
        if len((instructions + candidate).encode("utf-8")) <= CONTENT_BYTE_LIMIT:
            selected.append(record)
    return PromptContext(
        evidence=selected,
        messages=[
            {"role": "system", "content": instructions},
            {"role": "user", "content": user_message(selected)},
        ],
    )


def context_cache_entry(connection, employee, question):
    scope = connection.execute(text(
        "SELECT department,report_id FROM reporting.report_catalog ORDER BY report_id"
    )).tuples().all()
    revision = connection.execute(text(REVISION)).one()
    return CacheEntry("catalog", question, employee, [tuple(row) for row in scope], tuple(revision))


def prepare_context(engine, employee: dict, question: str) -> PromptContext:
    with employee_connection(engine, employee) as connection:
        entry = context_cache_entry(connection, employee, question)
    found = entry.read()
    if found is not None:
        return PromptContext.model_validate(found)
    try:
        vector = encode([question])[0]
        with employee_connection(engine, employee) as connection:
            current = context_cache_entry(connection, employee, question)
            if current.key != entry.key:
                entry.release()
                entry = current
                found = entry.read()
                if found is not None:
                    return PromptContext.model_validate(found)
            reserve_read(connection)
            ranked = search(connection, question, vector)
            evidence = add_function_signatures(connection, ranked)
        context = build_prompt(question, evidence)
        context.ranked_ids = [record.evidence_id for record in ranked]
        entry.save(context.model_dump(mode="json"))
        return context
    finally:
        entry.release()
