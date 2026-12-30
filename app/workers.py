"""Background execution. With REDIS_URL set, Celery runs the work in separate urgent/standard/batch queues;
otherwise agents run in a background thread and an in-process thread drives the scheduler.

    celery -A app.workers.celery_app worker -Q urgent,standard
    celery -A app.workers.celery_app worker -Q batch --concurrency 1
    celery -A app.workers.celery_app beat
"""

import logging
import threading

from celery import Celery
from sqlalchemy.orm import Session

from . import alerts, scheduler
from .audit import record
from .config import get_settings
from .db import SessionLocal
from .models import Ticket, User

log = logging.getLogger("hiredesk.workers")
settings = get_settings()

celery_app = Celery("hiredesk", broker=settings.redis_url or "memory://", backend=settings.redis_url or "cache+memory://")
celery_app.conf.update(
    task_acks_late=True, task_reject_on_worker_lost=True, worker_prefetch_multiplier=1, task_default_queue="standard",
    beat_schedule={"scheduler-tick": {"task": "app.workers.tick", "schedule": settings.scheduler_interval_seconds}},
)

@celery_app.task(name="app.workers.run_case", bind=True, autoretry_for=(ConnectionError, TimeoutError),
                 retry_backoff=True, max_retries=3)
def run_case_task(self, ticket_id: int, user_id: int) -> None:
    from .orchestrators.case_flow import run_case

    with SessionLocal() as db:
        ticket = db.get(Ticket, ticket_id)
        if not ticket or ticket.status not in ("new", "triaged"):
            return
        try:
            run_case(db, ticket, db.get(User, user_id))
        except Exception:
            if self.request.retries >= self.max_retries:
                log.error("Case %s permanently failed after %d retries; alerting admins", ticket_id, self.max_retries)
                alerts.raise_alert(db, "dead_letter", "critical",
                                   f"Ticket {ticket.number} failed all {self.max_retries} processing retries. Manual intervention required.")
                record(db, "system", "dead_letter", "ticket", ticket_id,
                       f"Agent processing failed after {self.max_retries} retries")
                db.commit()
            raise


@celery_app.task(name="app.workers.tick")
def tick_task() -> None:
    with SessionLocal() as db:
        scheduler.tick(db)


def _run_background(ticket_id: int, user_id: int) -> None:
    """Run case in a background thread so the HTTP response isn't blocked."""
    from .orchestrators.case_flow import run_case

    try:
        with SessionLocal() as db:
            ticket = db.get(Ticket, ticket_id)
            if not ticket or ticket.status not in ("new", "triaged"):
                return
            run_case(db, ticket, db.get(User, user_id))
    except Exception:
        log.exception("Background agent run failed for ticket %d", ticket_id)
        try:
            with SessionLocal() as db:
                ticket = db.get(Ticket, ticket_id)
                if ticket:
                    alerts.raise_alert(db, "inline_failure", "warning",
                                       f"Background processing of {ticket.number} failed. An officer should review it.")
                    db.commit()
        except Exception:
            log.exception("Failed to record failure alert for ticket %d", ticket_id)


def dispatch(db: Session, ticket: Ticket, user: User) -> None:
    from .orchestrators.case_flow import run_case

    if settings.async_agents and settings.redis_url:
        try:
            run_case_task.apply_async(args=(ticket.id, user.id), queue="urgent" if ticket.priority == "urgent" else "standard")
            return
        except Exception:
            log.exception("Queue unavailable; falling back to inline processing")

    if settings.app_env == "dev" or not settings.redis_url:
        run_case(db, ticket, user)
    else:
        thread = threading.Thread(target=_run_background, args=(ticket.id, user.id), daemon=True, name="agent-dispatch")
        thread.start()


def start_local_scheduler(stop: threading.Event) -> threading.Thread:
    def loop():
        while not stop.wait(settings.scheduler_interval_seconds):
            try:
                with SessionLocal() as db:
                    scheduler.tick(db)
            except Exception:
                log.exception("Scheduler tick failed")

    thread = threading.Thread(target=loop, name="hiredesk-scheduler", daemon=True)
    thread.start()
    return thread


def shutdown() -> None:
    pass
