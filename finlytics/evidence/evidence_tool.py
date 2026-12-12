"""A private MCP session inherits the authenticated job identity from its worker."""

import asyncio
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from ..contracts import Question
from .context import PromptContext, prepare_context


async def lookup_evidence(db, employee, request_id, question, *, timeout=120):
    server = FastMCP("Finlytics reporting catalog")

    @server.tool()
    async def search_catalog(question: str) -> PromptContext:
        """Find authorized report definitions, dates and SQL interfaces."""
        body = Question(question=question)
        return await asyncio.to_thread(prepare_context, db, employee, body.question)

    async with asyncio.timeout(timeout):
        async with create_connected_server_and_client_session(server) as client:
            available = await client.list_tools()
            if not any(tool.name == "search_catalog" for tool in available.tools):
                raise RuntimeError("Catalog tool unavailable")
            result = await client.call_tool(
                "search_catalog",
                {"question": question},
                meta={"request_id": str(request_id)},
            )
            if result.isError:
                raise RuntimeError("Catalog lookup failed")
            return PromptContext.model_validate(result.structuredContent)
