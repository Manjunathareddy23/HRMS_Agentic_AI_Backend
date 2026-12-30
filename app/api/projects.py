from datetime import date, timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import serialize, tickets
from ..audit import record
from ..db import get_db
from ..errors import conflict, invalid, not_found
from ..models import Milestone, Project, Risk, Suggestion, Task, TaskDependency, Ticket, User
from ..security import require, visible_tickets
from .auth import TASK_STATUSES, TASK_TYPES

router = APIRouter()
read, write = require("projects:read"), require("projects:write")


class ProjectIn(BaseModel):
    name: str | None = Field(default=None, min_length=3, max_length=160)
    description: str | None = None
    owner_id: int | None = None
    status: str | None = Field(default=None, pattern="^(planned|active|on_hold|completed)$")
    start_date: date | None = None
    due_date: date | None = None


class MilestoneIn(BaseModel):
    title: str = Field(min_length=3, max_length=160)
    owner_id: int | None = None
    due_date: date | None = None


class TaskIn(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=200)
    type: str | None = None
    status: str | None = None
    priority: str | None = None
    owner_id: int | None = None
    milestone_id: int | None = None
    parent_id: int | None = None
    ticket_id: int | None = None
    start_date: date | None = None
    due_date: date | None = None
    blocked_reason: str | None = Field(default=None, max_length=300)


class DependencyIn(BaseModel):
    depends_on_id: int


class LinkIn(BaseModel):
    number: str


class RiskIn(BaseModel):
    kind: str | None = Field(default=None, pattern="^(risk|issue)$")
    title: str | None = Field(default=None, min_length=3, max_length=200)
    severity: str | None = Field(default=None, pattern="^(low|medium|high)$")
    status: str | None = Field(default=None, pattern="^(open|mitigated|closed)$")
    owner_id: int | None = None


class SuggestionDecision(BaseModel):
    approve: bool


def _get(db: Session, model, ident: int):
    item = db.get(model, ident)
    if not item:
        raise not_found(model.__name__)
    return item


def _check_dates(start: date | None, due: date | None) -> None:
    if start and due and start > due:
        raise invalid("The start date is after the due date.")


def _progress(tasks: list[Task]) -> int:
    return round(100 * sum(t.status == "done" for t in tasks) / len(tasks)) if tasks else 0


def project_summary(db: Session, p: Project) -> dict:
    tasks = db.scalars(select(Task).where(Task.project_id == p.id)).all()
    open_tickets = db.scalars(select(Ticket.id).where(Ticket.project_id == p.id, Ticket.status.not_in(tickets.DONE))).all()
    return {
        "id": p.id, "name": p.name, "description": p.description, "status": p.status,
        "owner": serialize.user_lite(db.get(User, p.owner_id)) if p.owner_id else None,
        "start_date": serialize.iso(p.start_date), "due_date": serialize.iso(p.due_date), "progress": _progress(tasks),
        "late_count": sum(map(serialize.task_is_late, tasks)), "blocked_count": sum(t.status == "blocked" for t in tasks),
        "open_tickets": len(open_tickets), "task_count": len(tasks),
    }


def _risk(db: Session, r: Risk) -> dict:
    return {"id": r.id, "project_id": r.project_id, "kind": r.kind, "title": r.title, "severity": r.severity,
            "status": r.status, "owner": serialize.user_lite(db.get(User, r.owner_id)) if r.owner_id else None}


def _suggestion(db: Session, s: Suggestion) -> dict:
    decider = db.get(User, s.decided_by_id) if s.decided_by_id else None
    return {"id": s.id, "project_id": s.project_id, "summary": s.summary, "rationale": s.rationale, "changes": s.changes,
            "status": s.status, "created_at": serialize.iso(s.created_at), "decided_by": decider.name if decider else None}


@router.get("/projects")
def list_projects(user: User = Depends(read), db: Session = Depends(get_db)):
    return [project_summary(db, p) for p in db.scalars(select(Project).order_by(Project.name))]


@router.post("/projects", status_code=201)
def create_project(body: ProjectIn, user: User = Depends(write), db: Session = Depends(get_db)):
    if not body.name:
        raise invalid("A project name is required.")
    _check_dates(body.start_date, body.due_date)
    data = body.model_dump(exclude_none=True)
    project = Project(**data)
    db.add(project)
    db.flush()
    record(db, user.email, "create", "project", project.id, project.name)
    db.commit()
    return project_summary(db, project)


