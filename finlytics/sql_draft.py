"""Prepare model messages and generate a SQL proposal. Execution belongs to the query executor."""
import os
from typing import Literal
import httpx
from starlette.concurrency import run_in_threadpool

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, model_validator

from .evidence.context import PromptContext
from .model_settings import groq_model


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


class DraftUnavailable(Exception):
    pass


class DraftResponse(BaseModel):
    proposal: Draft
    prompt_version: str
    catalog_revision: str | None
    supplied_evidence_ids: list[str]


async def generate_draft(context: PromptContext, reserve) -> Draft:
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
    await run_in_threadpool(reserve, context.messages)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                os.getenv("INVESTIGATION_MODEL_URL", "https://api.groq.com/openai/v1/chat/completions"),
                json=payload, headers={"Authorization": "Bearer " + key},
            )
            response.raise_for_status()
            reply = response.json()
        choice = reply["choices"][0]
        if choice["finish_reason"] != "stop":
            raise DraftUnavailable("Incomplete model response")
        draft = Draft.model_validate_json(choice["message"]["content"])
    except httpx.TimeoutException as error:
        raise TimeoutError("Draft provider timed out") from error
    except httpx.HTTPStatusError as error:
        raise DraftUnavailable(f"Model HTTP {error.response.status_code}") from None
    except (httpx.RequestError, ValueError, KeyError, IndexError, TypeError) as error:
        raise DraftUnavailable(f"Model response unavailable ({type(error).__name__})") from None
    allowed_ids = {record.evidence_id for record in context.evidence}
    if not set(draft.evidence_ids).issubset(allowed_ids):
        raise DraftUnavailable("Model cited unknown evidence")
    return draft
