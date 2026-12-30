"""Projects, milestones, tasks, risks and agent suggestions."""

from datetime import date, datetime

from sqlalchemy import JSON, Date, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .base import fk, pk, utcnow


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = pk()
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    owner_id: Mapped[int | None] = fk("users.id", nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="planned")
    start_date: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)


class Milestone(Base):
    __tablename__ = "milestones"
    id: Mapped[int] = pk()
    project_id: Mapped[int] = fk("projects.id", index=True)
    title: Mapped[str] = mapped_column(String(160))
    owner_id: Mapped[int | None] = fk("users.id", nullable=True)
    due_date: Mapped[date | None] = mapped_column(Date)


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = pk()
    project_id: Mapped[int | None] = fk("projects.id", nullable=True, index=True)
    milestone_id: Mapped[int | None] = fk("milestones.id", nullable=True)
    parent_id: Mapped[int | None] = fk("tasks.id", nullable=True)
    ticket_id: Mapped[int | None] = fk("tickets.id", nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(30), default="action")
    status: Mapped[str] = mapped_column(String(20), default="todo")
    priority: Mapped[str] = mapped_column(String(10), default="medium")
    owner_id: Mapped[int | None] = fk("users.id", nullable=True)
    start_date: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)
    blocked_reason: Mapped[str | None] = mapped_column(String(300))


class TaskDependency(Base):
    __tablename__ = "task_dependencies"
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    depends_on_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), primary_key=True)


class Risk(Base):
    __tablename__ = "risks"
    id: Mapped[int] = pk()
    project_id: Mapped[int] = fk("projects.id", index=True)
    kind: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(200))
    severity: Mapped[str] = mapped_column(String(10), default="medium")
    status: Mapped[str] = mapped_column(String(12), default="open")
    owner_id: Mapped[int | None] = fk("users.id", nullable=True)


class Suggestion(Base):
    __tablename__ = "suggestions"
    id: Mapped[int] = pk()
    project_id: Mapped[int] = fk("projects.id", index=True)
    summary: Mapped[str] = mapped_column(String(300))
    rationale: Mapped[str] = mapped_column(Text)
    changes: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(12), default="pending")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    decided_by_id: Mapped[int | None] = fk("users.id", nullable=True)