@router.patch("/projects/{project_id}")
def update_project(project_id: int, body: ProjectIn, user: User = Depends(write), db: Session = Depends(get_db)):
    project = _get(db, Project, project_id)
    changes = body.model_dump(exclude_unset=True)
    for key, value in changes.items():
        if value is None and key in ("name", "status"):
            continue
        setattr(project, key, "" if key == "description" and value is None else value)
    _check_dates(project.start_date, project.due_date)
    record(db, user.email, "update", "project", project.id, str({k: str(v) for k, v in changes.items()}))
    db.commit()
    return project_summary(db, project)


@router.get("/projects/{project_id}")
def get_project(project_id: int, user: User = Depends(read), db: Session = Depends(get_db)):
    project = _get(db, Project, project_id)
    tasks = db.scalars(select(Task).where(Task.project_id == project.id).order_by(Task.parent_id.is_not(None), Task.id)).all()
    ordered = []
    for parent in [t for t in tasks if not t.parent_id]:
        ordered += [parent, *[t for t in tasks if t.parent_id == parent.id]]
    linked = db.scalars(select(Ticket).where(
        visible_tickets(user), (Ticket.project_id == project.id) | Ticket.id.in_([t.ticket_id for t in tasks if t.ticket_id])
    )).unique()
    milestones = db.scalars(select(Milestone).where(Milestone.project_id == project.id).order_by(Milestone.due_date))
    return project_summary(db, project) | {
        "milestones": [{
            "id": m.id, "project_id": m.project_id, "title": m.title, "due_date": serialize.iso(m.due_date),
            "owner": serialize.user_lite(db.get(User, m.owner_id)) if m.owner_id else None,
            "progress": _progress([t for t in tasks if t.milestone_id == m.id]),
            "is_late": bool(m.due_date and m.due_date < date.today()
                            and _progress([t for t in tasks if t.milestone_id == m.id]) < 100),
        } for m in milestones],
        "tasks": [serialize.task(db, t) for t in ordered],
        "tickets": [serialize.ticket_summary(t) for t in linked],
        "risks": [_risk(db, r) for r in db.scalars(select(Risk).where(Risk.project_id == project.id))],
        "suggestions": [_suggestion(db, s) for s in db.scalars(
            select(Suggestion).where(Suggestion.project_id == project.id).order_by(Suggestion.id.desc()).limit(20))],
    }


@router.post("/projects/{project_id}/milestones", status_code=201)
def create_milestone(project_id: int, body: MilestoneIn, user: User = Depends(write), db: Session = Depends(get_db)):
    _get(db, Project, project_id)
    milestone = Milestone(project_id=project_id, **body.model_dump())
    db.add(milestone)
    record(db, user.email, "create_milestone", "project", project_id, body.title)
    db.commit()
    return {"id": milestone.id}


def _apply_task(db: Session, user: User, task: Task, changes: dict) -> None:
    for key, allowed in (("type", TASK_TYPES), ("status", TASK_STATUSES), ("priority", tickets.PRIORITIES)):
        if changes.get(key) and changes[key] not in allowed:
            raise invalid(f"Unknown task {key}.")
    if changes.get("parent_id"):
        parent = _get(db, Task, changes["parent_id"])
        if parent.project_id != task.project_id or parent.parent_id:
            raise invalid("A subtask must belong to a top-level task in the same project.")
    if changes.get("milestone_id") and _get(db, Milestone, changes["milestone_id"]).project_id != task.project_id:
        raise invalid("That milestone belongs to another project.")
    if changes.get("ticket_id") and not db.scalar(select(Ticket.id).where(Ticket.id == changes["ticket_id"], visible_tickets(user))):
        raise not_found("Ticket")
    for key, value in changes.items():
        if value is None and key in ("title", "type", "status", "priority"):
            continue
        setattr(task, key, value)
    _check_dates(task.start_date, task.due_date)
    if task.status == "blocked" and not task.blocked_reason:
        raise invalid("Say why the task is blocked.", "Add a blocked reason.")
    if task.status != "blocked":
        task.blocked_reason = None
    if task.status in ("in_progress", "review", "done") and task.id:
        waiting = db.scalars(select(Task.title).join(TaskDependency, TaskDependency.depends_on_id == Task.id)
                             .where(TaskDependency.task_id == task.id, Task.status != "done")).all()
        if waiting:
            raise conflict(f"Waiting on: {', '.join(waiting)}.", "Finish the dependencies first.")


