"""Provider transport shared by chat and draft preview."""

import asyncio
import logging
import os
from contextlib import nullcontext
from functools import lru_cache
from time import monotonic

import httpx
from dotenv import dotenv_values
from pydantic import ValidationError

from . import telemetry
from .contracts import Plan

logger = logging.getLogger(__name__)
GPT_OSS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}


def groq_model():
    return os.getenv("INVESTIGATION_MODEL", "openai/gpt-oss-120b")


class InvalidModelReply(ValueError):
    pass


def model_client():
    return httpx.AsyncClient(timeout=httpx.Timeout(35, connect=5))


@lru_cache(maxsize=2)
def plan_schema(strict):
    schema = Plan.model_json_schema()
    if not strict:
        return schema

    def constrain(node):
        if isinstance(node, dict):
            for key in (
                "default",
                "format",
                "title",
                "minLength",
                "maxLength",
                "maxItems",
                "minimum",
                "maximum",
            ):
                node.pop(key, None)
            if "properties" in node:
                node["required"] = list(node["properties"])
                node["additionalProperties"] = False
            for value in node.values():
                constrain(value)
        elif isinstance(node, list):
            for value in node:
                constrain(value)

    constrain(schema)
    return schema


async def choose_action(messages, *, reserve=None, endpoint=None, client=None):
    key = os.getenv("GROQ_API_KEY") or dotenv_values(".env", interpolate=False).get("GROQ_API_KEY")
    model = groq_model()
    strict = model in GPT_OSS
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_completion_tokens": 1100,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "analytics_plan",
                "strict": strict,
                "schema": plan_schema(strict),
            },
        },
    }
    if strict:
        payload.update(reasoning_effort="low", max_completion_tokens=1600)
    record_usage = await asyncio.to_thread(reserve, [payload]) if reserve else None
    usage = None
    with telemetry.span("model.plan"):
        try:
            started = monotonic()
            try:
                async with nullcontext(client) if client is not None else model_client() as transport:
                    response = await transport.post(
                        endpoint
                        or os.getenv(
                            "INVESTIGATION_MODEL_URL",
                            "https://api.groq.com/openai/v1/chat/completions",
                        ),
                        headers={"Authorization": f"Bearer {key}"} if key else {},
                        json=payload,
                    )
            finally:
                telemetry.provider_duration.record(monotonic() - started)
            if response.status_code == 429:
                telemetry.throttled.add(1, {"source": "provider"})
            if response.status_code == 400:
                try:
                    code = response.json().get("error", {}).get("code")
                except (AttributeError, ValueError):
                    code = None
                if code == "json_validate_failed":
                    logger.warning("Provider rejected the plan schema output (json_validate_failed)")
                    raise InvalidModelReply("The provider could not generate a plan that matched the schema.")
            response.raise_for_status()
            try:
                completion = response.json()
                usage = completion.get("usage")
                if isinstance(usage, dict) and isinstance(tokens := usage.get("total_tokens"), int):
                    telemetry.tokens.record(tokens)
                    if (run_usage := telemetry.run_usage.get()) is not None:
                        run_usage.append(tokens)
                with telemetry.span("plan.validate"):
                    return Plan.model_validate_json(completion["choices"][0]["message"]["content"])
            except ValidationError as error:
                issue = error.errors(include_input=False, include_url=False)[0]
                field = next(iter(issue["loc"]), None)
                logger.warning(
                    "Plan validation failed: field=%s type=%s",
                    field if field in Plan.model_fields else "plan", issue["type"],
                )
                detail = (
                    issue["msg"]
                    if issue["type"] == "value_error"
                    else (
                        f"Field {field} failed validation ({issue['type']})."
                        if field in Plan.model_fields
                        else f"Plan failed validation ({issue['type']})."
                    )
                )
                raise InvalidModelReply(detail) from error
            except (
                ValueError,
                KeyError,
                IndexError,
                TypeError,
                AttributeError,
            ) as error:
                raise InvalidModelReply("The provider returned an invalid plan.") from error
        finally:
            if record_usage:
                try:
                    await asyncio.to_thread(record_usage, usage)
                except Exception:
                    logger.warning("Provider usage could not be recorded")
