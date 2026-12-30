"""Ticket lifecycle: the only place ticket state changes."""

import re
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .audit import record
from .errors import conflict, forbidden, invalid, not_found
from .models import AgentRun, Approval, Attachment, Task, Ticket, TicketEvent, TicketLink, User, utcnow
from .notifications import hr_team_for, notify, notify_parties
from .security import DEPARTMENT_SCOPE, can, visible_tickets

CATEGORIES: dict[str, tuple[str, list[str]]] = {
    "leave": ("Leave", ["HR Operations"]),
    "onboarding": ("Onboarding", ["HR Operations"]),
    "policy": ("Policy question", ["HR Operations"]),
    "employee_letter": ("Employment letter", ["HR Operations"]),
    "it_access": ("Accounts & access", ["IT"]),
    "benefits": ("Benefits", ["HR Operations"]),
    "complaint": ("Complaint / grievance", ["HR Operations"]),
    "termination": ("Termination / exit", ["HR Operations", "Payroll"]),
    "relocation": ("Relocation", ["HR Operations", "Payroll", "IT"]),
    "payroll": ("Payroll", ["Payroll"]),
    "tax": ("Tax deductions", ["Payroll"]),
    "reimbursement": ("Reimbursement", ["Finance"]),
    "compensation": ("Compensation", ["Payroll"]),
    "other": ("Other", ["HR Operations"]),
}
PRIORITIES = ["low", "medium", "high", "urgent"]
DEPARTMENTS = ["HR Operations", "Payroll", "Finance", "IT", "Legal"]
SLA_HOURS = {"urgent": 4, "high": 24, "medium": 72, "low": 120}
SLA_WARNING_AT = 0.75

TRANSITIONS: dict[str, set[str]] = {
    "new": {"triaged", "in_progress", "waiting_on_employee", "pending_approval", "escalated", "resolved", "rejected"},
    "triaged": {"in_progress", "waiting_on_employee", "pending_approval", "escalated", "resolved", "rejected"},
    "in_progress": {"waiting_on_employee", "pending_approval", "escalated", "resolved", "rejected"},
    "waiting_on_employee": {"in_progress", "pending_approval", "escalated", "resolved", "rejected"},
    "pending_approval": {"in_progress", "rejected", "waiting_on_employee", "escalated", "resolved"},
    "escalated": {"in_progress", "waiting_on_employee", "pending_approval", "resolved", "rejected"},
    "resolved": {"closed", "reopened"},
    "closed": {"reopened"},
    "rejected": {"reopened", "closed"},
    "reopened": {"triaged", "in_progress", "waiting_on_employee", "pending_approval", "escalated", "resolved", "rejected"},
}
STATUSES = list(TRANSITIONS)
DONE = ("resolved", "closed", "rejected")
# Statuses a person can set directly. Approval and escalation have their own gated paths.
MANUAL_STATUSES = ["in_progress", "waiting_on_employee", "resolved", "closed"]


def label(value: str) -> str:
    return value.replace("_", " ")


def add_event(db: Session, ticket: Ticket, action: str, detail: str = "", actor: User | None = None,
              agent: str | None = None, internal: bool = False) -> None:
    ticket.updated_at = utcnow()
    db.add(TicketEvent(
        ticket_id=ticket.id, action=action, detail=detail[:4000], internal=internal,
        actor_type="agent" if agent else "user" if actor else "system",
        actor_id=None if agent or not actor else actor.id,
        actor_name=agent or (actor.name if actor else "System"),
    ))


def actor_name(actor: User | None, agent: str | None) -> str:
    return f"agent:{agent}" if agent else actor.email if actor else "system"


def pending_approval(db: Session, ticket: Ticket) -> Approval | None:
    return db.scalar(select(Approval).where(Approval.ticket_id == ticket.id, Approval.status == "pending"))