@router.post("/projects/{project_id}/tasks", status_code=201)
def create_task(project_id: int, body: TaskIn, user: User = Depends(write), db: Session = Depends(get_db)):
    _get(db, Project, project_id)
    if not body.title:
        raise invalid("A task title is required.")
    task = Task(project_id=project_id, title=body.title, type="subtask" if body.parent_id else "action",
                status="todo", priority="medium")
    _apply_task(db, user, task, body.model_dump(exclude_none=True))
    db.add(task)
    db.flush()
    record(db, user.email, "create", "task", task.id, task.title)
    db.commit()
    return serialize.task(db, task)


@router.patch("/tasks/{task_id}")
def update_task(task_id: int, body: TaskIn, user: User = Depends(write), db: Session = Depends(get_db)):
    task = _get(db, Task, task_id)
    changes = body.model_dump(exclude_unset=True)
    _apply_task(db, user, task, changes)
    record(db, user.email, "update", "task", task.id, str({k: str(v) for k, v in changes.items()}))
    db.commit()
    return serialize.task(db, task)


def _depends_transitively(db: Session, start: int, target: int) -> bool:
    seen, stack = set(), [start]
    while stack:
        current = stack.pop()
        if current == target:
            return True
        if current not in seen:
            seen.add(current)
            stack += db.scalars(select(TaskDependency.depends_on_id).where(TaskDependency.task_id == current)).all()
    return False


@router.post("/tasks/{task_id}/dependencies", status_code=201)
def add_dependency(task_id: int, body: DependencyIn, user: User = Depends(write), db: Session = Depends(get_db)):
    task, other = _get(db, Task, task_id), _get(db, Task, body.depends_on_id)
    if task.project_id != other.project_id or _depends_transitively(db, other.id, task.id):
        raise invalid("That dependency would be circular or cross-project.")
    if not db.get(TaskDependency, (task.id, other.id)):
        db.add(TaskDependency(task_id=task.id, depends_on_id=other.id))
        record(db, user.email, "add_dependency", "task", task.id, f"depends on {other.id}")
    db.commit()
    return serialize.task(db, task)


@router.post("/projects/{project_id}/link-ticket")
def link_ticket(project_id: int, body: LinkIn, user: User = Depends(write), db: Session = Depends(get_db)):
    _get(db, Project, project_id)
    ticket = db.scalar(select(Ticket).where(Ticket.number == body.number.strip().upper(), visible_tickets(user)))
    if not ticket:
        raise not_found("Ticket")
    ticket.project_id = project_id
    tickets.add_event(db, ticket, "linked", "Linked to a project", actor=user)
    record(db, user.email, "link_ticket", "project", project_id, ticket.number)
    db.commit()
    return {"ok": True}


@router.post("/projects/{project_id}/risks", status_code=201)
def create_risk(project_id: int, body: RiskIn, user: User = Depends(write), db: Session = Depends(get_db)):
    _get(db, Project, project_id)
    if not body.title or not body.kind:
        raise invalid("Kind and title are required.")
    risk = Risk(project_id=project_id, **body.model_dump(exclude_none=True))
    db.add(risk)
    record(db, user.email, "create_risk", "project", project_id, body.title)
    db.commit()
    return _risk(db, risk)


@router.patch("/risks/{risk_id}")
def update_risk(risk_id: int, body: RiskIn, user: User = Depends(write), db: Session = Depends(get_db)):
    risk = _get(db, Risk, risk_id)
    for key, value in body.model_dump(exclude_none=True).items():
        setattr(risk, key, value)
    record(db, user.email, "update_risk", "project", risk.project_id, f"{risk.title}: {risk.status}")
    db.commit()
    return _risk(db, risk)


