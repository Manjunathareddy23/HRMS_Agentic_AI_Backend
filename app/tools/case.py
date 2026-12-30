"""Case tools: subtasks, approval requests and policy search."""

from datetime import timedelta

from pydantic import BaseModel, Field

from ..models import Task, utcnow
from .base import NoArgs, Tool


class SubtaskArgs(BaseModel):
    model_config = {"extra": "forbid"}
    title: str = Field(min_length=5, max_length=200)
    department: str
    priority: str = Field(pattern="^(low|medium|high|urgent)$")
    due_in_days: int = Field(ge=1, le=180)


def _subtask(ctx, args):
    task = Task(ticket_id=ctx.ticket.id, project_id=ctx.ticket.project_id, title=f"{args.title} ({args.department})",
                type="subtask", priority=args.priority, start_date=utcnow().date(),
                due_date=utcnow().date() + timedelta(days=args.due_in_days))
    ctx.db.add(task)
    ctx.db.flush()
    return {"task_id": task.id, "title": task.title}


SEARCH_POLICIES = Tool("search_policies", "Search approved policy documents (served over MCP)", False, NoArgs,
                       lambda c, a: {})
CREATE_SUBTASK = Tool("create_subtask", "Create a subtask on the case", True, SubtaskArgs, _subtask)
CREATE_APPROVAL_REQUEST = Tool("create_approval_request", "Ask a human to approve a sensitive action", True, NoArgs,
                               lambda c, a: {})
