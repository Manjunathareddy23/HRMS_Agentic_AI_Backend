"""Workflow Execution Agent: fixed-order steps for approved actions and onboarding.

Tool selection is AI-driven: the agent receives tool descriptions and chooses the right one
based on the request context. guard.py still enforces all safety checks after selection.
"""

from ..agents.registry import title_of
from ..agents.runtime import Run
from ..models import AgentRun, Approval, User
from ..security import can
from ..skills import SKILLS
from ..tickets import set_status
from ..tools import ToolContext, invoke
from ..tools.selector import select_tool
from .audit_override import handover_and_finish
from .resolution_engine import explain_resolution, format_resolution


def execute_approved(run: Run) -> AgentRun:
    db, ticket, state = run.db, run.ticket, run.row.checkpoint
    approval = db.get(Approval, state["approval_id"])
    if approval.status != "approved":
        return run.finish("paused", "awaiting_approval")
    action, key = state["action"], f"approval-{approval.id}"
    skill = SKILLS[{"leave_request": "leave-update", "termination": "offboarding"}.get(action, "payroll-adjustment")]

    def execute(msg):
        context = (f"Ticket: {ticket.title}. {ticket.description}. "
                   f"Approved action: {msg.action}. Approval ID: {msg.approval_id}.")
        choice = select_tool(run, "workflow_execution", context, skill.tools,
                             extra_context={"action": msg.action, "leave_days": msg.leave_days})
        tool = choice.tool_name
        args = choice.arguments
        if msg.action == "leave_request" and msg.leave_days and "days" not in args:
            args["days"] = msg.leave_days
        run.check()
        output = invoke(ToolContext(db, ticket), skill.tools, tool, args, key)
        run.step("workflow_execution", "execute",
                 f"AI selected '{tool}': {choice.reasoning}. Ran the approved action.",
                 tool=tool, output=output)
        return output

    output = run.delegate(run.lead, "workflow_execution", "execute_approved_action",
                          {"approval_id": approval.id, "action": action, "leave_days": state.get("leave_days")},
                          execute, skill)
    run.checkpoint(next="done")

    if action == "termination":
        set_status(db, ticket, "in_progress", agent=title_of("workflow_execution"))
        return handover_and_finish(run, "Humans complete the offboarding tasks.",
                                   "Approved. Offboarding tasks have been created and HR will complete them.")
    approval_comment = approval.comment if approval.comment else None
    summary = explain_resolution(run, action, output, approval_comment=approval_comment)
    approver_name = "Human Approver"
    if approval.approver_id:
        approver = db.get(User, approval.approver_id)
        if approver:
            approver_name = approver.name
    executor_agent = title_of("workflow_execution")
    ticket.resolution = format_resolution(
        action, summary,
        approved_by=f"{approver_name} (executed by {executor_agent})",
        decision="APPROVED",
        employee_name=ticket.requester.name,
        ticket_number=ticket.number,
        approval_comment=approval_comment,
    )
    set_status(db, ticket, "resolved", agent=executor_agent, reason=summary["outcome"])
    return run.finish("completed", "completion")


def onboard(run: Run) -> AgentRun:
    db, ticket = run.db, run.ticket
    if not (can(ticket.requester, "tickets:manage") or ticket.requester.role == "manager"):
        return handover_and_finish(run, "Requester may not provision accounts.", "HR will confirm the onboarding details.")
    skill = SKILLS["onboarding"]

    def provision(_message):
        ctx, done = ToolContext(db, ticket, run.dry), []
        for system in ("email", "hris", "laptop"):
            run.check()
            output = invoke(ctx, skill.tools, "provision_account", {"system": system}, system)
            run.step("workflow_execution", f"provision_{system}", "Fixed onboarding sequence.", tool="provision_account",
                     output=output, status="planned" if run.dry else "ok")
            done.append(system)
        return {"systems": done} | ({"reply_status": "planned"} if run.dry else {})

    prov_output = run.delegate(run.lead, "workflow_execution", "onboard", {}, provision, skill)
    if not run.dry:
        summary = explain_resolution(run, "onboarding", prov_output)
        agent_name = title_of("workflow_execution")
        ticket.resolution = format_resolution(
            "onboarding", summary,
            approved_by=f"{agent_name} (Automated Onboarding)",
            decision="COMPLETED",
            employee_name=ticket.requester.name,
            ticket_number=ticket.number,
        )
        ticket.resolved_by_agent = True
        set_status(db, ticket, "resolved", agent=agent_name, reason=summary["outcome"])
    return run.finish("completed", "completion")
