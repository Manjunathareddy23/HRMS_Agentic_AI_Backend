"""Response shapes consumed by the frontend (frontend/src/lib/types.ts)."""

from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import tickets
from .subagents.approval_gatekeeper import can_decide
from .models import (AgentMessage, AgentRun, AgentStep, Approval, Attachment, Project, Task, TaskDependency, Ticket, TicketEvent, User)
from .security import can, permissions_for


def iso(value: datetime | date | None) -> str | None:
    if value is None:
        return None
    return f"{value.isoformat()}Z" if isinstance(value, datetime) else value.isoformat()


def user_lite(u: User | None) -> dict | None:
    return u and {"id": u.id, "name": u.name, "email": u.email, "role": u.role, "department": u.department,
                  "team": u.team, "country": u.country, "manager_id": u.manager_id}


def user_full(db: Session, u: User) -> dict:
    manager = db.get(User, u.manager_id) if u.manager_id else None
    return user_lite(u) | {"manager_name": manager.name if manager else None, "permissions": sorted(permissions_for(u))}


def ticket_summary(t: Ticket) -> dict:
    return {
        "id": t.id, "number": t.number, "title": t.title, "category": t.category, "priority": t.priority,
        "status": t.status, "channel": t.channel, "departments": t.departments, "requester": user_lite(t.requester),
        "assignee": user_lite(t.assignee), "due_at": iso(t.due_at), "created_at": iso(t.created_at),
        "updated_at": iso(t.updated_at), "closed_at": iso(t.closed_at), "sla_state": tickets.sla_state(t),
        "is_overdue": tickets.is_overdue(t), "escalation_level": t.escalation_level, "reopen_count": t.reopen_count,
        "automation_halted": t.automation_halted, "project_id": t.project_id, "language": t.language,
    }


def approval(db: Session, a: Approval, viewer: User) -> dict:
    ticket = db.get(Ticket, a.ticket_id)
    person = lambda i: db.get(User, i) if i else None  # noqa: E731
    decided = person(a.decided_by_id)
    return {
        "id": a.id, "ticket_id": a.ticket_id, "ticket_number": ticket.number, "ticket_title": ticket.title,
        "action_type": a.action_type, "summary": a.summary, "payload": a.payload, "status": a.status,
        "requested_by": a.requested_by, "approver": user_lite(person(a.approver_id)),
        "backup_approver": user_lite(person(a.backup_approver_id)), "decided_by": decided.name if decided else None,
        "comment": a.comment, "created_at": iso(a.created_at), "expires_at": iso(a.expires_at), "escalated": a.escalated,
        "can_decide": a.status == "pending" and can_decide(viewer, a, ticket),
    }


def task(db: Session, t: Task) -> dict:
    owner = db.get(User, t.owner_id) if t.owner_id else None
    project = db.get(Project, t.project_id) if t.project_id else None
    ticket = db.get(Ticket, t.ticket_id) if t.ticket_id else None
    return {
        "id": t.id, "project_id": t.project_id, "project_name": project.name if project else None,
        "milestone_id": t.milestone_id, "parent_id": t.parent_id, "ticket_id": t.ticket_id,
        "ticket_number": ticket.number if ticket else None, "title": t.title, "type": t.type, "status": t.status,
        "priority": t.priority, "owner": user_lite(owner), "start_date": iso(t.start_date), "due_date": iso(t.due_date),
        "blocked_reason": t.blocked_reason if t.status == "blocked" else None, "is_late": task_is_late(t),
        "depends_on": list(db.scalars(select(TaskDependency.depends_on_id).where(TaskDependency.task_id == t.id))),
    }


def task_is_late(t: Task) -> bool:
    return bool(t.due_date and t.status != "done" and t.due_date < date.today())


def run_summary(db: Session, r: AgentRun) -> dict:
    ticket = db.get(Ticket, r.ticket_id) if r.ticket_id else None
    agents = db.scalars(select(AgentStep.agent).where(AgentStep.run_id == r.id).order_by(AgentStep.seq))
    return {
        "id": r.id, "ticket_id": r.ticket_id, "ticket_number": ticket.number if ticket else None,
        "orchestrator": r.orchestrator, "mode": r.mode, "working_mode": r.working_mode, "status": r.status,
        "terminal_reason": r.terminal_reason, "started_at": iso(r.started_at), "ended_at": iso(r.ended_at),
        "input_tokens": r.input_tokens, "output_tokens": r.output_tokens, "cost_usd": r.cost_usd,
        "latency_ms": r.latency_ms, "agents": list(dict.fromkeys(agents)),
    }


def run_detail(db: Session, r: AgentRun) -> dict:
    steps = db.scalars(select(AgentStep).where(AgentStep.run_id == r.id).order_by(AgentStep.seq))
    fields = ("seq", "agent", "action", "tool", "model", "status", "reasoning", "input", "output", "input_tokens",
              "output_tokens", "cache_read_tokens", "cost_usd", "latency_ms", "error")
    messages = db.scalars(select(AgentMessage).where(AgentMessage.run_id == r.id).order_by(AgentMessage.id))
    message_fields = ("id", "reply_to", "case_id", "sender", "recipient", "kind", "task", "skill", "status", "payload", "error")
    return run_summary(db, r) | {
        "steps": [{f: getattr(s, f) for f in fields} | {"created_at": iso(s.created_at)} for s in steps],
        "messages": [{f: getattr(m, f) for f in message_fields} | {"created_at": iso(m.created_at)} for m in messages],
    }


def event(e: TicketEvent) -> dict:
    return {"id": e.id, "actor_type": e.actor_type, "actor_name": e.actor_name, "action": e.action, "detail": e.detail,
            "internal": e.internal, "created_at": iso(e.created_at)}


def attachment(db: Session, a: Attachment) -> dict:
    return {"id": a.id, "filename": a.filename, "size": a.size, "content_type": a.content_type,
            "uploaded_by": db.get(User, a.uploaded_by_id).name, "created_at": iso(a.created_at), "flagged": a.flagged}


def ticket_detail(db: Session, t: Ticket, viewer: User) -> dict:
    staff = tickets.is_staff_for(viewer, t)
    events = db.scalars(select(TicketEvent).where(TicketEvent.ticket_id == t.id).order_by(TicketEvent.id.desc()))
    approvals = db.scalars(select(Approval).where(Approval.ticket_id == t.id).order_by(Approval.id.desc()))
    runs = db.scalars(select(AgentRun).where(AgentRun.ticket_id == t.id).order_by(AgentRun.started_at.desc())) \
        if can(viewer, "agents:read") else []
    return ticket_summary(t) | {
        "description": t.description, "subject_employee": user_lite(t.subject_employee), "resolution": t.resolution,
        "intent": t.intent, "contested": t.contested,
        "history": [event(e) for e in events if staff or not e.internal],
        "attachments": [attachment(db, a) for a in db.scalars(select(Attachment).where(Attachment.ticket_id == t.id))],
        "approvals": [approval(db, a, viewer) for a in approvals],
        "tasks": [task(db, x) for x in db.scalars(select(Task).where(Task.ticket_id == t.id))],
        "runs": [run_summary(db, r) for r in runs],
        "linked": tickets.linked_tickets(db, viewer, t),
        "allowed_actions": tickets.allowed_actions(db, viewer, t),
    }
