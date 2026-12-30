"""The eight filtered views, the dashboard, saved views and exports. Every query starts from visibility rules."""

import csv
import io
from collections import Counter
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import serialize, tickets
from ..db import get_db
from ..errors import conflict, forbidden, invalid, not_found
from ..models import AgentRun, AgentStep, Approval, Milestone, Project, SavedView, Task, Ticket, User, utcnow
from ..security import can, current_user, visible_tickets, visible_user_ids
from .projects import project_summary

router = APIRouter()
LIMIT = 500
TABS = ("employee", "project", "assignee", "task", "date", "status", "agents", "search")


def _tickets(db: Session, user: User, *where) -> list[Ticket]:
    query = select(Ticket).where(visible_tickets(user), *where).order_by(Ticket.updated_at.desc()).limit(LIMIT)
    return list(db.scalars(query).unique())


def _list(items: list[Ticket]) -> dict:
    return {"items": [serialize.ticket_summary(t) for t in items], "total": len(items)}


def _int(params: dict, key: str) -> int | None:
    value = params.get(key)
    if not value:
        return None
    if not value.isdigit():
        raise invalid(f"'{key}' must be a number.")
    return int(value)


def employee_view(db: Session, user: User, p: dict) -> dict:
    query = select(User).where(User.id.in_(visible_user_ids(user))).order_by(User.name)
    if q := p.get("q", "").strip():
        query = query.where(or_(User.name.ilike(f"%{q}%"), User.id == int(q)) if q.isdigit() else User.name.ilike(f"%{q}%"))
    for key, column in (("department", User.department), ("country", User.country)):
        if p.get(key):
            query = query.where(column == p[key])
    if manager := _int(p, "manager_id"):
        query = query.where(User.manager_id == manager)
    people = db.scalars(query).all()
    visible = _tickets(db, user)
    rows = []
    for person in people:
        mine = [t for t in visible if person.id in (t.requester_id, t.subject_employee_id)]
        manager = db.get(User, person.manager_id) if person.manager_id else None
        rows.append({"id": person.id, "name": person.name, "email": person.email, "department": person.department,
                     "manager_name": manager.name if manager else None, "country": person.country,
                     "open": sum(t.status not in tickets.DONE for t in mine),
                     "past": sum(t.status in tickets.DONE for t in mine)})
    return {"employees": rows, "total": len(rows)}


def project_view(db: Session, user: User, p: dict) -> dict:
    if not can(user, "projects:read"):
        raise forbidden()
    query = select(Project).order_by(Project.name)
    if pid := _int(p, "project_id"):
        query = query.where(Project.id == pid)
    if p.get("status"):
        query = query.where(Project.status == p["status"])
    milestone, owner = _int(p, "milestone_id"), _int(p, "owner_id")
    if milestone:
        query = query.where(Project.id.in_(select(Milestone.project_id).where(Milestone.id == milestone)))
    if owner:
        query = query.where(or_(Project.owner_id == owner, Project.id.in_(select(Task.project_id).where(Task.owner_id == owner))))
    items = []
    for project in db.scalars(query):
        tasks = db.scalars(select(Task).where(Task.project_id == project.id)).all()
        linked = _tickets(db, user, or_(Ticket.project_id == project.id, Ticket.id.in_([t.ticket_id for t in tasks if t.ticket_id])))
        if milestone:
            tasks = [t for t in tasks if t.milestone_id == milestone]
        items.append(project_summary(db, project) | {
            "tickets": [serialize.ticket_summary(t) for t in linked], "tasks": [serialize.task(db, t) for t in tasks]})
    return {"items": items, "total": len(items)}


