"""Approval Gatekeeper Agent: pauses sensitive actions until an eligible person decides."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import tickets
from ..agents.registry import title_of
from ..agents.runtime import Run
from ..agents.schemas import Triage
from ..config import get_settings
from ..models import AgentRun, Approval, Ticket, User, utcnow
from ..notifications import hr_team_for, notify
from ..security import can
from ..skills import SKILLS
from ..tickets import label
from .audit_override import handover_and_finish
from .resolution_engine import recommend_for_approval


def approvers_for(db: Session, ticket: Ticket, action: str) -> list[User]:
    """Eligible humans in preference order. Never the requester or the subject (conflict of interest)."""
    officers = sorted(hr_team_for(db, ticket), key=lambda u: ticket.departments[0] not in (u.department,))
    admins = list(db.scalars(select(User).where(User.role == "admin", User.active).order_by(User.id)))
    manager = db.get(User, ticket.requester.manager_id) if ticket.requester.manager_id else None
    order = [manager, *officers, *admins] if action == "leave_request" else [*officers, *admins, manager]
    excluded = {ticket.requester_id, ticket.subject_employee_id}
    unique = {u.id: u for u in order if u and u.active and u.id not in excluded and can(u, "approvals:decide")}
    return list(unique.values())


def can_decide(user: User, approval: Approval, ticket: Ticket) -> bool:
    if not can(user, "approvals:decide") or user.id in (ticket.requester_id, ticket.subject_employee_id):
        return False
    allowed = {approval.approver_id}
    if approval.escalated:
        allowed.add(approval.backup_approver_id)
    return user.id in allowed or user.role == "admin"


def request_approval(run: Run, triage: Triage) -> AgentRun:
    db, ticket = run.db, run.ticket
    action = triage.action
    if action == "leave_request":
        days = triage.leave_days
        if not days:
            return handover_and_finish(run, "Leave days not stated.", "Please tell us how many days you need; an officer will help.")
        if days > ticket.requester.leave_balance:
            return handover_and_finish(run, "Insufficient balance.",
                                       f"You have {ticket.requester.leave_balance:g} day(s) left, less than the {days:g} requested.")
        summary = f"{ticket.requester.name} requests {days:g} day(s) of leave. Balance: {ticket.requester.leave_balance:g}."
    else:
        summary = f"{label(action).capitalize()} requested by {ticket.requester.name}: {triage.intent}"

    def gatekeep(msg):
        approvers = approvers_for(db, ticket, msg.action)
        if run.dry or not approvers:
            run.step("approval_gatekeeper", "request_approval", f"Would pause for a human decision: {summary}",
                     status="planned" if run.dry else "failed", tool="create_approval_request")
            return {"approval_id": None, "reply_status": "planned" if run.dry else "failed"}

        rec = recommend_for_approval(run, msg.action, triage.intent,
                                     extra={"leave_days": msg.leave_days} if msg.leave_days else None)
        agent_name = title_of("approval_gatekeeper")
        rec_text = (
            f"\n\n--- AI Agent Assessment ({agent_name}) ---"
            f"\nRecommendation: {rec['recommendation'].upper()}"
            f"\nReasoning: {rec['reasoning']}"
        )
        if rec.get("policy_references"):
            refs = "; ".join(f"{r.get('policy_key', '')} § {r.get('section', '')}" for r in rec["policy_references"])
            rec_text += f"\nPolicy references: {refs}"
        if rec.get("conditions"):
            rec_text += "\nConditions to verify: " + "; ".join(rec["conditions"])
        rec_text += f"\n--- End of Agent Assessment ---"

        approval = Approval(
            ticket_id=ticket.id, action_type=msg.action, summary=summary + rec_text,
            payload={"leave_days": msg.leave_days, "recommendation": rec},
            requested_by=title_of("approval_gatekeeper"), approver_id=approvers[0].id,
            backup_approver_id=approvers[1].id if len(approvers) > 1 else None, run_id=run.row.id,
            expires_at=utcnow() + timedelta(hours=get_settings().approval_timeout_hours),
        )
        db.add(approval)
        db.flush()
        tickets.set_status(db, ticket, "pending_approval", agent=title_of("approval_gatekeeper"))
        notify(db, [approval.approver_id], ticket, "approval",
               f"[{ticket.number}] Action requires your approval. "
               f"{summary} — {agent_name} recommends: {rec['recommendation'].upper()}. "
               f"Reason: {rec['reasoning'][:200]}")
        run.row.working_mode = "assisted"
        run.step("approval_gatekeeper", "request_approval",
                 f"Sensitive action paused until {approvers[0].name} decides. "
                 f"Policy recommendation: {rec['recommendation'].upper()}.",
                 tool="create_approval_request",
                 output={"approval_id": approval.id, "approver": approvers[0].name, "recommendation": rec})
        return {"approval_id": approval.id, "approver": approvers[0].name, "reply_status": "waiting"}

    reply = run.delegate(run.lead, "approval_gatekeeper", "request_approval",
                         {"action": action, "intent": triage.intent, "leave_days": triage.leave_days},
                         gatekeep, SKILLS["approval-request"])
    if reply["approval_id"] is None:
        if run.dry:
            return run.finish("completed", "awaiting_approval")
        return handover_and_finish(run, "No eligible approver.", "A person will arrange the approval.")
    run.checkpoint(next="execute", approval_id=reply["approval_id"], action=action, leave_days=triage.leave_days)
    return run.finish("paused", "awaiting_approval")
