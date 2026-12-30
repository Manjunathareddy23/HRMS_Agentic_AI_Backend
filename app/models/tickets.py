"""Tickets, their history, attachments, approvals and notifications."""

from datetime import datetime

from sqlalchemy import JSON, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base
from .base import fk, new_id, pk, utcnow
from .users import User


class Ticket(Base):
    __tablename__ = "tickets"
    id: Mapped[int] = pk()
    # Placeholder until the row has an id; the public number is HD-000123.
    number: Mapped[str] = mapped_column(String(20), unique=True, default=lambda: f"tmp-{new_id()[:12]}")
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(40), default="other", index=True)
    priority: Mapped[str] = mapped_column(String(10), default="medium", index=True)
    status: Mapped[str] = mapped_column(String(30), default="new", index=True)
    channel: Mapped[str] = mapped_column(String(10), default="web")
    departments_key: Mapped[str] = mapped_column(String(200), default="|HR Operations|")
    requester_id: Mapped[int] = fk("users.id", index=True)
    subject_employee_id: Mapped[int | None] = fk("users.id", nullable=True)
    assignee_id: Mapped[int | None] = fk("users.id", nullable=True, index=True)
    project_id: Mapped[int | None] = fk("projects.id", nullable=True)
    due_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    resolved_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]
    resolution: Mapped[str | None] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(String(200))
    language: Mapped[str] = mapped_column(String(8), default="en")
    escalation_level: Mapped[int] = mapped_column(default=0)
    reopen_count: Mapped[int] = mapped_column(default=0)
    automation_halted: Mapped[bool] = mapped_column(default=False)
    contested: Mapped[bool] = mapped_column(default=False)
    sla_warned: Mapped[bool] = mapped_column(default=False)
    sla_breached: Mapped[bool] = mapped_column(default=False)
    resolved_by_agent: Mapped[bool] = mapped_column(default=False)
    # Fields a person chose explicitly; agents never overwrite them.
    locked_fields: Mapped[str] = mapped_column(String(40), default="")

    requester: Mapped[User] = relationship(foreign_keys=[requester_id], lazy="joined")
    assignee: Mapped[User | None] = relationship(foreign_keys=[assignee_id], lazy="joined")
    subject_employee: Mapped[User | None] = relationship(foreign_keys=[subject_employee_id])

    @property
    def departments(self) -> list[str]:
        return [d for d in self.departments_key.split("|") if d]

    @departments.setter
    def departments(self, values: list[str]) -> None:
        self.departments_key = "|" + "|".join(dict.fromkeys(values)) + "|"


class TicketEvent(Base):
    __tablename__ = "ticket_events"
    id: Mapped[int] = pk()
    ticket_id: Mapped[int] = fk("tickets.id", index=True)
    actor_type: Mapped[str] = mapped_column(String(10))
    actor_id: Mapped[int | None]
    actor_name: Mapped[str] = mapped_column(String(120))
    action: Mapped[str] = mapped_column(String(60))
    detail: Mapped[str] = mapped_column(Text, default="")
    internal: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class TicketLink(Base):
    __tablename__ = "ticket_links"
    __table_args__ = (UniqueConstraint("ticket_id", "other_id"),)
    id: Mapped[int] = pk()
    ticket_id: Mapped[int] = fk("tickets.id")
    other_id: Mapped[int] = fk("tickets.id")
    relation: Mapped[str] = mapped_column(String(20))


class Attachment(Base):
    __tablename__ = "attachments"
    id: Mapped[int] = pk()
    ticket_id: Mapped[int] = fk("tickets.id", index=True)
    filename: Mapped[str] = mapped_column(String(200))
    stored_name: Mapped[str] = mapped_column(String(80))
    content_type: Mapped[str] = mapped_column(String(120))
    size: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    uploaded_by_id: Mapped[int] = fk("users.id")
    flagged: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[int] = pk()
    ticket_id: Mapped[int] = fk("tickets.id", index=True)
    action_type: Mapped[str] = mapped_column(String(40))
    summary: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    requested_by: Mapped[str] = mapped_column(String(120))
    approver_id: Mapped[int | None] = fk("users.id", nullable=True)
    backup_approver_id: Mapped[int | None] = fk("users.id", nullable=True)
    decided_by_id: Mapped[int | None] = fk("users.id", nullable=True)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    decided_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]
    escalated: Mapped[bool] = mapped_column(default=False)
    run_id: Mapped[str | None] = mapped_column(String(36))


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = pk()
    user_id: Mapped[int] = fk("users.id", index=True)
    ticket_id: Mapped[int | None] = fk("tickets.id", nullable=True)
    type: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(String(400))
    read: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


Index("ix_events_ticket_time", TicketEvent.ticket_id, TicketEvent.created_at)
