"""Autonomous Resolution Agent: low-risk routine requests, verified before closing.

Tool selection is AI-driven: the agent receives tool descriptions and chooses the right one
based on the request context. guard.py still enforces all safety checks after selection.
"""

from ..agents.registry import title_of
from ..agents.runtime import Run
from ..models import AgentRun
from ..skills import SKILLS
from ..tickets import set_status
from ..tools import ToolContext, ToolError, invoke
from ..tools.selector import select_tool
from .audit_override import verify_result
from .resolution_engine import explain_resolution, format_resolution


def resolve_routine(run: Run, action: str) -> AgentRun:
    db, ticket = run.db, run.ticket
    skill = SKILLS["employment-letter" if action == "letter" else "password-reset"]

    def resolve(_message):
        context = f"Ticket: {ticket.title}. {ticket.description}. Action requested: {action}."
        choice = select_tool(run, "autonomous_resolution", context, skill.tools,
                             extra_context={"action": action})
        tool = choice.tool_name
        args = choice.arguments
        run.check()
        output = invoke(ToolContext(db, ticket, run.dry), skill.tools, tool, args, "once")
        run.step("autonomous_resolution", tool,
                 f"AI selected '{tool}': {choice.reasoning}. Low-risk routine request within strict limits.",
                 tool=tool, output=output, status="planned" if run.dry else "ok")
        confirmed = run.dry or bool(output.get("letter") or output.get("status") == "sent")
        run.delegate("autonomous_resolution", "audit_override", "verify_result",
                     {"tool": tool, "confirmed": confirmed}, verify_result(run), skill)
        if not confirmed:
            raise ToolError("The action could not be confirmed.")
        return output

    output = run.delegate(run.lead, "autonomous_resolution", "resolve_routine", {"action": action}, resolve, skill)
    if not run.dry:
        summary = explain_resolution(run, action, output)
        agent_name = title_of("autonomous_resolution")
        ticket.resolution = format_resolution(
            action, summary,
            approved_by=f"{agent_name} (Routine Request Handler)",
            decision="COMPLETED",
            employee_name=ticket.requester.name,
            ticket_number=ticket.number,
        )
        ticket.resolved_by_agent = True
        set_status(db, ticket, "resolved", agent=agent_name, reason=summary["outcome"])
    return run.finish("completed", "completion")
