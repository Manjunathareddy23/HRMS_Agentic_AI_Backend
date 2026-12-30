from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import serialize
from ..agents.registry import AGENTS
from ..audit import record
from ..config import get_settings
from ..db import get_db
from ..errors import forbidden, not_found
from ..llm import gateway
from ..models import Milestone, Project, User
from ..security import can, current_user, issue_token, visible_user_ids
from ..tickets import CATEGORIES, DEPARTMENTS, PRIORITIES, SLA_HOURS, STATUSES

router = APIRouter()
TASK_TYPES = ["action", "subtask", "review", "onboarding", "offboarding"]
TASK_STATUSES = ["todo", "in_progress", "blocked", "review", "done"]


class DevLogin(BaseModel):
    email: str


@router.get("/auth/config")
def auth_config(db: Session = Depends(get_db)):
    mode = get_settings().auth_mode
    users = db.scalars(select(User).where(User.active).order_by(User.id)) if mode == "dev" else []
    return {"mode": mode, "users": [{"email": u.email, "name": u.name, "role": u.role, "department": u.department} for u in users],
            "departments": ["HR Operations", "Payroll", "Finance", "IT", "Legal", "Engineering", "Sales", "Marketing"]}


@router.post("/auth/dev-login")
def dev_login(body: DevLogin, db: Session = Depends(get_db)):
    if get_settings().auth_mode != "dev":
        raise forbidden("Persona sign-in is disabled. Use the sign-in page.")
    user = db.scalar(select(User).where(User.email == body.email.lower(), User.active))
    if not user:
        raise not_found("User")
    record(db, user.email, "sign_in", "auth", user.id, "development persona sign-in")
    db.commit()
    return {"access_token": issue_token(user), "user": serialize.user_full(db, user)}


@router.get("/auth/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return serialize.user_full(db, user)


@router.get("/meta")
def meta(user: User = Depends(current_user), db: Session = Depends(get_db)):
    everyone = db.scalars(select(User).where(User.id.in_(visible_user_ids(user))).order_by(User.name)).all()
    staff = db.scalars(select(User).where(User.role.in_(["hr_officer", "payroll_officer", "admin"]), User.active).order_by(User.name)).all()
    projects = db.scalars(select(Project).order_by(Project.name)).all() if can(user, "projects:read") else []
    milestones = db.scalars(select(Milestone)).all() if can(user, "projects:read") else []
    return {
        "categories": [{"value": k, "label": v[0]} for k, v in CATEGORIES.items()],
        "priorities": PRIORITIES, "statuses": STATUSES, "departments": DEPARTMENTS, "sla_hours": SLA_HOURS,
        "staff": [serialize.user_lite(u) for u in staff], "employees": [serialize.user_lite(u) for u in everyone],
        "projects": [{"id": p.id, "name": p.name} for p in projects],
        "milestones": [{"id": m.id, "project_id": m.project_id, "title": m.title} for m in milestones],
        "task_types": TASK_TYPES, "task_statuses": TASK_STATUSES,
        "teams": sorted({u.team for u in staff if u.team}), "countries": sorted({u.country for u in everyone}),
        "agents": [{"name": a.name, "title": a.title} for a in AGENTS.values()],
    }


@router.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(select(1))
    return {"status": "ok", "mode": "degraded" if gateway.is_degraded() else "normal", "llm": gateway.mode(),
            "db": db.bind.dialect.name, "faults": sorted(gateway.FAULTS)}
