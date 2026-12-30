"""Pre-tool hook. Every call is checked outside the model (scope, halt, approval, arguments), and writes are
idempotent per case so retries and resumes never repeat a side effect."""

from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from ..llm import gateway
from ..models import Approval, WorkflowStep
from ..privacy import mask
from .base import Tool, ToolContext, ToolError
from .registry import TOOLS


def check(ctx: ToolContext, agent_tools: tuple[str, ...], name: str, args: dict) -> tuple[Tool, BaseModel]:
    """Raises before anything can happen."""
    tool = TOOLS.get(name)
    if not tool or name not in agent_tools:
        raise ToolError(f"This agent is not permitted to use '{name}'.")
    if tool.write:
        ctx.db.refresh(ctx.ticket, ["automation_halted"])
        if ctx.ticket.automation_halted:
            raise ToolError("Automation was halted by a person; no action taken.")
    if tool.approval and not ctx.dry_run:
        approved = ctx.db.scalar(select(Approval.id).where(
            Approval.ticket_id == ctx.ticket.id, Approval.action_type == tool.approval, Approval.status == "approved"))
        if not approved:
            raise ToolError("Blocked: no human approval is recorded for this action.")
    try:
        return tool, tool.params.model_validate(args)
    except ValidationError as exc:
        raise ToolError(f"Invalid arguments for {name}: {exc.errors()[0]['msg']}") from exc


def invoke(ctx: ToolContext, agent_tools: tuple[str, ...], name: str, args: dict | None = None, step_key: str = "") -> dict:
    tool, parsed = check(ctx, agent_tools, name, args or {})
    if gateway.is_tool_faulted():
        raise ToolError(f"The system behind '{name}' is not responding. It is safe to retry; nothing was changed.")
    if not tool.write:
        return tool.handler(ctx, parsed)
    if ctx.dry_run:
        return {"planned": True, "tool": name, "arguments": mask(parsed.model_dump())}
    case_key, step_key = f"ticket:{ctx.ticket.id}", f"{name}:{step_key}"
    done = ctx.db.scalar(select(WorkflowStep).where(WorkflowStep.case_key == case_key, WorkflowStep.step_key == step_key))
    if done:
        return done.result | {"replayed": True}
    result = tool.handler(ctx, parsed)
    ctx.db.add(WorkflowStep(case_key=case_key, step_key=step_key, result=result))
    ctx.db.flush()
    return result
