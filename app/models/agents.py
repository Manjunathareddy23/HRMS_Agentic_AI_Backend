"""Agent versions, runs, steps, messages and completed side effects."""

from datetime import datetime

from sqlalchemy import JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .base import fk, new_id, pk, utcnow


class AgentVersion(Base):
    __tablename__ = "agent_versions"
    __table_args__ = (UniqueConstraint("agent", "version"),)
    id: Mapped[int] = pk()
    agent: Mapped[str] = mapped_column(String(40))
    version: Mapped[int]
    instructions: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(default=False)
    note: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    ticket_id: Mapped[int | None] = fk("tickets.id", nullable=True, index=True)
    orchestrator: Mapped[str] = mapped_column(String(120), default="Intake")
    ticket_type: Mapped[str] = mapped_column(String(40), default="chat")
    mode: Mapped[str] = mapped_column(String(10), default="live")
    working_mode: Mapped[str] = mapped_column(String(10), default="auto")
    status: Mapped[str] = mapped_column(String(20), default="running", index=True)
    terminal_reason: Mapped[str | None] = mapped_column(String(40))
    acting_user_id: Mapped[int | None] = fk("users.id", nullable=True)
    started_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    ended_at: Mapped[datetime | None]
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cache_read_tokens: Mapped[int] = mapped_column(default=0)
    cache_hits: Mapped[int] = mapped_column(default=0)
    cost_usd: Mapped[float] = mapped_column(default=0)
    latency_ms: Mapped[int] = mapped_column(default=0)
    checkpoint: Mapped[dict] = mapped_column(JSON, default=dict)


class AgentStep(Base):
    __tablename__ = "agent_steps"
    id: Mapped[int] = pk()
    run_id: Mapped[str] = fk("agent_runs.id", index=True)
    seq: Mapped[int]
    agent: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(60))
    tool: Mapped[str | None] = mapped_column(String(60))
    model: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(20))
    reasoning: Mapped[str] = mapped_column(Text, default="")
    input: Mapped[dict | None] = mapped_column(JSON)
    output: Mapped[dict | None] = mapped_column(JSON)
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cache_read_tokens: Mapped[int] = mapped_column(default=0)
    cost_usd: Mapped[float] = mapped_column(default=0)
    latency_ms: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AgentMessage(Base):
    """One agent-to-agent message: a request, or the reply to one."""

    __tablename__ = "agent_messages"
    id: Mapped[int] = pk()
    run_id: Mapped[str] = fk("agent_runs.id", index=True)
    reply_to: Mapped[int | None] = fk("agent_messages.id", nullable=True)
    case_id: Mapped[str] = mapped_column(String(40))
    sender: Mapped[str] = mapped_column(String(40))
    recipient: Mapped[str] = mapped_column(String(40))
    kind: Mapped[str] = mapped_column(String(10))
    task: Mapped[str] = mapped_column(String(60))
    skill: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(12))
    payload: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AgentTrigger(Base):
    __tablename__ = "agent_triggers"
    __table_args__ = (UniqueConstraint("agent", "trigger_type", "trigger_value"),)
    id: Mapped[int] = pk()
    agent: Mapped[str] = mapped_column(String(80))
    trigger_type: Mapped[str] = mapped_column(String(30))
    trigger_value: Mapped[str] = mapped_column(String(80), default="*")
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class WorkflowStep(Base):
    """One row per side effect per case; the unique key makes retries and resumes safe."""

    __tablename__ = "workflow_steps"
    __table_args__ = (UniqueConstraint("case_key", "step_key"),)
    id: Mapped[int] = pk()
    case_key: Mapped[str] = mapped_column(String(60))
    step_key: Mapped[str] = mapped_column(String(80))
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    completed_at: Mapped[datetime] = mapped_column(default=utcnow)
