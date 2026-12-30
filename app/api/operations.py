"""Agents, traces, observability, cost, knowledge, audit, quality and batch endpoints."""

from datetime import timedelta

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import alerts, insights, serialize, tickets
from ..agents import registry
from ..audit import record, verify_chain
from ..config import get_settings
from ..db import get_db
from ..errors import conflict, forbidden, invalid, not_found
from ..idempotency import run_once
from ..llm import gateway
from ..models import (AgentRun, AgentStep, AgentTrigger, AgentVersion, Alert, AuditEntry, Batch, Policy, Record, Ticket, User, utcnow)
from ..orchestrators.case_flow import run_case
from ..policies import knowledge
from ..security import can, require, visible_tickets
from ..settings_store import get_toggles, set_toggles
from ..skills import SKILLS
from ..tools import TOOLS
from evals import harness

router = APIRouter()


class TriggerIn(BaseModel):
    trigger_type: str = Field(pattern=r"^(on_category|on_action)$")
    trigger_value: str = Field(min_length=1, max_length=80)


class CreateAgent(BaseModel):
    name: str = Field(min_length=2, max_length=80, pattern=r"^[a-z0-9_]+$")
    title: str = Field(min_length=2, max_length=120)
    purpose: str = Field(min_length=10, max_length=500)
    workload: str = Field(default="summary", pattern=r"^(triage|faq|policy|orchestration|decomposition|summary)$")
    tools: list[str] = Field(default_factory=list)
    instructions: str = Field(default="")
    triggers: list[TriggerIn] = Field(default_factory=list)


class Publish(BaseModel):
    instructions: str
    note: str = ""


class Version(BaseModel):
    version: int


class PolicyIn(BaseModel):
    key: str = Field(pattern="^[a-z0-9-]{3,80}$")
    title: str = Field(min_length=3, max_length=160)
    category: str = Field(min_length=2, max_length=40)
    content: str = Field(min_length=20, max_length=50_000)


class Fault(BaseModel):
    component: str = Field(pattern="^(llm|tool)$")
    enabled: bool


class BatchIn(BaseModel):
    type: str = Field(pattern="^retriage_open$")


@router.post("/agents", status_code=201)
def create_agent(body: CreateAgent, user: User = Depends(require("agents:admin")), db: Session = Depends(get_db)):
    if body.name in registry.AGENTS:
        raise conflict(f"Agent '{body.name}' already exists.")
    for t in body.tools:
        if t not in TOOLS:
            raise invalid(f"Unknown tool '{t}'.")
    agent = registry.Agent(
        name=body.name, title=body.title, purpose=body.purpose,
        workload=body.workload, tools=tuple(body.tools),
    )
    registry.AGENTS[agent.name] = agent
    instructions = body.instructions.strip() or agent.default_instructions()
    db.add(AgentVersion(agent=agent.name, version=1, instructions=instructions, active=True, note="Created"))
    for t in body.triggers:
        db.add(AgentTrigger(agent=agent.name, trigger_type=t.trigger_type, trigger_value=t.trigger_value))
    record(db, user.email, "agent_create", "agent", agent.name,
           f"Created agent: {agent.title}" + (f" with {len(body.triggers)} trigger(s)" if body.triggers else ""))
    db.commit()
    return {"ok": True, "name": agent.name}


