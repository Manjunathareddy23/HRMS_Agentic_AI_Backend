"""Seed data. `python -m app.seed` creates demo people, policies, tickets and projects (safe to re-run)."""

import re
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import tickets
from .agents import registry
from .db import SessionLocal, init_db
from .models import Milestone, Policy, Project, Risk, Task, TaskDependency, Ticket, User, utcnow
from .orchestrators.case_flow import run_case
from .security import hash_password

POLICY_DIR = Path(__file__).resolve().parent / "policies" / "documents"

# email, name, role, department, team, country, manager email
PEOPLE = [
    ("22g21a0593@audisankara.ac.in", "Manju Admin", "admin", "HR Operations", "HR Core", "India", None),
]


def seed_base(db: Session) -> None:
    by_email = {u.email: u for u in db.scalars(select(User))}
    for email, name, role, department, team, country, manager in PEOPLE:
        if email not in by_email:
            user = User(email=email, name=name, role=role, department=department, team=team, country=country,
                        manager_id=by_email[manager].id if manager else None)
            db.add(user)
            db.flush()
            by_email[email] = user
    existing = set(db.scalars(select(Policy.key)))
    for path in sorted(POLICY_DIR.glob("*.md")):
        header, body = re.match(r"---\n(.*?)\n---\n(.*)", path.read_text(encoding="utf-8").replace("\r\n", "\n"), re.S).groups()
        meta = dict(line.split(": ", 1) for line in header.splitlines())
        if meta["key"] not in existing:
            admin_user = by_email.get("22g21a0593@audisankara.ac.in") or next(
                (u for u in by_email.values() if u.role == "admin"), None)
            db.add(Policy(**meta, content=body.strip(), version=1, status="approved",
                          approved_by_id=admin_user.id if admin_user else None))

    # Make sure the admin account always exists and can sign in (works in dev and real auth modes).
    admin = by_email.get("22g21a0593@audisankara.ac.in")
    if admin:
        admin.role = "admin"
        admin.active = True
        admin.password_hash = hash_password("Manju@12345")
        admin.email_verified = True
        admin.must_change_password = False

    registry.seed_versions(db)
    db.commit()


# requester, hours ago, title, description
DEMO_TICKETS = [
    ("asha", 200, "Annual leave question", "How many days of annual leave do I get each year?"),
    ("marco", 170, "Employment verification letter", "I need an employment verification letter for my landlord."),
    ("asha", 150, "Taxi receipts", "Please reimburse my taxi receipts from the client visit in Pune."),
    ("marco", 100, "Salary short this month", "My salary was short this month and I was charged extra tax."),
    ("asha", 60, "Leave request", "I would like to request 3 days of leave from next Monday."),
    ("marco", 30, "Relocation to Germany", "I am relocating to Germany and need help with visa, payroll and IT equipment."),
    ("asha", 20, "Locked out", "My account is locked and I forgot my password, please reset it urgently."),
    ("marco", 10, "Salary increase", "I would like to request a salary increase based on my new responsibilities."),
    ("asha", 3, "Workplace concern", "I want to raise a complaint about unfair treatment in my team."),
]


def seed_demo(db: Session) -> None:
    if db.scalar(select(Ticket.id).limit(1)):
        return
    people = {u.email.split("@")[0]: u for u in db.scalars(select(User))}
    created = []
    for who, hours_ago, title, description in DEMO_TICKETS:
        ticket, _ = tickets.create_ticket(db, people[who], title, description, "web")
        shift = timedelta(hours=hours_ago)
        ticket.created_at -= shift
        ticket.due_at -= shift
        db.commit()
        run_case(db, ticket, people[who])
        ticket.due_at = ticket.created_at + timedelta(hours=tickets.SLA_HOURS[ticket.priority])
        if ticket.status in tickets.DONE:
            ticket.resolved_at = ticket.created_at + timedelta(hours=2)
        db.commit()
        created.append(ticket)

    today = date.today()
    d = lambda days: today + timedelta(days=days)  # noqa: E731
    relocation = Project(name="Germany Relocation", description="Cross-department support for transfers to Germany.",
                         owner_id=people["priya"].id, status="active", start_date=d(-20), due_date=d(60))
    onboarding = Project(name="Onboarding Revamp", description="Cut new-joiner setup from five days to one.",
                         owner_id=people["tom"].id, status="active", start_date=d(-40), due_date=d(30))
    db.add_all([relocation, onboarding])
    db.flush()
    visa = Milestone(project_id=relocation.id, title="Visa and paperwork", owner_id=people["priya"].id, due_date=d(20))
    setup = Milestone(project_id=relocation.id, title="Payroll and IT ready", owner_id=people["nina"].id, due_date=d(45))
    pilot = Milestone(project_id=onboarding.id, title="Pilot cohort", owner_id=people["tom"].id, due_date=d(-2))
    db.add_all([visa, setup, pilot])
    db.flush()

    def task(project, milestone, title, owner, status, start, due, priority="medium", parent=None, ticket=None, reason=None):
        item = Task(project_id=project.id, milestone_id=milestone.id, title=title, owner_id=people[owner].id if owner else None,
                    status=status, start_date=d(start), due_date=d(due), priority=priority, parent_id=parent,
                    ticket_id=ticket, blocked_reason=reason, type="subtask" if parent else "action")
        db.add(item)
        db.flush()
        return item

    case = created[5].id
    application = task(relocation, visa, "Submit visa application", "priya", "in_progress", -10, 10, "high", ticket=case)
    task(relocation, visa, "Collect passport and degree copies", "tom", "done", -10, -5, parent=application.id)
    payroll = task(relocation, setup, "Register German payroll", "nina", "blocked", -2, 30, "high",
                   reason="Waiting for the visa approval number")
    db.add(TaskDependency(task_id=payroll.id, depends_on_id=application.id))
    task(relocation, setup, "Order laptop for Berlin office", "tom", "todo", 15, 35)
    task(onboarding, pilot, "Map current joiner journey", "tom", "done", -40, -25)
    task(onboarding, pilot, "Automate account provisioning", "priya", "in_progress", -25, -3, "low")
    task(onboarding, pilot, "Run pilot with 5 joiners", None, "todo", -1, 10)
    db.add_all([
        Risk(project_id=relocation.id, kind="risk", title="Visa processing may exceed 12 weeks", severity="high", owner_id=people["priya"].id),
        Risk(project_id=onboarding.id, kind="issue", title="HRIS export is missing cost centres", severity="medium", owner_id=people["tom"].id),
    ])
    db.commit()


def main() -> None:
    init_db()
    with SessionLocal() as db:
        seed_base(db)
        seed_demo(db)
    print("Seeded demo data.")


if __name__ == "__main__":
    main()
