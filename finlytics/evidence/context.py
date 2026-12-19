"""Expose the employee-scoped report catalog to the worker over private MCP."""

import asyncio
from datetime import date, datetime

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import BaseModel, Field
from sqlalchemy import text

from ..access import employee_connection
from ..reports import CATALOG, authorized_scope
from .policy_document import DOCUMENTS, FINANCE_ID, policy_path


class MetricEvidence(BaseModel):
    id: str
    metric: str
    title: str
    definition: str
    dimensions: tuple[str, ...]


class CatalogContext(BaseModel):
    evidence: list[MetricEvidence]
    scope: str | None
    last_complete_month: date | None
    default_cutoff: datetime | None
    finance_procedure: bool = False
    knowledge_documents: dict[str, str] = Field(default_factory=dict)


def metric_evidence(metric):
    title, definition, dimensions = CATALOG[metric]
    return MetricEvidence(
        id=metric + ".definition", metric=metric, title=title, definition=definition, dimensions=dimensions
    )


def read_catalog(db, identity):
    with employee_connection(db, identity) as conn:
        _, reports, scope = authorized_scope(conn)
        window = conn.execute(text("SELECT * FROM reporting.dataset_window()")).mappings().one_or_none()
        visible_hashes = (
            set(conn.scalars(text("SELECT DISTINCT document_hash FROM reporting.evidence")))
            if scope
            else set()
        )

    documents = {
        key: document.title
        for key, document in DOCUMENTS.items()
        if document.digest in visible_hashes and policy_path(key).is_file()
    }

    return CatalogContext(
        evidence=[metric_evidence(metric) for metric in reports],
        scope=scope,
        last_complete_month=window["last_month"] if window else None,
        default_cutoff=window["cutoff"] if window else None,
        finance_procedure=FINANCE_ID in documents,
        knowledge_documents={key: title for key, title in documents.items() if key != FINANCE_ID},
    )


async def lookup_evidence(db, employee, request_id, *, timeout=10):
    server = FastMCP("Finlytics reporting catalog")

    @server.tool()
    async def search_catalog() -> CatalogContext:
        """Return authorized metric definitions and the available reporting period."""
        return await asyncio.to_thread(read_catalog, db, employee)

    async with asyncio.timeout(timeout):
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "search_catalog",
                meta={"request_id": str(request_id)},
            )
            if result.isError:
                raise RuntimeError("Catalog lookup failed")
            return CatalogContext.model_validate(result.structuredContent)