@router.get("/agents")
def agents(user: User = Depends(require("agents:read")), db: Session = Depends(get_db)):
    versions = db.scalars(select(AgentVersion).order_by(AgentVersion.version.desc())).all()
    all_triggers = db.scalars(select(AgentTrigger).order_by(AgentTrigger.id)).all()
    triggers_by_agent: dict[str, list[dict]] = {}
    for t in all_triggers:
        triggers_by_agent.setdefault(t.agent, []).append({
            "id": t.id, "trigger_type": t.trigger_type, "trigger_value": t.trigger_value, "active": t.active,
        })
    out = []
    for agent in registry.AGENTS.values():
        instructions, version = registry.active_instructions(db, agent.name)
        out.append({
            "name": agent.name, "title": agent.title, "purpose": agent.purpose, "owner": agent.owner,
            "tools": [{"name": t, "description": TOOLS[t].description,
                       "permission": "write (needs human approval)" if TOOLS[t].approval else "write" if TOOLS[t].write else "read"}
                      for t in agent.tools],
            "permissions": sorted({"write" if TOOLS[t].write else "read" for t in agent.tools}),
            "model_workload": agent.workload, "version": version, "instructions": instructions, "retire_on": agent.retire_on,
            "forbidden": agent.forbidden, "handoff_rules": agent.handoff_rules,
            "delegates_to": [registry.AGENTS[a].title for a in agent.delegates_to],
            "skills": [{"name": s.name, "version": s.version, "description": s.description, "tools": list(s.tools),
                        "instructions": s.instructions} for s in SKILLS.values() if s.agent == agent.name],
            "versions": [{"version": v.version, "active": v.active, "created_at": serialize.iso(v.created_at), "note": v.note}
                         for v in versions if v.agent == agent.name],
            "triggers": triggers_by_agent.get(agent.name, []),
        })
    return out


@router.get("/agents/daily-report")
def daily_report(user: User = Depends(require("agents:admin")), db: Session = Depends(get_db)):
    from datetime import timedelta as td
    today_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - td(days=1)

    def agent_stats(since, until):
        steps = db.execute(
            select(
                AgentStep.agent,
                func.count(AgentStep.id).label("total_steps"),
                func.sum(AgentStep.input_tokens).label("input_tokens"),
                func.sum(AgentStep.output_tokens).label("output_tokens"),
                func.sum(AgentStep.cost_usd).label("cost_usd"),
                func.avg(AgentStep.latency_ms).label("avg_latency_ms"),
                func.count(AgentStep.id).filter(AgentStep.status == "ok").label("success"),
                func.count(AgentStep.id).filter(AgentStep.status == "failed").label("failures"),
            ).where(AgentStep.created_at >= since, AgentStep.created_at < until)
            .group_by(AgentStep.agent)
        ).all()
        return {row.agent: {
            "steps": row.total_steps, "input_tokens": row.input_tokens or 0,
            "output_tokens": row.output_tokens or 0, "cost_usd": round(row.cost_usd or 0, 4),
            "avg_latency_ms": round(row.avg_latency_ms or 0), "success": row.success, "failures": row.failures,
        } for row in steps}

    today_stats = agent_stats(today_start, today_start + td(days=1))
    yesterday_stats = agent_stats(yesterday_start, today_start)

    runs_today = db.scalar(select(func.count(AgentRun.id)).where(AgentRun.started_at >= today_start)) or 0
    runs_yesterday = db.scalar(select(func.count(AgentRun.id)).where(
        AgentRun.started_at >= yesterday_start, AgentRun.started_at < today_start)) or 0
    tickets_today = db.scalar(select(func.count(Ticket.id)).where(Ticket.created_at >= today_start)) or 0
    resolved_today = db.scalar(select(func.count(Ticket.id)).where(
        Ticket.resolved_at >= today_start, Ticket.resolved_at.isnot(None))) or 0

    tools_today = db.execute(
        select(AgentStep.tool, func.count(AgentStep.id).label("count"))
        .where(AgentStep.created_at >= today_start, AgentStep.tool.isnot(None))
        .group_by(AgentStep.tool).order_by(func.count(AgentStep.id).desc())
    ).all()

    agents_list = []
    for name, agent in registry.AGENTS.items():
        today = today_stats.get(name, {})
        yesterday = yesterday_stats.get(name, {})
        agents_list.append({
            "name": name, "title": agent.title, "workload": agent.workload,
            "today": today if today else None,
            "yesterday": yesterday if yesterday else None,
        })

    return {
        "date": today_start.strftime("%Y-%m-%d"),
        "summary": {
            "runs_today": runs_today, "runs_yesterday": runs_yesterday,
            "tickets_created": tickets_today, "tickets_resolved": resolved_today,
        },
        "agents": agents_list,
        "tools_used": [{"tool": row.tool, "count": row.count} for row in tools_today],
    }


