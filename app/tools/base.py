"""What a tool is: one purpose, a strict argument schema, and whether it writes or needs approval."""

from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..models import Ticket


class ToolError(Exception):
    """Carries a message a person can act on."""


class NoArgs(BaseModel):
    model_config = {"extra": "forbid"}


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    write: bool
    params: type[BaseModel]
    handler: Callable
    approval: str | None = None


@dataclass
class ToolContext:
    db: Session
    ticket: Ticket
    dry_run: bool = False
