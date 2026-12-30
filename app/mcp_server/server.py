"""The three MCP tools. Each one applies the caller's own access."""

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select

from .. import tickets
from ..audit import record
from ..models import Ticket
from ..notifications import notify_parties
from ..policies import knowledge
from ..security import visible_tickets
from .auth import session_and_user


def build_server(**auth) -> MCPServer:
    server = MCPServer("hiredesk", instructions="Read approved HR policy and your own HireDesk tickets.", **auth)

    @server.tool()
    def search_policies(query: str) -> dict[str, Any]:
        """Search approved HR policies. Returns cited excerpts, or nothing when no approved source matches."""
        with session_and_user() as (db, _user):
            return {"results": [c.__dict__ for c in knowledge.search(db, query[:500])]}

    @server.tool()
    def get_ticket_status(number: str) -> dict[str, Any]:
        """Status, priority and due date of a ticket you are allowed to see."""
        with session_and_user() as (db, user):
            ticket = db.scalar(select(Ticket).where(Ticket.number == number.upper(), visible_tickets(user)))
            if not ticket:
                raise ToolError("Ticket not found or you don't have access to it. Check the number.")
            return {"number": ticket.number, "status": ticket.status, "priority": ticket.priority,
                    "due_at": ticket.due_at.isoformat() if ticket.due_at else None}

    @server.tool()
    def add_ticket_comment(number: str, comment: str) -> dict[str, Any]:
        """Add a comment to a ticket you are allowed to comment on."""
        with session_and_user() as (db, user):
            ticket = db.scalar(select(Ticket).where(Ticket.number == number.upper(), visible_tickets(user)))
            if not ticket or "comment" not in tickets.allowed_actions(db, user, ticket):
                raise ToolError("You can't comment on that ticket. Check the number and your access.")
            if not 1 <= len(comment.strip()) <= 4000:
                raise ToolError("The comment must be between 1 and 4000 characters.")
            tickets.add_event(db, ticket, "commented", comment.strip(), actor=user)
            record(db, user.email, "comment", "ticket", ticket.id, "MCP comment")
            notify_parties(db, ticket, "comment", f"new comment from {user.name} (MCP)", skip=user.id)
            db.commit()
            return {"ok": True}

    return server


server = build_server()
