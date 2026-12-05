"""Prepare model messages and generate a SQL proposal. Execution belongs to the query executor."""
import json
import os
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .access import employee_connection
from .embeddings import encode
from .model_settings import groq_model
from .reports import SIGNATURES
from .retrieval import Evidence, add_function_signatures, search

TEMPLATE = Path(__file__).with_name("prompts") / "sql_draft_v2.txt"
# For byte-based tokenizers, UTF-8 bytes conservatively bound content tokens.
CONTENT_BYTE_LIMIT = 8000


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=3, max_length=1000)


class PromptContext(BaseModel):
    prompt_version: str = "sql_draft_v2"
    evidence: list[Evidence]
    messages: list[dict[str, str]]


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["draft", "unsupported", "clarify"]
    sql: str
    evidence_ids: list[str]

    @model_validator(mode="after")
    def check_status(self):
        if self.status == "draft" and (not self.sql.strip() or not self.evidence_ids):
            raise ValueError("A draft requires SQL and supporting evidence")
        if self.status != "draft" and self.sql:
            raise ValueError("Only a draft can contain SQL")
        return self


def build_prompt(question: str, evidence: list[Evidence]) -> PromptContext:
    instructions = TEMPLATE.read_text(encoding="utf-8").strip()
    selected = []
    def user_message(records):
        allowed_functions = [signature.split("(")[0] for report, signature in SIGNATURES.items()
                             if any(r.evidence_id == f"{report}.interface" for r in records)]
        return json.dumps({"question": question, "allowed_functions": allowed_functions,
                           "evidence": [r.model_dump() for r in records]},
                          ensure_ascii=False)
    for record in evidence:
        candidate = user_message([*selected, record])
        if len((instructions + candidate).encode("utf-8")) <= CONTENT_BYTE_LIMIT:
            selected.append(record)
    return PromptContext(evidence=selected, messages=[
        {"role": "system", "content": instructions},
        {"role": "user", "content": user_message(selected)},
    ])


def prepare_context(engine, employee: dict, question: str) -> PromptContext:
    from .cache import CacheEntry, REVISION, reserve_read
    from sqlalchemy import text
    with employee_connection(engine, employee) as connection:
        scope = connection.execute(text("SELECT department,report_id FROM reporting.report_catalog ORDER BY report_id")).tuples().all()
        revision = connection.execute(text(REVISION)).one()
        entry = CacheEntry("catalog", question, employee, [tuple(row) for row in scope], tuple(revision))
        found = entry.read()
        if found is not None:
            return PromptContext.model_validate(found)
        reserve_read(connection)
        vector = encode([question])[0]
        ranked = search(connection, question, vector)
        evidence = add_function_signatures(connection, ranked)
    context = build_prompt(question, evidence)
    entry.save(context.model_dump(mode="json"))
    return context


class DraftUnavailable(Exception):
    pass


class DraftResponse(BaseModel):
    proposal: Draft
    prompt_version: str
    catalog_revision: str | None
    supplied_evidence_ids: list[str]


def generate_draft(context: PromptContext) -> Draft:
    if not context.evidence:
        return Draft(status="unsupported", sql="", evidence_ids=[])
    key = os.getenv("GROQ_API_KEY") or dotenv_values(".env", interpolate=False).get("GROQ_API_KEY")
    if not key:
        raise DraftUnavailable("Model credentials unavailable")
    payload = {
        "model": groq_model(), "temperature": 0, "max_completion_tokens": 1600,
        "messages": context.messages,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "sql_draft", "strict": True, "schema": Draft.model_json_schema()}},
    }
    request = Request("https://api.groq.com/openai/v1/chat/completions",
                      data=json.dumps(payload).encode(), headers={
                          "Authorization": "Bearer " + key, "Content-Type": "application/json",
                          "User-Agent": "finlytics/1"})
    try:
        with urlopen(request, timeout=40) as response:
            reply = json.load(response)
        choice = reply["choices"][0]
        if choice["finish_reason"] != "stop":
            raise DraftUnavailable("Incomplete model response")
        draft = Draft.model_validate_json(choice["message"]["content"])
    except HTTPError as error:
        raise DraftUnavailable(f"Model HTTP {error.code}") from None
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        raise DraftUnavailable(f"Model response unavailable ({type(error).__name__})") from None
    allowed_ids = {record.evidence_id for record in context.evidence}
    if not set(draft.evidence_ids).issubset(allowed_ids):
        raise DraftUnavailable("Model cited unknown evidence")
    return draft