@router.post("/agents/{name}/versions")
def publish_agent(name: str, body: Publish, user: User = Depends(require("agents:admin")), db: Session = Depends(get_db)):
    registry.publish(db, user, name, body.instructions, body.note)
    db.commit()
    return {"ok": True}


@router.post("/agents/{name}/rollback")
def rollback_agent(name: str, body: Version, user: User = Depends(require("agents:admin")), db: Session = Depends(get_db)):
    registry.rollback(db, user, name, body.version)
    db.commit()
    return {"ok": True}


@router.post("/agents/{name}/triggers", status_code=201)
def add_trigger(name: str, body: TriggerIn, user: User = Depends(require("agents:admin")), db: Session = Depends(get_db)):
    if name not in registry.AGENTS:
        raise not_found("Agent")
    existing = db.scalar(select(AgentTrigger).where(
        AgentTrigger.agent == name, AgentTrigger.trigger_type == body.trigger_type,
        AgentTrigger.trigger_value == body.trigger_value))
    if existing:
        raise conflict("This trigger already exists for the agent.")
    trigger = AgentTrigger(agent=name, trigger_type=body.trigger_type, trigger_value=body.trigger_value)
    db.add(trigger)
    record(db, user.email, "agent_trigger_add", "agent", name,
           f"Added trigger {body.trigger_type}={body.trigger_value}")
    db.commit()
    return {"id": trigger.id, "trigger_type": trigger.trigger_type,
            "trigger_value": trigger.trigger_value, "active": trigger.active}


@router.delete("/agents/{name}/triggers/{trigger_id}")
def delete_trigger(name: str, trigger_id: int, user: User = Depends(require("agents:admin")), db: Session = Depends(get_db)):
    trigger = db.scalar(select(AgentTrigger).where(AgentTrigger.id == trigger_id, AgentTrigger.agent == name))
    if not trigger:
        raise not_found("Trigger")
    record(db, user.email, "agent_trigger_delete", "agent", name,
           f"Removed trigger {trigger.trigger_type}={trigger.trigger_value}")
    db.delete(trigger)
    db.commit()
    return {"ok": True}


def _run(db: Session, user: User, run_id: str) -> AgentRun:
    run = db.get(AgentRun, run_id)
    if run and (can(user, "tickets:read:all") or run.acting_user_id == user.id or (
            run.ticket_id and db.scalar(select(Ticket.id).where(Ticket.id == run.ticket_id, visible_tickets(user))))):
        return run
    raise not_found("Run")


@router.get("/runs/{run_id}")
def run_detail(run_id: str, user: User = Depends(require("agents:read")), db: Session = Depends(get_db)):
    return serialize.run_detail(db, _run(db, user, run_id))


@router.post("/runs/{run_id}/replay")
def replay(run_id: str, user: User = Depends(require("quality:run")), db: Session = Depends(get_db)):
    original = _run(db, user, run_id)
    if not original.ticket_id:
        raise invalid("Chat-only runs have no case to replay.")
    replayed = run_case(db, db.get(Ticket, original.ticket_id), user, mode="replay")
    before, after = original.checkpoint.get("triage"), replayed.checkpoint.get("triage")
    same = before == after
    step_count = db.scalar(select(func.count(AgentStep.id)).where(AgentStep.run_id == replayed.id))
    db.add(AgentStep(
        run_id=replayed.id, seq=step_count + 1, agent="resilience_state", action="compare_replay", status="ok",
        reasoning=f"Replay of {original.id[:8]} with side effects disabled. Classification {'matches' if same else 'differs'}.",
        output={"original": before, "replay": after},
    ))
    db.commit()
    return serialize.run_detail(db, replayed)


