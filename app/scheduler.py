"""Periodic work: SLA warnings and breaches, approval timeouts, trace retention, and cleanup. Safe to run repeatedly."""

import logging
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import alerts, tickets
from .audit import record
from .config import get_settings
from .idempotency import cleanup_stale
from .models import AgentMessage, AgentRun, AgentStep, Approval, Ticket, User, utcnow
from .notifications import notify, notify_parties

log = logging.getLogger("hiredesk.scheduler")


def check_sla(db: Session) -> None:
    open_tickets = db.scalars(select(Ticket).where(Ticket.status.not_in(tickets.DONE))).unique().all()
    for ticket in open_tickets:
        state = tickets.sla_state(ticket)
        if state == "warning" and not ticket.sla_warned:
            ticket.sla_warned = True
            notify_parties(db, ticket, "sla_warning", "is close to its service target")
            tickets.add_event(db, ticket, "sla warning", "75% of the service target has elapsed.")
        elif state == "breached" and not ticket.sla_breached:
            ticket.sla_breached = ticket.sla_warned = True
            notify_parties(db, ticket, "missed_due_date", "has missed its due date")
            tickets.escalate(db, ticket, "Due date missed")


def check_approval_timeouts(db: Session) -> None:
    expired = db.scalars(select(Approval).where(Approval.status == "pending", Approval.expires_at < utcnow())).all()
    for approval in expired:
        ticket = db.get(Ticket, approval.ticket_id)
        approval.expires_at = utcnow() + timedelta(hours=get_settings().approval_timeout_hours)
        if not approval.escalated and approval.backup_approver_id:
            approval.escalated = True
            notify(db, [approval.backup_approver_id], ticket, "approval",
                   f"{ticket.number}: approval timed out and now needs your decision")
            tickets.add_event(db, ticket, "approval escalated", "Primary approver did not respond; sent to backup.")
            record(db, "system", "approval_escalate", "approval", approval.id, "timeout")
        else:
            admins = db.scalars(select(User.id).where(User.role == "admin", User.active)).all()
            notify(db, admins, ticket, "approval", f"{ticket.number}: approval is still waiting after escalation")


def check_stale_runs(db: Session) -> None:
    """Mark runs stuck in 'running' status as failed (e.g. from ungraceful shutdowns)."""
    cutoff = utcnow() - timedelta(minutes=15)
    stale = db.scalars(select(AgentRun).where(
        AgentRun.status == "running", AgentRun.started_at < cutoff)).all()
    for run in stale:
        run.status, run.terminal_reason, run.ended_at = "failed", "stale_timeout", utcnow()
        log.warning("Marked stale run %s as failed (started_at=%s)", run.id, run.started_at)


def apply_retention(db: Session) -> None:
    cutoff = utcnow() - timedelta(days=get_settings().retention_days_traces)
    db.execute(update(AgentStep).where(AgentStep.created_at < cutoff, AgentStep.input.is_not(None))
               .values(input=None, output=None, reasoning=None))
    db.execute(update(AgentMessage).where(AgentMessage.created_at < cutoff, AgentMessage.payload.is_not(None))
               .values(payload=None))


def tick(db: Session) -> None:
    for job in (check_sla, check_approval_timeouts, check_stale_runs, apply_retention, _cleanup_idempotency):
        try:
            job(db)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Scheduled job %s failed", job.__name__)
    alerts.evaluate(db)


def _cleanup_idempotency(db: Session) -> None:
    cleanup_stale(db)
