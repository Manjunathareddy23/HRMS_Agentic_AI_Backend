"""Run tracing: every agent step is persisted (checkpoint), totalled and exported as an OpenTelemetry span."""

from collections.abc import Callable
from functools import partial

from opentelemetry import trace
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..llm import gateway
from ..models import AgentMessage, AgentRun, AgentStep, Ticket, User, utcnow
from ..privacy import mask
from ..settings_store import get_toggles
from ..skills.loader import Skill
from . import messaging
from .registry import AGENTS, ORCHESTRATORS, active_instructions

tracer = trace.get_tracer("hiredesk.agents")


class Halted(Exception):
    pass


class LimitExceeded(Exception):
    pass


class Run:
    def __init__(self, db: Session, ticket: Ticket | None, actor: User | None, mode: str = "live",
                 existing: AgentRun | None = None, lane: str | None = None):
        self.db, self.ticket, self.actor, self.mode, self.lane = db, ticket, actor, mode, lane
        self.dry = mode != "live"
        self.toggles = get_toggles(db)
        if existing:
            self.row = existing
            self.row.status, self.row.ended_at, self.row.terminal_reason = "running", None, None
        else:
            self.row = AgentRun(ticket_id=ticket.id if ticket else None, mode=mode,
                                ticket_type=ticket.category if ticket else "chat",
                                acting_user_id=actor.id if actor else ticket.requester_id, checkpoint={})
            db.add(self.row)
            db.flush()
        self.seq = db.scalar(select(func.count(AgentStep.id)).where(AgentStep.run_id == self.row.id))
        # The orchestrator that delegates this run's work.
        self.lead = (self.row.checkpoint or {}).get("lead", ORCHESTRATORS[0])

    def check(self) -> None:
        """Before every step: honour human halt and the case token budget."""
        if not self.ticket:
            return
        if not self.dry:
            self.db.refresh(self.ticket, ["automation_halted"])
            if self.ticket.automation_halted:
                raise Halted
        spent = self.db.scalar(select(func.coalesce(func.sum(AgentRun.input_tokens + AgentRun.output_tokens), 0))
                               .where(AgentRun.ticket_id == self.ticket.id, AgentRun.mode == "live"))
        if spent >= get_settings().case_token_budget:
            raise LimitExceeded("The token budget for this case is used up.")

    def _message(self, sender: str, recipient: str, kind: str, task: str, status: str, payload: dict | None,
                 skill: str | None = None, error: str | None = None, reply_to: int | None = None) -> AgentMessage:
        message = AgentMessage(
            run_id=self.row.id, reply_to=reply_to, case_id=self.ticket.number if self.ticket else self.row.id,
            sender=sender, recipient=recipient, kind=kind, task=task, skill=skill, status=status,
            payload=mask(payload), error=mask(error),
        )
        self.db.add(message)
        self.db.flush()
        return message

    def send(self, sender: str, recipient: str, task: str, payload: dict,
             skill: Skill | None = None) -> tuple[AgentMessage, BaseModel]:
        ref = skill.ref if skill else None
        try:
            parsed = messaging.validate(sender, recipient, task, payload)
        except messaging.MessageRejected as exc:
            self._message(sender, recipient, "request", task, "refused", None, skill=ref, error=str(exc))
            raise
        return self._message(sender, recipient, "request", task, "sent", parsed.model_dump(), skill=ref), parsed

    def reply(self, request: AgentMessage, payload: dict | None = None, status: str = "completed",
              error: str | None = None) -> None:
        self._message(request.recipient, request.sender, "reply", request.task, status, payload,
                      skill=request.skill, error=error, reply_to=request.id)

    def delegate(self, sender: str, recipient: str, task: str, payload: dict,
                 handler: Callable[[BaseModel], dict], skill: Skill | None = None) -> dict:
        """One request and its reply. A handler may set "reply_status" (for example "waiting")."""
        request, parsed = self.send(sender, recipient, task, payload, skill)
        try:
            result = handler(parsed)
        except Halted:
            self.reply(request, status="halted")
            raise
        except Exception as exc:
            self.reply(request, status="failed", error=str(exc)[:500])
            raise
        status = result.pop("reply_status", "completed")
        self.reply(request, result, status)
        return result

    def llm_call(self, agent: str, prompt_messages: list[dict], schema, offline, context: list[str] | None = None,
                 workload: str | None = None, skill: Skill | None = None) -> Callable[[], gateway.LLMResult]:
        """Does the database work now and returns a thread-safe closure for the model call."""
        self.check()
        month = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        spend = self.db.scalar(select(func.coalesce(func.sum(AgentRun.cost_usd), 0.0)).where(AgentRun.started_at >= month))
        if spend >= get_settings().monthly_budget_usd:
            raise LimitExceeded("The monthly model budget has been reached.")
        system, version = active_instructions(self.db, agent)
        if skill:
            system = f"{system}\n\nSkill {skill.ref}:\n{skill.instructions}"
        owner = self.ticket.requester_id if self.ticket else self.actor.id
        return partial(
            gateway.complete,
            workload or AGENTS[agent].workload, gateway.Prompt(system, prompt_messages, context or []), schema, offline,
            toggles=self.toggles,
            metadata={"ticket_type": self.row.ticket_type, "agent": agent, "run_id": self.row.id,
                      "case_id": self.ticket.number if self.ticket else self.row.id, "agent_version": version},
            lane=self.lane or ("urgent" if self.ticket and self.ticket.priority == "urgent" else "standard"),
            # Private cases never share cached responses between people.
            scope=f"user-{owner}",
        )

    def llm(self, *args, **kwargs) -> gateway.LLMResult:
        return self.llm_call(*args, **kwargs)()

    def step(self, agent: str, action: str, reasoning: str, *, status: str = "ok", tool: str | None = None,
             input: dict | None = None, output: dict | None = None, llm: gateway.LLMResult | None = None,
             error: str | None = None) -> None:
        self.seq += 1
        step = AgentStep(
            run_id=self.row.id, seq=self.seq, agent=agent, action=action, tool=tool, status=status,
            reasoning=mask(reasoning), input=mask(input), output=mask(output), error=mask(error),
        )
        if llm:
            step.model, step.input_tokens, step.output_tokens = llm.model, llm.input_tokens, llm.output_tokens
            step.cache_read_tokens, step.cost_usd, step.latency_ms = llm.cache_read_tokens, llm.cost_usd, llm.latency_ms
            if llm.retry_summary:
                step.output = {**(step.output or {}), "retry_summary": llm.retry_summary}
            row = self.row
            row.input_tokens = (row.input_tokens or 0) + llm.input_tokens + llm.cache_write_tokens
            row.output_tokens = (row.output_tokens or 0) + llm.output_tokens
            row.cache_read_tokens = (row.cache_read_tokens or 0) + llm.cache_read_tokens
            row.cache_hits = (row.cache_hits or 0) + int(llm.cache_hit)
            row.cost_usd = (row.cost_usd or 0) + llm.cost_usd
            row.latency_ms = (row.latency_ms or 0) + llm.latency_ms
        with tracer.start_as_current_span(f"agent.{agent}.{action}", attributes={
            "run.id": self.row.id, "case.id": self.ticket.number if self.ticket else "", "agent": agent, "tool": tool or "",
            "status": status, "tokens.input": step.input_tokens or 0, "tokens.output": step.output_tokens or 0,
            "cost.usd": step.cost_usd or 0.0,
        }):
            self.db.add(step)
        self.db.commit()

    def checkpoint(self, **state) -> None:
        self.row.checkpoint = {**(self.row.checkpoint or {}), **state}
        self.db.commit()

    def finish(self, status: str, terminal_reason: str) -> AgentRun:
        self.row.status, self.row.terminal_reason, self.row.ended_at = status, terminal_reason, utcnow()
        with tracer.start_as_current_span("agent.run.end", attributes={"run.id": self.row.id, "terminal_reason": terminal_reason}):
            pass
        self.db.commit()
        return self.row