@router.post("/runs/{run_id}/resume")
def resume(run_id: str, user: User = Depends(require("quality:run")), db: Session = Depends(get_db),
           idempotency_key: str | None = Header(default=None)):
    run = _run(db, user, run_id)

    def apply():
        if run.status not in ("failed", "paused") or run.mode != "live":
            raise conflict("Only failed or paused live runs can be resumed.")
        ticket = db.get(Ticket, run.ticket_id) if run.ticket_id else None
        if not ticket or ticket.status in tickets.DONE:
            raise conflict("The case is already finished.")
        if tickets.pending_approval(db, ticket):
            raise conflict("This run is waiting for a human approval.", "Decide the approval to continue.")
        run_case(db, ticket, user, existing=run)
        return serialize.run_detail(db, run)

    return run_once(db, user.id, idempotency_key, ["resume", run_id], apply)


@router.get("/observability/summary")
def observability(user: User = Depends(require("observability:read")), db: Session = Depends(get_db)):
    return insights.summary(db)


@router.get("/observability/alerts")
def list_alerts(user: User = Depends(require("observability:read")), db: Session = Depends(get_db)):
    rows = db.scalars(select(Alert).order_by(Alert.acknowledged, Alert.id.desc()).limit(20))
    return [{"id": a.id, "type": a.type, "severity": a.severity, "message": a.message,
             "created_at": serialize.iso(a.created_at), "acknowledged": a.acknowledged} for a in rows]


@router.post("/observability/alerts/demo")
def demo_alert(user: User = Depends(require("agents:admin")), db: Session = Depends(get_db)):
    if get_settings().app_env != "dev":
        raise forbidden("Fault demos are only available in development.")
    ticket = db.scalar(select(Ticket).order_by(Ticket.id.desc()).limit(1))
    if not ticket:
        raise invalid("Create a ticket first.")
    with gateway._faults_lock:
        was_on = "llm" in gateway.FAULTS
        gateway.FAULTS.add("llm")
    try:
        run = run_case(db, ticket, user, mode="dry_run")
    finally:
        if not was_on:
            with gateway._faults_lock:
                gateway.FAULTS.discard("llm")
    failed = db.scalar(select(AgentStep).where(AgentStep.run_id == run.id, AgentStep.status == "failed").limit(1))
    alerts.raise_alert(db, "model_outage_demo", "critical",
                       f"Injected model outage detected: run {run.id[:8]} failed at {failed.agent}.{failed.action} (seq {failed.seq}).")
    db.commit()
    return {"run_id": run.id}


@router.post("/observability/alerts/{alert_id}/ack")
def ack(alert_id: int, user: User = Depends(require("observability:read")), db: Session = Depends(get_db)):
    alert = db.get(Alert, alert_id)
    if not alert:
        raise not_found("Alert")
    alert.acknowledged = True
    record(db, user.email, "alert_ack", "setting", alert_id, alert.message)
    db.commit()
    return {"ok": True}


@router.post("/admin/fault")
def fault(body: Fault, user: User = Depends(require("agents:admin")), db: Session = Depends(get_db)):
    if get_settings().app_env != "dev":
        raise forbidden("Fault injection is only available in development.")
    import threading
    with gateway._faults_lock:
        (gateway.FAULTS.add if body.enabled else gateway.FAULTS.discard)(body.component)
        faults = sorted(gateway.FAULTS)
    record(db, user.email, "fault_injection", "setting", body.component, f"enabled={body.enabled}")
    db.commit()
    return {"faults": faults}


@router.get("/observability/fairness")
def fairness(user: User = Depends(require("quality:run")), db: Session = Depends(get_db)):
    return insights.fairness(db)


