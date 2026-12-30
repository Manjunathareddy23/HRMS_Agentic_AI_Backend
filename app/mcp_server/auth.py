"""Who is calling: a bearer token for external clients, or the acting user for in-process agents."""

import os
from contextlib import contextmanager
from contextvars import ContextVar

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import Session

from ..db import SessionLocal
from ..errors import AppError
from ..models import User
from ..security import decode_token, rate_limit, user_from_token

# Set only by in-process callers that have already authenticated the user.
principal: ContextVar[tuple[Session, int] | None] = ContextVar("mcp_principal", default=None)


class JwtVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = decode_token(token)
        except Exception:  # any decoding problem means "not authenticated"
            return None
        return AccessToken(token=token, client_id=claims.get("sub", ""), scopes=str(claims.get("scope", "")).split())


@contextmanager
def session_and_user():
    current = principal.get()
    if current:
        db, user_id = current
        yield db, db.get(User, user_id)
        return
    access = get_access_token()
    token = access.token if access else os.environ.get("HIREDESK_MCP_TOKEN", "")
    with SessionLocal() as db:
        try:
            user = user_from_token(db, token)
            rate_limit(user)
        except AppError as exc:
            raise ToolError(f"{exc.detail} {exc.next_step}") from exc
        yield db, user