def propose_changes(db: Session, project: Project) -> list[tuple[str, str, list[dict]]]:
    """Deterministic project review: (summary, rationale, changes). Nothing is applied here."""
    tasks = db.scalars(select(Task).where(Task.project_id == project.id, Task.status != "done")).all()
    proposals = []
    late = [t for t in tasks if serialize.task_is_late(t) and t.priority in ("low", "medium")]
    if late:
        proposals.append((f"Raise priority of {len(late)} late task(s) to high",
                          "Late work: " + ", ".join(t.title for t in late),
                          [{"task_id": t.id, "priority": "high"} for t in late]))
    for task in tasks:
        waiting = db.scalars(select(Task).join(TaskDependency, TaskDependency.depends_on_id == Task.id)
                             .where(TaskDependency.task_id == task.id, Task.status != "done")).all()
        if waiting and task.status != "blocked" and task.start_date and task.start_date <= date.today():
            reason = "Waiting on " + ", ".join(w.title for w in waiting)
            proposals.append((f"Mark '{task.title}' as blocked", reason,
                              [{"task_id": task.id, "status": "blocked", "blocked_reason": reason[:300]}]))
    unscheduled = [t for t in tasks if not t.due_date]
    if unscheduled:
        due = (date.today() + timedelta(days=14)).isoformat()
        proposals.append((f"Give {len(unscheduled)} task(s) a due date", "Tasks without dates cannot be tracked as late.",
                          [{"task_id": t.id, "due_date": due} for t in unscheduled]))
    return proposals


@router.post("/projects/{project_id}/suggest")
def suggest(project_id: int, user: User = Depends(write), db: Session = Depends(get_db)):
    project = _get(db, Project, project_id)
    existing = set(db.scalars(select(Suggestion.summary).where(Suggestion.project_id == project_id, Suggestion.status == "pending")))
    created = 0
    for summary, rationale, changes in propose_changes(db, project):
        if summary not in existing:
            db.add(Suggestion(project_id=project_id, summary=summary, rationale=rationale, changes=changes))
            created += 1
    record(db, "agent:task_decomposition", "suggest", "project", project_id, f"{created} suggestion(s)")
    db.commit()
    return {"created": created}


@router.post("/suggestions/{suggestion_id}/decide")
def decide_suggestion(suggestion_id: int, body: SuggestionDecision, user: User = Depends(write), db: Session = Depends(get_db)):
    suggestion = _get(db, Suggestion, suggestion_id)
    if suggestion.status != "pending":
        raise conflict("This suggestion was already decided.")
    if body.approve:
        for change in suggestion.changes:
            task = _get(db, Task, change["task_id"])
            updates = {k: date.fromisoformat(v) if k == "due_date" else v for k, v in change.items() if k != "task_id"}
            _apply_task(db, user, task, updates)
    suggestion.status, suggestion.decided_by_id = "approved" if body.approve else "rejected", user.id
    record(db, user.email, f"suggestion_{suggestion.status}", "project", suggestion.project_id, suggestion.summary,
           approved_by=user.email if body.approve else None)
    db.commit()
    return _suggestion(db, suggestion)


@router.get("/reports/portfolio")
def portfolio(user: User = Depends(read), db: Session = Depends(get_db)):
    staff = db.scalars(select(User).where(User.role.in_(["hr_officer", "payroll_officer", "admin"]), User.active).order_by(User.name)).all()
    tasks = db.scalars(select(Task).where(Task.status != "done")).all()
    open_tickets = db.scalars(select(Ticket).where(visible_tickets(user), Ticket.status.not_in(tickets.DONE))).unique().all()
    workload = []
    for person in staff:
        mine = [t for t in tasks if t.owner_id == person.id]
        theirs = [t for t in open_tickets if t.assignee_id == person.id]
        workload.append({"user": serialize.user_lite(person), "open_tasks": len(mine), "open_tickets": len(theirs),
                         "late": sum(map(serialize.task_is_late, mine)) + sum(map(tickets.is_overdue, theirs))})
    return {
        "projects": [project_summary(db, p) for p in db.scalars(select(Project).order_by(Project.name))],
        "workload": workload,
        "risks": [_risk(db, r) for r in db.scalars(select(Risk).where(Risk.status == "open").order_by(Risk.severity))],
    }
