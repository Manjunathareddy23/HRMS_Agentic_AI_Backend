"""In-app notifications, with optional email delivery when SMTP is configured."""

import logging
import smtplib
import threading
from email.message import EmailMessage

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import Notification, Ticket, User
from .security import DEPARTMENT_SCOPE

log = logging.getLogger("hiredesk.notify")

_email_pool = threading.Thread  # replaced below


def hr_team_for(db: Session, ticket: Ticket) -> list[User]:
    roles = [r for r, depts in DEPARTMENT_SCOPE.items() if set(depts) & set(ticket.departments)]
    return list(db.scalars(select(User).where(User.role.in_(roles), User.active)))


def notify(db: Session, user_ids, ticket: Ticket | None, kind: str, message: str, skip: int | None = None) -> None:
    for user_id in {u for u in user_ids if u and u != skip}:
        db.add(Notification(user_id=user_id, ticket_id=ticket.id if ticket else None, type=kind, message=message[:400]))
        if get_settings().smtp_host:
            db.info.setdefault("emails", []).append((user_id, message))


def notify_parties(db: Session, ticket: Ticket, kind: str, message: str, skip: int | None = None) -> None:
    """Requester, assignee and the owning HR team (officers only, never the subject of a complaint)."""
    recipients = [ticket.requester_id, ticket.assignee_id]
    if not ticket.assignee_id:
        recipients += [u.id for u in hr_team_for(db, ticket)]
    if ticket.subject_employee_id != ticket.requester_id:
        recipients = [r for r in recipients if r != ticket.subject_employee_id]
    notify(db, recipients, ticket, kind, f"{ticket.number}: {message}", skip)


def _send_emails_background(queued: list[tuple[int, str]], bind) -> None:
    """Send emails in a background thread so the HTTP response is not blocked."""
    settings = get_settings()
    try:
        smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15)
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        with smtp:
            from sqlalchemy.orm import Session as Ses
            with Ses(bind) as lookup:
                for user_id, message in queued:
                    try:
                        user = lookup.get(User, user_id)
                        if not user:
                            continue
                        mail = EmailMessage()
                        mail["From"] = settings.smtp_from
                        mail["To"] = user.email
                        mail["Subject"] = "HireDesk update"
                        mail.set_content(message)
                        smtp.send_message(mail)
                    except (OSError, smtplib.SMTPException):
                        log.exception("Failed to send email to user %d", user_id)
    except (OSError, smtplib.SMTPException):
        log.exception("Email delivery failed; in-app notifications were still recorded")


@event.listens_for(Session, "after_commit")
def _send_emails(session: Session) -> None:
    queued = session.info.pop("emails", [])
    if not queued:
        return
    bind = session.get_bind()
    thread = threading.Thread(target=_send_emails_background, args=(queued, bind), daemon=True, name="email-send")
    thread.start()


def unread_count(db: Session, user_id: int) -> int:
    return db.scalar(select(func.count(Notification.id)).where(
        Notification.user_id == user_id, Notification.read.is_(False))) or 0
