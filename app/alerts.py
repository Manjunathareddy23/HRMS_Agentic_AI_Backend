"""Alert rules evaluated after runs and by the scheduler. Each rule raises at most one open alert."""

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import AgentRun, Alert, Ticket, User, utcnow
from .notifications import notify

FAILURE_RATE_THRESHOLD = 0.25
SLA_BREACH_ALERT_THRESHOLD = 0.20


def raise_alert(db: Session, kind: str, severity: str, message: str) -> Alert | None:
    if db.scalar(select(Alert.id).where(Alert.type == kind, Alert.acknowledged.is_(False))):
        return None
    alert = Alert(type=kind, severity=severity, message=message[:400])
    db.add(alert)
    admins = db.scalars(select(User.id).where(User.role == "admin", User.active)).all()
    notify(db, admins, None, "alert", message)
    return alert


def evaluate(db: Session) -> None:
    _check_failure_rate(db)
    _check_cost_spike(db)
    _check_sla_attainment(db)
    db.commit()


def _check_failure_rate(db: Session) -> None:
    recent = db.scalars(select(AgentRun.status).where(AgentRun.mode == "live")
                        .order_by(AgentRun.started_at.desc()).limit(20)).all()
    failed = recent.count("failed")
    if failed and failed / len(recent) >= FAILURE_RATE_THRESHOLD:
        raise_alert(db, "failure_rate", "critical",
                    f"{failed} of the last {len(recent)} agent runs failed. Open the traces to find the faulty step.")


def _check_cost_spike(db: Session) -> None:
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    spent_today = db.scalar(select(func.coalesce(func.sum(AgentRun.cost_usd), 0.0)).where(AgentRun.started_at >= today))
    week = db.scalar(select(func.coalesce(func.sum(AgentRun.cost_usd), 0.0))
                     .where(AgentRun.started_at >= today - timedelta(days=7), AgentRun.started_at < today))
    if spent_today > 1 and spent_today > 2 * (week / 7):
        raise_alert(db, "cost_spike", "warning", f"Model spend today (${spent_today:.2f}) is over twice the 7-day average.")


def _check_sla_attainment(db: Session) -> None:
    """Alert when the SLA breach rate over the past 7 days exceeds the threshold."""
    week_ago = utcnow() - timedelta(days=7)
    resolved = db.scalars(select(Ticket).where(
        Ticket.resolved_at.is_not(None), Ticket.resolved_at >= week_ago)).all()
    if len(resolved) < 10:
        return
    breached = sum(1 for t in resolved if t.due_at and t.resolved_at > t.due_at)
    rate = breached / len(resolved)
    if rate >= SLA_BREACH_ALERT_THRESHOLD:
        raise_alert(db, "sla_breach_rate", "warning",
                    f"SLA breach rate is {rate:.0%} over the past 7 days ({breached} of {len(resolved)} resolved tickets).")
