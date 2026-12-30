"""Applies a person's approval decision, then resumes or closes the paused case."""

import logging

from sqlalchemy import update
from sqlalchemy.orm import Session

from .. import tickets
from ..audit import record
from ..errors import conflict, forbidden, invalid
from ..models import AgentRun, Approval, Ticket, User, utcnow
from ..notifications import notify_parties
from ..subagents.approval_gatekeeper import can_decide
from ..tickets import add_event, label
from .case_flow import run_case

log = logging.getLogger("hiredesk.approvals")


def decide_approval(db: Session, user: User, approval: Approval, decision: str, comment: str) -> Approval:
    ticket = db.get(Ticket, approval.ticket_id)
    if approval.status != "pending":
        raise conflict("This approval has already been decided.")
    if not can_decide(user, approval, ticket):
        raise forbidden("You can't decide this approval (not the assigned approver, or conflict of interest).")
    if decision != "approve" and len(comment.strip()) < 3:
        raise invalid("A comment is required to reject or send back.")
    outcome = {"approve": "approved", "reject": "rejected", "send_back": "sent_back"}[decision]
    claimed = db.execute(update(Approval).where(Approval.id == approval.id, Approval.status == "pending").values(status=outcome))
    if not claimed.rowcount:
        raise conflict("This approval has already been decided.")
    approval.status = outcome
    approval.decided_by_id, approval.comment, approval.decided_at = user.id, comment.strip() or None, utcnow()
    record(db, user.email, f"approval_{approval.status}", "approval", approval.id,
           f"{ticket.number} {approval.action_type}: {comment}", approved_by=user.email if decision == "approve" else None)
    add_event(db, ticket, f"approval {label(approval.status)}", comment, actor=user)
    notify_parties(db, ticket, "approval", f"approval {label(approval.status)} by {user.name}", skip=user.id)
    db.commit()

    run = db.get(AgentRun, approval.run_id) if approval.run_id else None
    if decision == "approve" and run:
        try:
            run_case(db, ticket, user, existing=run)
        except Exception:
            log.exception("Case resumption failed after approval %s; the approval is recorded and a retry is safe", approval.id)
            if run.status == "running":
                run.status, run.terminal_reason, run.ended_at = "failed", "resume_error", utcnow()
                db.commit()
    else:
        if decision == "reject":
            ticket.resolution = f"Not approved: {approval.comment}"
            tickets.set_status(db, ticket, "rejected", actor=user, reason=approval.comment or "")
        elif decision == "send_back":
            tickets.set_status(db, ticket, "waiting_on_employee", actor=user, reason=approval.comment or "")
        if run:
            run.status, run.ended_at = "completed", utcnow()
            run.terminal_reason = "rejection" if decision == "reject" else "handover"
            run.checkpoint = {**run.checkpoint, "next": "done"}
        db.commit()
    return approval
