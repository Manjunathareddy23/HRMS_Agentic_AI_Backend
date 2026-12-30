"""In-process MCP client used by agents."""

import asyncio

from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import Session

from .auth import principal
from .server import server


async def _call(name: str, arguments: dict) -> dict:
    async with Client(server) as client:
        result = await client.call_tool(name, arguments)
    if result.is_error:
        raise ToolError(result.content[0].text)
    return result.structured_content


def call_tool(db: Session, user_id: int, name: str, arguments: dict) -> dict:
    """A real MCP round trip over the in-memory transport, as the acting user."""
    token = principal.set((db, user_id))
    try:
        return asyncio.run(_call(name, arguments))
    finally:
        principal.reset(token)