def set_status(db: Session, ticket: Ticket, status: str, actor: User | None = None, agent: str | None = None,
               reason: str = "") -> None:
    old = ticket.status
    if status == old:
        return
    if status not in TRANSITIONS.get(old, set()):
        raise conflict(f"A {label(old)} ticket cannot move to {label(status)}.")
    if status in ("resolved", "closed") and old != "resolved":
        verify_closure(db, ticket)
    ticket.status = status
    now = utcnow()
    if status == "resolved":
        ticket.resolved_at = now
    if status in ("closed", "rejected"):
        ticket.closed_at = now
        ticket.resolved_at = ticket.resolved_at or now
    if status == "reopened":
        ticket.resolved_at = ticket.closed_at = ticket.resolution = None
        ticket.reopen_count += 1
        ticket.resolved_by_agent = False
    add_event(db, ticket, "status changed", f"{label(old)} → {label(status)}. {reason}".strip(), actor, agent)
    record(db, actor_name(actor, agent), "status_change", "ticket", ticket.id, f"{old} -> {status}. {reason}")
    notify_parties(db, ticket, "status_change", f"status is now {label(status)}", skip=actor.id if actor else None)


def verify_closure(db: Session, ticket: Ticket) -> None:
    """Deterministic checks that must pass before a case can be resolved (never skippable)."""
    if pending_approval(db, ticket):
        raise conflict("This case is waiting for an approval.", "Get the approval decided first.")
    open_tasks = db.scalar(select(func.count(Task.id)).where(Task.ticket_id == ticket.id, Task.status != "done"))
    if open_tasks:
        raise conflict(f"{open_tasks} linked task(s) are still open.", "Complete the tasks, then resolve the case.")


def eligible_assignee(ticket: Ticket, user: User) -> bool:
    return (
        user.active and can(user, "tickets:manage")
        and user.id not in (ticket.requester_id, ticket.subject_employee_id)
    )


def dept_managers_for(db: Session, ticket: Ticket) -> list[User]:
    """Managers whose department matches the requester's department."""
    requester = db.get(User, ticket.requester_id)
    if not requester:
        return []
    return list(db.scalars(
        select(User).where(User.role == "manager", User.department == requester.department, User.active)
    ))


def pick_assignee(db: Session, ticket: Ticket, exclude: set[int] = frozenset()) -> User | None:
    """Department manager first, then HR/Payroll officers (shared for everyone), then admin."""
    open_counts = dict(db.execute(
        select(Ticket.assignee_id, func.count(Ticket.id)).where(Ticket.status.not_in(DONE)).group_by(Ticket.assignee_id)
    ).all())
    dept_mgrs = [u for u in dept_managers_for(db, ticket) if eligible_assignee(ticket, u) and u.id not in exclude]
    team = [u for u in hr_team_for(db, ticket) if eligible_assignee(ticket, u) and u.id not in exclude]
    primary = ticket.departments[0]
    preferred_officers = [u for u in team if primary in DEPARTMENT_SCOPE.get(u.role, [])]
    pool = dept_mgrs or preferred_officers or team or [
        u for u in db.scalars(select(User).where(User.role == "admin", User.active))
        if eligible_assignee(ticket, u) and u.id not in exclude
    ]
    return min(pool, key=lambda u: (open_counts.get(u.id, 0), u.id), default=None)


def assign(db: Session, ticket: Ticket, assignee: User, actor: User | None = None, agent: str | None = None) -> None:
    if not eligible_assignee(ticket, assignee):
        raise invalid("That person can't own this case (not HR staff, or has a conflict of interest).", "Choose another officer.")
    if ticket.assignee_id == assignee.id:
        return
    previous = ticket.assignee.name if ticket.assignee else "nobody"
    ticket.assignee_id, ticket.assignee = assignee.id, assignee
    add_event(db, ticket, "assigned" if previous == "nobody" else "reassigned", f"{previous} → {assignee.name}", actor, agent)
    record(db, actor_name(actor, agent), "assign", "ticket", ticket.id, f"{previous} -> {assignee.name}")
    notify(db, [assignee.id], ticket, "assignment", f"{ticket.number} is assigned to you", skip=actor.id if actor else None)


def escalate(db: Session, ticket: Ticket, reason: str, actor: User | None = None, agent: str | None = None) -> None:
    if ticket.status in DONE:
        raise conflict("A finished case cannot be escalated.", "Reopen or contest it instead.")
    ticket.escalation_level += 1
    senior = db.scalars(select(User).where(User.role == "admin", User.active)).all()
    if ticket.status != "escalated" and not pending_approval(db, ticket):
        set_status(db, ticket, "escalated", actor, agent, reason)
    add_event(db, ticket, "escalated", f"Level {ticket.escalation_level}: {reason}", actor, agent)
    record(db, actor_name(actor, agent), "escalate", "ticket", ticket.id, reason)
    notify(db, [u.id for u in senior if u.id != ticket.subject_employee_id], ticket, "escalation",
           f"{ticket.number} escalated: {reason}")


