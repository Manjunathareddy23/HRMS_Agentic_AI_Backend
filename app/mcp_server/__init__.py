"""HireDesk MCP server: access-checked tools for AI clients.

Run over stdio (token from HIREDESK_MCP_TOKEN):   python -m app.mcp_server
Run over HTTP (Bearer token per request):          python -m app.mcp_server --http
"""

from .client import call_tool
from .server import build_server, server