@router.get("/cost")
def cost(user: User = Depends(require("cost:admin")), db: Session = Depends(get_db)):
    settings, toggles = get_settings(), get_toggles(db)
    month = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last30 = utcnow() - timedelta(days=30)
    spend = db.scalar(select(func.coalesce(func.sum(AgentRun.cost_usd), 0.0)).where(AgentRun.started_at >= month))
    spend30 = db.scalar(select(func.coalesce(func.sum(AgentRun.cost_usd), 0.0)).where(AgentRun.started_at >= last30))
    volume = db.scalar(select(func.count(Ticket.id)).where(Ticket.created_at >= last30))
    average = spend30 / volume if volume else 0.0
    latest = db.scalar(select(Record).where(Record.kind == "benchmark").order_by(Record.id.desc()).limit(1))
    return {
        "llm_mode": gateway.mode(), "settings": toggles,
        "budgets": {"monthly_usd": settings.monthly_budget_usd, "per_case_tokens": settings.case_token_budget,
                    "requests_per_minute": settings.requests_per_minute},
        "month_spend_usd": spend, "avg_cost_per_ticket_usd": average, "monthly_ticket_volume": volume,
        "forecast": [{"label": f"{m}x", "tickets": volume * m, "cost_usd": average * volume * m} for m in (1, 5)],
        "routes": gateway.routing_table(toggles),
        "benchmarks": [row | {"created_at": serialize.iso(latest.created_at)} for row in latest.data["rows"]] if latest else [],
    }


@router.put("/cost/settings")
def cost_settings(body: dict[str, bool], user: User = Depends(require("cost:admin")), db: Session = Depends(get_db)):
    value = set_toggles(db, body)
    record(db, user.email, "token_saving", "setting", "token_saving", str(value), approved_by=user.email)
    db.commit()
    return cost(user, db)


@router.post("/cost/benchmark")
def run_benchmark(user: User = Depends(require("cost:admin")), db: Session = Depends(get_db)):
    rows = insights.benchmark(db)
    db.commit()
    return {"rows": len(rows)}


def _policy(db: Session, p: Policy) -> dict:
    approver = db.get(User, p.approved_by_id) if p.approved_by_id else None
    return {"id": p.id, "key": p.key, "title": p.title, "category": p.category, "version": p.version, "status": p.status,
            "content": p.content, "approved_by": approver.name if approver else None, "updated_at": serialize.iso(p.updated_at)}


@router.get("/policies")
def policies(user: User = Depends(require("tickets:create")), db: Session = Depends(get_db)):
    query = select(Policy).order_by(Policy.key, Policy.version.desc())
    if not can(user, "knowledge:write"):
        query = query.where(Policy.status == "approved")
    return [_policy(db, p) for p in db.scalars(query)]


@router.post("/policies", status_code=201)
def draft_policy(body: PolicyIn, user: User = Depends(require("knowledge:write")), db: Session = Depends(get_db)):
    policy = knowledge.create_version(db, user, **body.model_dump())
    db.commit()
    return _policy(db, policy)


@router.post("/policies/{policy_id}/approve")
def approve_policy(policy_id: int, user: User = Depends(require("knowledge:write")), db: Session = Depends(get_db)):
    policy = db.get(Policy, policy_id)
    if not policy:
        raise not_found("Policy")
    if policy.status != "draft":
        raise conflict("Only drafts can be approved.")
    knowledge.activate(db, user, policy)
    gateway.clear_caches()
    db.commit()
    return _policy(db, policy)


@router.post("/policies/{key}/rollback")
def rollback_policy(key: str, body: Version, user: User = Depends(require("knowledge:write")), db: Session = Depends(get_db)):
    policy = knowledge.rollback(db, user, key, body.version)
    gateway.clear_caches()
    db.commit()
    return _policy(db, policy)