def assignee_view(db: Session, user: User, p: dict) -> dict:
    if not can(user, "tickets:manage"):
        raise forbidden()
    staff = db.scalars(select(User).where(User.role.in_(["hr_officer", "payroll_officer", "admin"]), User.active).order_by(User.name)).all()
    if uid := _int(p, "user_id"):
        staff = [u for u in staff if u.id == uid]
    if team := p.get("team"):
        staff = [u for u in staff if u.team == team]
    everything = _tickets(db, user, Ticket.status.not_in(tickets.DONE))
    selected = everything
    if p.get("unassigned") == "true":
        selected = [t for t in selected if t.assignee_id is None]
    elif p.get("user_id") or p.get("team"):
        selected = [t for t in selected if t.assignee_id in {u.id for u in staff}]
    waiting = ("waiting_on_employee", "pending_approval")
    workload = []
    for person in staff:
        mine = [t for t in everything if t.assignee_id == person.id]
        workload.append({"user": serialize.user_lite(person), "open": len(mine), "overdue": sum(map(tickets.is_overdue, mine)),
                         "waiting": sum(t.status in waiting for t in mine), "urgent": sum(t.priority == "urgent" for t in mine)})
    return {
        "open": [serialize.ticket_summary(t) for t in selected],
        "overdue": [serialize.ticket_summary(t) for t in selected if tickets.is_overdue(t)],
        "waiting": [serialize.ticket_summary(t) for t in selected if t.status in waiting],
        "workload": workload, "total": len(selected),
    }


def visible_tasks(db: Session, user: User, *where) -> list[Task]:
    query = select(Task).where(*where).order_by(Task.due_date.asc(), Task.id)
    mine = select(Ticket.id).where(visible_tickets(user))
    if can(user, "projects:read"):
        query = query.where(or_(Task.ticket_id.is_(None), Task.ticket_id.in_(mine)))
    else:
        query = query.where(Task.ticket_id.in_(mine))
    return list(db.scalars(query.limit(LIMIT)))


def task_view(db: Session, user: User, p: dict) -> dict:
    where = [column == p[key] for key, column in (("type", Task.type), ("status", Task.status), ("priority", Task.priority)) if p.get(key)]
    if owner := _int(p, "owner_id"):
        where.append(Task.owner_id == owner)
    if p.get("blocked") == "true":
        where.append(Task.status == "blocked")
    items = visible_tasks(db, user, *where)
    return {"items": [serialize.task(db, t) for t in items], "total": len(items)}