_STOPWORDS = {"the", "is", "my", "i", "and", "to", "of", "for", "a", "an", "in", "on", "it", "this", "that", "with", "be", "are", "was", "have", "has", "had", "do", "does", "did", "will", "would", "can", "could", "should", "may", "might", "need", "please", "want", "help", "get", "got"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[^\W_]{3,}", text.lower()) if w not in _STOPWORDS}


def find_duplicate(db: Session, requester_id: int, title: str, description: str) -> Ticket | None:
    """Same requester, last 14 days, very similar wording: link across chat and web rather than handle twice."""
    mine = _words(f"{title} {description}")
    if len(mine) < 3:
        return None
    recent = db.scalars(select(Ticket).where(
        Ticket.requester_id == requester_id, Ticket.created_at > utcnow() - timedelta(days=14),
        Ticket.status.not_in(("closed", "rejected")),
    ).order_by(Ticket.created_at.desc()).limit(25))
    for other in recent:
        theirs = _words(f"{other.title} {other.description}")
        if theirs and len(mine & theirs) / len(mine | theirs) >= 0.65:
            return other
    return None


def create_ticket(db: Session, requester: User, title: str, description: str, channel: str, category: str | None = None,
                  priority: str | None = None, subject_employee_id: int | None = None, project_id: int | None = None,
                  language: str = "en") -> tuple[Ticket, Ticket | None]:
    if category and category not in CATEGORIES:
        raise invalid("Unknown category.")
    if priority and priority not in PRIORITIES:
        raise invalid("Unknown priority.")
    if subject_employee_id and not db.get(User, subject_employee_id):
        raise invalid("The selected employee does not exist.")
    duplicate = find_duplicate(db, requester.id, title, description)
    now = utcnow()
    ticket = Ticket(
        title=title.strip(), description=description.strip(), channel=channel, requester_id=requester.id,
        category=category or "other", priority=priority or "medium", subject_employee_id=subject_employee_id,
        project_id=project_id, language=language, created_at=now, updated_at=now,
        due_at=now + timedelta(hours=SLA_HOURS[priority or "medium"]),
        locked_fields=",".join(f for f, v in (("category", category), ("priority", priority)) if v),
    )
    ticket.departments = CATEGORIES[ticket.category][1]
    db.add(ticket)
    db.flush()
    ticket.number = f"HD-{ticket.id:06d}"
    ticket.requester = requester
    add_event(db, ticket, "created", f"Submitted via {channel}", requester)
    record(db, requester.email, "create", "ticket", ticket.id, f"{ticket.number} via {channel}")
    notify(db, [requester.id], ticket, "status_change", f"{ticket.number} received")
    dept_mgrs = db.scalars(
        select(User).where(User.role == "manager", User.department == requester.department, User.active)
    ).all()
    if dept_mgrs:
        notify(db, [m.id for m in dept_mgrs], ticket, "new_ticket",
               f"{ticket.number}: New ticket from {requester.name} ({requester.department})")
    if duplicate:
        db.add(TicketLink(ticket_id=ticket.id, other_id=duplicate.id, relation="possible_duplicate"))
        add_event(db, ticket, "linked", f"Looks like a repeat of {duplicate.number}", internal=False)
    return ticket, duplicate


def apply_classification(db: Session, ticket: Ticket, category: str | None, priority: str | None,
                         departments: list[str] | None = None, actor: User | None = None, agent: str | None = None) -> None:
    changes = []
    if category and category != ticket.category:
        changes.append(f"category {ticket.category} → {category}")
        ticket.category = category
        ticket.departments = departments or CATEGORIES[category][1]
    elif departments and departments != ticket.departments:
        changes.append(f"departments {' + '.join(departments)}")
        ticket.departments = departments
    if priority and priority != ticket.priority:
        changes.append(f"priority {ticket.priority} → {priority}")
        ticket.priority = priority
        ticket.due_at = ticket.created_at + timedelta(hours=SLA_HOURS[priority])
        ticket.sla_warned = ticket.sla_breached = False
    if changes:
        add_event(db, ticket, "classified", "; ".join(changes), actor, agent)
        record(db, actor_name(actor, agent), "classify", "ticket", ticket.id, "; ".join(changes))


def sla_state(ticket: Ticket) -> str:
    if not ticket.due_at:
        return "ok"
    if ticket.status in DONE:
        return "met" if (ticket.resolved_at or ticket.closed_at or utcnow()) <= ticket.due_at else "breached"
    now = utcnow()
    if now > ticket.due_at:
        return "breached"
    total = (ticket.due_at - ticket.created_at).total_seconds() or 1
    return "warning" if (now - ticket.created_at).total_seconds() / total >= SLA_WARNING_AT else "ok"


def is_overdue(ticket: Ticket) -> bool:
    return bool(ticket.due_at and ticket.status not in DONE and utcnow() > ticket.due_at)


def get_visible(db: Session, user: User, ticket_id: int) -> Ticket:
    ticket = db.scalar(select(Ticket).where(Ticket.id == ticket_id, visible_tickets(user)))
    if not ticket:
        raise not_found("Ticket")
    return ticket


def is_staff_for(user: User, ticket: Ticket) -> bool:
    """May manage this case: has the permission, owns it by department/assignment, and has no conflict."""
    if not can(user, "tickets:manage") or user.id in (ticket.requester_id, ticket.subject_employee_id):
        return False
    if can(user, "tickets:read:all") or ticket.assignee_id == user.id:
        return True
    if bool(set(DEPARTMENT_SCOPE.get(user.role, [])) & set(ticket.departments)):
        return True
    if user.role == "manager" and ticket.requester and user.department == ticket.requester.department:
        return True
    return False


def allowed_actions(db: Session, user: User, ticket: Ticket) -> list[str]:
    staff, owner = is_staff_for(user, ticket), user.id == ticket.requester_id
    status, actions = ticket.status, []
    if not (staff or owner):
        return ["comment"] if status not in ("closed",) else []
    if status != "closed":
        actions += ["comment", "attach"]
    if status not in DONE:
        actions.append("escalate")
    if status in DONE:
        actions.append("reopen")
    if owner and status in DONE and not ticket.contested:
        actions.append("contest")
    if owner and status == "resolved":
        actions.append("transition:closed")
    if staff:
        actions += ["internal_comment", "update", "assign", "dry_run"]
        blocked = pending_approval(db, ticket) is not None
        for target in MANUAL_STATUSES:
            if target in TRANSITIONS[status] and not (blocked and target in ("resolved", "in_progress", "waiting_on_employee")):
                actions.append(f"transition:{target}")
        if not ticket.automation_halted and status not in DONE:
            actions.append("run_agents")
        if can(user, "automation:halt") and status not in DONE:
            actions += ["resume"] if ticket.automation_halted else ["halt", "takeover"]
    return actions


def require_action(db: Session, user: User, ticket: Ticket, action: str) -> None:
    if action not in allowed_actions(db, user, ticket):
        if user.id == ticket.requester_id and can(user, "tickets:manage"):
            raise forbidden("You can't manage your own case (conflict of interest).")
        raise forbidden(f"You can't {label(action.split(':')[-1])} this ticket in its current state.")


def linked_tickets(db: Session, user: User, ticket: Ticket) -> list[dict]:
    links = db.scalars(select(TicketLink).where((TicketLink.ticket_id == ticket.id) | (TicketLink.other_id == ticket.id))).all()
    ids = {(l.other_id if l.ticket_id == ticket.id else l.ticket_id): l.relation for l in links}
    others = db.scalars(select(Ticket).where(Ticket.id.in_(ids), visible_tickets(user)))
    return [{"id": t.id, "number": t.number, "title": t.title, "relation": ids[t.id]} for t in others]


def attachment_text(db: Session, ticket: Ticket, upload_dir) -> str:
    """Plain-text excerpts of attachments, always treated as untrusted data."""
    parts = []
    for a in db.scalars(select(Attachment).where(Attachment.ticket_id == ticket.id)):
        path = upload_dir / a.stored_name
        if a.content_type.startswith("text/") and path.exists():
            parts.append(path.read_text(errors="ignore")[:2000])
    return "\n".join(parts)


def latest_run(db: Session, ticket: Ticket, status: str) -> AgentRun | None:
    return db.scalar(select(AgentRun).where(
        AgentRun.ticket_id == ticket.id, AgentRun.status == status, AgentRun.mode == "live"
    ).order_by(AgentRun.started_at.desc()).limit(1))