@router.get("/audit")
def audit(entity: str = "", user: User = Depends(require("audit:read")), db: Session = Depends(get_db)):
    query = select(AuditEntry)
    if entity:
        query = query.where(AuditEntry.entity == entity)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(AuditEntry.id.desc()).limit(200))
    return {"items": [{"id": a.id, "at": serialize.iso(a.at), "actor": a.actor, "action": a.action, "entity": a.entity,
                       "entity_id": a.entity_id, "details": a.details, "approved_by": a.approved_by, "hash": a.hash}
                      for a in rows],
            "chain_valid": verify_chain(db), "total": total}


def _report(row: Record) -> dict:
    return row.data | {"id": row.id, "created_at": serialize.iso(row.created_at)}


@router.get("/evals")
def latest_eval(user: User = Depends(require("quality:run")), db: Session = Depends(get_db)):
    row = db.scalar(select(Record).where(Record.kind == "eval").order_by(Record.id.desc()).limit(1))
    return _report(row) if row else None


@router.post("/evals/run")
def run_evals(user: User = Depends(require("quality:run")), db: Session = Depends(get_db)):
    report = harness.run_suite()
    row = Record(kind="eval", data=report)
    db.add(row)
    if not report["passed"]:
        alerts.raise_alert(db, "quality_regression", "critical",
                           f"Evaluation gate failed: pass rate {report['pass_rate']:.0%}. The release is blocked.")
    record(db, user.email, "eval_run", "setting", "evals", f"passed={report['passed']} rate={report['pass_rate']:.2f}")
    db.commit()
    return _report(row)


def _batch(b: Batch) -> dict:
    return {"id": b.id, "type": b.type, "status": b.status, "total": len(b.items),
            "succeeded": sum(i["status"] == "ok" for i in b.items), "failed": sum(i["status"] == "failed" for i in b.items),
            "cost_usd": b.cost_usd, "created_at": serialize.iso(b.created_at)}


def _process(db: Session, user: User, batch: Batch) -> None:
    """Re-triage as a dry run in the low-priority lane. Only unfinished items run; failures retry selectively."""
    items = [dict(i) for i in batch.items]
    for item in items:
        if item["status"] == "ok":
            continue
        item["attempts"] += 1
        ticket = db.get(Ticket, item["ticket_id"])
        run = run_case(db, ticket, user, mode="dry_run", lane="batch")
        failed = run.status == "failed" or db.scalar(select(AgentStep.id).where(AgentStep.run_id == run.id, AgentStep.status == "failed"))
        item.update(status="failed" if failed else "ok", run_id=run.id)
        batch.cost_usd += run.cost_usd
    batch.items = items
    batch.status = "failed" if any(i["status"] == "failed" for i in items) else "completed"
    db.commit()


@router.get("/batches")
def batches(user: User = Depends(require("quality:run")), db: Session = Depends(get_db)):
    return [_batch(b) for b in db.scalars(select(Batch).order_by(Batch.id.desc()).limit(20))]


@router.post("/batches", status_code=201)
def create_batch(body: BatchIn, user: User = Depends(require("quality:run")), db: Session = Depends(get_db),
                 idempotency_key: str | None = Header(default=None)):
    def apply():
        open_ids = db.scalars(select(Ticket.id).where(Ticket.status.not_in(tickets.DONE)).order_by(Ticket.id).limit(100)).all()
        batch = Batch(type=body.type, items=[{"ticket_id": i, "status": "pending", "attempts": 0} for i in open_ids])
        db.add(batch)
        db.commit()
        _process(db, user, batch)
        return _batch(batch)

    return run_once(db, user.id, idempotency_key, body, apply)


@router.post("/batches/{batch_id}/retry")
def retry_batch(batch_id: int, user: User = Depends(require("quality:run")), db: Session = Depends(get_db)):
    batch = db.get(Batch, batch_id)
    if not batch:
        raise not_found("Batch")
    _process(db, user, batch)
    return _batch(batch)