def date_range(p: dict, today: date) -> tuple[date | None, date | None, str | None]:
    """Returns (from, to, problem). A problem means: show nothing and explain why."""
    kind = p.get("range", "")
    if not kind:
        return None, None, None
    if kind == "today":
        return today, today, None
    if kind in ("7d", "30d"):
        return today - timedelta(days=int(kind[:-1]) - 1), today, None
    if kind == "next7d":
        return today, today + timedelta(days=7), None
    if kind == "month":
        return today.replace(day=1), today, None
    if kind == "quarter":
        return date(today.year, 3 * ((today.month - 1) // 3) + 1, 1), today, None
    if kind != "custom":
        return None, None, "Unknown date range. Choose one from the list."
    try:
        start, end = date.fromisoformat(p.get("from", "")), date.fromisoformat(p.get("to", ""))
    except ValueError:
        return None, None, "Choose both a valid start date and end date."
    if start > end:
        return None, None, "The start date is after the end date."
    return start, end, None


def date_view(db: Session, user: User, p: dict) -> dict:
    field = p.get("field", "created")
    columns = {"created": Ticket.created_at, "due": Ticket.due_at, "updated": Ticket.updated_at, "closed": Ticket.closed_at}
    if field not in columns:
        raise invalid("Unknown date field.")
    start, end, problem = date_range(p, utcnow().date())
    if problem:
        return _list([]) | {"from": None, "to": None, "message": problem}
    where = [columns[field].is_not(None)]
    if start:
        where += [columns[field] >= datetime.combine(start, datetime.min.time()),
                  columns[field] < datetime.combine(end + timedelta(days=1), datetime.min.time())]
    result = _list(_tickets(db, user, *where))
    message = None if result["total"] else f"No tickets have a {field} date in this range."
    return result | {"from": serialize.iso(start), "to": serialize.iso(end), "message": message}


def status_view(db: Session, user: User, p: dict) -> dict:
    where = [column == p[key] for key, column in (("category", Ticket.category), ("priority", Ticket.priority),
                                                   ("status", Ticket.status)) if p.get(key)]
    if p.get("queue") == "approval":
        where.append(Ticket.id.in_(select(Approval.ticket_id).where(Approval.status == "pending")))
    items = _tickets(db, user, *where)
    if p.get("overdue") == "true":
        items = [t for t in items if tickets.is_overdue(t)]
    if near := _int(p, "near_sla"):
        def time_left(t):
            total = (t.due_at - t.created_at).total_seconds() or 1
            return (t.due_at - utcnow()).total_seconds() / total

        items = [t for t in items if t.status not in tickets.DONE and t.due_at and 0 <= time_left(t) < near / 100]
    approvals = []
    if p.get("queue") == "approval":
        ids = [t.id for t in items]
        approvals = [serialize.approval(db, a, user) for a in
                     db.scalars(select(Approval).where(Approval.status == "pending", Approval.ticket_id.in_(ids)))]
    return _list(items) | {"counts": dict(Counter(t.status for t in items)), "approvals": approvals}


def agent_view(db: Session, user: User, p: dict) -> dict:
    if not can(user, "agents:read"):
        raise forbidden()
    query = select(AgentRun).order_by(AgentRun.started_at.desc()).limit(200)
    if not can(user, "tickets:read:all"):
        query = query.where(or_(AgentRun.ticket_id.in_(select(Ticket.id).where(visible_tickets(user))), AgentRun.acting_user_id == user.id))
    if agent := p.get("agent"):
        query = query.where(AgentRun.id.in_(select(AgentStep.run_id).where(AgentStep.agent == agent)))
    for key, column in (("working_mode", AgentRun.working_mode), ("mode", AgentRun.mode), ("outcome", AgentRun.status)):
        if p.get(key):
            query = query.where(column == p[key])
    runs = [serialize.run_summary(db, r) for r in db.scalars(query)]
    return {"items": runs, "total": len(runs)}


def search_view(db: Session, user: User, p: dict) -> dict:
    where = []
    if q := p.get("q", "").strip()[:100]:
        like = f"%{q}%"
        people = select(User.id).where(User.name.ilike(like))
        where.append(or_(Ticket.number.ilike(like), Ticket.title.ilike(like), Ticket.description.ilike(like),
                         Ticket.requester_id.in_(people), Ticket.subject_employee_id.in_(people)))
    items = _tickets(db, user, *where)
    sort, reverse = p.get("sort", "updated_at"), p.get("order", "desc") != "asc"
    keys = {
        "updated_at": lambda t: t.updated_at, "created_at": lambda t: t.created_at,
        "due_at": lambda t: t.due_at or datetime.max, "number": lambda t: t.id,
        "priority": lambda t: tickets.PRIORITIES.index(t.priority), "status": lambda t: tickets.STATUSES.index(t.status),
        "title": lambda t: t.title.lower(),
    }
    items.sort(key=keys.get(sort, keys["updated_at"]), reverse=reverse)
    return _list(items)


VIEWS = {"employee": employee_view, "project": project_view, "assignee": assignee_view, "task": task_view,
         "date": date_view, "status": status_view, "agents": agent_view, "search": search_view}


@router.get("/views/employee/{employee_id}/tickets")
def employee_tickets(employee_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    person = db.scalar(select(User).where(User.id == employee_id, User.id.in_(visible_user_ids(user))))
    if not person:
        raise not_found("Employee")
    mine = _tickets(db, user, or_(Ticket.requester_id == person.id, Ticket.subject_employee_id == person.id))
    return {"employee": serialize.user_lite(person),
            "open": [serialize.ticket_summary(t) for t in mine if t.status not in tickets.DONE],
            "past": [serialize.ticket_summary(t) for t in mine if t.status in tickets.DONE]}


def _view(db: Session, user: User, tab: str, request: Request) -> dict:
    if tab not in VIEWS:
        raise not_found("View")
    return VIEWS[tab](db, user, dict(request.query_params))


@router.get("/views/{tab}")
def view(tab: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _view(db, user, tab, request)


def _cell(value) -> str:
    text = "" if value is None else str(value)
    # Neutralise spreadsheet formula injection from user-supplied text.
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def _export_rows(tab: str, data: dict) -> list[dict]:
    def flat(row: dict) -> dict:
        out = {}
        for key, value in row.items():
            if key in ("tickets", "tasks"):
                continue
            if isinstance(value, dict):
                value = value.get("name")
            elif isinstance(value, list):
                value = "; ".join(map(str, value))
            out[key] = value
        return out

    key = {"employee": "employees", "assignee": "open"}.get(tab, "items")
    return [flat(r) for r in data.get(key, [])]


@router.get("/views/{tab}/export")
def export(tab: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = _export_rows(tab, _view(db, user, tab, request))
    buffer = io.StringIO()
    if rows:
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows({k: _cell(v) for k, v in r.items()} for r in rows)
    return Response(buffer.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="hiredesk-{tab}.csv"'})


class SavedViewIn(BaseModel):
    tab: str
    name: str = Field(min_length=1, max_length=60)
    filters: dict[str, str] = {}


@router.get("/saved-views")
def saved_views(tab: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(SavedView).where(SavedView.user_id == user.id, SavedView.tab == tab).order_by(SavedView.name))
    return [{"id": v.id, "tab": v.tab, "name": v.name, "filters": v.filters} for v in rows]


@router.post("/saved-views", status_code=201)
def save_view(body: SavedViewIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.tab not in TABS:
        raise invalid("Unknown view.")
    if db.scalar(select(SavedView.id).where(SavedView.user_id == user.id, SavedView.tab == body.tab, SavedView.name == body.name)):
        raise conflict("You already have a saved view with that name.", "Choose another name.")
    view = SavedView(user_id=user.id, **body.model_dump())
    db.add(view)
    db.commit()
    return {"id": view.id, "tab": view.tab, "name": view.name, "filters": view.filters}


@router.delete("/saved-views/{view_id}", status_code=204)
def delete_view(view_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    view = db.get(SavedView, view_id)
    if not view or view.user_id != user.id:
        raise not_found("Saved view")
    db.delete(view)
    db.commit()


SCOPES = {"employee": "Your requests", "manager": "You and your team", "hr_officer": "HR Operations queue",
          "payroll_officer": "Payroll & Finance queue", "admin": "Organisation-wide"}


@router.get("/dashboard")
def dashboard(user: User = Depends(current_user), db: Session = Depends(get_db)):
    every = list(db.scalars(select(Ticket).where(visible_tickets(user))).unique())
    open_ = [t for t in every if t.status not in tickets.DONE]
    week_ago, today = utcnow() - timedelta(days=7), utcnow().date()
    counts = {
        "open": len(open_), "overdue": sum(map(tickets.is_overdue, open_)),
        "urgent": sum(t.priority == "urgent" for t in open_),
        "reopened": sum(t.reopen_count > 0 for t in open_),
        "awaiting_approval": sum(t.status == "pending_approval" for t in open_),
        "escalated": sum(t.escalation_level > 0 for t in open_),
        "nearing_sla": sum(tickets.sla_state(t) == "warning" for t in open_),
        "resolved_7d": sum(bool(t.resolved_at and t.resolved_at > week_ago) for t in every),
    }
    rank = tickets.PRIORITIES.index
    attention = sorted(
        (t for t in open_ if tickets.is_overdue(t) or t.priority in ("high", "urgent") or t.escalation_level
         or t.status in ("pending_approval", "reopened")),
        key=lambda t: (not tickets.is_overdue(t), -rank(t.priority), t.due_at or datetime.max))[:8]
    created = Counter(t.created_at.date() for t in every)
    resolved = Counter(t.resolved_at.date() for t in every if t.resolved_at)
    days = [today - timedelta(days=i) for i in range(13, -1, -1)]
    return {
        "role": user.role, "scope_label": SCOPES.get(user.role, "Your requests"), "counts": counts,
        "attention": [serialize.ticket_summary(t) for t in attention],
        "trend": [{"date": d.isoformat(), "created": created[d], "resolved": resolved[d]} for d in days],
        "by_category": [{"name": k, "value": v} for k, v in Counter(t.category for t in open_).most_common(8)],
        "by_status": [{"name": k, "value": v} for k, v in Counter(t.status for t in every).most_common()],
    }
